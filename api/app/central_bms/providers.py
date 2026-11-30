"""Authenticated requests to fixed, official provider origins."""
import re
from urllib.parse import urlsplit

import httpx

from .store import normalize_phone, secret


class ProviderError(Exception):
    def __init__(self, status=None, code=None, reason=None):
        self.status, self.code = status, str(code or "")
        self.reason = reason
        super().__init__(f"Provedor HTTP {status or 'indisponível'} {self.code}".strip())

    @property
    def uncertain(self):
        return self.status is None or self.status >= 500 or self.status in (408, 425)


def infobip_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not re.fullmatch(r"[a-z0-9-]+\.api\.infobip\.com", parsed.hostname or "")
            or parsed.port not in (None, 443) or parsed.username or parsed.password
            or parsed.path not in ("/", "") or parsed.query or parsed.fragment):
        raise ValueError("Informe a Base URL HTTPS da conta Infobip.")
    return f"https://{parsed.hostname}"


def request(provider, cfg, method, path, params=None, data=None):
    if provider == "meta":
        version = cfg.get("meta_version", "v25.0")
        if not re.fullmatch(r"v[0-9]+\.[0-9]+", version):
            raise ProviderError(400, "version")
        base = f"https://graph.facebook.com/{version}"
        credential = secret(cfg, "meta_token")
        scheme = "Bearer"
    else:
        try:
            base = infobip_origin(cfg.get("infobip_url", ""))
        except ValueError:
            raise ProviderError(400, "configuration") from None
        credential = secret(cfg, "infobip_key")
        scheme = "App"
    if not credential:
        raise ProviderError(400, "configuration")
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Caminho inválido.")
    try:
        with httpx.Client(timeout=15.0, follow_redirects=False, trust_env=False) as client:
            response = client.request(method, base + path, params=params, json=data,
                                      headers={"Authorization": f"{scheme} {credential}"})
    except httpx.HTTPError:
        raise ProviderError() from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not response.is_success or "error" in body:
        error = body.get("error", {}) if provider == "meta" else body.get("requestError", {}).get("serviceException", {})
        raise ProviderError(response.status_code, error.get("code") or error.get("messageId"))
    return body


def pages(cfg, path, fields, extra=None):
    params = {"fields": fields, "limit": 100, **(extra or {})}
    result = []
    for _ in range(100):
        response = request("meta", cfg, "GET", path, params)
        result.extend(response.get("data", []))
        paging = response.get("paging", {})
        if not paging.get("next"):
            return result
        cursor = paging.get("cursors", {}).get("after")
        if not cursor or params.get("after") == cursor:
            break
        params["after"] = cursor
    raise ProviderError(502, "pagination")


def meta_accounts(cfg, business):
    found, failures = {}, []
    edges = ["me/assigned_whatsapp_business_accounts"]
    if business:
        edges.extend(f"{business}/{edge}_whatsapp_business_accounts" for edge in ("owned", "client"))
    for edge in edges:
        try:
            for row in pages(cfg, "/" + edge, "id,name"):
                if str(row.get("id", "")).isdigit():
                    found[str(row["id"])] = row
        except ProviderError as exc:
            failures.append({"edge": edge.split("/")[-1], "status": exc.status, "code": exc.code})
    return list(found.values()), failures


def senders(provider, cfg, external_id, phones=()):
    if provider == "meta":
        fields = "id,display_phone_number,verified_name,quality_rating,messaging_limit_tier,status"
        try:
            result = pages(cfg, f"/{external_id}/phone_numbers", fields)
        except ProviderError as exc:
            if exc.status != 400 or exc.code != "100":
                raise
            result = pages(cfg, f"/{external_id}/phone_numbers", fields.replace(",messaging_limit_tier", ""))
        waba_tier = None
        if any(not row.get("messaging_limit_tier") for row in result):
            try:
                waba_tier = request("meta", cfg, "GET", f"/{external_id}",
                                    {"fields": "whatsapp_business_manager_messaging_limit"}).get(
                                        "whatsapp_business_manager_messaging_limit"
                                    )
            except ProviderError:
                pass
        return [
            dict(id=str(row["id"]), phone=row["display_phone_number"],
                 verified_name=row.get("verified_name"), quality=row.get("quality_rating"),
                 tier=row.get("messaging_limit_tier") or waba_tier, status=row.get("status"))
            for row in result if str(row.get("id", "")).isdigit() and normalize_phone(row.get("display_phone_number"))
        ]
    if not phones:
        return []
    response = request("infobip", cfg, "GET", "/whatsapp/1/senders/quality", {"senders": ",".join(phones)})
    return [
        dict(id=str(row["sender"]), phone="+" + str(row["sender"]), verified_name=row.get("verifiedName"),
             quality=row.get("qualityRating"), tier=row.get("currentLimit") or row.get("messagingLimit"),
             status=row.get("status"))
        for row in response.get("results", []) if str(row.get("sender")) in phones
    ]


def lookup_template(provider, cfg, target, template):
    if provider == "meta":
        entries = pages(cfg, f"/{target}/message_templates", "id,name,language,status,rejected_reason",
                        {"name": template["name"]})
    else:
        entries = request("infobip", cfg, "GET", f"/whatsapp/2/senders/{target}/templates").get("templates", [])
    return next((row for row in entries if row.get("name") == template["name"]
                 and row.get("language") == template["language"]), None)


def create_template(provider, cfg, target, template):
    payload = {key: template[key] for key in ("name", "language", "category")}
    if provider == "meta":
        return request(provider, cfg, "POST", f"/{target}/message_templates",
                       data={**payload, "components": template["components"]})
    structure = {"type": "TEXT"}
    for item in template["components"]:
        key = item["type"].lower()
        if key == "buttons":
            structure[key] = item["buttons"]
        else:
            structure[key] = {"text": item["text"]}
            if key == "header":
                structure[key]["format"] = "TEXT"
            if "example" in item:
                structure[key]["examples"] = item["example"]["body_text"][0]
    return request(provider, cfg, "POST", f"/whatsapp/2/senders/{target}/templates",
                   data={**payload, "allowCategoryChange": False, "structure": structure})


def send_message(item, cfg, variables):
    template = item["name"]
    language = item["language"]
    if item["provider"] == "meta":
        payload = {"messaging_product": "whatsapp", "to": item["phone"], "type": "template",
                   "biz_opaque_callback_data": str(item["id"]),
                   "template": {"name": template, "language": {"code": language}}}
        if variables:
            payload["template"]["components"] = [{"type": "body",
                "parameters": [{"type": "text", "text": value} for value in variables]}]
        response = request("meta", cfg, "POST", f"/{item['external_id']}/messages", data=payload)
        messages = response.get("messages") or [{}]
        identifier = messages[0].get("id")
    else:
        payload = {"from": item["external_id"], "to": item["phone"], "messageId": str(item["id"]),
                   "content": {"templateName": template, "language": language,
                               "templateData": {"body": {"placeholders": variables}}}}
        if cfg.get("infobip_webhook_secret"):
            payload["notifyUrl"] = "https://hardt-systems-api.onrender.com/webhooks/whatsapp/infobip"
        response = request("infobip", cfg, "POST", "/whatsapp/1/message/template", data={"messages": [payload]})
        message = (response.get("messages") or [{}])[0]
        if (message.get("status") or {}).get("groupName") in {"REJECTED", "UNDELIVERABLE"}:
            raise ProviderError(400, (message.get("status") or {}).get("id"))
        identifier = message.get("messageId")
    if not identifier:
        raise ProviderError()
    return identifier
