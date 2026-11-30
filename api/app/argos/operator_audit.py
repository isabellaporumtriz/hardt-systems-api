"""Record Argos actions in the transaction that records the operation."""

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.users.models import User


def record_operator_action(db: Session, actor: User, action: str, object_id):
    db.execute(text("""
        INSERT INTO argos_operator_actions (actor_id, action, object_id)
        VALUES (:actor, :action, :object_id)
    """), {"actor": actor.id, "action": action, "object_id": object_id})
