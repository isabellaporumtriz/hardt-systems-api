from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import (
    DateTime,
    ForeignKey,
    String,
    Text,
    select,
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import (
    UUID as PGUUID,
)
from sqlalchemy.orm import (
    Mapped,
    Session,
    mapped_column,
)

from app.core.database import BaseModel
from app.argos.models import (
    ArgosMetaAssignment,
    ArgosMetaProfile,
    ArgosOperation,
)
BM_FINANCE_PREFIX = "ARGOS_BM:"


class ArgosBmAdmin(BaseModel):
    """
    Camada EXCLUSIVAMENTE administrativa da BM.

    Não participa da criação da BM.
    Não participa de domínio.
    Não participa de LP.
    Não participa de Login Meta.
    Não participa de CREATE_BUSINESS.

    Registra apenas descarte administrativo.
    Venda é derivada do Financeiro.
    """

    __tablename__ = "argos_bm_admin"

    operation_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "argos_operations.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        unique=True,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="available",
        server_default="available",
        index=True,
    )

    discard_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    discarded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )


class ArgosBmAdminError(RuntimeError):
    pass


def bm_finance_reference(
    operation_id: UUID,
) -> str:
    return (
        BM_FINANCE_PREFIX
        + str(operation_id)
    )


def _profile_email(
    profile: ArgosMetaProfile,
) -> str:
    label = str(
        profile.label or ""
    ).strip()

    first = (
        label.split("·", 1)[0]
        .strip()
    )

    if "@" in first:
        return first

    return ""


def _load_admin_map(
    db: Session,
    operation_ids: list[UUID],
) -> dict[UUID, ArgosBmAdmin]:
    if not operation_ids:
        return {}

    rows = list(
        db.scalars(
            select(ArgosBmAdmin).where(
                ArgosBmAdmin.operation_id.in_(
                    operation_ids
                )
            )
        ).all()
    )

    return {
        row.operation_id: row
        for row in rows
    }


def _load_sale_map(
    db: Session,
) -> dict[UUID, dict]:
    """
    Lê SOMENTE os lançamentos manuais vinculados
    administrativamente às BMs.

    Usa SQL direto para não inicializar os mappers
    do módulo Financeiro dentro da camada Argos.
    """

    rows = db.execute(
        sql_text(
            """
            SELECT
                id,
                external_reference,
                status,
                occurred_at,
                settled_at
            FROM manual_financial_entries
            WHERE external_reference
                LIKE :reference_pattern
              AND status <> 'cancelled'
            ORDER BY created_at ASC
            """
        ),
        {
            "reference_pattern":
                BM_FINANCE_PREFIX + "%"
        },
    ).mappings().all()

    result: dict[UUID, dict] = {}

    for row in rows:
        reference = str(
            row.get(
                "external_reference"
            )
            or ""
        )

        raw_id = reference[
            len(BM_FINANCE_PREFIX):
        ]

        try:
            operation_id = UUID(
                raw_id
            )
        except Exception:
            continue

        result[operation_id] = {
            "id": row.get("id"),
            "occurred_at":
                row.get("occurred_at"),
            "settled_at":
                row.get("settled_at"),
            "status":
                row.get("status"),
        }

    return result

def build_bm_state_map(
    db: Session,
    operation_ids: list[UUID],
) -> dict[UUID, dict]:
    admins = _load_admin_map(
        db,
        operation_ids,
    )

    sales = _load_sale_map(db)

    result = {}

    for operation_id in operation_ids:
        admin = admins.get(
            operation_id
        )

        sale = sales.get(
            operation_id
        )

        if (
            admin is not None
            and admin.status
            == "discarded"
        ):
            effective_status = (
                "DISCARDED"
            )
        elif sale is not None:
            effective_status = "SOLD"
        elif (
            admin is not None
            and admin.status
            == "verified"
        ):
            effective_status = "READY"
        else:
            effective_status = None

        result[operation_id] = {
            "status":
                effective_status,
            "discard_reason":
                (
                    admin.discard_reason
                    if admin is not None
                    else None
                ),
            "discarded_at":
                (
                    admin.discarded_at
                    if admin is not None
                    else None
                ),
            "finance_entry_id":
                (
                    sale["id"]
                    if sale is not None
                    else None
                ),
            "sold_at":
                (
                    (
                        sale.get("settled_at")
                        or sale.get("occurred_at")
                    )
                    if sale is not None
                    else None
                ),
        }

    return result


