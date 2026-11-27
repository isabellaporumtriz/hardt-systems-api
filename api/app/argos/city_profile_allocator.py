from __future__ import annotations

import unicodedata
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.argos.meta_pool import (
    ACTIVE_ASSIGNMENT_STATUSES,
    count_active_assignments,
    deserialize_meta_payload,
    serialize_meta_payload,
)
from app.argos.models import (
    ArgosMetaAssignment,
    ArgosMetaProfile,
    ArgosOperation,
    ArgosProxy,
)


class ArgosCityProfileError(RuntimeError):
    pass


# =====================================================================
# ARGOS_CITY_PROFILE_REUSE_COMPLETE_GUARD_V1
#
# Um perfil que já possui uma operação ativa só pode receber
# a segunda BM quando TODAS as operações ativas anteriores
# já ultrapassaram o fluxo principal de BUSINESS_INFO.
#
# Mantém alinhamento com a semântica já usada em finalization.py.
# =====================================================================

PROFILE_REUSE_READY_STEPS = frozenset(
    {
        "BUSINESS_INFO_COMPLETE",
        "BUSINESS_VERIFICATION_REVIEW",
        "BUSINESS_VERIFIED",
        "HARDT_ADMIN_ACCESS_PENDING",
        "HARDT_ADMIN_ACCESS_INVITED",
        "HARDT_ADMIN_ACCESS_COMPLETE",
        "COMPLETED",
    }
)


def _profile_existing_operations_complete(
    db: Session,
    *,
    profile_id: UUID,
) -> bool:
    assignments = list(
        db.scalars(
            select(ArgosMetaAssignment)
            .where(
                ArgosMetaAssignment.meta_profile_id
                == profile_id,
                ArgosMetaAssignment.status.in_(
                    tuple(ACTIVE_ASSIGNMENT_STATUSES)
                ),
            )
        ).all()
    )

    for assignment in assignments:
        operation = db.get(
            ArgosOperation,
            assignment.operation_id,
        )

        if operation is None:
            return False

        if (
            str(operation.status or "")
            .strip()
            .lower()
            == "completed"
        ):
            continue

        current_step = (
            str(operation.current_step or "")
            .strip()
            .upper()
        )

        if current_step not in PROFILE_REUSE_READY_STEPS:
            return False

    return True


def _norm(value: Any) -> str:
    text = unicodedata.normalize(
        "NFKD",
        str(value or ""),
    )

    text = "".join(
        char
        for char in text
        if not unicodedata.combining(char)
    )

    return " ".join(
        text.lower().strip().split()
    )


# =====================================================================
# ARGOS_PROXY_GEO_METADATA_V1
#
# Separa:
# - requested_* : cidade/UF da empresa;
# - resolved_*  : localização física/comercial do proxy;
# - geo_match   : relação do proxy com uma NOVA empresa.
#
# Proxies legados continuam compatíveis via city/state.
# =====================================================================


# =====================================================================
# ARGOS_LOCATION_PATH_SEQUENCE_NORMALIZATION_V1
#
# IPRoyal pode entregar location_path como:
#   ["Brazil"]
# ou persistido como:
#   "['Brazil']"
#
# Normalizamos somente o LEAF para o guard GEO.
# Um path específico continua específico:
#   ["Brazil", "Minas Gerais"] -> "minas gerais"
# =====================================================================

def _norm_location_path_leaf(
    value: Any,
) -> str:
    parsed = value

    if isinstance(parsed, str):
        raw = parsed.strip()

        if (
            len(raw) >= 2
            and raw[0] in "[("
            and raw[-1] in "])"
        ):
            try:
                import ast

                candidate = ast.literal_eval(raw)

                if isinstance(
                    candidate,
                    (list, tuple),
                ):
                    parsed = candidate

            except (
                ValueError,
                SyntaxError,
            ):
                pass

    if isinstance(
        parsed,
        (list, tuple),
    ):
        normalized = [
            _norm(item)
            for item in parsed
            if _norm(item)
        ]

        return (
            normalized[-1]
            if normalized
            else ""
        )

    return _norm(parsed)


