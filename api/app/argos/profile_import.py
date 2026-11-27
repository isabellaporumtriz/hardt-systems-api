from __future__ import annotations

import re

from hashlib import sha256
from typing import Any

from sqlalchemy import (
    func,
    select,
)
from sqlalchemy.orm import Session

from app.argos.meta_pool import (
    add_meta_profile,
    deserialize_meta_payload,
    serialize_meta_payload,
)
from app.argos.models import (
    ArgosMetaProfile,
)


MAX_PROFILE_IMPORT_BYTES = (
    2 * 1024 * 1024
)

DEFAULT_IMPORTED_PROFILE_CAPACITY = 2


MANUAL_COOKIE_AUTH_MARKER = (
    "__ARGOS_MANUAL_COOKIE__"
)


class ArgosProfileImportError(
    RuntimeError
):
    pass


def _looks_like_email(
    value: str,
) -> bool:
    value = str(
        value or ""
    ).strip()

    return (
        "@" in value
        and "." in value.split(
            "@",
            1,
        )[-1]
    )


def _normalize_totp_secret(
    value: str,
) -> str:
    normalized = re.sub(
        r"\s+",
        "",
        str(
            value or ""
        ),
    ).upper()

    if not normalized:
        raise ArgosProfileImportError(
            "TOTP_SECRET_REQUIRED"
        )

    if not re.fullmatch(
        r"[A-Z2-7]+=*",
        normalized,
    ):
        raise ArgosProfileImportError(
            "TOTP_SECRET_INVALID"
        )

    return normalized


def _profile_ref(
    *,
    facebook_id: str,
    primary_email: str,
) -> str:
    identity = (
        f"{facebook_id}|{primary_email}"
    ).encode(
        "utf-8"
    )

    digest = sha256(
        identity
    ).hexdigest()[:12]

    return f"meta_{digest}"



def _normalize_email_first_profile_line(
    raw_line: str,
) -> str:
    """
    Formatos email-first aceitos:

    5 campos:
        email
        :senha_facebook
        :username_auxiliar
        :totp_secret
        :url_facebook

    6 campos:
        email
        :senha_email
        :senha_facebook
        :data_nascimento
        :totp_secret
        :url_facebook

    O Facebook ID é extraído de:
        facebook.com/profile.php?id=...

    Os formatos PIPE e os formatos
    canônicos existentes permanecem
    inalterados.
    """

    line = str(
        raw_line or ""
    ).strip()

    if (
        not line
        or "|" in line
    ):
        return line

    # Tolera escapes literais provenientes
    # de copy/paste/Markdown.
    line = (
        line
        .replace(r"\@", "@")
        .replace(r"\:", ":")
    )

    first = (
        line.split(
            ":",
            1,
        )[0]
        .strip()
    )

    if not _looks_like_email(
        first
    ):
        return line

    primary_email = ""
    email_password = ""
    facebook_password = ""
    totp_secret = ""
    facebook_value = ""

    # ---------------------------------------------------------
    # Variante de 6 campos, com data.
    # ---------------------------------------------------------

    parts_6 = [
        part.strip()
        for part in line.split(
            ":",
            5,
        )
    ]

    if (
        len(parts_6) == 6
        and re.fullmatch(
            r"\d{1,2}/\d{1,2}/\d{4}",
            parts_6[3],
        )
    ):
        (
            primary_email,
            email_password,
            facebook_password,
            _birth_date,
            totp_secret,
            facebook_value,
        ) = parts_6

    else:
        # -----------------------------------------------------
        # Variante de 5 campos, sem data.
        #
        # maxsplit=4 preserva o ":" de https://
        # dentro do último campo.
        # -----------------------------------------------------

        parts_5 = [
            part.strip()
            for part in line.split(
                ":",
                4,
            )
        ]

        if len(parts_5) != 5:
            return line

        (
            primary_email,
            facebook_password,
            _supplier_username,
            totp_secret,
            facebook_value,
        ) = parts_5

        # Este fornecedor não fornece
        # senha separada do e-mail neste
        # formato. O campo 2 é a senha Meta.
        email_password = ""

    if not _looks_like_email(
        primary_email
    ):
        raise ArgosProfileImportError(
            "PRIMARY_EMAIL_INVALID"
        )

    if not facebook_password:
        raise ArgosProfileImportError(
            "FACEBOOK_PASSWORD_REQUIRED"
        )

    match = re.search(
        r"facebook\.com/profile\.php\?id=(\d+)",
        facebook_value,
        flags=re.IGNORECASE,
    )

    if match is None:
        raise ArgosProfileImportError(
            "FACEBOOK_PROFILE_URL_INVALID"
        )

    facebook_id = (
        match.group(1)
        .strip()
    )

    normalized_totp = (
        _normalize_totp_secret(
            totp_secret
        )
    )

    # Converte somente o formato email-first
    # para o formato TOTP canônico existente.
    #
    # O restante do Argos não precisa conhecer
    # este fornecedor.
    return ":".join(
        [
            facebook_id,
            facebook_password,
            normalized_totp,
            primary_email,
            email_password,
        ]
    )


