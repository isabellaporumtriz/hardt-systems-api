"""Domain-only publication helpers. No job dispatch or DNS writes."""
from hashlib import sha256
from html import escape
from html.parser import HTMLParser
from http.client import HTTPSConnection, HTTPException
from ipaddress import ip_address
import json
import re
import socket
import ssl
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from botocore.exceptions import ClientError

from app.argos.domain_pool_v2 import CAPACITY_PER_ROOT
from app.argos.meta_manual import _extract_token
from app.argos.sites_storage import site_object_key

MAX_HTML = 1_000_000
TECHNICAL = frozenset({
    "www", "mail", "webmail", "autodiscover", "autoconfig", "ftp", "sftp",
    "smtp", "pop", "pop3", "imap", "ns", "ns1", "ns2", "mx", "mx1", "mx2",
    "api", "cdn", "status", "admin", "cpanel",
})
META_NAME = "facebook-domain-verification"
MARKER_NAME = "argos-publication"
HEAD_END = re.compile(r"</head\s*>", re.IGNORECASE)
BODY_END = re.compile(rb"</body\s*>", re.IGNORECASE)
BEACON_SCRIPT = re.compile(rb"<script\s+[^<>]+></script>", re.IGNORECASE)
BEACON_SRC = re.compile(r"https://static\.cloudflareinsights\.com/beacon\.min\.js/v[a-f0-9]+")
BEACON_INTEGRITY = re.compile(r"sha512-[A-Za-z0-9+/]{86}==")


class DomainOnlyConflict(ValueError):
    pass


def company_hostname(hostname, root):
    suffix = "." + root
    if not hostname.endswith(suffix):
        return False
    label = hostname[:-len(suffix)]
    return bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)) and label not in TECHNICAL


def check_capacity(hostname, occupied, collisions):
    if hostname in occupied or hostname in collisions:
        raise DomainOnlyConflict("Subdomínio já ocupado.")
    if len(occupied) >= CAPACITY_PER_ROOT:
        raise DomainOnlyConflict("O domínio-raiz atingiu a capacidade empresarial.")


class MetaFields(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = {}
        self.in_head = False
        self.inert = []

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            self.in_head = True
        if tag in {"template", "noscript", "title", "style", "script"}:
            self.inert.append(tag)
        if tag == "meta" and self.in_head and not self.inert:
            fields = dict(attrs)
            name = (fields.get("name") or "").lower()
            self.tags.setdefault(name, []).append(fields.get("content"))

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False
        if self.inert and self.inert[-1] == tag:
            self.inert.pop()


def page_tags(html):
    parser = MetaFields()
    parser.feed(html)
    return parser.tags


def build_html(company, uploaded, raw_meta, publication_id):
    value = _extract_token(raw_meta) if raw_meta else None
    if uploaded is None:
        name = escape(company["razao_social"])
        cnpj = escape(company["cnpj"])
        activity = escape(company.get("atividade_principal") or "")
        uploaded = (
            '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{name}</title></head><body><main><h1>{name}</h1>"
            f"<p>CNPJ {cnpj}</p>" + (f"<p>{activity}</p>" if activity else "")
            + "</main></body></html>"
        )
    match = HEAD_END.search(uploaded)
    if not match:
        raise ValueError("O HTML precisa conter uma seção head.")
    tags = page_tags(uploaded)
    if MARKER_NAME in tags:
        raise ValueError("O HTML contém um identificador de publicação reservado.")
    if META_NAME in tags:
        raise ValueError("Remova a metatag do HTML e informe seu conteúdo no campo de verificação.")
    markup = f'<meta name="{MARKER_NAME}" content="{publication_id}">'
    if value:
        markup += f'<meta name="{META_NAME}" content="{escape(value, quote=True)}">'
    html = uploaded[:match.start()] + markup + uploaded[match.start():]
    if len(html.encode()) > MAX_HTML or page_tags(html).get(MARKER_NAME) != [str(publication_id)]:
        raise ValueError("HTML inválido ou acima de 1 MB.")
    return html, value


def object_metadata(publication):
    digest = sha256(publication["html"].encode()).hexdigest()
    return {"argos-publication": str(publication["id"]), "sha256": digest}


def staged_object_exists(client, bucket, publication):
    key = site_object_key(hostname=publication["hostname"], relative_path="index.html")
    try:
        existing = client.head_object(Bucket=bucket, Key=key).get("Metadata", {})
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return False
        raise
    if any(existing.get(field) != value for field, value in object_metadata(publication).items()):
        raise DomainOnlyConflict("Já existe uma landing page neste destino.")
    return True


def upload_once(client, bucket, publication):
    key = site_object_key(hostname=publication["hostname"], relative_path="index.html")
    try:
        client.put_object(
            Bucket=bucket, Key=key, Body=publication["html"].encode(),
            ContentType="text/html; charset=utf-8", CacheControl="no-cache",
            Metadata=object_metadata(publication), IfNoneMatch="*",
        )
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise
        if not staged_object_exists(client, bucket, publication):
            raise DomainOnlyConflict("Não foi possível confirmar o objeto já existente.") from exc


class PublicDNSUnavailable(OSError):
    pass


def _public_dns_addresses(hostname):
    """Fallback for a local resolver missing a public hostname."""
    addresses = []
    for record_type in ("A", "AAAA"):
        query = urlencode({"name": hostname, "type": record_type})
        request = Request("https://cloudflare-dns.com/dns-query?" + query,
                          headers={"Accept": "application/dns-json"})
        try:
            with urlopen(request, timeout=4) as response:
                data = json.loads(response.read(65536))
            if data.get("Status") == 0:
                expected_type = 1 if record_type == "A" else 28
                addresses.extend(answer["data"] for answer in data.get("Answer", [])
                                 if answer["type"] == expected_type and
                                 answer["name"].lower().rstrip(".") == hostname)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return addresses


class PublicHTTPSConnection(HTTPSConnection):
    def connect(self):
        try:
            addresses = [item[4][0] for item in socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)]
        except socket.gaierror:
            addresses = []
        if not addresses:
            addresses = _public_dns_addresses(self.host)
        try:
            public = bool(addresses) and all(ip_address(address).is_global for address in addresses)
        except ValueError:
            public = False
        if not public:
            raise PublicDNSUnavailable("Nenhum endereço público seguro retornado pelo DNS.")

        # Pin each numeric IP while preserving certificate validation for the hostname.
        last_error = None
        tls_error = None
        for address in list(dict.fromkeys(addresses))[:4]:
            try:
                with socket.create_connection((address, self.port), self.timeout) as conn:
                    self.sock = self._context.wrap_socket(conn.dup(), server_hostname=self.host)
                    return
            except ssl.SSLError as exc:
                tls_error = exc
            except OSError as exc:
                last_error = exc
        raise tls_error or last_error