def proxy_city_metadata(
    proxy: ArgosProxy,
) -> dict[str, Any]:
    try:
        payload = deserialize_meta_payload(
            proxy.encrypted_payload
        )
    except Exception:
        payload = {}

    resolved_city = str(
        payload.get("resolved_city")
        or payload.get("city")
        or ""
    ).strip()

    resolved_state = str(
        payload.get("resolved_state")
        or payload.get("state")
        or ""
    ).strip().upper()

    requested_city = str(
        payload.get("requested_city")
        or ""
    ).strip()

    requested_state = str(
        payload.get("requested_state")
        or ""
    ).strip().upper()

    return {
        # Legado: city/state continuam sendo a localização resolvida.
        "city":
            resolved_city,
        "state":
            resolved_state,

        "requested_city":
            requested_city,
        "requested_state":
            requested_state,
        "resolved_city":
            resolved_city,
        "resolved_state":
            resolved_state,
        "geo_match":
            str(
                payload.get("geo_match")
                or ""
            ).strip().lower(),

        "country":
            str(
                payload.get("country")
                or proxy.country
                or ""
            ).strip().upper(),

        "order_id":
            str(
                payload.get("order_id")
                or ""
            ).strip(),

        "location_id":
            payload.get("location_id"),

        "location_name":
            payload.get("location_name"),

        "location_path":
            payload.get("location_path"),

        "product_id":
            payload.get("product_id"),

        "product_plan_id":
            payload.get(
                "product_plan_id"
            ),

        "price_usd":
            str(
                payload.get("price_usd")
                or ""
            ).strip(),
    }


def proxy_geo_match(
    proxy: ArgosProxy,
    *,
    city: str,
    state: str,
) -> str | None:
    """
    Classifica um proxy BR existente contra a localização
    de UMA NOVA empresa.

    Prioridade semântica:
    exact_city > same_state > country_only.
    """
    city = " ".join(
        str(city or "").split()
    )
    state = str(
        state or ""
    ).strip().upper()

    if not city or not state:
        return None

    metadata = proxy_city_metadata(
        proxy
    )

    if (
        _norm(metadata["country"])
        not in {"br", "brazil", "brasil"}
    ):
        return None

    resolved_city = str(
        metadata["resolved_city"]
        or ""
    ).strip()

    resolved_state = str(
        metadata["resolved_state"]
        or ""
    ).strip().upper()

    if (
        resolved_city
        and resolved_state
        and _norm(resolved_city)
        == _norm(city)
        and _norm(resolved_state)
        == _norm(state)
    ):
        return "exact_city"

    if (
        resolved_state
        and _norm(resolved_state)
        == _norm(state)
    ):
        return "same_state"

    # ARGOS_NATIONAL_PROXY_SCOPE_V1
    #
    # country_only é reservado ao endpoint nacional.
    # Um proxy city/state-specific de outra UF não pode
    # ser reinterpretado como fallback Brasil.
    if resolved_city or resolved_state:
        return None

    if (
        str(
            metadata.get("geo_match")
            or ""
        ).strip().lower()
        == "country_only"
    ):
        return "country_only"

    location_name = _norm(
        metadata.get("location_name")
        or ""
    )

    location_path = _norm(
        metadata.get("location_path")
        or ""
    )

    if (
        location_name
        in {
            "brazil",
            "brasil",
        }
        and location_path
        in {
            "brazil",
            "brasil",
        }
    ):
        return "country_only"

    return None


def proxy_geo_rank(
    proxy: ArgosProxy,
    *,
    city: str,
    state: str,
) -> int | None:
    match = proxy_geo_match(
        proxy,
        city=city,
        state=state,
    )

    return {
        "exact_city": 0,
        "same_state": 1,
        "country_only": 2,
    }.get(match)


