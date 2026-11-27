from __future__ import annotations

import json
import os
import re
import subprocess
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


# =====================================================================
# ARGOS_IPROYAL_CITY_PROXY_V1
#
# Winner de produto preservado:
# - Provider: IPRoyal
# - Product: ISP Dedicated
# - Product ID: 9
# - Plan: 30 Days
# - Plan ID: 22
# - Quantity: 1
# - Protocol: HTTP/HTTPS
#
# REGRA:
# cidade exata + estoque.
# Nunca faz fallback silencioso para Brazil/outra cidade.
# =====================================================================

IPROYAL_BASE_URL = (
    "https://apid.iproyal.com/v1/reseller"
)

IPROYAL_PRODUCT_ID = 9
IPROYAL_PRODUCT_PLAN_ID = 22
IPROYAL_EXPECTED_PRODUCT_NAME = "ISP Dedicated"
IPROYAL_EXPECTED_PLAN_NAME = "30 Days"

IPROYAL_KEYCHAIN_SERVICE = (
    "ARGOS_IPROYAL_API_TOKEN"
)

DEFAULT_MAX_PRICE_USD = Decimal("6.00")

BR_UF_NAMES = {
    "AC": "Acre",
    "AL": "Alagoas",
    "AP": "Amapa",
    "AM": "Amazonas",
    "BA": "Bahia",
    "CE": "Ceara",
    "DF": "Distrito Federal",
    "ES": "Espirito Santo",
    "GO": "Goias",
    "MA": "Maranhao",
    "MT": "Mato Grosso",
    "MS": "Mato Grosso Do Sul",
    "MG": "Minas Gerais",
    "PA": "Para",
    "PB": "Paraiba",
    "PR": "Parana",
    "PE": "Pernambuco",
    "PI": "Piaui",
    "RJ": "Rio De Janeiro",
    "RN": "Rio Grande Do Norte",
    "RS": "Rio Grande Do Sul",
    "RO": "Rondonia",
    "RR": "Roraima",
    "SC": "Santa Catarina",
    "SP": "Sao Paulo",
    "SE": "Sergipe",
    "TO": "Tocantins",
}


class IPRoyalCityProxyError(RuntimeError):
    pass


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
    text = text.lower()
    text = re.sub(
        r"[^a-z0-9]+",
        " ",
        text,
    )
    return " ".join(text.split())