def _parse_manual_cookie_line(
    raw_line: str,
    *,
    line_number: int,
) -> dict[str, Any]:
    """
    Formato manual-cookie:

        facebook_id
        | username
        | primary_email
        | facebook_password
        | recovery_email
        | meta_cookie
        | optional_extra

    O cookie é persistido somente dentro
    do encrypted_payload.

    Nenhum segredo é retornado para o front.
    """

    parts = [
        part.strip()
        for part in str(
            raw_line or ""
        ).split("|")
    ]

    if len(parts) not in {
        6,
        7,
    }:
        raise ArgosProfileImportError(
            "MANUAL_COOKIE_FIELDS_INVALID"
        )

    # =========================================================
    # HARDT — SUPPLIER MANUAL COOKIE V2
    #
    # Formato adicional aceito:
    #
    # facebook_id
    # | facebook_password
    # | primary_email
    # | email_password
    # | recovery_email
    # | meta_cookie
    # | friends
    #
    # Só ativa quando TODAS as evidências abaixo batem.
    # O formato legado permanece exatamente com a semântica
    # anterior.
    # =========================================================

    candidate_c_user = re.search(
        r"(?:^|;)c_user=(\d+)(?:;|$)",
        parts[5],
    )

    supplier_layout = (
        len(parts) == 7
        and parts[0].isdigit()
        and _looks_like_email(
            parts[2]
        )
        and _looks_like_email(
            parts[4]
        )
        and parts[6].isdigit()
        and candidate_c_user
        is not None
        and candidate_c_user.group(1)
        == parts[0]
    )

    if supplier_layout:
        facebook_id = parts[0]

        # Neste fornecedor, o login Meta é
        # explicitamente o Facebook ID.
        username = facebook_id

        primary_email = parts[2]

        # Senha FACEBOOK é o segundo campo.
        password = parts[1]

        supplier_email_password = (
            parts[3]
        )

        recovery_email = parts[4]
        meta_cookie = parts[5]

        # Número de amigos.
        auxiliary_token = parts[6]

        # Não usamos Facebook ID como
        # nome administrativo do perfil.
        imported_display_name = ""

    else:
        # ---------------------------------------------
        # FORMATO LEGADO — INALTERADO
        # ---------------------------------------------
        facebook_id = parts[0]
        username = parts[1]
        primary_email = parts[2]
        password = parts[3]
        recovery_email = parts[4]
        meta_cookie = parts[5]

        auxiliary_token = (
            parts[6]
            if len(parts) == 7
            else ""
        )

        supplier_email_password = ""

        imported_display_name = (
            username
        )

    if not facebook_id:
        raise ArgosProfileImportError(
            "FACEBOOK_ID_REQUIRED"
        )

    if not facebook_id.isdigit():
        raise ArgosProfileImportError(
            "FACEBOOK_ID_INVALID"
        )

    if not username:
        raise ArgosProfileImportError(
            "MANUAL_COOKIE_USERNAME_REQUIRED"
        )

    if not _looks_like_email(
        primary_email
    ):
        raise ArgosProfileImportError(
            "PRIMARY_EMAIL_INVALID"
        )

    if not password:
        raise ArgosProfileImportError(
            "FACEBOOK_PASSWORD_REQUIRED"
        )

    if (
        recovery_email
        and not _looks_like_email(
            recovery_email
        )
    ):
        raise ArgosProfileImportError(
            "RECOVERY_EMAIL_INVALID"
        )

    if not meta_cookie:
        raise ArgosProfileImportError(
            "META_COOKIE_REQUIRED"
        )

    generated_ref = _profile_ref(
        facebook_id=facebook_id,
        primary_email=primary_email,
    )

    suffix = facebook_id[-4:]

    # Mantemos o e-mail primeiro no label.
    # Há código administrativo que extrai
    # o e-mail dessa posição.
    label = (
        f"{primary_email} "
        f"· Facebook …{suffix}"
    )

    payload = {
        "schema_version": 2,
        "source":
            "hardt_admin_txt_import_manual_cookie",

        "auth_mode":
            "manual_cookie",

        "username":
            username,

        "facebook_id":
            facebook_id,

        "primary_email":
            primary_email,

        "password":
            password,

        # Intencionalmente vazio.
        # NÃO inventamos TOTP.
        "totp_secret":
            "",

        "email_password":
            supplier_email_password,

        "recovery_email":
            recovery_email,

        "recovery_email_password":
            "",

        "two_factor_site":
            "",

        "auxiliary_token":
            auxiliary_token,

        # Segredo armazenado somente no
        # encrypted_payload do Argos.
        "meta_cookie":
            meta_cookie,
    }

    return {
        "line_number":
            line_number,

        "facebook_id":
            facebook_id,

        "primary_email":
            primary_email,

        "profile_ref":
            generated_ref,

        "label":
            label,

        "display_name":
            imported_display_name,

        "payload":
            payload,
    }


