"""Local, audited permission changes for Domain Only reservations."""
from sqlalchemy import text


def root_states(db):
    rows = db.execute(text("""
        SELECT DISTINCT ON (root_domain) root_domain, action, evidence_reference, zone_id
        FROM argos_domain_root_events
        ORDER BY root_domain, id DESC
    """)).mappings()
    return {row["root_domain"]: row for row in rows}


def reservation_roots(baseline, states):
    roots = {root: None for root in baseline}
    for root, row in states.items():
        if row["action"] == "enable":
            roots[root] = row["zone_id"]
        else:
            roots.pop(root, None)
    return roots


def record_root_event(db, root, action, evidence, zone_id, actor_id):
    db.execute(text("""
        INSERT INTO argos_domain_root_events
            (root_domain, action, evidence_reference, zone_id, actor_id)
        VALUES (:root, :action, :evidence, :zone, :actor)
    """), {"root": root, "action": action, "evidence": evidence, "zone": zone_id, "actor": actor_id})
