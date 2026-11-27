"""Consulta somente leitura da selecao de dominio Argos V2.

Este modulo nao cria jobs, autorizacoes ou compras.
"""

from uuid import UUID

from sqlalchemy import text


class DomainSelectionV2Error(RuntimeError):
    pass


def resolve_persisted_domain_selection_v2(session, operation):
    try:
        operation_id = UUID(str(operation.id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise DomainSelectionV2Error(
            "V2_OPERATION_ID_INVALID"
        ) from exc

    statement = text("""
        SELECT mode, disabled_at
        FROM argos_v2_domain_operation_selection
        WHERE operation_id = :operation_id
    """)

    rows = session.execute(
        statement,
        {"operation_id": operation_id},
    ).mappings().all()

    if not rows:
        return "UNSELECTED"

    if len(rows) != 1:
        raise DomainSelectionV2Error(
            "V2_SELECTION_NOT_UNIQUE"
        )

    row = rows[0]
    mode = row["mode"]
    disabled_at = row["disabled_at"]

    if mode == "V2" and disabled_at is None:
        return "V2"

    if mode == "DISABLED" and disabled_at is not None:
        return "DISABLED"

    raise DomainSelectionV2Error(
        "V2_SELECTION_INVALID_STATE"
    )
