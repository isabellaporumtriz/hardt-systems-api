#!/usr/bin/env python3
"""Argos: monitored Cloudflare root capacity and one-at-a-time registrar purchases.

Reads: Cloudflare DNS+Pages and *canonical* Argos Postgres history/reservations.
Writes: only a local idempotency ledger and, when needed, one Cloudflare Registrar order.
Does NOT perform subdomain allocation or run Meta/business winners. Those operations
need a separately validated Control Plane adapter. Never prints API credentials.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

CAPACITY = 15
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.com$")
API = "https://api.cloudflare.com/client/v4"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def error(msg):
    raise RuntimeError(msg)


def load_config(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("capacity_per_root") != CAPACITY:
        error("CONFIG_CAPACITY_MUST_BE_15")
    roots = data.get("approved_pool_roots", [])
    if not roots or len(roots) != len(set(roots)) or not all(DOMAIN_RE.fullmatch(x) for x in roots):
        error("APPROVED_ROOTS_INVALID")
    reg = data.get("registrar", {})
    for name in ("max_registration_usd", "max_renewal_usd"):
        if Decimal(str(reg.get(name, 0))) <= 0:
            error("MAX_PRICE_INVALID")
    if not (1 <= int(reg.get("max_new_domains_per_day", 0)) <= 4):
        error("MAX_NEW_DOMAINS_PER_DAY_INVALID")
    prefix = str(reg.get("candidate_prefix", ""))
    if not re.fullmatch(r"[a-z]{6,32}", prefix):
        error("CANDIDATE_PREFIX_INVALID")
    return data


def load_token():
    key = os.environ.get("ARGOS_MANAGER_CF_TOKEN", "").strip()
    if key:
        return key
    try:
        cp = subprocess.run(["security", "find-generic-password", "-s", "argos-v2-cloudflare",
                             "-a", "api-token", "-w"], text=True, capture_output=True, timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        error("CLOUDFLARE_TOKEN_NOT_IN_KEYCHAIN")
    if cp.returncode or not cp.stdout.strip():
        error("CLOUDFLARE_TOKEN_NOT_IN_KEYCHAIN")
    return cp.stdout.strip()


def tls_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class Cloudflare:
    def __init__(self, token):
        self.token = token
        self.ctx = tls_context()

    def request(self, method, path, data=None):
        body = json.dumps(data).encode("utf-8") if data is not None else None
        req = urllib.request.Request(API + path, data=body, method=method,
                                     headers={"Authorization": "Bearer " + self.token,
                                              "Accept": "application/json",
                                              "Content-Type": "application/json",
                                              "User-Agent": "Argos-DomainAutopilot/1.0"})
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=25) as res:
                payload = json.load(res)
        except urllib.error.HTTPError as e:
            # Decode only Cloudflare error codes and messages; never display auth headers.
            try:
                cloudflare_error = json.loads(e.read(4096))
                errs = cloudflare_error.get("errors") or []
                detail = "; ".join(
                    str(item.get("code", "")) + ":" + str(item.get("message", ""))[:120]
                    for item in errs[:2] if isinstance(item, dict)
                )
            except Exception:
                detail = ""
            if self.token:
                detail = detail.replace(self.token, "[REDACTED]")
            route = path.split("?", 1)[0]
            raise RuntimeError(
                "CLOUDFLARE_HTTP_" + str(e.code) + ":" + route + ":" + detail[:240]
            ) from None
        except (urllib.error.URLError, TimeoutError) as exc:
            endpoint = path.split("?")[0]
            raise RuntimeError(
                f"CLOUDFLARE_TRANSPORT_UNKNOWN:"
                f"{method}:{endpoint}:{type(exc).__name__}"
            ) from None
        if not payload.get("success"):
            raise RuntimeError("CLOUDFLARE_API_FAILED")
        return payload

    def get_all(self, path):
        # ARGOS_CF_PAGES_NO_PARAM_V2
        is_pages = bool(re.fullmatch(
            r"/accounts/[^/]+/pages/projects(?:/[^/]+/domains)?",
            path
        ))
        rows = []

        for page in range(1, 101):
            if is_pages:
                url = path if page == 1 else path + f"?page={page}"
            else:
                size = 50 if (
                    path == "/zones" or path.startswith("/zones?")
                ) else 100
                sep = "&" if "?" in path else "?"
                url = path + sep + f"page={page}&per_page={size}"

            response = self.request("GET", url)
            batch = response.get("result", [])

            if not isinstance(batch, list):
                error("CLOUDFLARE_PAGINATION_INVALID")

            rows.extend(batch)
            info = response.get("result_info") or {}

            if is_pages and "total_pages" not in info:
                error("CLOUDFLARE_PAGES_PAGINATION_UNVERIFIED")

            total = int(info.get("total_pages", 1))

            if page == 1 and total == 0 and not batch:
                return rows
            if total < 1:
                error(f"CLOUDFLARE_TOTAL_PAGES_INVALID:{path}:{total}")

            if "page" in info and int(info["page"]) != page:
                if is_pages and page == 1 and not batch and int(info.get("total_count", 0)) == 0:
                    return rows
                error(f"CLOUDFLARE_PAGE_MISMATCH:{path}:got={info['page']}:expected={page}")

            if page >= total:
                return rows

            if not batch:
                error("CLOUDFLARE_PAGE_EMPTY_BEFORE_END")

        error("CLOUDFLARE_PAGINATION_EXCEEDED")

    def zone(self, root):
        zones = self.get_all("/zones?name=" + urllib.parse.quote(root))
        candidates = [z for z in zones if z.get("name") == root and z.get("status") == "active"]
        if len(candidates) != 1:
            error("ZONE_NOT_ACTIVE_OR_AMBIGUOUS:" + root)
        return candidates[0]

    def records(self, zone_id):
        return self.get_all("/zones/" + zone_id + "/dns_records")

    def pages_custom_domains(self, account_id):
        # ARGOS_PAGES_PROJECT_DOMAINS_FAST_V1
        projects = self.get_all(
            "/accounts/" + account_id + "/pages/projects"
        )
        names = set()

        for project in projects:
            project_name = project.get("name")

            if not isinstance(project_name, str) or not project_name:
                error("PAGES_PROJECT_INVALID")

            embedded = project.get("domains")

            if isinstance(embedded, list):
                domains = embedded
            else:
                domains = self.get_all(
                    "/accounts/" + account_id +
                    "/pages/projects/" +
                    urllib.parse.quote(project_name, safe="") +
                    "/domains"
                )

            for domain in domains:
                host = (
                    domain if isinstance(domain, str)
                    else domain.get("name")
                    if isinstance(domain, dict)
                    else None
                )

                if host:
                    names.add(str(host).lower().rstrip("."))

        return names

    def domain_check(self, account, domains):
        result = self.request("POST", f"/accounts/{account}/registrar/domain-check", {"domains": domains})
        return result.get("result", {}).get("domains", [])

    def register(self, account, root):
        return self.request("POST", f"/accounts/{account}/registrar/registrations",
                            {"domain_name": root, "auto_renew": False})["result"]

    def registration_status(self, account, root):
        return self.request("GET", f"/accounts/{account}/registrar/registrations/" + root + "/registration-status")["result"]


def company_hostname(name, root):
    """True for one-label company hostnames, not DKIM/MX/technical records."""
    name = (name or "").lower().rstrip(".")
    if not name.endswith("." + root):
        return False
    label = name[:-(len(root) + 1)]
    if not label or "." in label or "_" in label:
        return False
    if label in {"www", "mail", "autodiscover", "autoconfig", "ftp", "smtp", "pop", "imap"}:
        return False
    return True


def canonical_history():
    """Requires existing Isabella Control Plane database. Fail closed if unavailable."""
    try:
        from app.core.database import engine
        from sqlalchemy import text
        with engine.connect() as conn:
            ops = [str(x).lower().rstrip(".") for x in conn.execute(text(
                "SELECT domain FROM argos_operations WHERE domain IS NOT NULL" )).scalars() if x]
            res = conn.execute(text(
                "SELECT root_domain,hostname FROM argos_domain_reservations_v2" )).mappings().all()
            reservations = [(str(r["root_domain"]).lower().rstrip("."),
                             str(r["hostname"]).lower().rstrip(".")) for r in res]
    except Exception as exc:
        raise RuntimeError("CANONICAL_DB_INVENTORY_UNAVAILABLE:" + type(exc).__name__) from None
    return ops, reservations


def init_ledger(conn):
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS purchase_orders(
        domain TEXT PRIMARY KEY, account_id TEXT NOT NULL,
        state TEXT NOT NULL, price_usd TEXT NOT NULL, started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT ''
      );
      CREATE TABLE IF NOT EXISTS history(
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, event TEXT NOT NULL, data TEXT NOT NULL
      );
    """)