def _parse_line(
    raw_line: str,
    *,
    line_number: int,
) -> dict[str, Any]:
    line = str(
        raw_line or ""
    ).strip()

    if not line:
        raise ArgosProfileImportError(
            "EMPTY_LINE"
        )

    # ---------------------------------------------------------
    # Formato alternativo MANUAL_COOKIE.
    #
    # O caminho antigo abaixo permanece inalterado.
    # ---------------------------------------------------------
    if "|" in line:
        return _parse_manual_cookie_line(
            line,
            line_number=line_number,
        )

    # ---------------------------------------------------------
    # Formato oficial:
    #
    # facebook_id
    # :senha_facebook
    # :totp_secret
    # :email_principal
    # :senha_email
    # :extra_1
    # :extra_2
    #
    # maxsplit=6 preserva ':' dentro do último campo.
    # ---------------------------------------------------------

    # Compatibilidade com fornecedor:
    # email:senha_email:senha_facebook:data:totp:url_facebook
    line = _normalize_email_first_profile_line(
        line
    )

    parts = [
        part.strip()
        for part in line.split(
            ":",
            6,
        )
    ]

    if len(parts) < 5:
        raise ArgosProfileImportError(
            "PROFILE_LINE_FIELDS_MISSING"
        )

    facebook_id = parts[0]
    password = parts[1]
    totp_secret = parts[2]
    primary_email = parts[3]
    email_password = parts[4]

    extra_1 = (
        parts[5]
        if len(parts) > 5
        else ""
    )

    extra_2 = (
        parts[6]
        if len(parts) > 6
        else ""
    )

    if not facebook_id:
        raise ArgosProfileImportError(
            "FACEBOOK_ID_REQUIRED"
        )

    if not facebook_id.isdigit():
        raise ArgosProfileImportError(
            "FACEBOOK_ID_INVALID"
        )

    if not password:
        raise ArgosProfileImportError(
            "FACEBOOK_PASSWORD_REQUIRED"
        )

    if not _looks_like_email(
        primary_email
    ):
        raise ArgosProfileImportError(
            "PRIMARY_EMAIL_INVALID"
        )

    normalized_totp = (
        _normalize_totp_secret(
            totp_secret
        )
    )

    recovery_email = ""
    recovery_email_password = ""

    two_factor_site = ""
    auxiliary_token = ""

    if extra_1:
        if _looks_like_email(
            extra_1
        ):
            recovery_email = (
                extra_1
            )

            recovery_email_password = (
                extra_2
            )

        else:
            two_factor_site = (
                extra_1
            )

            auxiliary_token = (
                extra_2
            )

    generated_ref = _profile_ref(
        facebook_id=facebook_id,
        primary_email=primary_email,
    )

    suffix = facebook_id[-4:]

    label = (
        f"{primary_email} "
        f"· Facebook …{suffix}"
    )

    payload = {
        "schema_version": 1,
        "source":
            "hardt_admin_txt_import",

        "facebook_id":
            facebook_id,

        "primary_email":
            primary_email,

        "password":
            password,

        "totp_secret":
            normalized_totp,

        "email_password":
            email_password,

        "recovery_email":
            recovery_email,

        "recovery_email_password":
            recovery_email_password,

        "two_factor_site":
            two_factor_site,

        "auxiliary_token":
            auxiliary_token,
    }

    return {
        "line_number":
            line_number,

        "facebook_id":
            facebook_id,

        "primary_email":
            primary_email,

        "profile_ref":
            generated_ref,

        "label":
            label,

        "payload":
            payload,
    }


