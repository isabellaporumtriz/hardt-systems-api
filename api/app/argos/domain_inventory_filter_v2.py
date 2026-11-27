from dataclasses import replace
from app.argos.domain_inventory_cloudflare_v2 import collect_inventory as original
from app.argos.domain_pool_v2 import normalize_hostname

def filter_technical(root, hosts):
    root = normalize_hostname(root)
    suffix = '.' + root
    business, skipped = set(), []
    for value in hosts:
        host = str(value).strip().lower().rstrip('.')
        relative = host[:-len(suffix)] if host.endswith(suffix) else ''
        if relative == '_domainkey' or relative.endswith('._domainkey'):
            skipped.append(host)
            continue
        business.add(normalize_hostname(host))
    return frozenset(business), skipped

def collect_inventory(root):
    snapshot = original(root)
    business, ignored = filter_technical(root, snapshot.occupied)
    if ignored:
        print('DKIM_TECNICO_IGNORADO:', ', '.join(ignored), flush=True)
    return replace(snapshot, occupied=business)