def list_bms(
    db: Session,
    *,
    status_filter: str | None = None,
) -> list[dict]:

    # ==========================================================
    # 1. BMs LEGADAS — mantém fonte antiga intacta
    # ==========================================================

    rows = db.execute(
        select(
            ArgosOperation,
            ArgosMetaAssignment,
            ArgosMetaProfile,
        )
        .join(
            ArgosMetaAssignment,
            ArgosMetaAssignment.operation_id
            == ArgosOperation.id,
        )
        .join(
            ArgosMetaProfile,
            ArgosMetaProfile.id
            == ArgosMetaAssignment.meta_profile_id,
        )
        .where(
            ArgosMetaAssignment.status
            == "assigned",
        )
        .order_by(
            ArgosOperation.created_at.desc()
        )
    ).all()

    legacy_operation_ids = {
        operation.id
        for operation, _, _
        in rows
    }

    # ==========================================================
    # 2. BMs MANUAIS — armazenadas na própria operação
    # ==========================================================

    manual_operations = []

    candidates = list(
        db.scalars(
            select(
                ArgosOperation
            )
            .where(
                ArgosOperation.status
                == "completed",
                ArgosOperation.business_id
                .is_not(None),
            )
            .order_by(
                ArgosOperation.created_at.desc()
            )
        ).all()
    )

    for operation in candidates:
        if operation.id in legacy_operation_ids:
            continue

        company_data = (
            operation.company_data
            or {}
        )

        manual_bm = (
            company_data.get(
                "manual_bm"
            )
            if isinstance(
                company_data,
                dict,
            )
            else None
        )

        if not isinstance(
            manual_bm,
            dict,
        ):
            continue

        if not str(
            manual_bm.get(
                "profile_login"
            )
            or ""
        ).strip():
            continue

        manual_operations.append(
            operation
        )

    operation_ids = (
        list(
            legacy_operation_ids
        )
        + [
            operation.id
            for operation
            in manual_operations
        ]
    )

    states = build_bm_state_map(
        db,
        operation_ids,
    )

    wanted = (
        str(status_filter or "")
        .strip()
        .upper()
    )

    result = []

    # ==========================================================
    # LEGADO
    # ==========================================================

    for (
        operation,
        assignment,
        profile,
    ) in rows:

        business_id = (
            assignment.business_id
            or operation.business_id
            or ""
        )

        state = states.get(
            operation.id,
            {},
        )

        effective_status = (
            state.get("status")
            or (
                "AVAILABLE"
                if business_id
                else "IN_PROGRESS"
            )
        )

        if (
            wanted
            and effective_status
            != wanted
        ):
            continue

        company_data = (
            operation.company_data
            or {}
        )

        manual_bm = (
            company_data.get(
                "manual_bm"
            )
            if isinstance(
                company_data,
                dict,
            )
            else {}
        ) or {}

        result.append(
            {
                "operation_id":
                    str(operation.id),

                "company_name":
                    operation.company_name,

                "legal_name":
                    (
                        company_data.get(
                            "razao_social"
                        )
                        or operation.company_name
                    ),

                "cnpj":
                    (
                        company_data.get(
                            "cnpj"
                        )
                        or ""
                    ),

                "business_id":
                    business_id,

                "profile_label":
                    (
                        "Perfil "
                        + str(
                            profile
                            .allocation_order
                        )
                    ),

                "profile_login":
                    _profile_email(
                        profile
                    ),

                "facebook_id":
                    (
                        profile.facebook_id
                        or ""
                    ),

                "profile_ref":
                    profile.profile_ref,

                "message_capacity":
                    (
                        manual_bm.get(
                            "message_capacity"
                        )
                    ),

                "domain":
                    (
                        operation.domain
                        or ""
                    ),

                "site_url":
                    (
                        operation.site_url
                        or ""
                    ),

                "effective_status":
                    effective_status,

                "available":
                    (
                        effective_status
                        in (
                            "AVAILABLE",
                            "READY",
                        )
                    ),

                "verified":
                    effective_status
                    == "READY",

                "ready":
                    effective_status
                    == "READY",

                "discarded":
                    effective_status
                    == "DISCARDED",

                "sold":
                    effective_status
                    == "SOLD",

                "discard_reason":
                    state.get(
                        "discard_reason"
                    ),

                "discarded_at":
                    state.get(
                        "discarded_at"
                    ),

                "sold_at":
                    state.get(
                        "sold_at"
                    ),

                "finance_entry_id":
                    (
                        str(
                            state[
                                "finance_entry_id"
                            ]
                        )
                        if state.get(
                            "finance_entry_id"
                        )
                        else None
                    ),
            }
        )

    # ==========================================================
    # MANUAL
    # ==========================================================

    for operation in manual_operations:
        company_data = (
            operation.company_data
            or {}
        )

        manual_bm = dict(
            company_data.get(
                "manual_bm"
            )
            or {}
        )

        business_id = str(
            operation.business_id
            or manual_bm.get(
                "business_id"
            )
            or ""
        ).strip()

        profile_login = str(
            manual_bm.get(
                "profile_login"
            )
            or ""
        ).strip()

        try:
            message_capacity = int(
                manual_bm.get(
                    "message_capacity"
                )
                or 0
            )
        except Exception:
            message_capacity = 0

        state = states.get(
            operation.id,
            {},
        )

        effective_status = (
            state.get("status")
            or (
                "AVAILABLE"
                if business_id
                else "IN_PROGRESS"
            )
        )

        if (
            wanted
            and effective_status
            != wanted
        ):
            continue

        result.append(
            {
                "operation_id":
                    str(operation.id),

                "company_name":
                    operation.company_name,

                "legal_name":
                    (
                        company_data.get(
                            "razao_social"
                        )
                        or operation.company_name
                    ),

                "cnpj":
                    (
                        company_data.get(
                            "cnpj"
                        )
                        or ""
                    ),

                "business_id":
                    business_id,

                "profile_label":
                    "Manual",

                "profile_login":
                    profile_login,

                "facebook_id":
                    "",

                "profile_ref":
                    "",

                "message_capacity":
                    (
                        message_capacity
                        if message_capacity > 0
                        else None
                    ),

                "domain":
                    (
                        operation.domain
                        or ""
                    ),

                "site_url":
                    (
                        operation.site_url
                        or ""
                    ),

                "effective_status":
                    effective_status,

                "available":
                    (
                        effective_status
                        in (
                            "AVAILABLE",
                            "READY",
                        )
                    ),

                "verified":
                    effective_status
                    == "READY",

                "ready":
                    effective_status
                    == "READY",

                "discarded":
                    effective_status
                    == "DISCARDED",

                "sold":
                    effective_status
                    == "SOLD",

                "discard_reason":
                    state.get(
                        "discard_reason"
                    ),

                "discarded_at":
                    state.get(
                        "discarded_at"
                    ),

                "sold_at":
                    state.get(
                        "sold_at"
                    ),

                "finance_entry_id":
                    (
                        str(
                            state[
                                "finance_entry_id"
                            ]
                        )
                        if state.get(
                            "finance_entry_id"
                        )
                        else None
                    ),
            }
        )

    result.sort(
        key=lambda item: (
            str(
                item.get(
                    "company_name"
                )
                or ""
            ).lower()
        )
    )

    return result