def proxy_matches_city(
    proxy: ArgosProxy,
    *,
    city: str,
    state: str,
) -> bool:
    # Mantém a semântica histórica desta função:
    # SOMENTE cidade + UF exatas.
    return (
        proxy_geo_match(
            proxy,
            city=city,
            state=state,
        )
        == "exact_city"
    )


def get_profile_proxy(
    db: Session,
    *,
    profile_ref: str,
) -> ArgosProxy | None:
    return db.scalar(
        select(ArgosProxy)
        .where(
            ArgosProxy.assigned_profile_ref
            == str(profile_ref).strip()
        )
        .order_by(
            ArgosProxy.created_at.asc()
        )
        .limit(1)
    )


def inspect_city_profile_candidate(
    db: Session,
    *,
    city: str,
    state: str,
) -> dict[str, Any]:
    """
    SOMENTE LEITURA.

    Prioridade:
    1. proxy BR exact_city;
    2. proxy BR same_state;
    3. proxy BR country_only;
    4. perfil VIRGEM sem proxy;
    5. nenhum perfil elegível.

    O mode externo de reutilização permanece
    REUSE_SAME_CITY_PROXY por compatibilidade.
    A precisão real fica em geo_match.
    """
    city = " ".join(
        str(city or "").split()
    )
    state = str(
        state or ""
    ).strip().upper()

    if not city:
        raise ArgosCityProfileError(
            "COMPANY_CITY_REQUIRED"
        )

    if not state:
        raise ArgosCityProfileError(
            "COMPANY_STATE_REQUIRED"
        )

    profiles = list(
        db.scalars(
            select(ArgosMetaProfile)
            .where(
                ArgosMetaProfile.status
                == "available"
            )
            .order_by(
                ArgosMetaProfile
                .allocation_order
                .asc(),
                ArgosMetaProfile
                .created_at
                .asc(),
                ArgosMetaProfile
                .id
                .asc(),
            )
        ).all()
    )

    fresh_candidate = None
    best_reuse = None
    best_reuse_rank = None
    skipped = []

    for profile in profiles:
        active = count_active_assignments(
            db,
            meta_profile_id=profile.id,
        )

        if active >= int(
            profile.capacity or 0
        ):
            skipped.append(
                {
                    "profile_ref":
                        profile.profile_ref,
                    "reason":
                        "CAPACITY_FULL",
                    "active":
                        active,
                    "capacity":
                        profile.capacity,
                }
            )
            continue

        proxy = get_profile_proxy(
            db,
            profile_ref=profile.profile_ref,
        )

        if proxy is None:
            # Perfis antigos já utilizados sem proxy
            # continuam intocados.
            if active != 0:
                skipped.append(
                    {
                        "profile_ref":
                            profile.profile_ref,
                        "reason":
                            "LEGACY_PROFILE_IN_USE_WITHOUT_PROXY",
                        "active":
                            active,
                        "capacity":
                            profile.capacity,
                    }
                )
                continue

            if fresh_candidate is None:
                fresh_candidate = {
                    "mode":
                        "NEW_CITY_PROXY",
                    "profile_id":
                        str(profile.id),
                    "profile_ref":
                        profile.profile_ref,
                    "label":
                        profile.label,
                    "active":
                        active,
                    "capacity":
                        profile.capacity,
                    "city":
                        city,
                    "state":
                        state,
                    "requested_city":
                        city,
                    "requested_state":
                        state,
                    "geo_match":
                        None,
                }

            continue

        if proxy.status != "assigned":
            skipped.append(
                {
                    "profile_ref":
                        profile.profile_ref,
                    "reason":
                        "PROXY_NOT_READY",
                    "proxy_status":
                        proxy.status,
                }
            )
            continue

        geo_match = proxy_geo_match(
            proxy,
            city=city,
            state=state,
        )

        geo_rank = proxy_geo_rank(
            proxy,
            city=city,
            state=state,
        )

        if (
            geo_match is None
            or geo_rank is None
        ):
            skipped.append(
                {
                    "profile_ref":
                        profile.profile_ref,
                    "reason":
                        "PROXY_LOCATION_MISMATCH",
                    "proxy_status":
                        proxy.status,
                }
            )
            continue

        if (
            active > 0
            and not _profile_existing_operations_complete(
                db,
                profile_id=profile.id,
            )
        ):
            skipped.append(
                {
                    "profile_ref":
                        profile.profile_ref,
                    "reason":
                        "EXISTING_OPERATION_NOT_COMPLETE",
                    "active":
                        active,
                    "capacity":
                        profile.capacity,
                }
            )
            continue

        metadata = proxy_city_metadata(
            proxy
        )

        candidate = {
            # Compatibilidade externa.
            "mode":
                "REUSE_SAME_CITY_PROXY",
            "profile_id":
                str(profile.id),
            "profile_ref":
                profile.profile_ref,
            "label":
                profile.label,
            "active":
                active,
            "capacity":
                profile.capacity,
            "proxy_id":
                str(proxy.id),

            "requested_city":
                city,
            "requested_state":
                state,

            "city":
                metadata["resolved_city"],
            "state":
                metadata["resolved_state"],
            "resolved_city":
                metadata["resolved_city"],
            "resolved_state":
                metadata["resolved_state"],

            "geo_match":
                geo_match,
            "location_id":
                metadata["location_id"],
        }

        # Perfis já vêm ordenados por allocation_order.
        # Só substituímos o candidato se o nível GEO
        # for estritamente melhor.
        if (
            best_reuse is None
            or best_reuse_rank is None
            or geo_rank < best_reuse_rank
        ):
            best_reuse = candidate
            best_reuse_rank = geo_rank

    if best_reuse is not None:
        return best_reuse

    if fresh_candidate is not None:
        return fresh_candidate

    raise ArgosCityProfileError(
        f"NO_PROFILE_AVAILABLE_FOR_CITY:"
        f"{city}/{state}"
    )