def import_meta_profiles_text(
    db: Session,
    *,
    text: str,
) -> dict[str, Any]:
    raw_lines = str(
        text or ""
    ).splitlines()

    parsed = []

    for line_number, raw_line in enumerate(
        raw_lines,
        start=1,
    ):
        stripped = raw_line.strip()

        if (
            not stripped
            or stripped.startswith("#")
        ):
            continue

        try:
            item = _parse_line(
                stripped,
                line_number=line_number,
            )

        except ArgosProfileImportError as exc:
            raise ArgosProfileImportError(
                f"LINE_{line_number}:"
                f"{exc}"
            ) from exc

        parsed.append(
            item
        )

    if not parsed:
        raise ArgosProfileImportError(
            "NO_VALID_PROFILES"
        )

    refs = [
        item["profile_ref"]
        for item in parsed
    ]

    if len(refs) != len(
        set(refs)
    ):
        raise ArgosProfileImportError(
            "DUPLICATE_PROFILE_IN_FILE"
        )

    max_order = db.scalar(
        select(
            func.max(
                ArgosMetaProfile
                .allocation_order
            )
        )
    )

    next_order = int(
        max_order or 0
    ) + 1

    created_count = 0
    updated_count = 0

    result_profiles = []

    try:
        for item in parsed:
            facebook_id = str(
                item["facebook_id"]
            )

            generated_ref = str(
                item["profile_ref"]
            )

            existing = db.scalar(
                select(
                    ArgosMetaProfile
                ).where(
                    ArgosMetaProfile
                    .profile_ref
                    == generated_ref
                )
            )

            if existing is None:
                existing = db.scalar(
                    select(
                        ArgosMetaProfile
                    )
                    .where(
                        ArgosMetaProfile
                        .facebook_id
                        == facebook_id
                    )
                    .order_by(
                        ArgosMetaProfile
                        .created_at
                        .asc()
                    )
                    .limit(1)
                )

            if existing is not None:
                # ---------------------------------------------
                # Mantém profile_ref e allocation_order
                # existentes para não quebrar sessões,
                # assignments ou histórico.
                # ---------------------------------------------

                existing.label = str(
                    item["label"]
                )

                existing.facebook_id = (
                    facebook_id
                )

                existing.encrypted_payload = (
                    serialize_meta_payload(
                        item["payload"]
                    )
                )

                db.flush()

                profile = existing
                import_status = "updated"
                updated_count += 1

            else:
                profile = add_meta_profile(
                    db,
                    label=str(
                        item["label"]
                    ),
                    profile_ref=(
                        generated_ref
                    ),
                    facebook_id=(
                        facebook_id
                    ),
                    payload=dict(
                        item["payload"]
                    ),
                    allocation_order=(
                        next_order
                    ),
                    capacity=(
                        DEFAULT_IMPORTED_PROFILE_CAPACITY
                    ),
                    notes=(
                        "Importado via "
                        "Hardt Admin TXT."
                    ),
                )

                next_order += 1
                import_status = "created"
                created_count += 1

            imported_display_name = str(
                item.get(
                    "display_name"
                )
                or ""
            ).strip()

            # Só preenche automaticamente quando
            # ainda não há nome/apelido administrativo.
            #
            # Nunca sobrescreve edição manual existente.
            if (
                imported_display_name
                and not str(
                    profile.display_name
                    or ""
                ).strip()
            ):
                profile.display_name = (
                    imported_display_name
                )

                db.flush()

            result_profiles.append(
                {
                    "id":
                        str(profile.id),

                    "profile_ref":
                        profile.profile_ref,

                    "label":
                        profile.label,

                    "facebook_id_suffix":
                        (
                            profile.facebook_id[-4:]
                            if profile.facebook_id
                            else None
                        ),

                    "allocation_order":
                        profile.allocation_order,

                    "status":
                        profile.status,

                    "capacity":
                        profile.capacity,

                    "import_status":
                        import_status,

                    "totp_configured":
                        True,
                }
            )

        db.commit()

    except Exception:
        db.rollback()
        raise

    return {
        "total":
            len(result_profiles),

        "created":
            created_count,

        "updated":
            updated_count,

        "profiles":
            result_profiles,
    }


