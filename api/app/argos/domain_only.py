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


def _format_company_cnpj(value):
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    if len(digits) != 14:
        return escape(str(value or ""))
    return (
        f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/"
        f"{digits[8:12]}-{digits[12:]}"
    )


def _default_company_html(company):
    """Renderer institucional padrão do Argos Domain Only.

    Usa somente dados empresariais realmente disponíveis.
    Campos ausentes são omitidos; nenhum dado é inventado.
    """

    def field(name):
        value = company.get(name)
        if value is None:
            return ""
        return escape(str(value).strip())

    razao = field("razao_social")
    fantasia = field("nome_fantasia")
    display_name = fantasia or razao

    cnpj = _format_company_cnpj(company.get("cnpj"))
    atividade = field("atividade_principal")
    cnae = field("cnae_principal")
    abertura = field("data_abertura")
    situacao = field("situacao_cadastral")
    natureza = field("natureza_juridica")

    logradouro = field("logradouro")
    numero = field("numero")
    complemento = field("complemento")
    bairro = field("bairro")
    cidade = field("cidade")
    estado = field("estado")
    cep = field("cep")

    words = re.findall(r"[A-Za-zÀ-ÿ0-9]+", display_name)
    initials = "".join(word[0] for word in words[:2]).upper() or "BR"

    location = ""
    if cidade and estado:
        location = f"{cidade} - {estado}"
    elif cidade:
        location = cidade
    elif estado:
        location = estado

    address_parts = []

    street = logradouro
    if street and numero:
        street += f", {numero}"
    if street and complemento:
        street += f" - {complemento}"
    if street:
        address_parts.append(street)

    if bairro:
        address_parts.append(bairro)

    if location:
        address_parts.append(location)

    address = " — ".join(address_parts)

    activity_label = atividade or "atividades empresariais"

    location_card = ""
    if address or cep:
        location_card = f"""
        <div class="location">
          <div class="label">Localização</div>
          {f'<div class="location-main">{address}</div>' if address else ''}
          {f'<div class="muted small">CEP {cep}</div>' if cep else ''}
        </div>
        """

    city_differential = (
        f'<li><span></span>Atuação empresarial em {location}</li>'
        if location else
        '<li><span></span>Atuação empresarial e atendimento profissional</li>'
    )

    about_opening = (
        f'Com registro desde <strong>{abertura}</strong>, '
        if abertura else
        ''
    )

    about_location = (
        f', com atuação em <strong>{location}</strong>'
        if location else
        ''
    )

    service_code = (
        f'<div class="service-code">CNAE {cnae}</div>'
        if cnae else
        ''
    )

    registration = [
        ("Razão Social", razao),
        ("CNPJ", cnpj),
        ("Atividade Principal", atividade),
        ("CNAE Principal", cnae),
        ("Situação Cadastral", situacao),
        ("Natureza Jurídica", natureza),
        ("Data de Abertura", abertura),
        ("Município/UF", location),
        ("Endereço", address),
        ("CEP", cep),
    ]

    registration_html = "".join(
        f"""
        <div class="info">
          <div class="label">{label}</div>
          <div class="value">{value}</div>
        </div>
        """
        for label, value in registration
        if value
    )

    styles = """
    :root {
      color-scheme: dark;
      --bg: #0a0a0a;
      --card: #111111;
      --card-2: #151515;
      --border: #242424;
      --text: #fafafa;
      --muted: #a3a3a3;
      --accent: #facc15;
      --accent-hover: #eab308;
    }

    * { box-sizing: border-box; }

    html { scroll-behavior: smooth; }

    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family:
        Inter, ui-sans-serif, system-ui, -apple-system,
        BlinkMacSystemFont, "Segoe UI", sans-serif;
      -webkit-font-smoothing: antialiased;
    }

    a { color: inherit; text-decoration: none; }

    .container {
      width: min(1120px, calc(100% - 40px));
      margin: 0 auto;
    }

    header {
      position: sticky;
      top: 0;
      z-index: 20;
      background: rgba(10,10,10,.92);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid #171717;
    }

    .nav {
      min-height: 76px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 24px;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 14px;
      min-width: 0;
    }

    .logo {
      width: 46px;
      height: 46px;
      flex: 0 0 46px;
      display: grid;
      place-items: center;
      border-radius: 13px;
      background: var(--accent);
      color: #090909;
      font-weight: 900;
    }

    .brand-name {
      font-weight: 800;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .brand-meta {
      margin-top: 3px;
      font-size: 12px;
      color: var(--muted);
    }

    nav {
      display: flex;
      gap: 24px;
      color: #d4d4d4;
      font-size: 14px;
    }

    nav a:hover { color: #fff; }

    .hero {
      padding: 76px 0 58px;
      display: grid;
      grid-template-columns: minmax(0,1.2fr) minmax(320px,.8fr);
      gap: 44px;
      align-items: start;
    }

    h1 {
      margin: 0;
      max-width: 760px;
      font-size: clamp(42px, 6vw, 68px);
      line-height: 1.03;
      letter-spacing: -2.5px;
    }

    .accent { color: var(--accent); }

    .lead {
      margin: 26px 0 0;
      max-width: 720px;
      color: #c7c7c7;
      font-size: 18px;
      line-height: 1.7;
    }

    .actions {
      margin-top: 32px;
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
    }

    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 48px;
      padding: 0 22px;
      border-radius: 10px;
      font-weight: 800;
    }

    .btn-primary {
      background: var(--accent);
      color: #090909;
    }

    .btn-primary:hover { background: var(--accent-hover); }

    .btn-secondary {
      background: #181818;
      border: 1px solid #2b2b2b;
      color: #eee;
    }

    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 18px;
    }

    .difference-card { padding: 28px; }

    .difference-card h2 {
      margin: 0;
      font-size: 19px;
    }

    .difference-card ul {
      list-style: none;
      padding: 0;
      margin: 22px 0 0;
      display: grid;
      gap: 16px;
      color: #dfdfdf;
    }

    .difference-card li {
      display: flex;
      gap: 12px;
      line-height: 1.5;
    }

    .difference-card li span:first-child {
      width: 7px;
      height: 7px;
      margin-top: 8px;
      flex: 0 0 7px;
      border-radius: 999px;
      background: var(--accent);
    }

    .location {
      margin-top: 26px;
      padding-top: 22px;
      border-top: 1px solid #282828;
    }

    .location-main {
      margin-top: 6px;
      line-height: 1.5;
    }

    section.content {
      padding: 68px 0;
    }

    .section-card { padding: clamp(28px, 5vw, 48px); }

    h2.section-title {
      margin: 0;
      font-size: clamp(30px, 4vw, 42px);
      letter-spacing: -1.2px;
    }

    .section-copy {
      margin: 20px 0 0;
      max-width: 850px;
      color: #c9c9c9;
      line-height: 1.8;
      font-size: 16px;
    }

    .section-copy strong { color: #fff; }

    .service-grid {
      margin-top: 30px;
      display: grid;
      grid-template-columns: repeat(3, minmax(0,1fr));
      gap: 18px;
    }

    .service {
      padding: 26px;
      min-height: 210px;
    }

    .service-code {
      color: #737373;
      font-size: 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }

    .service h3 {
      margin: 10px 0 0;
      font-size: 20px;
      line-height: 1.3;
    }

    .service p {
      margin: 12px 0 0;
      color: #a9a9a9;
      line-height: 1.65;
    }

    .tag {
      display: inline-block;
      margin-top: 22px;
      padding: 6px 10px;
      border-radius: 7px;
      border: 1px solid #2a2a2a;
      background: #191919;
      color: #cfcfcf;
      font-size: 12px;
    }

    .info-grid {
      margin-top: 32px;
      display: grid;
      grid-template-columns: repeat(2, minmax(0,1fr));
      gap: 26px 42px;
    }

    .label {
      color: var(--muted);
      font-size: 13px;
    }

    .value {
      margin-top: 6px;
      color: #f4f4f4;
      font-weight: 650;
      line-height: 1.45;
    }

    .muted { color: var(--muted); }
    .small { margin-top: 5px; font-size: 13px; }

    footer {
      margin-top: 44px;
      border-top: 1px solid #171717;
    }

    .footer {
      min-height: 90px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 20px;
      color: #737373;
      font-size: 13px;
    }

    @media (max-width: 820px) {
      nav { display: none; }

      .hero {
        grid-template-columns: 1fr;
        padding-top: 52px;
      }

      h1 {
        font-size: clamp(38px, 12vw, 56px);
        letter-spacing: -1.8px;
      }

      .service-grid,
      .info-grid {
        grid-template-columns: 1fr;
      }

      .footer {
        padding: 26px 0;
        align-items: flex-start;
        flex-direction: column;
      }
    }
    """

    return (
        '<!doctype html><html lang="pt-BR"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{display_name} — {activity_label}</title>'
        f'<meta name="description" content="{display_name}. {activity_label}.">'
        f'<style>{styles}</style>'
        '</head><body>'

        '<header><div class="container nav">'
        '<div class="brand">'
        f'<div class="logo">{initials}</div>'
        '<div>'
        f'<div class="brand-name">{display_name}</div>'
        f'<div class="brand-meta">CNPJ {cnpj}'
        f'{" — " + location if location else ""}</div>'
        '</div></div>'
        '<nav>'
        '<a href="#sobre">Sobre</a>'
        '<a href="#servicos">Serviços</a>'
        '<a href="#registro">Registro</a>'
        '</nav>'
        '</div></header>'

        '<main>'

        '<section class="container hero">'
        '<div>'
        '<h1>Atuação profissional em '
        f'<span class="accent">{activity_label.lower()}</span></h1>'
        '<p class="lead">'
        f'{display_name} atua no segmento de {activity_label}'
        f'{" em " + location if location else ""}, '
        'com apresentação institucional clara e informações empresariais verificáveis.'
        '</p>'
        '<div class="actions">'
        '<a class="btn btn-primary" href="#servicos">Conheça nossa atuação</a>'
        '<a class="btn btn-secondary" href="#registro">Informações da empresa</a>'
        '</div>'
        '</div>'

        '<div class="card difference-card">'
        '<h2>Nossos Diferenciais</h2>'
        '<ul>'
        '<li><span></span>Atendimento profissional e organizado</li>'
        '<li><span></span>Compromisso com qualidade e clareza</li>'
        '<li><span></span>Atuação focada no segmento empresarial</li>'
        f'{city_differential}'
        '</ul>'
        f'{location_card}'
        '</div>'
        '</section>'

        '<section id="sobre" class="content">'
        '<div class="container">'
        '<div class="card section-card">'
        '<h2 class="section-title">Sobre a empresa</h2>'
        '<p class="section-copy">'
        f'{about_opening}a empresa <strong>{razao}</strong> '
        f'atua no segmento de <strong>{activity_label}</strong>'
        f'{about_location}. '
        'Esta página reúne informações institucionais e cadastrais da empresa.'
        '</p>'
        '</div></div>'
        '</section>'

        '<section id="servicos" class="content">'
        '<div class="container">'
        '<h2 class="section-title">Serviços</h2>'
        '<p class="section-copy">'
        'Confira a principal área de atuação registrada para a empresa.'
        '</p>'
        '<div class="service-grid">'
        '<article class="card service">'
        f'{service_code}'
        f'<h3>{activity_label}</h3>'
        f'<p>{activity_label}</p>'
        '<span class="tag">Atividade principal</span>'
        '</article>'
        '</div></div>'
        '</section>'

        '<section id="registro" class="content">'
        '<div class="container">'
        '<div class="card section-card">'
        '<h2 class="section-title">Informações de Registro</h2>'
        f'<div class="info-grid">{registration_html}</div>'
        '</div></div>'
        '</section>'

        '</main>'

        '<footer>'
        '<div class="container footer">'
        f'<div>© {display_name} — CNPJ {cnpj}</div>'
        f'<div>{location or "Informações institucionais"}</div>'
        '</div>'
        '</footer>'

        '</body></html>'
    )


def build_html(company, uploaded, raw_meta, publication_id):
    value = _extract_token(raw_meta) if raw_meta else None
    if uploaded is None:
        uploaded = _default_company_html(company)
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