# =====================================================================
# ARGOS_ATOMIC_GEO_PRIORITY_V1
#
# Reserva atômica conhecendo cidade/UF da empresa.
#
# PRIORIDADE:
# 1. exact_city;
# 2. same_state;
# 3. country_only;
# 4. perfil VIRGEM sem proxy;
# 5. erro.
#
# COMPATIBILIDADE:
# reutilização continua expondo mode=REUSE_SAME_CITY_PROXY
# para não quebrar company_intake existente.
# O nível real é retornado em geo_match.
#
# SEGURANÇA:
# - lock da operação;
# - idempotência;
# - descoberta read-only;
# - lock do perfil com SKIP LOCKED;
# - revalidação de capacidade;
# - revalidação do MESMO nível geo após lock;
# - guard da BM anterior antes de slot 2;
# - NÃO faz commit.
# =====================================================================


def reserve_city_profile_for_operation(
    db: Session,
    *,
    operation_id: UUID,
    city: str,
    state: str,
) -> dict[str, Any]:
    city = " ".join(
        str(city or "").split()
    )
    state = str(
        state or ""
    ).strip().upper()

    if not city:
        raise ArgosCityProfileError(
            "COMPANY_CITY_REQUIRED"
        )

    if not state:
        raise ArgosCityProfileError(
            "COMPANY_STATE_REQUIRED"
        )

    # -------------------------------------------------------------
    # 1. LOCK DA OPERAÇÃO
    # -------------------------------------------------------------
    operation = db.scalar(
        select(ArgosOperation)
        .where(
            ArgosOperation.id
            == operation_id
        )
        .with_for_update()
    )

    if operation is None:
        raise ArgosCityProfileError(
            "ARGOS_OPERATION_NOT_FOUND"
        )

    company_data = (
        operation.company_data
        if isinstance(
            operation.company_data,
            dict,
        )
        else {}
    )

    operation_city = " ".join(
        str(
            company_data.get("cidade")
            or ""
        ).split()
    )

    operation_state = str(
        company_data.get("estado")
        or ""
    ).strip().upper()

    if (
        operation_city
        and _norm(operation_city)
        != _norm(city)
    ):
        raise ArgosCityProfileError(
            "OPERATION_CITY_MISMATCH"
        )

    if (
        operation_state
        and _norm(operation_state)
        != _norm(state)
    ):
        raise ArgosCityProfileError(
            "OPERATION_STATE_MISMATCH"
        )

    # -------------------------------------------------------------
    # 2. IDEMPOTÊNCIA
    # -------------------------------------------------------------
    existing = db.scalar(
        select(ArgosMetaAssignment)
        .where(
            ArgosMetaAssignment.operation_id
            == operation.id,
            ArgosMetaAssignment.status.in_(
                tuple(
                    ACTIVE_ASSIGNMENT_STATUSES
                )
            ),
        )
        .order_by(
            ArgosMetaAssignment
            .created_at
            .desc()
        )
        .limit(1)
    )

    if existing is not None:
        profile = db.get(
            ArgosMetaProfile,
            existing.meta_profile_id,
        )

        if profile is None:
            raise ArgosCityProfileError(
                "META_PROFILE_NOT_FOUND"
            )

        proxy = get_profile_proxy(
            db,
            profile_ref=profile.profile_ref,
        )

        active = count_active_assignments(
            db,
            meta_profile_id=profile.id,
        )

        if proxy is None:
            # Primeira operação reservou o perfil,
            # mas o proxy ainda não foi comprado/persistido.
            if active != 1:
                raise ArgosCityProfileError(
                    "CITY_PROFILE_STATE_INCONSISTENT"
                )

            return {
                "mode":
                    "NEW_CITY_PROXY",
                "assignment_id":
                    str(existing.id),
                "profile_id":
                    str(profile.id),
                "profile_ref":
                    profile.profile_ref,
                "label":
                    profile.label,
                "active_before":
                    0,
                "active_after":
                    active,
                "capacity":
                    profile.capacity,
                "proxy_id":
                    None,
                "city":
                    city,
                "state":
                    state,
                "requested_city":
                    city,
                "requested_state":
                    state,
                "geo_match":
                    None,
                "idempotent":
                    True,
            }

        if proxy.status != "assigned":
            raise ArgosCityProfileError(
                "EXISTING_ASSIGNMENT_PROXY_NOT_READY"
            )

        geo_match = proxy_geo_match(
            proxy,
            city=city,
            state=state,
        )

        if geo_match is None:
            raise ArgosCityProfileError(
                "EXISTING_ASSIGNMENT_PROXY_LOCATION_MISMATCH"
            )

        metadata = proxy_city_metadata(
            proxy
        )

        return {
            # Compatibilidade externa.
            "mode":
                "REUSE_SAME_CITY_PROXY",
            "assignment_id":
                str(existing.id),
            "profile_id":
                str(profile.id),
            "profile_ref":
                profile.profile_ref,
            "label":
                profile.label,
            "active_before":
                max(0, active - 1),
            "active_after":
                active,
            "capacity":
                profile.capacity,
            "proxy_id":
                str(proxy.id),

            "requested_city":
                city,
            "requested_state":
                state,

            "city":
                metadata["resolved_city"],
            "state":
                metadata["resolved_state"],
            "resolved_city":
                metadata["resolved_city"],
            "resolved_state":
                metadata["resolved_state"],

            "geo_match":
                geo_match,
            "location_id":
                metadata["location_id"],
            "idempotent":
                True,
        }

    # -------------------------------------------------------------
    # 3. DESCOBERTA READ-ONLY DOS CANDIDATOS
    # -------------------------------------------------------------
    profiles = list(
        db.scalars(
            select(ArgosMetaProfile)
            .where(
                ArgosMetaProfile.status
                == "available"
            )
            .order_by(
                ArgosMetaProfile
                .allocation_order
                .asc(),
                ArgosMetaProfile
                .created_at
                .asc(),
                ArgosMetaProfile
                .id
                .asc(),
            )
        ).all()
    )

    exact_ids: list[UUID] = []
    state_ids: list[UUID] = []
    country_ids: list[UUID] = []
    fresh_ids: list[UUID] = []

    for profile in profiles:
        active = count_active_assignments(
            db,
            meta_profile_id=profile.id,
        )

        if active >= int(
            profile.capacity or 0
        ):
            continue

        proxy = get_profile_proxy(
            db,
            profile_ref=profile.profile_ref,
        )

        if proxy is None:
            # Novo proxy só nasce em perfil virgem.
            if active == 0:
                fresh_ids.append(
                    profile.id
                )
            continue

        if proxy.status != "assigned":
            continue

        geo_match = proxy_geo_match(
            proxy,
            city=city,
            state=state,
        )

        if geo_match is None:
            continue

        if (
            active > 0
            and not _profile_existing_operations_complete(
                db,
                profile_id=profile.id,
            )
        ):
            continue

        if geo_match == "exact_city":
            exact_ids.append(
                profile.id
            )
        elif geo_match == "same_state":
            state_ids.append(
                profile.id
            )
        elif geo_match == "country_only":
            country_ids.append(
                profile.id
            )

    # Preserva order de profile dentro de cada nível,
    # mas GEO sempre vence allocation_order de nível inferior.
    candidates = (
        [
            (
                profile_id,
                "REUSE_SAME_CITY_PROXY",
                "exact_city",
            )
            for profile_id in exact_ids
        ]
        + [
            (
                profile_id,
                "REUSE_SAME_CITY_PROXY",
                "same_state",
            )
            for profile_id in state_ids
        ]
        + [
            (
                profile_id,
                "REUSE_SAME_CITY_PROXY",
                "country_only",
            )
            for profile_id in country_ids
        ]
        + [
            (
                profile_id,
                "NEW_CITY_PROXY",
                None,
            )
            for profile_id in fresh_ids
        ]
    )

    # -------------------------------------------------------------
    # 4. LOCK + REVALIDAÇÃO + RESERVA
    # -------------------------------------------------------------
    for (
        candidate_id,
        expected_mode,
        expected_geo_match,
    ) in candidates:
        profile = db.scalar(
            select(ArgosMetaProfile)
            .where(
                ArgosMetaProfile.id
                == candidate_id,
                ArgosMetaProfile.status
                == "available",
            )
            .with_for_update(
                skip_locked=True
            )
            .limit(1)
        )

        # Outro processo está usando este perfil.
        if profile is None:
            continue

        active = count_active_assignments(
            db,
            meta_profile_id=profile.id,
        )

        capacity = int(
            profile.capacity or 0
        )

        if active >= capacity:
            continue

        proxy = get_profile_proxy(
            db,
            profile_ref=profile.profile_ref,
        )

        locked_geo_match = None

        if (
            expected_mode
            == "REUSE_SAME_CITY_PROXY"
        ):
            if proxy is None:
                continue

            if proxy.status != "assigned":
                continue

            locked_geo_match = (
                proxy_geo_match(
                    proxy,
                    city=city,
                    state=state,
                )
            )

            # Revalidação forte:
            # o proxy precisa continuar exatamente
            # no nível GEO pelo qual entrou na fila.
            if (
                locked_geo_match
                != expected_geo_match
            ):
                continue

            if (
                active > 0
                and not _profile_existing_operations_complete(
                    db,
                    profile_id=profile.id,
                )
            ):
                continue

        else:
            # NEW_CITY_PROXY:
            # obrigatoriamente perfil completamente virgem.
            if active != 0:
                continue

            if proxy is not None:
                continue

        assignment = ArgosMetaAssignment(
            operation_id=operation.id,
            meta_profile_id=profile.id,
            status="reserved",
            reserved_at=datetime.now(
                timezone.utc
            ),
            login_completed_at=None,
            released_at=None,
            business_id=None,
            last_error=None,
        )

        db.add(
            assignment
        )

        # NÃO COMMITA.
        # O chamador controla a transação.
        db.flush()

        result = {
            "mode":
                expected_mode,
            "assignment_id":
                str(assignment.id),
            "profile_id":
                str(profile.id),
            "profile_ref":
                profile.profile_ref,
            "label":
                profile.label,
            "active_before":
                active,
            "active_after":
                active + 1,
            "capacity":
                profile.capacity,

            "requested_city":
                city,
            "requested_state":
                state,

            "city":
                city,
            "state":
                state,

            "geo_match":
                locked_geo_match,
            "idempotent":
                False,
        }

        if proxy is not None:
            metadata = (
                proxy_city_metadata(
                    proxy
                )
            )

            result.update(
                {
                    "proxy_id":
                        str(proxy.id),

                    "city":
                        metadata[
                            "resolved_city"
                        ],
                    "state":
                        metadata[
                            "resolved_state"
                        ],

                    "resolved_city":
                        metadata[
                            "resolved_city"
                        ],
                    "resolved_state":
                        metadata[
                            "resolved_state"
                        ],

                    "location_id":
                        metadata[
                            "location_id"
                        ],

                    "geo_match":
                        locked_geo_match,
                }
            )

        else:
            result["proxy_id"] = None
            result["resolved_city"] = ""
            result["resolved_state"] = ""

        return result

    raise ArgosCityProfileError(
        f"NO_PROFILE_AVAILABLE_FOR_CITY:"
        f"{city}/{state}"
    )