def audit(conn, event, d):
    conn.execute("INSERT INTO history(at,event,data) VALUES(?,?,?)",
                 (now(), event, json.dumps(d, ensure_ascii=False, separators=(",", ":"))))
    conn.commit()


@contextmanager
def locked_ledger(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive across processes on the same Mac, including periodic launchd runs.
    with (path.parent / (path.name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with sqlite3.connect(path, timeout=30) as db:
            db.row_factory = sqlite3.Row
            init_ledger(db)
            yield db
        fcntl.flock(lock, fcntl.LOCK_UN)


def reconcile_existing_order(cf, db):
    orders = db.execute("SELECT * FROM purchase_orders WHERE state IN ('intent','in_progress','uncertain','action_required') ORDER BY started_at").fetchall()
    if not orders:
        return None
    first = dict(orders[0])
    root = first["domain"]
    # Never issue a second registration while any previous order is unresolved.
    try:
        result = cf.registration_status(first["account_id"], root)
    except RuntimeError as exc:
        audit(db, "PURCHASE_UNRESOLVED", {"domain":root,"reason":str(exc)})
        return {"action":"STOP_UNRESOLVED_PURCHASE","domain":root,"reason":str(exc)}
    state = str(result.get("state") or "").lower()
    if state not in {"succeeded", "in_progress", "failed", "action_required", "blocked"}:
        state = "uncertain"
    db.execute("UPDATE purchase_orders SET state=?,updated_at=? WHERE domain=?", (state, now(), root))
    audit(db, "PURCHASE_STATUS", {"domain":root,"state":state})
    if state == "succeeded":
        return {"action":"PURCHASE_SUCCEEDED_AWAIT_ZONE","domain":root}
    return {"action":"STOP_PURCHASE_"+state.upper(),"domain":root}


def inventory(cfg, cf, db):
    roots = list(cfg["approved_pool_roots"])
    # All successful purchases are automatically promoted to pool candidates.
    purchased = db.execute("SELECT domain,state FROM purchase_orders ORDER BY started_at").fetchall()
    for order in purchased:
        if order["state"] == "succeeded":
            roots.append(order["domain"])
    roots = list(dict.fromkeys(roots))
    ops, reserves = canonical_history()
    zone_map = {}
    for root in roots:
        z = cf.zone(root)
        zone_map[root] = z
    accounts = {str(z.get("account", {}).get("id") or "") for z in zone_map.values()}
    if len(accounts) != 1 or "" in accounts:
        error("ROOTS_MIXED_OR_MISSING_CLOUDFLARE_ACCOUNT")
    account = next(iter(accounts))
    pages = cf.pages_custom_domains(account)
    result = []
    for root in roots:
        records = cf.records(zone_map[root]["id"])
        dns = {r.get("name", "").lower().rstrip(".") for r in records
               if r.get("type") in ("A", "AAAA", "CNAME") and company_hostname(r.get("name"), root)}
        history = {name for name in ops if company_hostname(name, root)}
        booked = {h for r, h in reserves if r == root and company_hostname(h, root)}
        page_domains = {name for name in pages if company_hostname(name, root)}
        hosts = dns | history | booked | page_domains
        result.append({"root":root,"used":len(hosts),"remaining":max(0,CAPACITY-len(hosts)),
                       "occupied":sorted(hosts),"sources":{"dns":len(dns),"operations":len(history),
                                                           "reservations":len(booked),"pages":len(page_domains)}})
    return account, result


def check_price(quote, reg):
    if not quote.get("registrable") or quote.get("tier") != "standard":
        return False
    price = quote.get("pricing") or {}
    if price.get("currency") != "USD":
        return False
    try:
        cost = Decimal(str(price["registration_cost"]))
        renewal = Decimal(str(price["renewal_cost"]))
        if not cost.is_finite() or not renewal.is_finite():
            return False
    except (KeyError, ValueError, InvalidOperation):
        return False
    return (Decimal("0") < cost <= Decimal(str(reg["max_registration_usd"])) and
            Decimal("0") < renewal <= Decimal(str(reg["max_renewal_usd"])))


def run(cfg, cf, db, allow_buy=False):
    # Resolve all pending orders before considering inventory/new charges.
    prior = reconcile_existing_order(cf, db)
    if prior:
        return prior
    account, roots = inventory(cfg, cf, db)
    existing = sorted((r for r in roots if r["remaining"] > 0), key=lambda r: (-r["used"], r["root"]))
    if existing:
        result = {"action":"USE_EXISTING_ROOT", "root":existing[0]["root"],
                  "remaining":existing[0]["remaining"],"inventory":roots,
                  "note":"Not a reservation. Canonical V2 must allocate atomically."}
        audit(db, "ROOT_SELECTED", {"root":result["root"],"remaining":result["remaining"]})
        return result
    if not allow_buy:
        return {"action":"ALL_ROOTS_FULL_NO_PURCHASE", "inventory":roots}
    reg = cfg["registrar"]
    if not reg.get("auto_purchase_enabled"):
        return {"action":"PURCHASE_DISABLED", "inventory":roots}
    today = now()[:10]
    todays = db.execute("SELECT COUNT(*) FROM purchase_orders WHERE substr(started_at,1,10)=?", (today,)).fetchone()[0]
    if todays >= reg["max_new_domains_per_day"]:
        return {"action":"DAILY_BUY_LIMIT", "purchases_today":todays}
    prior_charges = db.execute("SELECT COUNT(*) FROM purchase_orders WHERE state IN ('succeeded','in_progress','intent','uncertain','action_required')").fetchone()[0]
    if prior_charges >= int(reg.get("max_total_purchases", 8)):
        return {"action":"TOTAL_BUY_LIMIT"}
    prefix = reg["candidate_prefix"]
    start = int(reg["candidate_start_number"])
    known = {r["root"] for r in roots}
    previously_attempted = {row[0] for row in db.execute("SELECT domain FROM purchase_orders")}
    candidates = []
    for i in range(start, start + 400):
        name = f"{prefix}{i}.com"
        if name not in known and name not in previously_attempted:
            candidates.append(name)
        if len(candidates) == 10:
            break
    quotes = cf.domain_check(account, candidates)
    selected = next((q for q in quotes if q.get("name") in candidates and check_price(q,reg)), None)
    if not selected:
        return {"action":"NO_REGISTRABLE_DOMAIN_WITHIN_BUDGET","candidates_checked":len(candidates)}
    root = selected["name"]
    price = str(selected["pricing"]["registration_cost"])
    # Commit durable intent BEFORE any billable request. Crash => unresolved, never auto-rebuy.
    db.execute("INSERT INTO purchase_orders(domain,account_id,state,price_usd,started_at,updated_at) VALUES(?,?,?,?,?,?)",
               (root, account, "intent", price, now(), now()))
    audit(db, "PURCHASE_INTENT", {"domain":root,"price_usd":price,"limit_usd":str(reg["max_registration_usd"])})
    try:
        response = cf.register(account, root)
    except Exception as exc:
        db.execute("UPDATE purchase_orders SET state='uncertain',updated_at=?,last_error=? WHERE domain=?",
                   (now(),type(exc).__name__,root))
        audit(db,"PURCHASE_UNCERTAIN",{"domain":root,"reason":type(exc).__name__})
        return {"action":"STOP_PURCHASE_UNCERTAIN","domain":root,
                "note":"No retry. Reconcile Cloudflare registration status before any new purchase."}
    state = str(response.get("state") or "uncertain").lower()
    if state not in {"succeeded", "in_progress", "action_required", "failed", "blocked"}:
        state = "uncertain"
    db.execute("UPDATE purchase_orders SET state=?,updated_at=? WHERE domain=?",(state,now(),root))
    audit(db,"REGISTRATION_RESPONSE",{"domain":root,"state":state,"price_usd":price})
    return {"action":"PURCHASE_"+state.upper(),"domain":root,"price_usd":price,
            "note":"The purchased root needs an active Cloudflare zone and canonical allocator handoff."}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.json")))
    parser.add_argument("--state", default=str(Path(__file__).with_name("state") / "purchases.sqlite3"))
    parser.add_argument("--once", action="store_true", help="Run one guarded decision")
    parser.add_argument("--dry-run", action="store_true", help="Show inventory; no purchase")
    args = parser.parse_args()
    cfg = load_config(args.config)
    with locked_ledger(args.state) as db:
        out = run(cfg, Cloudflare(load_token()), db, allow_buy=not args.dry_run)
    print(json.dumps({"time":now(),"capacity_per_root":CAPACITY, **out}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(json.dumps({"status":"BLOCKED", "reason":str(exc)[:220], "time":now()}, ensure_ascii=False))
        sys.exit(2)
