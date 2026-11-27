"""Read-only Cloudflare inventory for Argos V2."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
import logging
import socket
import sys
from subprocess import TimeoutExpired, run
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
import json

from app.argos.domain_reservations_v2 import (
    InventorySnapshot,
    ALLOWED_ROOTS,
    ReservationV2Error,
)
from app.argos.domain_pool_v2 import normalize_hostname
from app.core.config import settings


API = "https://api.cloudflare.com/client/v4"
LOG = logging.getLogger("uvicorn.error")
READ_ATTEMPTS = 3
MAX_RETRY_DELAY = 15


def _operation(path, params):
    ending = path.split("/")[3:]
    if path == "/zones":
        label = "zones"
    elif ending[:2] == ["pages", "projects"]:
        label = "pages/projects/domains" if len(ending) > 2 else "pages/projects"
    elif ending[:2] == ["workers", "scripts"]:
        label = "workers/scripts/settings"
    else:
        label = "/".join(ending[:2])
    return f"{label}, página {(params or {}).get('page', 1)}"


def _retry_delay(error, attempt):
    if isinstance(error, HTTPError):
        if error.code not in {408, 429} and not 500 <= error.code < 600:
            return None
        header = error.headers.get("Retry-After") if error.headers else None
        if header:
            try:
                seconds = max(0, int(header))
            except ValueError:
                try:
                    date = parsedate_to_datetime(header)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    seconds = max(0, (date - datetime.now(timezone.utc)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    seconds = None
            if seconds is not None:
                return seconds
    else:
        reason = error.reason if isinstance(error, URLError) else error
        temporary_dns = isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_AGAIN
        if not temporary_dns and not isinstance(reason, (TimeoutError, ConnectionError, IncompleteRead)):
            return None
    return 0.5 * 2 ** (attempt - 1)


def _failure_label(error):
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    reason = error.reason if isinstance(error, URLError) else error
    return type(reason).__name__


def _inventory_error(operation, reason):
    LOG.warning("Cloudflare inventory %s: %s", operation, reason)
    return ReservationV2Error(f"{operation}: {reason}")


def _token():
    configured = settings.argos_cloudflare_api_token
    if configured and configured.get_secret_value().strip():
        return configured.get_secret_value().strip()
    if sys.platform != "darwin":
        raise _inventory_error("Cloudflare", "ARGOS_CLOUDFLARE_API_TOKEN não configurado")
    try:
        result = run(
            [
                "security", "find-generic-password",
                "-s", "argos-v2-cloudflare",
                "-a", "api-token", "-w",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, TimeoutExpired) as exc:
        raise _inventory_error("Keychain", type(exc).__name__) from exc
    if result.returncode or not result.stdout.strip():
        raise _inventory_error("Keychain", "CLOUDFLARE_TOKEN_UNAVAILABLE")
    return result.stdout.strip()


def _get(token, path, params=None):
    url = API + path
    if params:
        url += "?" + urlencode(params)

    request = Request(
        url,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
        },
        method="GET",
    )

    operation = _operation(path, params)
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            with urlopen(request, timeout=12) as response:
                payload = json.load(response)
        except (OSError, IncompleteRead) as exc:
            failure = _failure_label(exc)
            delay = _retry_delay(exc, attempt)
            if attempt == READ_ATTEMPTS or delay is None or delay > MAX_RETRY_DELAY:
                LOG.warning("Cloudflare GET %s: %s, attempt=%d", operation, failure, attempt)
                exc.argos_inventory_context = f"{operation}: {failure}"
                raise
            LOG.warning("Cloudflare GET %s: %s, attempt=%d, retry_in=%.1fs", operation, failure, attempt, delay)
            sleep(delay)
            continue
        except ValueError as exc:
            raise _inventory_error(operation, "resposta JSON inválida") from exc
        if not isinstance(payload, dict) or not payload.get("success"):
            raise _inventory_error(operation, "CLOUDFLARE_API_FAILURE")
        return payload


# ARGOS_DKIM_AST_V4
def _argos_is_dkim(raw, root):
    host = str(raw or "").strip().lower().rstrip(".")
    suffix = "." + str(root).strip().lower().rstrip(".")
    if not host.endswith(suffix):
        return False
    name = host[:-len(suffix)]
    return name == "_domainkey" or name.endswith("._domainkey")


def _entries(token, path, params=None):
    count = 0
    for page in range(1, 101):
        query = dict(params or {})
        if query or page > 1:
            query["page"] = page
        operation = _operation(path, query)
        response = _get(token, path, query)
        batch = response.get("result")
        info = response.get("result_info") or {}
        try:
            total = int(info.get("total_pages") or 1)
            current = int(info["page"]) if info.get("page") is not None else page
            expected_count = int(info["total_count"]) if info.get("total_count") is not None else None
        except (AttributeError, ValueError, TypeError) as exc:
            raise _inventory_error(operation, "metadados de paginação inválidos") from exc
        if not isinstance(batch, list) or (page < total and not batch) or current != page:
            raise _inventory_error(operation, "INVENTORY_INCOMPLETE")
        count += len(batch)
        yield from batch
        if page >= total:
            if expected_count is not None and count != expected_count:
                raise _inventory_error(operation, f"INVENTORY_INCOMPLETE: {count} de {expected_count} itens")
            return
    raise _inventory_error(_operation(path, {"page": 100}), "INVENTORY_PAGINATION_OVERFLOW")


def list_publication_zones():
    return list(_entries(_token(), "/zones", {"per_page": 50}))


def publication_zone(root, token=None):
    token = _token() if token is None else token
    matches = [zone for zone in _entries(token, "/zones", {"name": root}) if zone["name"] == root]
    if len(matches) != 1:
        raise ReservationV2Error("ZONE_UNAVAILABLE")
    return matches[0]


def publication_page_hosts(token, account):
    projects = f"/accounts/{account}/pages/projects"
    page_hosts = set()
    for project in _entries(token, projects):
        domains = project.get("domains")
        if not isinstance(domains, list):
            endpoint = projects + "/" + quote(project["name"], safe="") + "/domains"
            domains = _entries(token, endpoint)
        for record in domains:
            name = record if isinstance(record, str) else record["name"]
            page_hosts.add(name.lower().rstrip("."))
    return page_hosts


def collect_publication_inventory(
    root, approved_roots, is_company_hostname, *, pages_cache=None, expected_zone_id=None, require_active=True
):
    """Keep exact DNS collisions separate from names consuming company slots."""
    if root not in approved_roots:
        raise ReservationV2Error("ROOT_NOT_APPROVED")
    token = _token()
    zone = publication_zone(root, token)
    if (require_active and zone.get("status") != "active") or (expected_zone_id and zone["id"] != expected_zone_id):
        raise ReservationV2Error("ZONE_UNAVAILABLE")

    dns = f"/zones/{zone['id']}/dns_records"
    account = zone["account"]["id"]
    occupied, collisions = set(), set()
    for record in _entries(token, dns, {"per_page": 100}):
        hostname = record["name"].lower().rstrip(".")
        if not hostname.endswith("." + root):
            continue
        collisions.add(hostname)
        if record["type"] in {"A", "AAAA", "CNAME"} and is_company_hostname(hostname, root):
            occupied.add(hostname)

    pages = pages_cache if pages_cache is not None else {}
    if account not in pages:
        page_hosts = publication_page_hosts(token, account)
        pages[account] = page_hosts

    for hostname in pages[account]:
        if hostname.endswith("." + root):
            collisions.add(hostname)
            if is_company_hostname(hostname, root):
                occupied.add(hostname)
    return occupied, collisions


def collect_inventory(root):
    """Fetch complete DNS and Pages inventory for approved root."""
    root = normalize_hostname(root)

    if root not in ALLOWED_ROOTS:
        raise ReservationV2Error("ROOT_NOT_APPROVED")

    token = _token()

    zones = _get(token, "/zones", {"name": root}).get("result") or []
    zone = next(
        (item for item in zones if item.get("name") == root),
        None,
    )

    if not zone or zone.get("status") != "active":
        raise ReservationV2Error("ZONE_UNAVAILABLE")

    zone_id = zone["id"]
    account_id = zone["account"]["id"]
    occupied = set()

    # DNS pagination.
    page = 1
    while True:
        response = _get(
            token,
            f"/zones/{zone_id}/dns_records",
            {"page": page, "per_page": 100},
        )
        for record in response.get("result") or []:
            if _argos_is_dkim(record.get("name"), root):
                continue
            hostname = normalize_hostname(record["name"])
            if hostname.endswith("." + root):
                occupied.add(hostname)

        info = response.get("result_info") or {}
        if page >= int(info.get("total_pages") or 1):
            break
        page += 1
        if page > 100:
            raise ReservationV2Error("DNS_PAGINATION_OVERFLOW")

    # Pages: default page size 10; do not send per_page,
    # which previously caused HTTP 400 for this account.
    endpoint = f"/accounts/{account_id}/pages/projects"
    first = _get(token, endpoint)
    projects = list(first.get("result") or [])
    info = first.get("result_info") or {}
    total_pages = int(info.get("total_pages") or 1)
    expected_total = int(info.get("total_count") or len(projects))

    if total_pages > 100:
        raise ReservationV2Error("PAGES_PAGINATION_OVERFLOW")

    for number in range(2, total_pages + 1):
        response = _get(token, endpoint, {"page": number})
        projects.extend(response.get("result") or [])

    unique = {
        project["name"]: project
        for project in projects
        if project.get("name")
    }

    if len(unique) != expected_total:
        raise ReservationV2Error("PAGES_INVENTORY_INCOMPLETE")

    for project in unique.values():
        for entry in project.get("domains") or []:
            raw = entry.get("name") if isinstance(entry, dict) else entry
            if _argos_is_dkim(raw, root):
                continue
            hostname = normalize_hostname(str(raw))
            if hostname.endswith("." + root):
                occupied.add(hostname)

    return InventorySnapshot(
        root=root,
        occupied=frozenset(occupied),
        checked_at=datetime.now(timezone.utc),
        dns_checked=True,
        pages_checked=True,
    )