# =====================================================================
# ARGOS_PERSIST_GEO_PROXY_V1
#
# Persiste proxy comprado após confirmação do provider.
# Não compra nada e não faz commit.
#
# requested_* são obrigatórios.
# resolved_* podem ser vazios quando geo_match=country_only.
# =====================================================================


def persist_purchased_city_proxy(
    db: Session,
    *,
    profile_ref: str,
    purchased: dict[str, Any],
) -> ArgosProxy:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    if not profile_ref:
        raise ArgosCityProfileError(
            "PROFILE_REF_REQUIRED"
        )

    host = str(
        purchased.get("host")
        or ""
    ).strip()

    port = str(
        purchased.get("port")
        or ""
    ).strip()

    user = str(
        purchased.get("user")
        or ""
    ).strip()

    password = str(
        purchased.get("password")
        or ""
    ).strip()

    requested_city = " ".join(
        str(
            purchased.get(
                "requested_city"
            )
            or purchased.get("city")
            or ""
        ).split()
    )

    requested_state = str(
        purchased.get(
            "requested_state"
        )
        or purchased.get("state")
        or ""
    ).strip().upper()

    resolved_city = " ".join(
        str(
            purchased.get(
                "resolved_city"
            )
            or purchased.get("city")
            or ""
        ).split()
    )

    resolved_state = str(
        purchased.get(
            "resolved_state"
        )
        or purchased.get("state")
        or ""
    ).strip().upper()

    country = str(
        purchased.get("country")
        or "BR"
    ).strip().upper()

    geo_match = str(
        purchased.get("geo_match")
        or ""
    ).strip().lower()

    if geo_match not in {
        "exact_city",
        "same_state",
        "country_only",
    }:
        if (
            resolved_city
            and resolved_state
            and _norm(resolved_city)
            == _norm(requested_city)
            and _norm(resolved_state)
            == _norm(requested_state)
        ):
            geo_match = "exact_city"
        elif (
            resolved_state
            and _norm(resolved_state)
            == _norm(requested_state)
        ):
            geo_match = "same_state"
        else:
            location_name = _norm(
                purchased.get("location_name")
                or ""
            )
            location_path = _norm(
                purchased.get("location_path")
                or ""
            )

            if (
                not resolved_city
                and not resolved_state
                and location_name
                in {
                    "brazil",
                    "brasil",
                }
                and location_path
                in {
                    "brazil",
                    "brasil",
                }
            ):
                geo_match = "country_only"

    # ARGOS_PERSIST_NATIONAL_PROXY_SCOPE_V1
    #
    # Persistência também precisa respeitar o contrato GEO.
    # Um endpoint city/state-specific nunca pode entrar no banco
    # reinterpretado como fallback nacional.
    if geo_match == "country_only":
        location_name = _norm(
            purchased.get("location_name")
            or ""
        )
        location_path = (
            _norm_location_path_leaf(
                purchased.get(
                    "location_path"
                )
                or ""
            )
        )

        if (
            resolved_city
            or resolved_state
            or location_name
            not in {
                "brazil",
                "brasil",
            }
            or location_path
            not in {
                "brazil",
                "brasil",
            }
        ):
            raise ArgosCityProfileError(
                "PURCHASED_PROXY_COUNTRY_SCOPE_INVALID"
            )

    if not (
        host
        and port.isdigit()
        and user
        and password
        and requested_city
        and requested_state
        and geo_match
    ):
        raise ArgosCityProfileError(
            "PURCHASED_PROXY_INVALID"
        )

    if (
        geo_match == "exact_city"
        and (
            not resolved_city
            or not resolved_state
        )
    ):
        raise ArgosCityProfileError(
            "PURCHASED_PROXY_EXACT_LOCATION_MISSING"
        )

    if (
        geo_match == "same_state"
        and not resolved_state
    ):
        raise ArgosCityProfileError(
            "PURCHASED_PROXY_STATE_LOCATION_MISSING"
        )

    existing_for_profile = (
        get_profile_proxy(
            db,
            profile_ref=profile_ref,
        )
    )

    purchase_order_id = str(
        purchased.get("order_id")
        or ""
    ).strip()

    if existing_for_profile is not None:
        existing_metadata = (
            proxy_city_metadata(
                existing_for_profile
            )
        )

        if (
            purchase_order_id
            and existing_metadata[
                "order_id"
            ]
            == purchase_order_id
        ):
            return existing_for_profile

        if (
            str(
                existing_for_profile.host
                or ""
            ).strip()
            == host
            and str(
                existing_for_profile.port
                or ""
            ).strip()
            == port
        ):
            return existing_for_profile

        raise ArgosCityProfileError(
            "PROFILE_ALREADY_HAS_OTHER_PROXY"
        )

    duplicate = db.scalar(
        select(ArgosProxy)
        .where(
            ArgosProxy.host == host,
            ArgosProxy.port == port,
        )
        .limit(1)
    )

    if duplicate is not None:
        raise ArgosCityProfileError(
            "PURCHASED_PROXY_ALREADY_EXISTS"
        )

    secret_payload = (
        serialize_meta_payload(
            {
                "user":
                    user,
                "password":
                    password,

                # Compatibilidade legada:
                "city":
                    resolved_city,
                "state":
                    resolved_state,

                # Contrato geo V1:
                "requested_city":
                    requested_city,
                "requested_state":
                    requested_state,
                "resolved_city":
                    resolved_city,
                "resolved_state":
                    resolved_state,
                "geo_match":
                    geo_match,
                "country":
                    country,

                "order_id":
                    purchase_order_id,

                "location_id":
                    purchased.get(
                        "location_id"
                    ),

                "location_name":
                    purchased.get(
                        "location_name"
                    ),

                "location_path":
                    purchased.get(
                        "location_path"
                    ),

                "product_id":
                    purchased.get(
                        "product_id"
                    ),

                "product_plan_id":
                    purchased.get(
                        "product_plan_id"
                    ),

                "price_usd":
                    str(
                        purchased.get(
                            "price_usd"
                        )
                        or ""
                    ),
            }
        )
    )

    proxy = ArgosProxy(
        provider="iproyal",
        protocol="http",
        host=host,
        port=port,
        country=country,
        status="assigning",
        assigned_profile_ref=
            profile_ref,
        adspower_proxy_id=None,
        encrypted_payload=
            secret_payload,
        assigned_at=None,
        last_error=None,
    )

    db.add(proxy)
    db.flush()

    return proxy
