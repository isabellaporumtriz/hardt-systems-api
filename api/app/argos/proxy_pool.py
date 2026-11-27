from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.argos.meta_pool import (
    deserialize_meta_payload,
    serialize_meta_payload,
)
from app.argos.models import (
    ArgosControlJob,
    ArgosMetaProfile,
    ArgosProxy,
)


ACTION_ASSIGN_ADSPOWER_PROXY = "ASSIGN_ADSPOWER_PROXY"

MAX_PROXY_IMPORT_BYTES = 256 * 1024


class ArgosProxyError(RuntimeError):
    pass


def _safe_proxy(proxy: ArgosProxy) -> dict[str, Any]:
    return {
        "id": str(proxy.id),
        "provider": proxy.provider,
        "protocol": proxy.protocol,
        "host": proxy.host,
        "port": proxy.port,
        "country": proxy.country,
        "status": proxy.status,
        "assigned_profile_ref": proxy.assigned_profile_ref,
        "adspower_proxy_id": proxy.adspower_proxy_id,
        "assigned_at": (
            proxy.assigned_at.isoformat()
            if proxy.assigned_at
            else None
        ),
        "last_error": proxy.last_error,
        "created_at": proxy.created_at.isoformat(),
        "updated_at": proxy.updated_at.isoformat(),
    }


def list_proxies(
    db: Session,
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(ArgosProxy).order_by(
            ArgosProxy.created_at.asc()
        )
    ).all()

    return [_safe_proxy(row) for row in rows]