def update_bm_message_capacity(
    db: Session,
    *,
    operation_id: UUID,
    message_capacity: int,
) -> dict:

    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if operation is None:
        raise ArgosBmAdminError(
            "BM_OPERATION_NOT_FOUND"
        )

    try:
        capacity = int(
            message_capacity
        )
    except Exception:
        capacity = 0

    if capacity <= 0:
        raise ArgosBmAdminError(
            "MESSAGE_CAPACITY_INVALID"
        )

    assignment = db.scalar(
        select(
            ArgosMetaAssignment
        )
        .where(
            ArgosMetaAssignment.operation_id
            == operation_id,
            ArgosMetaAssignment.status
            == "assigned",
        )
        .order_by(
            ArgosMetaAssignment
            .created_at.desc()
        )
        .limit(1)
    )

    business_id = (
        (
            assignment.business_id
            if assignment is not None
            else None
        )
        or operation.business_id
    )

    if not business_id:
        raise ArgosBmAdminError(
            "BM_NOT_CREATED_YET"
        )

    company_data = dict(
        operation.company_data
        or {}
    )

    manual_bm = dict(
        company_data.get(
            "manual_bm"
        )
        or {}
    )

    manual_bm[
        "message_capacity"
    ] = capacity

    company_data[
        "manual_bm"
    ] = manual_bm

    operation.company_data = (
        company_data
    )

    db.commit()

    db.refresh(
        operation
    )

    return {
        "operation_id":
            str(operation.id),
        "message_capacity":
            capacity,
    }