class BeaconAttributes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        if tag == "script" and len(dict(attrs)) == len(attrs):
            self.fields = dict(attrs)


def _matches_stored_html(body, expected):
    if body == expected:
        return True
    endings = list(BODY_END.finditer(expected))
    if not endings or len(body) <= len(expected):
        return False
    split = endings[-1].start()
    prefix, suffix = expected[:split], expected[split:]
    if not body.startswith(prefix) or not body.endswith(suffix):
        return False

    # Cloudflare may add Web Analytics immediately before the final body tag.
    # Accept only that single insertion; everything around it must match exactly.
    extra = body[split:len(body) - len(suffix)].strip()
    if not BEACON_SCRIPT.fullmatch(extra):
        return False
    parser = BeaconAttributes()
    try:
        parser.feed(extra.decode("utf-8"))
    except ValueError:
        return False
    fields = parser.fields
    required = {"src", "integrity", "data-cf-beacon", "crossorigin"}
    if not required <= fields.keys() or fields.keys() - required - {"defer", "type"}:
        return False
    return bool(
        BEACON_SRC.fullmatch(fields["src"] or "") and
        BEACON_INTEGRITY.fullmatch(fields["integrity"] or "") and
        fields["data-cf-beacon"] and fields["crossorigin"] == "anonymous" and
        fields.get("defer") in (None, "", "defer") and
        fields.get("type") in (None, "module", "text/javascript", "application/javascript")
    )


def probe_publication(publication):
    hostname = publication["hostname"]
    if not company_hostname(hostname, publication["root_domain"]):
        return "https_pending", None
    connection = PublicHTTPSConnection(hostname, timeout=5)
    try:
        connection.request("GET", "/", headers={"Cache-Control": "no-cache"})
        response = connection.getresponse()
        if response.status != 200:
            return "http_error", None
        if response.headers.get_content_type() != "text/html":
            return "content_mismatch", None
        body = response.read(MAX_HTML + 1)
        if len(body) > MAX_HTML:
            return "https_pending", None
    except PublicDNSUnavailable:
        return "dns_pending", None
    except ssl.SSLError:
        return "tls_pending", None
    except (OSError, HTTPException):
        return "https_pending", None
    finally:
        connection.close()
    tags = page_tags(body.decode("utf-8", errors="replace"))
    if tags.get(MARKER_NAME) != [str(publication["id"])]:
        return "content_mismatch", None
    expected = publication["meta_content"]
    meta_valid = tags.get(META_NAME) == [expected] if expected else None
    if meta_valid is False:
        return "meta_mismatch", False
    if not _matches_stored_html(body, publication["html"].encode()):
        return "content_mismatch", meta_valid
    return "verified", meta_valid