def resolve_meta_profile_for_worker(
    db: Session,
    *,
    profile_ref: str,
) -> dict[str, Any]:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    if not profile_ref:
        raise ArgosProfileImportError(
            "PROFILE_REF_REQUIRED"
        )

    profile = db.scalar(
        select(
            ArgosMetaProfile
        ).where(
            ArgosMetaProfile.profile_ref
            == profile_ref
        )
    )

    if profile is None:
        raise ArgosProfileImportError(
            "META_PROFILE_NOT_FOUND"
        )

    payload = deserialize_meta_payload(
        profile.encrypted_payload
    )

    auth_mode = str(
        payload.get(
            "auth_mode"
        )
        or "totp"
    ).strip().lower()

    if auth_mode not in {
        "totp",
        "manual_cookie",
    }:
        raise ArgosProfileImportError(
            "META_PROFILE_AUTH_MODE_INVALID"
        )

    legacy_pointer_only = (
        "credential_source" in payload
        and "session_name" in payload
        and not any(
            key in payload
            for key in (
                "facebook_id",
                "primary_email",
                "email",
                "password",
                "facebook_password",
                "totp_secret",
                "two_factor_secret",
            )
        )
    )

    if legacy_pointer_only:
        raise ArgosProfileImportError(
            "META_PROFILE_REMOTE_CREDENTIALS_NOT_MIGRATED"
        )

    facebook_id = str(
        payload.get("facebook_id")
        or profile.facebook_id
        or ""
    ).strip()

    primary_email = str(
        payload.get("primary_email")
        or payload.get("email")
        or ""
    ).strip()

    password = str(
        payload.get("password")
        or payload.get(
            "facebook_password"
        )
        or ""
    )

    totp_secret = str(
        payload.get("totp_secret")
        or payload.get(
            "two_factor_secret"
        )
        or ""
    )

    if not (
        facebook_id
        or primary_email
    ):
        raise ArgosProfileImportError(
            "META_PROFILE_LOGIN_MISSING"
        )

    if not password:
        raise ArgosProfileImportError(
            "META_PROFILE_PASSWORD_MISSING"
        )

    if (
        auth_mode == "totp"
        and not totp_secret
    ):
        raise ArgosProfileImportError(
            "META_PROFILE_TOTP_MISSING"
        )

    if auth_mode == "manual_cookie":
        meta_cookie = str(
            payload.get(
                "meta_cookie"
            )
            or ""
        ).strip()

        if not meta_cookie:
            raise ArgosProfileImportError(
                "META_PROFILE_COOKIE_MISSING"
            )

        # Marcador interno de compatibilidade.
        #
        # NÃO é um segredo TOTP.
        # NÃO é persistido como TOTP.
        # NÃO expõe o cookie.
        #
        # Ele permite que os contratos antigos
        # continuem recebendo um totp_secret
        # não-vazio sem alterar os módulos
        # congelados.
        worker_totp_secret = (
            MANUAL_COOKIE_AUTH_MARKER
        )

    else:
        worker_totp_secret = (
            totp_secret
        )

    return {
        "profile_ref":
            profile.profile_ref,

        "label":
            profile.label,

        "allocation_order":
            profile.allocation_order,

        "facebook_id":
            facebook_id,

        "primary_email":
            primary_email,

        "password":
            password,

        "totp_secret":
            worker_totp_secret,

        "email_password":
            str(
                payload.get(
                    "email_password"
                )
                or ""
            ),

        "recovery_email":
            str(
                payload.get(
                    "recovery_email"
                )
                or ""
            ),

        "recovery_email_password":
            str(
                payload.get(
                    "recovery_email_password"
                )
                or ""
            ),

        "two_factor_site":
            str(
                payload.get(
                    "two_factor_site"
                )
                or ""
            ),

        "auxiliary_token":
            str(
                payload.get(
                    "auxiliary_token"
                )
                or ""
            ),
    }