def import_proxies_text(
    db: Session,
    *,
    text: str,
) -> dict[str, Any]:
    created = 0
    existing = 0
    processed = 0

    for line_number, raw_line in enumerate(
        str(text or "").splitlines(),
        start=1,
    ):
        line = raw_line.strip()

        if not line:
            continue

        processed += 1

        # IPRoyal export:
        # HOST:PORT:USER:PASS
        #
        # split(..., 3) preserva ":" eventualmente existente
        # dentro da senha.
        parts = line.split(":", 3)

        if len(parts) != 4:
            raise ArgosProxyError(
                f"PROXY_LINE_INVALID:{line_number}"
            )

        host, port, user, password = [
            item.strip()
            for item in parts
        ]

        if not host:
            raise ArgosProxyError(
                f"PROXY_HOST_REQUIRED:{line_number}"
            )

        if not port.isdigit():
            raise ArgosProxyError(
                f"PROXY_PORT_INVALID:{line_number}"
            )

        port_number = int(port)

        if not 1 <= port_number <= 65535:
            raise ArgosProxyError(
                f"PROXY_PORT_INVALID:{line_number}"
            )

        if not user or not password:
            raise ArgosProxyError(
                f"PROXY_CREDENTIALS_REQUIRED:{line_number}"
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
            existing += 1
            continue

        secret_payload = serialize_meta_payload(
            {
                "user": user,
                "password": password,
            }
        )

        db.add(
            ArgosProxy(
                provider="iproyal",
                protocol="http",
                host=host,
                port=port,
                country="BR",
                status="available",
                encrypted_payload=secret_payload,
            )
        )

        created += 1

    if processed == 0:
        raise ArgosProxyError(
            "PROXY_IMPORT_EMPTY"
        )

    db.commit()

    return {
        "total": processed,
        "created": created,
        "existing": existing,
        "proxies": list_proxies(db),
    }


def create_assign_proxy_job(
    db: Session,
    *,
    proxy_id: UUID,
    profile_ref: str,
) -> ArgosControlJob:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    if not profile_ref:
        raise ArgosProxyError(
            "PROFILE_REF_REQUIRED"
        )

    proxy = db.get(
        ArgosProxy,
        proxy_id,
    )

    if proxy is None:
        raise ArgosProxyError(
            "PROXY_NOT_FOUND"
        )

    profile = db.scalar(
        select(ArgosMetaProfile)
        .where(
            ArgosMetaProfile.profile_ref
            == profile_ref
        )
        .limit(1)
    )

    if profile is None:
        raise ArgosProxyError(
            "META_PROFILE_NOT_FOUND"
        )

    if proxy.status == "assigned":
        if proxy.assigned_profile_ref == profile_ref:
            raise ArgosProxyError(
                "PROXY_ALREADY_ASSIGNED_TO_PROFILE"
            )

        raise ArgosProxyError(
            "PROXY_ALREADY_ASSIGNED"
        )

    if proxy.status not in {
        "available",
        "error",
    }:
        raise ArgosProxyError(
            "PROXY_NOT_AVAILABLE"
        )

    other = db.scalar(
        select(ArgosProxy)
        .where(
            ArgosProxy.assigned_profile_ref
            == profile_ref,
            ArgosProxy.status.in_(
                [
                    "assigning",
                    "assigned",
                ]
            ),
            ArgosProxy.id != proxy.id,
        )
        .limit(1)
    )

    if other is not None:
        raise ArgosProxyError(
            "PROFILE_ALREADY_HAS_PROXY"
        )

    active = db.scalar(
        select(ArgosControlJob)
        .where(
            ArgosControlJob.action
            == ACTION_ASSIGN_ADSPOWER_PROXY,
            ArgosControlJob.profile_ref
            == profile_ref,
            ArgosControlJob.status.in_(
                [
                    "queued",
                    "running",
                ]
            ),
        )
        .limit(1)
    )

    if active is not None:
        return active

    job = ArgosControlJob(
        action=ACTION_ASSIGN_ADSPOWER_PROXY,
        profile_ref=profile_ref,
        status="queued",
        payload={
            "proxy_id": str(proxy.id),
            "profile_ref": profile_ref,
        },
    )

    proxy.status = "assigning"
    proxy.assigned_profile_ref = profile_ref
    proxy.last_error = None

    db.add(job)
    db.commit()
    db.refresh(job)

    return job


def resolve_proxy_for_worker(
    db: Session,
    *,
    proxy_id: UUID,
) -> dict[str, Any]:
    proxy = db.get(
        ArgosProxy,
        proxy_id,
    )

    if proxy is None:
        raise ArgosProxyError(
            "PROXY_NOT_FOUND"
        )

    if not proxy.assigned_profile_ref:
        raise ArgosProxyError(
            "PROXY_PROFILE_BINDING_MISSING"
        )

    secret = deserialize_meta_payload(
        proxy.encrypted_payload
    )

    user = str(
        secret.get("user")
        or ""
    )

    password = str(
        secret.get("password")
        or ""
    )

    if not user or not password:
        raise ArgosProxyError(
            "PROXY_SECRET_INVALID"
        )

    return {
        "proxy_id": str(proxy.id),
        "provider": proxy.provider,
        "protocol": proxy.protocol,
        "host": proxy.host,
        "port": proxy.port,
        "user": user,
        "password": password,
        "country": proxy.country,
        "profile_ref": (
            proxy.assigned_profile_ref
        ),
        "adspower_proxy_id": (
            proxy.adspower_proxy_id
        ),
    }


def mark_proxy_assigned(
    db: Session,
    *,
    proxy_id: UUID,
    adspower_proxy_id: str,
) -> dict[str, Any]:
    proxy = db.get(
        ArgosProxy,
        proxy_id,
    )

    if proxy is None:
        raise ArgosProxyError(
            "PROXY_NOT_FOUND"
        )

    adspower_proxy_id = str(
        adspower_proxy_id or ""
    ).strip()

    if not adspower_proxy_id:
        raise ArgosProxyError(
            "ADSPOWER_PROXY_ID_REQUIRED"
        )

    proxy.adspower_proxy_id = (
        adspower_proxy_id
    )
    proxy.status = "assigned"
    proxy.assigned_at = datetime.now(
        timezone.utc
    )
    proxy.last_error = None

    db.commit()
    db.refresh(proxy)

    return _safe_proxy(proxy)


def mark_proxy_failed(
    db: Session,
    *,
    proxy_id: UUID,
    error: str,
) -> dict[str, Any]:
    proxy = db.get(
        ArgosProxy,
        proxy_id,
    )

    if proxy is None:
        raise ArgosProxyError(
            "PROXY_NOT_FOUND"
        )

    proxy.status = "error"
    proxy.last_error = str(
        error or "UNKNOWN_ERROR"
    )[:2000]

    db.commit()
    db.refresh(proxy)

    return _safe_proxy(proxy)



# =====================================================================
# ARGOS_PROXY_RESERVE_FOR_IMPORT_V1
#
# Reserva 1 proxy para 1 profile_ref ANTES de o job
# IMPORT_ADSPOWER_PROFILE poder ser criado.
#
# Não recicla proxy entre perfis.
# Retry do MESMO profile_ref mantém o MESMO proxy.
# =====================================================================

def reserve_proxy_for_profile(
    db: Session,
    *,
    profile_ref: str,
) -> ArgosProxy | None:
    profile_ref = str(
        profile_ref or ""
    ).strip()

    if not profile_ref:
        raise ArgosProxyError(
            "PROFILE_REF_REQUIRED"
        )

    # --------------------------------------------------------------
    # IDEMPOTÊNCIA / BINDING PERMANENTE
    #
    # Se este profile_ref já recebeu um proxy,
    # nunca selecionamos outro automaticamente.
    # --------------------------------------------------------------

    existing = db.scalar(
        select(ArgosProxy)
        .where(
            ArgosProxy.assigned_profile_ref
            == profile_ref
        )
        .order_by(
            ArgosProxy.created_at.asc()
        )
        .limit(1)
    )

    if existing is not None:
        if existing.status == "assigned":
            return existing

        if existing.status in {
            "assigning",
            "error",
        }:
            existing.status = "assigning"
            existing.last_error = None

            db.flush()

            return existing

        raise ArgosProxyError(
            "PROFILE_PROXY_BINDING_INVALID"
        )

    # --------------------------------------------------------------
    # NOVO PERFIL:
    # pega SOMENTE proxy nunca usado.
    #
    # FOR UPDATE / SKIP LOCKED evita duas importações concorrentes
    # reservarem a mesma linha.
    # --------------------------------------------------------------

    proxy = db.scalar(
        select(ArgosProxy)
        .where(
            ArgosProxy.status
            == "available",
            ArgosProxy.assigned_profile_ref
            .is_(None),
        )
        .order_by(
            ArgosProxy.created_at.asc()
        )
        .with_for_update(
            skip_locked=True
        )
        .limit(1)
    )

    if proxy is None:
        return None

    proxy.status = "assigning"
    proxy.assigned_profile_ref = (
        profile_ref
    )
    proxy.last_error = None

    db.flush()

    return proxy


def mark_proxy_embedded(
    db: Session,
    *,
    proxy_id: UUID,
) -> dict[str, Any]:
    """
    Confirma que um perfil NOVO nasceu no AdsPower
    já usando este proxy via user_proxy_config.

    Nesse fluxo não existe AdsPower proxy-list ID,
    portanto adspower_proxy_id permanece NULL.
    """

    proxy = db.get(
        ArgosProxy,
        proxy_id,
    )

    if proxy is None:
        raise ArgosProxyError(
            "PROXY_NOT_FOUND"
        )

    if not proxy.assigned_profile_ref:
        raise ArgosProxyError(
            "PROXY_PROFILE_BINDING_MISSING"
        )

    if proxy.status == "assigned":
        return _safe_proxy(proxy)

    if proxy.status not in {
        "assigning",
        "error",
    }:
        raise ArgosProxyError(
            "PROXY_NOT_ASSIGNING"
        )

    proxy.status = "assigned"
    proxy.assigned_at = datetime.now(
        timezone.utc
    )
    proxy.last_error = None

    db.commit()
    db.refresh(proxy)

    return _safe_proxy(proxy)
