from __future__ import annotations

import json
import os
import re
import unicodedata

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.argos.models import (
    ArgosJob,
    ArgosOperation,
)
from app.argos.services import (
    ACTION_BUY_DOMAIN,
    create_job,
)


ARGOS_AUTO_COMPANY_DOMAIN_V1 = True

MAX_DOMAIN_PRICE_USD = Decimal("15.00")

CLOUDFLARE_API_BASE = (
    "https://api.cloudflare.com/client/v4"
)


def _env_file_value(
    path: Path,
    name: str,
) -> str:
    if not path.is_file():
        return ""

    try:
        lines = path.read_text(
            encoding="utf-8",
        ).splitlines()
    except OSError:
        return ""

    prefix = f"{name}="

    for raw in lines:
        line = raw.strip()

        if (
            not line
            or line.startswith("#")
            or not line.startswith(prefix)
        ):
            continue

        value = line[len(prefix):].strip()

        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {'"', "'"}
        ):
            value = value[1:-1]

        return value.strip()

    return ""


def _env(name: str) -> str:
    current = str(
        os.getenv(name) or ""
    ).strip()

    if current:
        return current

    api_dir = (
        Path(__file__)
        .resolve()
        .parents[2]
    )

    repo_dir = api_dir.parent

    for path in (
        api_dir / ".env",
        api_dir / ".env.local",
        repo_dir / ".env",
        repo_dir / ".env.local",
    ):
        value = _env_file_value(
            path,
            name,
        )

        if value:
            return value

    return ""


def _ascii_words(value: str) -> list[str]:
    normalized = unicodedata.normalize(
        "NFKD",
        str(value or ""),
    )

    ascii_value = normalized.encode(
        "ascii",
        "ignore",
    ).decode(
        "ascii"
    ).lower()

    words = re.findall(
        r"[a-z0-9]+",
        ascii_value,
    )

    noise = {
        "ltda",
        "limitada",
        "eireli",
        "mei",
        "me",
        "sa",
        "s",
        "a",
        "sociedade",
        "unipessoal",
        "empresa",
        "individual",
    }

    return [
        word
        for word in words
        if word not in noise
    ]


def _safe_label(
    value: str,
    *,
    max_length: int = 48,
) -> str:
    cleaned = re.sub(
        r"[^a-z0-9]",
        "",
        value.lower(),
    )

    return cleaned[:max_length]


def make_company_domain_candidates(
    operation: ArgosOperation,
) -> list[str]:
    company_data = dict(
        operation.company_data
        or {}
    )

    fantasia = str(
        company_data.get(
            "nome_fantasia"
        )
        or ""
    ).strip()

    razao = str(
        company_data.get(
            "razao_social"
        )
        or ""
    ).strip()

    source = (
        fantasia
        or str(
            operation.company_name
            or ""
        ).strip()
        or razao
    )

    words = _ascii_words(source)

    if not words:
        words = _ascii_words(razao)

    if not words:
        raise RuntimeError(
            "COMPANY_DOMAIN_NAME_EMPTY"
        )

    full = _safe_label(
        "".join(words)
    )

    primary = _safe_label(
        words[0]
    )

    if len(primary) < 3:
        primary = full

    state = _safe_label(
        str(
            company_data.get(
                "estado"
            )
            or ""
        )
    )

    cnpj_digits = re.sub(
        r"\D",
        "",
        str(
            company_data.get("cnpj")
            or ""
        ),
    )

    cnpj_suffix = (
        cnpj_digits[-4:]
        if len(cnpj_digits) >= 4
        else ""
    )

    stems: list[str] = []

    def add_stem(value: str) -> None:
        value = _safe_label(value)

        if (
            len(value) >= 3
            and value not in stems
        ):
            stems.append(value)

    add_stem(full)
    add_stem(f"{full}br")
    add_stem(f"{full}brasil")

    if primary != full:
        add_stem(primary)
        add_stem(
            f"{primary}br"
        )
        add_stem(
            f"{primary}brasil"
        )

    add_stem(
        f"grupo{primary}"
    )

    add_stem(
        f"{primary}oficial"
    )

    add_stem(
        f"{primary}online"
    )

    if state:
        add_stem(
            f"{primary}{state}"
        )

    if cnpj_suffix:
        add_stem(
            f"{primary}{cnpj_suffix}"
        )

    candidates = [
        f"{stem}.com"
        for stem in stems
        if len(stem) <= 59
    ]

    return candidates[:20]


