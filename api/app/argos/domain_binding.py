"""Conflict checks and create-only workflow for Argos Workers Custom Domains."""
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from http.client import IncompleteRead
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.argos.domain_inventory_cloudflare_v2 import API, _entries, _get, _token, publication_zone, publication_page_hosts
from app.argos.domain_reservations_v2 import ReservationV2Error

WORKER = "hardt-sites-worker"
BUCKET = "hardt-argos-sites"
BINDING = "SITES"
WRITE_PERMISSION = "Workers Editor (ou Workers Scripts Write) no Worker de sites e Workers Routes Write na zona."


class BindingError(RuntimeError):
    def __init__(self, stage, message):
        super().__init__(message)
        self.stage = stage


@dataclass
class BindingTarget:
    token: str = field(repr=False)
    account: str
    zone: str
    hostname: str
    existing: dict | None

    @property
    def endpoint(self):
        return f"/accounts/{self.account}/workers/domains"


def _matches_route(hostname, pattern):
    pattern = pattern.lower().split("://", 1)[-1].split("/", 1)[0]
    return fnmatchcase(hostname, pattern.rstrip("."))


def inspect_binding(publication, *, allow_existing, check_dns=True):
    host = publication["hostname"]
    root = publication["root_domain"]
    try:
        token = _token()
        zone = publication_zone(root, token)
        if zone.get("status") != "active" or (publication.get("root_zone_id") and zone["id"] != publication["root_zone_id"]):
            raise BindingError("conflict", "A zona Cloudflare está inativa ou perdeu a vinculação autorizada.")
        zone_id, account = zone["id"], zone["account"]["id"]
        settings = _get(token, f"/accounts/{account}/workers/scripts/{WORKER}/settings")["result"]
        if not any(b.get("type") == "r2_bucket" and b.get("name") == BINDING and b.get("bucket_name") == BUCKET
                   for b in settings.get("bindings", [])):
            raise BindingError("conflict", "O Worker de sites não tem o binding R2 SITES esperado.")
        domains = [d for d in _entries(token, f"/accounts/{account}/workers/domains", {"hostname": host})
                   if d["hostname"].lower().rstrip(".") == host]
        if len(domains) > 1:
            raise BindingError("conflict", "Há mais de um vínculo de Custom Domain para o hostname.")
        existing = domains[0] if domains else None
        if existing and (not allow_existing or existing.get("service") != WORKER or
                         existing.get("zone_id") != zone_id or not existing.get("enabled")):
            raise BindingError("conflict", "O Custom Domain já existe e não pode ser adotado com segurança.")
        if host in publication_page_hosts(token, account):
            raise BindingError("conflict", "O hostname já pertence a um projeto Cloudflare Pages.")
        routes = _entries(token, f"/zones/{zone_id}/workers/routes")
        if any(_matches_route(host, route["pattern"]) and route.get("script") != WORKER for route in routes):
            raise BindingError("conflict", "Uma Workers Route de outro serviço ou de exclusão cobre o hostname.")
        if check_dns and existing is None:
            for name in (host, "*." + root):
                dns = _entries(token, f"/zones/{zone_id}/dns_records", {"name": name})
                if any(record["name"].lower().rstrip(".") == name for record in dns):
                    raise BindingError("conflict", "Um registro DNS existente ou curinga cobre o hostname.")
        return BindingTarget(token, account, zone_id, host, existing)
    except HTTPError as exc:
        detail = getattr(exc, "argos_inventory_context", f"HTTP {exc.code}")
        if exc.code in (401, 403):
            raise BindingError("permission", f"Cloudflare recusou a leitura ({detail}). Confira a permissão desse endpoint.") from exc
        raise BindingError("retry", f"Não foi possível confirmar o inventário da Cloudflare ({detail}). Tente novamente.") from exc
    except ReservationV2Error as exc:
        raise BindingError("retry", f"Não foi possível confirmar o inventário da Cloudflare ({exc}). Tente novamente.") from exc
    except (OSError, IncompleteRead, ValueError, KeyError) as exc:
        detail = getattr(exc, "argos_inventory_context", type(exc).__name__)
        raise BindingError("retry", f"Não foi possível confirmar o inventário da Cloudflare ({detail}). Tente novamente.") from exc


def attach_binding(target):
    if target.existing:
        return target.existing
    request = Request(
        API + target.endpoint, method="PUT",
        headers={"Authorization": "Bearer " + target.token, "Content-Type": "application/json",
                 "If-None-Match": "*"},
        data=json.dumps({"hostname": target.hostname, "service": WORKER, "zone_id": target.zone,
                         "enabled": True, "previews_enabled": False}).encode(),
    )
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.load(response)
        if not payload.get("success"):
            raise BindingError("retry", "A Cloudflare não confirmou o vínculo. Confira o status antes de repetir.")
        result = payload["result"]
        if (result.get("hostname"), result.get("service"), result.get("zone_id"), result.get("enabled")) != (
            target.hostname, WORKER, target.zone, True
        ):
            raise BindingError("retry", "O vínculo retornado difere do esperado. Confira o status antes de repetir.")
        return result
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise BindingError("permission", "Permissão de escrita necessária: " + WRITE_PERMISSION) from exc
        if exc.code in (400, 409, 412):
            raise BindingError("conflict", "A Cloudflare rejeitou o vínculo. Confira os vínculos e registros existentes.") from exc
        raise BindingError("retry", "A Cloudflare não confirmou o vínculo. A retomada consultará o hostname antes de tentar novamente.") from exc
    except (OSError, ValueError, KeyError) as exc:
        raise BindingError("retry", "A Cloudflare não confirmou o vínculo. A retomada consultará o hostname antes de tentar novamente.") from exc
