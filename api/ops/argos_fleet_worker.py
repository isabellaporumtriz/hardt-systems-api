"""AdsPower inventory and authorized Meta evidence relay for a local Argos worker."""

import argparse
import getpass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import os
import re
import subprocess
import sys
import time
import warnings
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from app.argos.fleet_analytics import Business, BusinessID, Inventory, Observation, ProfileID, TIERS
from pydantic import TypeAdapter, ValidationError

PROFILE_ID = TypeAdapter(ProfileID)
BUSINESS_IDS = TypeAdapter(list[BusinessID])
ADSPOWER_CONFIG = Path.home() / "Library/Application Support/adspower_global/cwd_global/source/local_api"
PENDING_VERIFICATION = {"pending", "pending_need_more_info", "pending_submission"}
UNVERIFIED = {"expired", "failed", "ineligible", "not_verified", "rejected", "revoked"}


class ServiceHTTPError(RuntimeError):
    def __init__(self, status, provider_code=None, retry_after=None):
        super().__init__(f"Serviço respondeu HTTP {status}.")
        self.status = status
        self.provider_code = provider_code
        self.retry_after = retry_after


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(opener, base, path, headers, payload=None, *, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        base.rstrip("/") + path, data=data, method=method or ("PUT" if data is not None else "GET"),
        headers={**headers, "Content-Type": "application/json"},
    )
    try:
        with opener.open(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as exc:
        provider_code = None
        with exc:
            try:
                error = json.loads(exc.read(65536))
                provider_code = error["error"]["code"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
        raise ServiceHTTPError(exc.code, provider_code, exc.headers.get("Retry-After")) from None
    except (OSError, URLError, ValueError):
        raise RuntimeError("Falha na comunicação com o serviço.") from None


def adspower_inventory(fetch_page, groups, pause=time.sleep, *, page_size=100, group_names=None):
    ids = set()
    metadata = {}
    for group in groups:
        group_ids = set()
        for page in range(1, 502):
            params = {"page": page, "page_size": page_size}
            if group is not None:
                params["group_id"] = group
            result = fetch_page(params)
            if not isinstance(result, dict) or result.get("code") != 0:
                raise RuntimeError("AdsPower recusou a consulta do inventário.")
            data = result.get("data")
            if not isinstance(data, dict) or str(data.get("page")) != str(page):
                raise RuntimeError("Paginação AdsPower inconsistente.")
            rows = data.get("list")
            if not isinstance(rows, list) or len(rows) > page_size:
                raise RuntimeError("Página AdsPower inválida.")
            for row in rows:
                if not isinstance(row, dict) or (group is not None and str(row.get("group_id")) != group):
                    raise RuntimeError("AdsPower retornou um perfil fora do grupo autorizado.")
                profile = PROFILE_ID.validate_python(row.get("user_id"))
                if profile in group_ids:
                    raise RuntimeError("Inventário AdsPower mudou durante a paginação. Repita a coleta.")
                group_ids.add(profile)
                if group_names is not None:
                    group_id = str(row.get("group_id") or "0")
                    metadata[profile] = {
                        "profile_id": profile, "name": str(row.get("name") or "")[:250] or None,
                        "group_id": group_id, "group_name": group_names.get(group_id),
                    }
            pause(1.1)
            if len(rows) < page_size:
                break
        else:
            raise RuntimeError("Inventário excede o limite de paginação.")
        ids.update(group_ids)
    return Inventory(source="adspower_local_api", profile_ids=sorted(ids), profiles=list(metadata.values()))


def meta_observation(fetch_business, authorized_ids):
    businesses = []
    auth_failures = unavailable = 0
    ids = sorted(set(authorized_ids))
    for index, business_id in enumerate(ids):
        try:
            row = fetch_business(business_id)
        except ServiceHTTPError as exc:
            if exc.status in (401, 403) or exc.provider_code in (10, 190, 200):
                auth_failures += 1
                continue
            if exc.status == 429 or exc.provider_code in (4, 17, 32, 613):
                unavailable += len(ids) - index
                break
            unavailable += 1
            continue
        except RuntimeError:
            unavailable += 1
            continue
        if not isinstance(row, dict) or row.get("id") != business_id:
            raise RuntimeError("A Meta devolveu um Business ID diferente do autorizado.")
        status = row.get("verification_status")
        verification = (
            "verified" if status == "verified" else
            "pending" if status in PENDING_VERIFICATION else
            "not_verified" if status in UNVERIFIED else "unknown"
        )
        tier = row.get("whatsapp_business_manager_messaging_limit")
        tier = tier if tier in TIERS or tier == "UNTIERED" else "UNKNOWN"
        businesses.append(Business(
            business_id=business_id, verification=verification, tier=tier,
            name=str(row.get("name") or "")[:250] or None, waba_ids=row.get("confirmed_waba_ids"),
            account_status=row.get("account_status", "unknown"), waba_status=row.get("waba_status", "unknown"),
            messaging_limit=TIERS.get(tier),
        ))
    return Observation(
        source="meta_official", consulted_at=datetime.now(timezone.utc),
        access="accessible" if businesses else "unavailable" if auth_failures or unavailable else "unknown",
        queries_succeeded=len(businesses), queries_unavailable=unavailable, authentication_failures=auth_failures,
        businesses=businesses, coverage_issue="partial_source",
    )


def checked_base(value, *, local=False):
    parsed = urlsplit(value)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.scheme not in {"http", "https"} or (local and not loopback)
        or (parsed.scheme != "https" and not loopback)
    ):
        raise ValueError("URL de serviço inválida.")
    return value.rstrip("/")


def keychain_secret(service):
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-a", getpass.getuser(), "-s", service, "-w"],
            capture_output=True, text=True, check=False, timeout=45,
        )
        return (result.stdout.strip() or None) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def profile_meta_token(profile):
    if os.environ.get("ARGOS_FLEET_META_PROFILE_ID") == profile:
        if token := os.environ.get("ARGOS_FLEET_META_ACCESS_TOKEN"):
            return token
    return keychain_secret(f"ARGOS_FLEET_META_GRAPH_TOKEN.{profile}")


