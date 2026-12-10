import json
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.auth.dependencies import get_current_admin
from app.core.config import settings


router = APIRouter(
    prefix="/admin/hardt-store", tags=["Hardt Store"],
    dependencies=[Depends(get_current_admin)],
)

FIELDS = {
    "overview": "confirmed_cents approved_payments pending_payments orders_by_status available_assets reserved_assets review_assets reconciliation_alerts order_alerts access_alerts",
    "orders": "id order_number customer_id customer total_cents status financial_status created_at product",
    "payments": "attempt_id order_id order_number provider payment_id amount_cents status reconciliation review_reason observed_at confirmed",
    "catalog": "id slug name price_cents max_order_quantity status",
    "reservations": "id order_id product status expires_at reconciliation",
    "financial-events": "provider reference event order_id recorded_at",
    "inventory": "id business_id business_name observed_capacity status authorization verified_at restriction",
    "customers": "id name email order_count",
    "access": "id business_id recipient requested_scope status accepted_at revoked_at created_at",
    "order-history": "parent_id event recorded_at event_id",
    "access-history": "parent_id id event actor_id resulting_status recorded_at",
}
QUERY_KEYS = {"q", "page", "limit", "status", "provider", "reconciliation", "customer", "id"}


def store_url(resource: str) -> str:
    parsed = urlsplit(settings.hardt_store_admin_url)
    if (
        not parsed.hostname or parsed.username is not None or parsed.password is not None
        or parsed.path not in ("", "/") or parsed.query or parsed.fragment
        or not (parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        ))
    ):
        raise ValueError("invalid Store origin")
    return f"{parsed.scheme}://{parsed.netloc}/api/internal/admin/store/{resource}"


def select_fields(resource: str, data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("invalid payload")
    allowed = FIELDS[resource].split()
    if resource == "overview":
        result = {key: data[key] for key in allowed}
        if not isinstance(result["orders_by_status"], dict) or any(
            not isinstance(count, int) for count in result["orders_by_status"].values()
        ):
            raise ValueError("invalid overview")
        return result
    items = data["items"]
    if not isinstance(items, list) or len(items) > 100 or any(not isinstance(row, dict) for row in items):
        raise ValueError("invalid page")
    return {
        "items": [{key: row[key] for key in allowed} for row in items],
        "page": int(data["page"]), "limit": int(data["limit"]),
        "has_more": data["has_more"] is True,
    }


@router.get("/{resource}")
async def read_store(resource: str, request: Request):
    if resource not in FIELDS:
        raise HTTPException(404, "Recurso da Store não encontrado.")
    params = request.query_params.multi_items()
    if len(params) > len(QUERY_KEYS) or any(key not in QUERY_KEYS or len(value) > 120 for key, value in params):
        raise HTTPException(400, "Filtros da Store inválidos.")
    secret = settings.hardt_store_admin_read_token
    if secret is None or len(secret.get_secret_value()) < 32:
        raise HTTPException(503, "Hardt Store temporariamente indisponível.")

    try:
        async with httpx.AsyncClient(timeout=7.0, follow_redirects=False, trust_env=False) as client:
            async with client.stream(
                "GET", store_url(resource), params=params,
                headers={"Authorization": f"Bearer {secret.get_secret_value()}", "Accept": "application/json"},
            ) as upstream:
                if upstream.status_code == 400:
                    raise HTTPException(400, "Filtros da Store inválidos.")
                upstream.raise_for_status()
                body = bytearray()
                async for chunk in upstream.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 1024 * 1024:
                        raise ValueError("oversized Store response")
            result = select_fields(resource, json.loads(body))
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise HTTPException(503, "Hardt Store temporariamente indisponível.") from None

    return JSONResponse(result, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