def _used_domains(
    db: Session,
) -> set[str]:
    used: set[str] = set()

    operation_domains = db.scalars(
        select(
            ArgosOperation.domain
        ).where(
            ArgosOperation.domain
            .is_not(None)
        )
    ).all()

    for value in operation_domains:
        domain = str(
            value or ""
        ).strip().lower().rstrip(".")

        if domain:
            used.add(domain)

    jobs = db.scalars(
        select(
            ArgosJob
        ).where(
            ArgosJob.action
            == ACTION_BUY_DOMAIN
        )
    ).all()

    for job in jobs:
        payload = dict(
            job.payload
            or {}
        )

        selected = str(
            payload.get(
                "selected_domain"
            )
            or ""
        ).strip().lower().rstrip(".")

        if selected:
            used.add(selected)

    return used


def _cloudflare_headers() -> dict[str, str]:
    token = (
        _env(
            "CLOUDFLARE_REGISTRAR_API_TOKEN"
        )
        or _env(
            "CLOUDFLARE_API_TOKEN"
        )
    )

    if token:
        return {
            "Authorization":
                f"Bearer {token}",
            "Content-Type":
                "application/json",
        }

    email = _env(
        "CLOUDFLARE_EMAIL"
    )

    global_key = _env(
        "CLOUDFLARE_GLOBAL_API_KEY"
    )

    if email and global_key:
        return {
            "X-Auth-Email":
                email,
            "X-Auth-Key":
                global_key,
            "Content-Type":
                "application/json",
        }

    raise RuntimeError(
        "CLOUDFLARE_REGISTRAR_CREDENTIALS_MISSING"
    )


def _cloudflare_domain_check(
    domains: list[str],
) -> list[dict[str, Any]]:
    account_id = _env(
        "CLOUDFLARE_ACCOUNT_ID"
    )

    if not account_id:
        raise RuntimeError(
            "CLOUDFLARE_ACCOUNT_ID_MISSING"
        )

    if not domains:
        raise RuntimeError(
            "DOMAIN_CANDIDATES_EMPTY"
        )

    url = (
        f"{CLOUDFLARE_API_BASE}"
        f"/accounts/{account_id}"
        "/registrar/domain-check"
    )

    body = json.dumps(
        {
            "domains":
                domains[:20],
        }
    ).encode(
        "utf-8"
    )

    request = Request(
        url,
        data=body,
        headers=_cloudflare_headers(),
        method="POST",
    )

    try:
        with urlopen(
            request,
            timeout=20,
        ) as response:
            raw = response.read()

    except HTTPError as exc:
        detail = ""

        try:
            detail = exc.read().decode(
                "utf-8",
                "replace",
            )[:500]
        except Exception:
            detail = ""

        raise RuntimeError(
            "CLOUDFLARE_DOMAIN_CHECK_HTTP_ERROR:"
            f"{exc.code}:{detail}"
        ) from exc

    except URLError as exc:
        raise RuntimeError(
            "CLOUDFLARE_DOMAIN_CHECK_UNREACHABLE:"
            f"{exc}"
        ) from exc

    payload = json.loads(
        raw.decode("utf-8")
    )

    if payload.get("success") is False:
        errors = payload.get(
            "errors"
        ) or []

        raise RuntimeError(
            "CLOUDFLARE_DOMAIN_CHECK_ERROR:"
            + json.dumps(
                errors,
                ensure_ascii=False,
            )[:800]
        )

    result = payload.get(
        "result"
    ) or {}

    domains_result = result.get(
        "domains"
    ) or []

    if not isinstance(
        domains_result,
        list,
    ):
        raise RuntimeError(
            "CLOUDFLARE_DOMAIN_CHECK_INVALID_RESULT"
        )

    return domains_result


