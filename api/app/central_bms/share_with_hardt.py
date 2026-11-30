"""Staged SHARE_WITH_HARDT checkpoint outside the Argos executors.

The adapter is intentionally not registered in the Argos run chain. It can
confirm an owner-granted partnership in the official API. It never creates
a partnership itself.
"""
from .argos_integration import PARTNER_BUSINESS_ID, candidates, provider_reason, shared_ids
from .providers import ProviderError
from .store import config, event, rows, run

STEP = "SHARE_WITH_HARDT"


def prepare(db, actor_id, waba_id, authority_reference):
    cfg = config(db)
    if cfg.get("argos_share_with_hardt_enabled") != "true":
        return {"stage": STEP, "state": "DISABLED", "pause": False}
    item = candidates(db).get(waba_id)
    reference = authority_reference.strip()
    if not item or item["identity_conflict"] or len(reference) < 8:
        return {"stage": STEP, "state": "BLOCKED", "pause": True,
                "reason": "Vínculo exato e autorização específica de compartilhamento são obrigatórios."}
    args = {"waba": waba_id, "business": item["business_id"], "partner": PARTNER_BUSINESS_ID}
    run(db, "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))", key=f"central-argos-share:{waba_id}")
    old = rows(db, """
        SELECT state, reason, authority_reference FROM central_bms.argos_share_checkpoints
        WHERE waba_id=:waba AND business_id=:business AND partner_id=:partner
    """, **args)
    if old and old[0]["authority_reference"] != reference:
        return {"stage": STEP, "state": "BLOCKED", "pause": True,
                "reason": "A referência diverge do checkpoint existente."}
    try:
        shared = waba_id in shared_ids(cfg)
        state = "SHARED" if shared else "AWAITING_OWNER_GRANT"
        reason = None if shared else "O titular deve compartilhar a WABA no fluxo oficial da Meta."
    except ProviderError as exc:
        state, reason = "BLOCKED", provider_reason("A Meta bloqueou a conferência", exc)
    if not old or (old[0]["state"], old[0]["reason"]) != (state, reason):
        run(db, """
            INSERT INTO central_bms.argos_share_checkpoints
                (waba_id,business_id,partner_id,authority_reference,state,reason,actor_id)
            VALUES (:waba,:business,:partner,:reference,:state,:reason,:actor)
            ON CONFLICT (waba_id,business_id,partner_id)
            DO UPDATE SET state=excluded.state,reason=excluded.reason,updated_at=now()
        """, **args, reference=reference, state=state, reason=reason, actor=actor_id)
        event(db, actor_id, STEP + "_" + state, waba_id)
    return {"stage": STEP, "state": state, "reason": reason, "pause": state != "SHARED"}