# =====================================================================
# ADSPOWER IMPORT BOUNDARY
#
# Resolver exclusivo para criação do browser profile.
# Não é utilizado por LOGIN_META, CREATE_BUSINESS,
# META_DOMAIN, BUSINESS_INFO ou WABA.
# =====================================================================

def resolve_meta_profile_for_adspower_import(
    db: Session,
    *,
    profile_ref: str,
) -> dict[str, Any]:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    if not profile_ref:
        raise ArgosProfileImportError(
            "PROFILE_REF_REQUIRED"
        )

    profile = db.scalar(
        select(
            ArgosMetaProfile
        ).where(
            ArgosMetaProfile.profile_ref
            == profile_ref
        )
    )

    if profile is None:
        raise ArgosProfileImportError(
            "META_PROFILE_NOT_FOUND"
        )

    payload = deserialize_meta_payload(
        profile.encrypted_payload
    )

    auth_mode = str(
        payload.get(
            "auth_mode"
        )
        or "totp"
    ).strip().lower()

    if auth_mode not in {
        "totp",
        "manual_cookie",
    }:
        raise ArgosProfileImportError(
            "META_PROFILE_AUTH_MODE_INVALID"
        )

    facebook_id = str(
        payload.get(
            "facebook_id"
        )
        or profile.facebook_id
        or ""
    ).strip()

    primary_email = str(
        payload.get(
            "primary_email"
        )
        or payload.get(
            "email"
        )
        or ""
    ).strip()

    username = str(
        payload.get(
            "username"
        )
        or primary_email
        or facebook_id
        or ""
    ).strip()

    password = str(
        payload.get(
            "facebook_password"
        )
        or payload.get(
            "password"
        )
        or ""
    )

    meta_cookie = str(
        payload.get(
            "meta_cookie"
        )
        or ""
    ).strip()

    fakey = str(
        payload.get(
            "totp_secret"
        )
        or payload.get(
            "two_factor_secret"
        )
        or ""
    ).replace(
        " ",
        "",
    ).strip()

    if not facebook_id:
        raise ArgosProfileImportError(
            "FACEBOOK_ID_REQUIRED"
        )

    if not username:
        raise ArgosProfileImportError(
            "ADSPOWER_USERNAME_REQUIRED"
        )

    if not password:
        raise ArgosProfileImportError(
            "ADSPOWER_PASSWORD_REQUIRED"
        )

    return {
        "profile_ref":
            profile.profile_ref,
        "facebook_id":
            facebook_id,
        "username":
            username,
        "password":
            password,
        "primary_email":
            primary_email,

        # Segredos abaixo são devolvidos APENAS
        # pela rota protegida por worker token.
        "cookie":
            meta_cookie,
        "fakey":
            fakey,

        "auth_mode":
            auth_mode,
        "allocation_order":
            profile.allocation_order,
    }