def _choose_domain(
    candidates: list[str],
) -> tuple[str, Decimal]:
    raw_quotes = (
        _cloudflare_domain_check(
            candidates
        )
    )

    quote_by_name: dict[
        str,
        dict[str, Any],
    ] = {}

    for item in raw_quotes:
        if not isinstance(
            item,
            dict,
        ):
            continue

        name = str(
            item.get("name")
            or ""
        ).strip().lower().rstrip(".")

        if name:
            quote_by_name[name] = item

    for domain in candidates:
        quote = quote_by_name.get(
            domain
        )

        if not quote:
            continue

        if not bool(
            quote.get("registrable")
        ):
            continue

        tier = str(
            quote.get("tier")
            or ""
        ).strip().lower()

        if tier != "standard":
            continue

        pricing = (
            quote.get("pricing")
            or {}
        )

        currency = str(
            pricing.get("currency")
            or ""
        ).strip().upper()

        if currency != "USD":
            continue

        raw_cost = pricing.get(
            "registration_cost"
        )

        if raw_cost is None:
            continue

        try:
            cost = Decimal(
                str(raw_cost)
            )
        except InvalidOperation:
            continue

        if (
            cost
            > MAX_DOMAIN_PRICE_USD
        ):
            continue

        return (
            domain,
            cost,
        )

    raise RuntimeError(
        "DOMAIN_NO_ELIGIBLE_COMPANY_CANDIDATE"
    )


def create_auto_company_domain_job(
    db: Session,
    *,
    operation_id: str,
) -> dict[str, Any]:
    try:
        operation_uuid = UUID(
            str(operation_id)
        )
    except ValueError as exc:
        raise ValueError(
            "OPERATION_ID_INVALID"
        ) from exc

    operation = db.get(
        ArgosOperation,
        operation_uuid,
    )

    if operation is None:
        raise LookupError(
            "ARGOS_OPERATION_NOT_FOUND"
        )

    existing = db.scalar(
        select(
            ArgosJob
        )
        .where(
            ArgosJob.operation_id
            == operation.id,
            ArgosJob.action
            == ACTION_BUY_DOMAIN,
        )
        .order_by(
            ArgosJob.created_at.desc()
        )
        .limit(1)
    )

    if existing is not None:
        existing_payload = dict(
            existing.payload
            or {}
        )

        return {
            "operation_id":
                str(operation.id),
            "job_id":
                str(existing.id),
            "status":
                existing.status,
            "action":
                existing.action,
            "selected_domain":
                existing_payload.get(
                    "selected_domain"
                ),
            "domain_candidates":
                existing_payload.get(
                    "domain_candidates"
                )
                or [],
            "price_usd":
                None,
            "reused_existing_job":
                True,
        }

    if operation.domain:
        raise RuntimeError(
            "DOMAIN_ALREADY_COMPLETE"
        )

    used = _used_domains(db)

    candidates = [
        candidate
        for candidate
        in make_company_domain_candidates(
            operation
        )
        if candidate not in used
    ]

    if not candidates:
        raise RuntimeError(
            "NO_UNUSED_COMPANY_DOMAIN_CANDIDATES"
        )

    selected_domain, price = (
        _choose_domain(
            candidates
        )
    )

    operation.domain_candidates = (
        candidates
    )

    company_data = dict(
        operation.company_data
        or {}
    )

    company_data[
        "domain_candidates"
    ] = candidates

    company_data[
        "selected_domain"
    ] = selected_domain

    operation.company_data = (
        company_data
    )

    operation.last_message = (
        "Domínio empresarial selecionado "
        "automaticamente: "
        f"{selected_domain}. "
        "BUY_DOMAIN adicionado à fila."
    )

    db.add(operation)
    db.flush()

    job = create_job(
        db,
        operation=operation,
        action=ACTION_BUY_DOMAIN,
        selected_domain=(
            selected_domain
        ),
    )

    return {
        "operation_id":
            str(operation.id),
        "job_id":
            str(job.id),
        "status":
            job.status,
        "action":
            job.action,
        "selected_domain":
            selected_domain,
        "domain_candidates":
            candidates,
        "price_usd":
            str(price),
        "max_price_usd":
            str(
                MAX_DOMAIN_PRICE_USD
            ),
        "reused_existing_job":
            False,
    }