def _api_token() -> str:
    env_token = str(
        os.getenv(
            "ARGOS_IPROYAL_API_TOKEN",
            "",
        )
        or ""
    ).strip()

    if env_token:
        return env_token

    try:
        result = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-a",
                os.getenv("USER", ""),
                "-s",
                IPROYAL_KEYCHAIN_SERVICE,
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (
        FileNotFoundError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise IPRoyalCityProxyError(
            "IPROYAL_API_TOKEN_NOT_AVAILABLE"
        ) from exc

    token = str(
        result.stdout or ""
    ).strip()

    if not token:
        raise IPRoyalCityProxyError(
            "IPROYAL_API_TOKEN_EMPTY"
        )

    return token


def _request_json(
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 30,
) -> Any:
    url = (
        IPROYAL_BASE_URL
        + "/"
        + path.lstrip("/")
    )

    if query:
        clean_query = {
            key: value
            for key, value in query.items()
            if value is not None
        }
        url += "?" + urlencode(clean_query)

    raw_body = None

    if body is not None:
        raw_body = json.dumps(
            body,
            separators=(",", ":"),
        ).encode("utf-8")

    request = Request(
        url=url,
        data=raw_body,
        method=method.upper(),
        headers={
            "X-Access-Token": _api_token(),
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    try:
        with urlopen(
            request,
            timeout=timeout,
        ) as response:
            raw = response.read()
    except HTTPError as exc:
        try:
            detail = exc.read().decode(
                "utf-8",
                errors="replace",
            )
        except Exception:
            detail = ""

        raise IPRoyalCityProxyError(
            "IPROYAL_HTTP_ERROR:"
            f"{exc.code}:"
            f"{detail[:1000]}"
        ) from exc

    except URLError as exc:
        raise IPRoyalCityProxyError(
            "IPROYAL_NETWORK_ERROR:"
            + str(exc.reason)
        ) from exc

    try:
        return json.loads(
            raw.decode("utf-8")
        )
    except Exception as exc:
        raise IPRoyalCityProxyError(
            "IPROYAL_INVALID_JSON"
        ) from exc


def _products() -> list[dict[str, Any]]:
    payload = _request_json(
        "GET",
        "/products",
    )

    if isinstance(payload, dict):
        rows = payload.get("data")
    else:
        rows = payload

    if not isinstance(rows, list):
        raise IPRoyalCityProxyError(
            "IPROYAL_PRODUCTS_INVALID"
        )

    return [
        row
        for row in rows
        if isinstance(row, dict)
    ]


def _isp_product() -> dict[str, Any]:
    for product in _products():
        try:
            product_id = int(
                product.get("id")
            )
        except (
            TypeError,
            ValueError,
        ):
            continue

        if product_id != IPROYAL_PRODUCT_ID:
            continue

        product_name = str(
            product.get("name")
            or ""
        ).strip()

        if (
            _norm(product_name)
            != _norm(
                IPROYAL_EXPECTED_PRODUCT_NAME
            )
        ):
            raise IPRoyalCityProxyError(
                "IPROYAL_PRODUCT_IDENTITY_MISMATCH"
            )

        plans = (
            product.get("plans")
            or []
        )

        plan = None

        for candidate in plans:
            if not isinstance(
                candidate,
                dict,
            ):
                continue

            try:
                plan_id = int(
                    candidate.get("id")
                )
            except (
                TypeError,
                ValueError,
            ):
                continue

            if (
                plan_id
                == IPROYAL_PRODUCT_PLAN_ID
            ):
                plan = candidate
                break

        if plan is None:
            raise IPRoyalCityProxyError(
                "IPROYAL_30_DAY_PLAN_NOT_FOUND"
            )

        if (
            _norm(
                plan.get("name")
            )
            != _norm(
                IPROYAL_EXPECTED_PLAN_NAME
            )
        ):
            raise IPRoyalCityProxyError(
                "IPROYAL_PLAN_IDENTITY_MISMATCH"
            )

        return product

    raise IPRoyalCityProxyError(
        "IPROYAL_ISP_PRODUCT_NOT_FOUND"
    )


def _walk_locations(
    locations: list[Any],
    *,
    parents: tuple[str, ...] = (),
):
    for location in locations or []:
        if not isinstance(
            location,
            dict,
        ):
            continue

        name = str(
            location.get("name")
            or ""
        ).strip()

        path = (
            *parents,
            name,
        )

        yield (
            location,
            path,
        )

        children = (
            location.get(
                "child_locations"
            )
            or []
        )

        yield from _walk_locations(
            children,
            parents=path,
        )


def resolve_exact_city_location(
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
        raise IPRoyalCityProxyError(
            "COMPANY_CITY_REQUIRED"
        )

    if not state:
        raise IPRoyalCityProxyError(
            "COMPANY_STATE_REQUIRED"
        )

    city_norm = _norm(city)

    state_name = (
        BR_UF_NAMES.get(state)
        or state
    )
    state_norm = _norm(
        state_name
    )

    product = _isp_product()

    candidates: list[
        tuple[
            int,
            int,
            dict[str, Any],
            tuple[str, ...],
        ]
    ] = []

    for location, path in _walk_locations(
        product.get("locations")
        or []
    ):
        name = str(
            location.get("name")
            or ""
        ).strip()

        name_norm = _norm(name)

        path_norm = _norm(
            " ".join(path)
        )

        # Somente árvore brasileira.
        if (
            "brazil"
            not in path_norm
            and "brasil"
            not in path_norm
        ):
            continue

        # Nunca usar o nó nacional como
        # fallback para uma cidade.
        if name_norm in {
            "brazil",
            "brasil",
        }:
            continue

        city_match = (
            name_norm == city_norm
            or name_norm.startswith(
                city_norm + " "
            )
        )

        if not city_match:
            continue

        if bool(
            location.get(
                "out_of_stock",
                False,
            )
        ):
            continue

        # ARGOS_STRICT_CITY_STATE_V1
        #
        # Cidade e UF precisam estar explicitamente
        # representadas na localização do provider.
        #
        # Não aceitamos:
        # - fallback nacional;
        # - cidade homônima de outra UF;
        # - cidade sem evidência da UF solicitada.
        state_match = int(
            bool(
                state_norm
                and state_norm
                in (
                    name_norm
                    + " "
                    + path_norm
                )
            )
        )

        if state_match != 1:
            continue

        available_raw = (
            location.get(
                "available_proxies_count"
            )
        )

        try:
            available = int(
                available_raw
            )
        except (
            TypeError,
            ValueError,
        ):
            available = 0

        try:
            location_id = int(
                location.get("id")
            )
        except (
            TypeError,
            ValueError,
        ):
            continue

        candidates.append(
            (
                state_match,
                available,
                location,
                path,
            )
        )

    if not candidates:
        raise IPRoyalCityProxyError(
            "IPROYAL_CITY_UNAVAILABLE:"
            f"{city}/{state}"
        )

    candidates.sort(
        key=lambda item: (
            -item[0],
            -item[1],
            int(
                item[2].get("id")
                or 0
            ),
        )
    )

    _, available, location, path = (
        candidates[0]
    )

    return {
        "product_id":
            IPROYAL_PRODUCT_ID,
        "product_plan_id":
            IPROYAL_PRODUCT_PLAN_ID,
        "location_id":
            int(location["id"]),
        "location_name":
            str(
                location.get("name")
                or ""
            ),
        "location_path":
            list(path),
        "city": city,
        "state": state,
        "available_proxies_count":
            available,
    }


def calculate_price(
    location_id: int,
) -> dict[str, Any]:
    payload = _request_json(
        "GET",
        "/orders/calculate-pricing",
        query={
            "product_id":
                IPROYAL_PRODUCT_ID,
            "product_plan_id":
                IPROYAL_PRODUCT_PLAN_ID,
            "product_location_id":
                int(location_id),
            "quantity": 1,
        },
    )

    if not isinstance(
        payload,
        dict,
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_PRICE_INVALID"
        )

    raw_price = (
        payload.get(
            "price_with_vat"
        )
    )

    if raw_price is None:
        raw_price = payload.get(
            "price"
        )

    try:
        price = Decimal(
            str(raw_price)
        )
    except (
        InvalidOperation,
        TypeError,
        ValueError,
    ) as exc:
        raise IPRoyalCityProxyError(
            "IPROYAL_PRICE_MISSING"
        ) from exc

    return {
        "price": price,
        "raw": payload,
    }


# =====================================================================
# ARGOS_IPROYAL_GEO_FALLBACK_V1
#
# Política de localização:
#
# 1. EXACT_CITY
#    cidade + UF solicitadas, quando disponível e dentro do teto;
#
# 2. SAME_STATE
#    outra localização que o próprio provider identifique
#    explicitamente como pertencente à mesma UF;
#
# 3. COUNTRY_ONLY
#    nó nacional Brazil.
#
# O fallback geográfico NÃO ignora o price guard.
# purchase_one_city_proxy() permanece responsável pela operação cobrável.
# =====================================================================


def _location_available(
    location: dict[str, Any],
) -> bool:
    return not bool(
        location.get(
            "out_of_stock",
            False,
        )
    )


def _location_available_count(
    location: dict[str, Any],
) -> int:
    try:
        return int(
            location.get(
                "available_proxies_count"
            )
            or 0
        )
    except (
        TypeError,
        ValueError,
    ):
        return 0


def _location_id(
    location: dict[str, Any],
) -> int | None:
    try:
        return int(
            location.get("id")
        )
    except (
        TypeError,
        ValueError,
    ):
        return None


def _resolved_city_name(
    location_name: str,
) -> str:
    return re.sub(
        r"\s*\([^()]*\)\s*$",
        "",
        str(location_name or ""),
    ).strip()


def _location_has_explicit_state(
    *,
    location_name: str,
    path: tuple[str, ...],
    state_norm: str,
) -> bool:
    # Formato observado no provider:
    # "Niteroi (Rio De Janeiro)"
    # "Sao Paulo (Sao Paulo)"
    match = re.search(
        r"\(([^()]*)\)\s*$",
        str(location_name or ""),
    )
    if (
        match
        and _norm(match.group(1))
        == state_norm
    ):
        return True

    # Também suporta eventual árvore futura:
    # Brazil > Estado > Cidade
    for part in path[:-1]:
        part_norm = _norm(part)
        if part_norm in {
            "brazil",
            "brasil",
        }:
            continue
        if part_norm == state_norm:
            return True

    return False


def _same_state_location_candidates(
    *,
    city: str,
    state: str,
) -> list[dict[str, Any]]:
    state = str(
        state or ""
    ).strip().upper()

    state_name = (
        BR_UF_NAMES.get(state)
        or state
    )
    state_norm = _norm(
        state_name
    )
    city_norm = _norm(city)

    product = _isp_product()
    candidates: list[
        dict[str, Any]
    ] = []

    for location, location_path in _walk_locations(
        product.get("locations")
        or []
    ):
        if not _location_available(
            location
        ):
            continue

        location_id = _location_id(
            location
        )
        if location_id is None:
            continue

        name = str(
            location.get("name")
            or ""
        ).strip()

        name_norm = _norm(name)
        path_norm = _norm(
            " ".join(location_path)
        )

        if (
            "brazil" not in path_norm
            and "brasil" not in path_norm
        ):
            continue

        if name_norm in {
            "brazil",
            "brasil",
        }:
            continue

        if not _location_has_explicit_state(
            location_name=name,
            path=location_path,
            state_norm=state_norm,
        ):
            continue

        resolved_city = (
            _resolved_city_name(name)
        )

        # EXACT_CITY já foi tentada antes.
        if (
            resolved_city
            and _norm(resolved_city)
            == city_norm
        ):
            continue

        candidates.append(
            {
                "product_id":
                    IPROYAL_PRODUCT_ID,
                "product_plan_id":
                    IPROYAL_PRODUCT_PLAN_ID,
                "location_id":
                    location_id,
                "location_name":
                    name,
                "location_path":
                    list(location_path),
                "city":
                    resolved_city,
                "state":
                    state,
                "available_proxies_count":
                    _location_available_count(
                        location
                    ),
            }
        )

    candidates.sort(
        key=lambda row: (
            -int(
                row[
                    "available_proxies_count"
                ]
                or 0
            ),
            int(row["location_id"]),
        )
    )

    return candidates


def _country_location() -> dict[str, Any]:
    product = _isp_product()

    for location, location_path in _walk_locations(
        product.get("locations")
        or []
    ):
        name = str(
            location.get("name")
            or ""
        ).strip()

        if _norm(name) not in {
            "brazil",
            "brasil",
        }:
            continue

        if not _location_available(
            location
        ):
            continue

        location_id = _location_id(
            location
        )
        if location_id is None:
            continue

        return {
            "product_id":
                IPROYAL_PRODUCT_ID,
            "product_plan_id":
                IPROYAL_PRODUCT_PLAN_ID,
            "location_id":
                location_id,
            "location_name":
                name,
            "location_path":
                list(location_path),
            "city":
                "",
            "state":
                "",
            "available_proxies_count":
                _location_available_count(
                    location
                ),
        }

    raise IPRoyalCityProxyError(
        "IPROYAL_COUNTRY_UNAVAILABLE:BR"
    )


def preview_city_proxy(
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
        raise IPRoyalCityProxyError(
            "COMPANY_CITY_REQUIRED"
        )

    if not state:
        raise IPRoyalCityProxyError(
            "COMPANY_STATE_REQUIRED"
        )

    max_price = Decimal(
        str(
            os.getenv(
                "ARGOS_IPROYAL_MAX_PRICE_USD",
                DEFAULT_MAX_PRICE_USD,
            )
        )
    )

    # -------------------------------------------------------------
    # 1. EXACT CITY
    # -------------------------------------------------------------
    try:
        exact = resolve_exact_city_location(
            city,
            state,
        )
    except IPRoyalCityProxyError as exc:
        if not str(exc).startswith(
            "IPROYAL_CITY_UNAVAILABLE:"
        ):
            raise
    else:
        pricing = calculate_price(
            exact["location_id"]
        )

        if pricing["price"] <= max_price:
            return {
                **exact,
                "requested_city":
                    city,
                "requested_state":
                    state,
                "resolved_city":
                    exact["city"],
                "resolved_state":
                    exact["state"],
                "geo_match":
                    "exact_city",
                "price_usd":
                    str(pricing["price"]),
                "max_price_usd":
                    str(max_price),
                "price_ok":
                    True,
            }

    # -------------------------------------------------------------
    # 2. SAME STATE
    #
    # Não inventa UF por nome parecido.
    # Só aceita localização explicitamente marcada pelo provider
    # como pertencente à UF solicitada.
    # -------------------------------------------------------------
    priced_same_state = []

    for candidate in (
        _same_state_location_candidates(
            city=city,
            state=state,
        )
    ):
        pricing = calculate_price(
            candidate["location_id"]
        )

        if pricing["price"] > max_price:
            continue

        priced_same_state.append(
            (
                pricing["price"],
                -int(
                    candidate[
                        "available_proxies_count"
                    ]
                    or 0
                ),
                int(
                    candidate["location_id"]
                ),
                candidate,
            )
        )

    if priced_same_state:
        priced_same_state.sort(
            key=lambda item: (
                item[0],
                item[1],
                item[2],
            )
        )

        price, _, _, candidate = (
            priced_same_state[0]
        )

        return {
            **candidate,
            "requested_city":
                city,
            "requested_state":
                state,
            "resolved_city":
                candidate["city"],
            "resolved_state":
                candidate["state"],
            "geo_match":
                "same_state",
            "price_usd":
                str(price),
            "max_price_usd":
                str(max_price),
            "price_ok":
                True,
        }

    # -------------------------------------------------------------
    # 3. COUNTRY ONLY — BRAZIL
    #
    # Último fallback geográfico.
    # Ainda respeita o price guard.
    # -------------------------------------------------------------
    country = _country_location()

    pricing = calculate_price(
        country["location_id"]
    )

    return {
        **country,
        "requested_city":
            city,
        "requested_state":
            state,
        "resolved_city":
            "",
        "resolved_state":
            "",
        "geo_match":
            "country_only",
        "price_usd":
            str(pricing["price"]),
        "max_price_usd":
            str(max_price),
        "price_ok":
            pricing["price"]
            <= max_price,
    }


# =====================================================================
# ARGOS_IPROYAL_IDEMPOTENT_ORDER_SPLIT_V1
#
# Fronteiras de side effect:
#
# preview_city_proxy(...)
#   READ ONLY
#
# post_city_proxy_order_once(...)
#   EXATAMENTE UM POST /orders
#   SEM polling
#   SEM retry
#
# fetch_city_proxy_order(...)
#   EXATAMENTE UM GET /orders/{id}
#
# confirmed_city_proxy_order_to_purchase(...)
#   parser PURO
#
# purchase_one_city_proxy(...)
#   wrapper legado preservado.
# =====================================================================


def _unwrap_iproyal_order(
    payload: Any,
    *,
    error_code: str,
) -> dict[str, Any]:
    if (
        isinstance(payload, dict)
        and isinstance(
            payload.get("data"),
            dict,
        )
    ):
        return payload["data"]

    if isinstance(
        payload,
        dict,
    ):
        return payload

    raise IPRoyalCityProxyError(
        error_code
    )


def _validated_order_preview(
    preview: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(
        preview,
        dict,
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_PREVIEW_INVALID"
        )

    try:
        price = Decimal(
            str(
                preview.get("price_usd")
                or ""
            )
        )
    except (
        InvalidOperation,
        ValueError,
    ) as exc:
        raise IPRoyalCityProxyError(
            "IPROYAL_PREVIEW_PRICE_INVALID"
        ) from exc

    try:
        max_price = Decimal(
            str(
                preview.get("max_price_usd")
                or DEFAULT_MAX_PRICE_USD
            )
        )
    except (
        InvalidOperation,
        ValueError,
    ) as exc:
        raise IPRoyalCityProxyError(
            "IPROYAL_PREVIEW_MAX_PRICE_INVALID"
        ) from exc

    if price > max_price:
        raise IPRoyalCityProxyError(
            "IPROYAL_PRICE_GUARD:"
            f"{price}>{max_price}"
        )

    location_id = preview.get(
        "location_id"
    )

    if (
        isinstance(location_id, bool)
        or not isinstance(
            location_id,
            int,
        )
        or location_id <= 0
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_LOCATION_ID_INVALID"
        )

    geo_match = str(
        preview.get("geo_match")
        or ""
    ).strip().lower()

    if geo_match not in {
        "exact_city",
        "same_state",
        "country_only",
    }:
        raise IPRoyalCityProxyError(
            "IPROYAL_GEO_MATCH_INVALID"
        )

    requested_city = " ".join(
        str(
            preview.get(
                "requested_city"
            )
            or ""
        ).split()
    )

    requested_state = str(
        preview.get(
            "requested_state"
        )
        or ""
    ).strip().upper()

    if (
        not requested_city
        or not requested_state
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_REQUESTED_LOCATION_INVALID"
        )

    return dict(preview)


def post_city_proxy_order_once(
    preview: dict[str, Any],
) -> dict[str, Any]:
    """
    Operação COBRÁVEL.

    Faz EXATAMENTE UM POST /orders.

    NÃO:
    - faz retry;
    - faz polling;
    - executa GET.

    O chamador deve persistir order_id imediatamente.
    """

    preview = _validated_order_preview(
        preview
    )

    payload = _request_json(
        "POST",
        "/orders",
        body={
            "product_id":
                IPROYAL_PRODUCT_ID,
            "product_plan_id":
                IPROYAL_PRODUCT_PLAN_ID,
            "auto_extend":
                False,
            "selection": {
                "locations": [
                    {
                        "product_location_id":
                            preview[
                                "location_id"
                            ],
                        "quantity":
                            1,
                    }
                ]
            },
        },
        timeout=45,
    )

    order = _unwrap_iproyal_order(
        payload,
        error_code=(
            "IPROYAL_ORDER_RESPONSE_INVALID"
        ),
    )

    order_id = str(
        order.get("id")
        or ""
    ).strip()

    if not order_id:
        raise IPRoyalCityProxyError(
            "IPROYAL_ORDER_ID_MISSING"
        )

    return {
        "order_id":
            order_id,
        "order":
            order,
    }


def fetch_city_proxy_order(
    order_id: str,
) -> dict[str, Any]:
    """
    Faz exatamente UM GET de order já conhecido.

    Nunca cria novo order.
    """

    order_id = str(
        order_id or ""
    ).strip()

    if not order_id:
        raise IPRoyalCityProxyError(
            "IPROYAL_ORDER_ID_REQUIRED"
        )

    payload = _request_json(
        "GET",
        f"/orders/{order_id}",
    )

    order = _unwrap_iproyal_order(
        payload,
        error_code=(
            "IPROYAL_ORDER_FETCH_INVALID"
        ),
    )

    fetched_id = str(
        order.get("id")
        or ""
    ).strip()

    if (
        fetched_id
        and fetched_id != order_id
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_ORDER_ID_MISMATCH"
        )

    return order


def confirmed_city_proxy_order_to_purchase(
    *,
    order: dict[str, Any],
    order_id: str,
    preview: dict[str, Any],
) -> dict[str, Any]:
    """
    Parser puro.

    ZERO rede.
    ZERO side effect.
    """

    if not isinstance(
        order,
        dict,
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_ORDER_FORMAT_INVALID"
        )

    order_id = str(
        order_id or ""
    ).strip()

    if not order_id:
        raise IPRoyalCityProxyError(
            "IPROYAL_ORDER_ID_REQUIRED"
        )

    actual_order_id = str(
        order.get("id")
        or ""
    ).strip()

    if (
        actual_order_id
        and actual_order_id != order_id
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_ORDER_ID_MISMATCH"
        )

    preview = _validated_order_preview(
        preview
    )

    status = _norm(
        order.get("status")
    )

    if status != "confirmed":
        raise IPRoyalCityProxyError(
            "IPROYAL_ORDER_NOT_CONFIRMED:"
            + status
        )

    proxy_data = (
        order.get("proxy_data")
        or {}
    )

    if not isinstance(
        proxy_data,
        dict,
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_PROXY_DATA_INVALID"
        )

    proxies = (
        proxy_data.get("proxies")
        or []
    )

    if len(proxies) != 1:
        raise IPRoyalCityProxyError(
            "IPROYAL_PROXY_COUNT_INVALID"
        )

    proxy = proxies[0]

    if not isinstance(
        proxy,
        dict,
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_PROXY_FORMAT_INVALID"
        )

    host = str(
        proxy.get("ip")
        or ""
    ).strip()

    user = str(
        proxy.get("username")
        or ""
    ).strip()

    password = str(
        proxy.get("password")
        or ""
    ).strip()

    ports = (
        proxy_data.get("ports")
        or {}
    )

    if not isinstance(
        ports,
        dict,
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_PROXY_PORTS_INVALID"
        )

    port = str(
        ports.get("http|https")
        or ""
    ).strip()

    if (
        not host
        or not user
        or not password
        or not port.isdigit()
    ):
        raise IPRoyalCityProxyError(
            "IPROYAL_PROXY_CREDENTIALS_INVALID"
        )

    return {
        "provider":
            "iproyal",
        "product_id":
            IPROYAL_PRODUCT_ID,
        "product_plan_id":
            IPROYAL_PRODUCT_PLAN_ID,
        "order_id":
            order_id,
        "location_id":
            preview["location_id"],
        "location_name":
            preview["location_name"],
        "location_path":
            preview["location_path"],

        "requested_city":
            preview["requested_city"],
        "requested_state":
            preview["requested_state"],
        "resolved_city":
            preview["resolved_city"],
        "resolved_state":
            preview["resolved_state"],
        "geo_match":
            preview["geo_match"],

        # Compatibilidade legada.
        "city":
            preview["resolved_city"],
        "state":
            preview["resolved_state"],

        "price_usd":
            preview["price_usd"],
        "protocol":
            "http",
        "host":
            host,
        "port":
            port,
        "user":
            user,
        "password":
            password,
        "country":
            "BR",
    }


def purchase_one_city_proxy(
    city: str,
    state: str,
) -> dict[str, Any]:
    """
    Wrapper legado COBRÁVEL.

    Mantém:
      preview -> POST -> polling -> retorno confirmado.

    A nova state machine NÃO deve usar este wrapper.
    """

    preview = preview_city_proxy(
        city,
        state,
    )

    created = (
        post_city_proxy_order_once(
            preview
        )
    )

    order_id = created[
        "order_id"
    ]

    order = created[
        "order"
    ]

    deadline = (
        time.monotonic()
        + 60
    )

    while True:
        proxy_data = (
            order.get("proxy_data")
            or {}
        )

        if not isinstance(
            proxy_data,
            dict,
        ):
            proxy_data = {}

        proxies = (
            proxy_data.get(
                "proxies"
            )
            or []
        )

        status = _norm(
            order.get("status")
        )

        if (
            status == "confirmed"
            and len(proxies) == 1
        ):
            break

        if (
            time.monotonic()
            >= deadline
        ):
            raise IPRoyalCityProxyError(
                "IPROYAL_ORDER_CONFIRM_TIMEOUT:"
                + order_id
            )

        time.sleep(2)

        order = fetch_city_proxy_order(
            order_id
        )

    return (
        confirmed_city_proxy_order_to_purchase(
            order=order,
            order_id=order_id,
            preview=preview,
        )
    )