def discard_bm(
    db: Session,
    *,
    operation_id: UUID,
    reason: str,
) -> ArgosBmAdmin:
    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if operation is None:
        raise ArgosBmAdminError(
            "BM_OPERATION_NOT_FOUND"
        )

    assignment = db.scalar(
        select(
            ArgosMetaAssignment
        )
        .where(
            ArgosMetaAssignment.operation_id
            == operation_id,
            ArgosMetaAssignment.status
            == "assigned",
        )
        .order_by(
            ArgosMetaAssignment
            .created_at.desc()
        )
        .limit(1)
    )

    business_id = (
        (
            assignment.business_id
            if assignment is not None
            else None
        )
        or operation.business_id
    )

    if not business_id:
        raise ArgosBmAdminError(
            "BM_NOT_CREATED_YET"
        )

    states = build_bm_state_map(
        db,
        [operation_id],
    )

    state = states.get(
        operation_id,
        {},
    )

    if state.get("status") == "SOLD":
        raise ArgosBmAdminError(
            "BM_ALREADY_SOLD"
        )

    admin = db.scalar(
        select(
            ArgosBmAdmin
        ).where(
            ArgosBmAdmin.operation_id
            == operation_id
        )
    )

    if admin is None:
        admin = ArgosBmAdmin(
            operation_id=operation_id,
        )
        db.add(admin)

    admin.status = "discarded"
    admin.discard_reason = (
        str(reason or "")
        .strip()
        or (
            "META_LOCKED_AFTER_"
            "BUSINESS_CREATE"
        )
    )
    admin.discarded_at = (
        datetime.now(
            timezone.utc
        )
    )

    db.commit()
    db.refresh(admin)

    return admin



def verify_bm(
    db: Session,
    *,
    operation_id: UUID,
) -> ArgosBmAdmin:
    """
    Confirmação EXCLUSIVAMENTE administrativa.

    Significa que um operador confirmou manualmente
    no Meta que a BM está verificada e pronta.

    NÃO consulta a Meta.
    NÃO cria BM.
    NÃO altera Login Meta.
    NÃO altera domínio.
    NÃO altera Business Info.
    """

    operation = db.get(
        ArgosOperation,
        operation_id,
    )

    if operation is None:
        raise ArgosBmAdminError(
            "BM_OPERATION_NOT_FOUND"
        )

    assignment = db.scalar(
        select(
            ArgosMetaAssignment
        )
        .where(
            ArgosMetaAssignment.operation_id
            == operation_id,
            ArgosMetaAssignment.status
            == "assigned",
        )
        .order_by(
            ArgosMetaAssignment
            .created_at.desc()
        )
        .limit(1)
    )

    business_id = (
        (
            assignment.business_id
            if assignment is not None
            else None
        )
        or operation.business_id
    )

    if not business_id:
        raise ArgosBmAdminError(
            "BM_NOT_CREATED_YET"
        )

    state = build_bm_state_map(
        db,
        [operation_id],
    ).get(
        operation_id,
        {},
    )

    if state.get("status") == "SOLD":
        raise ArgosBmAdminError(
            "BM_ALREADY_SOLD"
        )

    if state.get("status") == "DISCARDED":
        raise ArgosBmAdminError(
            "BM_ALREADY_DISCARDED"
        )

    admin = db.scalar(
        select(
            ArgosBmAdmin
        ).where(
            ArgosBmAdmin.operation_id
            == operation_id
        )
    )

    if admin is None:
        admin = ArgosBmAdmin(
            operation_id=operation_id,
        )
        db.add(admin)

    admin.status = "verified"

    # Garantia defensiva:
    # READY nunca carrega resíduos de descarte.
    admin.discard_reason = None
    admin.discarded_at = None

    db.commit()
    db.refresh(admin)

    return admin