def adspower_connection(*, prompt=False):
    base = os.environ.get("ADSPOWER_LOCAL_API")
    if not base:
        base = ADSPOWER_CONFIG.read_text().strip() if ADSPOWER_CONFIG.is_file() else "http://127.0.0.1:50325"
        parsed = urlsplit(base if "://" in base else f"http://{base}")
        if parsed.hostname in {"local.adspower.com", "local.adspower.net"} and not (
            parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment
        ):
            base = f"{parsed.scheme}://127.0.0.1:{parsed.port or 50325}"
        elif "://" not in base:
            base = f"http://{base}"
    base = checked_base(base, local=True)
    key = os.environ.get("ADSPOWER_API_KEY")
    if not key:
        key = keychain_secret("ARGOS_ADSPOWER_API_KEY")
    if not key and prompt:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                key = getpass.getpass("Chave AdsPower existente: ").strip()
            except (getpass.GetPassWarning, EOFError, OSError):
                raise RuntimeError("Entrada protegida indisponível neste terminal.") from None
    if not key:
        raise RuntimeError("Credencial AdsPower indisponível no worker local.")
    return base, {"Authorization": f"Bearer {key}"}


def collect_registered_meta(targets, fetch_business):
    ids = BUSINESS_IDS.validate_python(targets["business_ids"])
    if ids:
        if not targets["mapped"] or len(ids) > 500:
            raise RuntimeError("O cadastro Argos retornou alvos inconsistentes.")
        return meta_observation(fetch_business, ids)
    return Observation(
        source="argos_registry", consulted_at=datetime.now(timezone.utc), access="unknown",
        coverage_issue="no_authorized_targets" if targets["mapped"] else "unmapped_profile",
    )


def ads_group_names(fetch_page, pause=time.sleep):
    groups = {}
    page_size = 100
    for page in range(1, 502):
        result = fetch_page({"page": page, "page_size": page_size})
        data = result.get("data") or {}
        rows = data.get("list")
        if result.get("code") != 0 or str(data.get("page")) != str(page) or not isinstance(rows, list):
            raise RuntimeError("AdsPower recusou a consulta de grupos ou retornou paginação inválida.")
        for row in rows:
            groups[str(row["group_id"])] = str(row.get("group_name") or "")[:250] or None
        if len(rows) < page_size:
            return groups
        pause(1.1)
    raise RuntimeError("Inventário de grupos excede o limite de paginação.")


