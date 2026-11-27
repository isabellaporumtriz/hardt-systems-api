from __future__ import annotations

from datetime import datetime, timezone
import re
import time
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from botocore.exceptions import ClientError

from app.argos.sites_storage import (
    get_argos_sites_r2_client,
    site_object_key,
)
from app.core.config import settings


class MetaManualError(
    RuntimeError
):
    pass


_META_NAME_RE = re.compile(
    r"""\bname\s*=\s*(['"])facebook-domain-verification\1""",
    re.IGNORECASE,
)

_META_CONTENT_RE = re.compile(
    r"""\bcontent\s*=\s*(['"])([^'"]+)\1""",
    re.IGNORECASE,
)

_EXISTING_META_RE = re.compile(
    r"""<meta\b[^>]*\bname\s*=\s*(['"])facebook-domain-verification\1[^>]*>""",
    re.IGNORECASE,
)

_TOKEN_RE = re.compile(
    r"^[A-Za-z0-9._:-]{6,256}$",
)


def _extract_token(
    value: str,
) -> str:
    raw = str(value or "").strip()

    if not raw:
        raise MetaManualError(
            "META_VERIFICATION_TAG_REQUIRED"
        )

    # Aceita tanto:
    # <meta name="facebook-domain-verification" content="...">
    # quanto somente o token.
    if "<" in raw or ">" in raw:
        if not _META_NAME_RE.search(raw):
            raise MetaManualError(
                "META_VERIFICATION_TAG_NAME_INVALID"
            )

        match = _META_CONTENT_RE.search(
            raw
        )

        if not match:
            raise MetaManualError(
                "META_VERIFICATION_TAG_CONTENT_MISSING"
            )

        token = str(
            match.group(2) or ""
        ).strip()

    else:
        token = raw

    if not _TOKEN_RE.fullmatch(
        token
    ):
        raise MetaManualError(
            "META_VERIFICATION_TOKEN_INVALID"
        )

    return token


def _public_url(
    *,
    hostname: str,
    site_url: str | None,
) -> str:
    raw = str(site_url or "").strip()

    if raw.startswith(
        ("http://", "https://")
    ):
        parts = urlsplit(raw)

        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path or "/",
                "",
                "",
            )
        )

    return "https://" + hostname + "/"


def _public_contains_tag(
    *,
    url: str,
    token: str,
) -> bool:
    for attempt in range(45):
        separator = (
            "&"
            if "?" in url
            else "?"
        )

        bust = (
            url
            + separator
            + "_argos_meta="
            + str(
                int(
                    time.time() * 1000
                )
            )
        )

        try:
            request = Request(
                bust,
                headers={
                    "User-Agent":
                        "HardtSystems-Argos/1.0",
                    "Cache-Control":
                        "no-cache, no-store, max-age=0, must-revalidate",
                    "Pragma":
                        "no-cache",
                },
            )

            with urlopen(
                request,
                timeout=10,
            ) as response:
                body = response.read(
                    2_000_000
                ).decode(
                    "utf-8",
                    errors="replace",
                )

            if (
                "facebook-domain-verification"
                in body
                and token in body
            ):
                return True

        except Exception:
            pass

        if attempt < 44:
            time.sleep(2)

    return False


def publish_facebook_domain_verification(
    *,
    hostname: str,
    site_url: str | None,
    operation_id: str,
    meta_tag: str,
) -> dict:
    hostname = (
        str(hostname or "")
        .strip()
        .lower()
        .rstrip(".")
    )

    if not hostname:
        raise MetaManualError(
            "META_MANUAL_DOMAIN_REQUIRED"
        )

    operation_id = str(
        operation_id or ""
    ).strip()

    if not operation_id:
        raise MetaManualError(
            "META_MANUAL_OPERATION_ID_REQUIRED"
        )

    token = _extract_token(
        meta_tag
    )

    object_key = site_object_key(
        hostname=hostname,
        relative_path="index.html",
    )

    client = (
        get_argos_sites_r2_client()
    )

    try:
        current = client.get_object(
            Bucket=(
                settings
                .argos_sites_r2_bucket
            ),
            Key=object_key,
        )

    except ClientError as exc:
        code = str(
            exc.response
            .get("Error", {})
            .get("Code", "")
        )

        raise MetaManualError(
            "META_MANUAL_INDEX_NOT_FOUND: "
            + object_key
            + "; code="
            + code
        ) from exc

    body = current[
        "Body"
    ].read()

    if not body:
        raise MetaManualError(
            "META_MANUAL_INDEX_EMPTY"
        )

    html = body.decode(
        "utf-8",
        errors="strict",
    )

    clean_html, replaced_count = (
        _EXISTING_META_RE.subn(
            "",
            html,
        )
    )

    closing_head = re.search(
        r"</head\s*>",
        clean_html,
        re.IGNORECASE,
    )

    if not closing_head:
        raise MetaManualError(
            "META_MANUAL_HEAD_NOT_FOUND"
        )

    canonical_tag = (
        '<meta name="facebook-domain-verification" '
        'content="'
        + token
        + '" />'
    )

    insertion = (
        "    "
        + canonical_tag
        + "\n"
    )

    new_html = (
        clean_html[
            :closing_head.start()
        ]
        + insertion
        + clean_html[
            closing_head.start():
        ]
    )

    metadata = dict(
        current.get(
            "Metadata"
        )
        or {}
    )

    # Preserva metadata do upload original.
    metadata[
        "argos-operation-id"
    ] = operation_id

    put_params = {
        "Bucket":
            settings
            .argos_sites_r2_bucket,
        "Key":
            object_key,
        "Body":
            new_html.encode(
                "utf-8"
            ),
        "ContentType":
            (
                str(
                    current.get(
                        "ContentType"
                    )
                    or ""
                ).strip()
                or "text/html; charset=utf-8"
            ),
        "CacheControl":
            "no-cache, no-store, max-age=0, must-revalidate",
        "Metadata":
            metadata,
    }

    for key in (
        "ContentLanguage",
        "ContentDisposition",
        "ContentEncoding",
    ):
        value = current.get(
            key
        )

        if value:
            put_params[
                key
            ] = value

    try:
        client.put_object(
            **put_params
        )

    except ClientError as exc:
        code = str(
            exc.response
            .get("Error", {})
            .get("Code", "")
        )

        raise MetaManualError(
            "META_MANUAL_INDEX_UPLOAD_FAILED: "
            + code
        ) from exc

    # Prova imediatamente no próprio R2.
    proof = client.get_object(
        Bucket=(
            settings
            .argos_sites_r2_bucket
        ),
        Key=object_key,
    )

    proof_html = (
        proof["Body"]
        .read()
        .decode(
            "utf-8",
            errors="replace",
        )
    )

    if (
        "facebook-domain-verification"
        not in proof_html
        or token not in proof_html
    ):
        raise MetaManualError(
            "META_MANUAL_R2_VERIFICATION_FAILED"
        )

    public_url = _public_url(
        hostname=hostname,
        site_url=site_url,
    )

    publicly_verified = (
        _public_contains_tag(
            url=public_url,
            token=token,
        )
    )

    return {
        "published": True,
        "publicly_verified":
            publicly_verified,
        "replaced_existing":
            replaced_count > 0,
        "object_key":
            object_key,
        "public_url":
            public_url,
        "published_at":
            datetime.now(
                timezone.utc
            ).isoformat(),
    }


def recheck_facebook_domain_verification(
    *,
    hostname: str,
    site_url: str | None,
) -> dict:
    """
    Revalida publicamente uma meta tag que já foi publicada.

    IMPORTANTE:
    - não altera o HTML;
    - não executa put_object;
    - não exige que o token seja persistido no banco;
    - lê o token diretamente do index.html existente no R2.
    """

    hostname = (
        str(hostname or "")
        .strip()
        .lower()
        .rstrip(".")
    )

    if not hostname:
        raise MetaManualError(
            "META_MANUAL_DOMAIN_REQUIRED"
        )

    object_key = site_object_key(
        hostname=hostname,
        relative_path="index.html",
    )

    client = (
        get_argos_sites_r2_client()
    )

    try:
        current = client.get_object(
            Bucket=(
                settings
                .argos_sites_r2_bucket
            ),
            Key=object_key,
        )

    except ClientError as exc:
        code = str(
            exc.response
            .get("Error", {})
            .get("Code", "")
        )

        raise MetaManualError(
            "META_MANUAL_INDEX_NOT_FOUND: "
            + object_key
            + "; code="
            + code
        ) from exc

    body = current[
        "Body"
    ].read()

    if not body:
        raise MetaManualError(
            "META_MANUAL_INDEX_EMPTY"
        )

    html = body.decode(
        "utf-8",
        errors="replace",
    )

    existing_tag = (
        _EXISTING_META_RE.search(
            html
        )
    )

    if not existing_tag:
        raise MetaManualError(
            "META_MANUAL_TAG_NOT_FOUND_IN_R2"
        )

    content_match = (
        _META_CONTENT_RE.search(
            existing_tag.group(0)
        )
    )

    if not content_match:
        raise MetaManualError(
            "META_MANUAL_TAG_CONTENT_MISSING_IN_R2"
        )

    token = str(
        content_match.group(2)
        or ""
    ).strip()

    if not _TOKEN_RE.fullmatch(
        token
    ):
        raise MetaManualError(
            "META_MANUAL_TAG_TOKEN_INVALID_IN_R2"
        )

    public_url = _public_url(
        hostname=hostname,
        site_url=site_url,
    )

    publicly_verified = (
        _public_contains_tag(
            url=public_url,
            token=token,
        )
    )

    return {
        "published": True,
        "publicly_verified":
            publicly_verified,
        "replaced_existing":
            False,
        "object_key":
            object_key,
        "public_url":
            public_url,
        "checked_at":
            datetime.now(
                timezone.utc
            ).isoformat(),
    }