def read_adspower(opener, *, prompt=False, full=False):
    groups = sorted({
        group.strip() for group in os.environ.get("ARGOS_FLEET_ADSPOWER_GROUPS", "").split(",")
        if group.strip()
    })
    if not groups and not full:
        raise ValueError("Configure os grupos AdsPower autorizados.")
    local, headers = adspower_connection(prompt=prompt)
    group_names = None
    if full:
        group_names = ads_group_names(
            lambda params: request_json(opener, local, "/api/v1/group/list?" + urlencode(params), headers)
        )
        time.sleep(1.1)
    return adspower_inventory(
        lambda params: request_json(opener, local, "/api/v1/user/list?" + urlencode(params), headers),
        groups or [None], group_names=group_names,
    )


def retry_delay(value, attempt):
    if value:
        try:
            return max(0, int(value))
        except ValueError:
            try:
                expires = parsedate_to_datetime(value)
                return max(0, (expires - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    return 2 ** attempt


def health_restrictions(account):
    health = account.get("health_status")
    if not isinstance(health, dict):
        return set()
    return {
        entity.get("entity_type") for entity in health.get("entities") or []
        if isinstance(entity, dict) and entity.get("can_send_message") in ("BLOCKED", "LIMITED")
    }


def graph_reader(opener, token, version):
    def read(path, params):
        for attempt in range(3):
            try:
                return request_json(opener, "https://graph.facebook.com", f"/{version}/{path}?{urlencode(params)}",
                                    {"Authorization": f"Bearer {token}"})
            except ServiceHTTPError as exc:
                transient = exc.status == 429 or exc.status >= 500 or exc.provider_code in (4, 17, 32, 613)
                delay = retry_delay(exc.retry_after, attempt)
                if not transient or attempt == 2 or delay > 30:
                    raise
                time.sleep(delay)
            except RuntimeError:
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)

    def fetch(business_id):
        if not token or not version or not re.fullmatch(r"v[0-9]+\.[0-9]+", version):
            raise RuntimeError("Credencial oficial da Meta indisponível para este perfil.")
        fields = "id,name,verification_status"
        try:
            row = read(business_id, {"fields": fields + ",whatsapp_business_manager_messaging_limit"})
        except ServiceHTTPError as exc:
            if exc.status != 400 or exc.provider_code != 100:
                raise
            row = read(business_id, {"fields": fields})
        if row.get("id") != business_id:
            return row
        waba_ids = set()
        params = {"fields": "id,health_status", "limit": 100}
        try:
            for _ in range(50):
                try:
                    edge = read(f"{business_id}/owned_whatsapp_business_accounts", params)
                except ServiceHTTPError as exc:
                    if exc.status != 400 or exc.provider_code != 100 or params["fields"] == "id":
                        raise
                    params["fields"] = "id"
                    edge = read(f"{business_id}/owned_whatsapp_business_accounts", params)
                accounts = edge["data"]
                waba_ids.update(BUSINESS_IDS.validate_python([item["id"] for item in accounts]))
                restrictions = {entity for account in accounts for entity in health_restrictions(account)}
                if "BUSINESS" in restrictions:
                    row["account_status"] = "restricted"
                if {"WABA", "WHATSAPP_BUSINESS_ACCOUNT"} & restrictions:
                    row["waba_status"] = "restricted"
                paging = edge.get("paging") or {}
                if not paging.get("next"):
                    if len(waba_ids) <= 500:
                        row["confirmed_waba_ids"] = sorted(waba_ids)
                    break
                cursor = (paging.get("cursors") or {}).get("after")
                if not cursor or params.get("after") == cursor:
                    break
                params["after"] = cursor
        except (RuntimeError, ValueError, KeyError, TypeError):
            pass
        return row

    return fetch


def run_worker(opener, base, token, worker, *, prompt=False):
    headers = {"X-Argos-Worker-Token": token}
    while True:
        try:
            request_json(opener, base, "/argos-fleet-worker/heartbeat", headers, method="POST")
            for audit in worker():
                audit_path = f"/{audit['id']}"
                if audit["inventory_at"] is None:
                    inventory = read_adspower(opener, prompt=prompt, full=True)
                    worker(audit_path + "/inventory", {**inventory.model_dump(), "reconcile_registry": True})
                while pending := worker(audit_path + "/pending"):
                    for profile in pending:
                        request_json(opener, base, "/argos-fleet-worker/heartbeat", headers, method="POST")
                        path = f"{audit_path}/profiles/{profile}"
                        targets = worker(path + "/targets")
                        # A credential can be used only for the explicitly associated profile.
                        token = profile_meta_token(profile) if targets["business_ids"] else None
                        if targets["business_ids"] and not token:
                            observation = Observation(
                                source="argos_registry", consulted_at=datetime.now(timezone.utc),
                                access="unknown", coverage_issue="credential_missing",
                            )
                        else:
                            observation = collect_registered_meta(targets, graph_reader(
                                opener, token, os.environ.get("ARGOS_FLEET_META_GRAPH_VERSION"),
                            ))
                        try:
                            worker(path, observation.model_dump(mode="json"))
                        except ServiceHTTPError as exc:
                            if exc.status != 409:
                                raise
        except (RuntimeError, ValueError):
            print("Auditoria pausada por falha de comunicação ou autenticação. Nova tentativa em 15 segundos.", file=sys.stderr)
        time.sleep(15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["pilot", "run", "audits", "inventory", "pending", "observation", "meta"])
    parser.add_argument("audit_id", nargs="?", type=UUID)
    parser.add_argument("profile_id", nargs="?")
    parser.add_argument("--after", default="")
    parser.add_argument("--prompt-adspower-key", action="store_true")
    parser.add_argument("--full", action="store_true", help="Inclui todos os perfis visíveis pela credencial.")
    args = parser.parse_args()
    opener = build_opener(NoRedirect(), ProxyHandler({}))
    if args.action == "pilot":
        inventory = read_adspower(opener, prompt=args.prompt_adspower_key, full=args.full)
        result = {"total_authorized_profiles": len(inventory.profile_ids)}
        if args.full:
            result["groups"] = [dict(group_id=group, name=name, profiles=sum(p.group_id == group for p in inventory.profiles))
                                for group, name in sorted({(p.group_id, p.group_name) for p in inventory.profiles})]
        print(json.dumps(result, ensure_ascii=False))
        return
    if (args.action not in {"audits", "run"} and not args.audit_id) or (args.action in {"observation", "meta"} and not args.profile_id):
        parser.error("Informe o ID da auditoria e, para uma observação, o ID do perfil.")
    base = checked_base(os.environ["ARGOS_FLEET_API_BASE"])
    worker_token = os.environ["ARGOS_WORKER_TOKEN"]
    path = "/argos-fleet-worker/audits"

    def worker(suffix="", payload=None):
        return request_json(opener, base, path + suffix, {"X-Argos-Worker-Token": worker_token}, payload)

    if args.action == "run":
        run_worker(opener, base, worker_token, worker, prompt=args.prompt_adspower_key)
        return
    if args.action == "audits":
        output = worker()
    elif args.action == "inventory":
        inventory = read_adspower(opener, prompt=args.prompt_adspower_key)
        output = worker(f"/{args.audit_id}/inventory", {**inventory.model_dump(), "reconcile_registry": True})
    elif args.action == "pending":
        after = PROFILE_ID.validate_python(args.after) if args.after else ""
        output = worker(f"/{args.audit_id}/pending?" + urlencode({"after": after}))
    else:
        profile = PROFILE_ID.validate_python(args.profile_id)
        if args.action == "meta":
            targets = worker(f"/{args.audit_id}/profiles/{profile}/targets")

            observation = collect_registered_meta(targets, graph_reader(
                opener, profile_meta_token(profile) if targets["business_ids"] else None,
                os.environ.get("ARGOS_FLEET_META_GRAPH_VERSION"),
            ))
        else:
            observation = Observation.model_validate_json(sys.stdin.buffer.read(1_000_001))
        output = worker(f"/{args.audit_id}/profiles/{profile}", observation.model_dump(mode="json"))
    print(json.dumps(output))


if __name__ == "__main__":
    try:
        main()
    except ValidationError:
        sys.exit("Formato de evidência ou inventário inválido.")
    except KeyError:
        sys.exit("Configuração obrigatória do worker ausente.")
    except (RuntimeError, ValueError) as exc:
        sys.exit(str(exc))
