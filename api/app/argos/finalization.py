from __future__ import annotations

from io import BytesIO
from datetime import timezone

from openpyxl import Workbook
from openpyxl.styles import (
    Alignment,
    Font,
    PatternFill,
)
from openpyxl.utils import (
    get_column_letter,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.argos.models import (
    ArgosMetaAssignment,
    ArgosMetaProfile,
    ArgosOperation,
)
from app.argos.bm_admin import (
    build_bm_state_map,
)

from app.downloads.storage import (
    upload_private_object,
)


PROFILE_COMPANY_SHEET_KEY = (
    "argos/exports/"
    "Hardt_Argos_Relacao_Empresa_Perfil_Meta.xlsx"
)

PROFILE_COMPANY_FILENAME = (
    "Hardt_Argos_Relacao_Empresa_Perfil_Meta.xlsx"
)


class ArgosFinalizationError(
    RuntimeError
):
    pass


def _company_value(
    operation: ArgosOperation,
    key: str,
) -> str:
    data = (
        operation.company_data
        or {}
    )

    return str(
        data.get(key)
        or ""
    ).strip()


def _excel_datetime(
    value,
):
    if value is None:
        return None

    if (
        getattr(
            value,
            "tzinfo",
            None,
        )
        is not None
    ):
        return (
            value
            .astimezone(
                timezone.utc
            )
            .replace(
                tzinfo=None
            )
        )

    return value


def _profile_email(
    profile: ArgosMetaProfile,
) -> str:
    label = str(
        profile.label
        or ""
    ).strip()

    first = (
        label.split("·", 1)[0]
        .strip()
    )

    if "@" in first:
        return first

    return ""


def _business_info_status(
    operation: ArgosOperation,
) -> str:
    if (
        operation.status == "completed"
        or operation.current_step
        in {
            "BUSINESS_INFO_COMPLETE",
            "BUSINESS_VERIFICATION_REVIEW",
            "BUSINESS_VERIFIED",
            "HARDT_ADMIN_ACCESS_PENDING",
            "HARDT_ADMIN_ACCESS_INVITED",
            "HARDT_ADMIN_ACCESS_COMPLETE",
            "COMPLETED",
        }
    ):
        return "Concluído"

    return "Pendente"


def _bm_status(
    operation: ArgosOperation,
) -> str:
    if operation.status == "completed":
        return "Finalizada"

    return "Em andamento"


def _style_title(
    sheet,
    title: str,
    last_column: int,
) -> None:
    sheet.merge_cells(
        start_row=1,
        start_column=1,
        end_row=1,
        end_column=last_column,
    )

    cell = sheet.cell(
        row=1,
        column=1,
    )

    cell.value = title

    cell.font = Font(
        bold=True,
        size=14,
        color="FFFFFF",
    )

    cell.fill = PatternFill(
        "solid",
        fgColor="18181B",
    )

    cell.alignment = Alignment(
        vertical="center",
    )

    sheet.row_dimensions[1].height = 26


def _style_headers(
    sheet,
    row: int,
    last_column: int,
) -> None:
    for column in range(
        1,
        last_column + 1,
    ):
        cell = sheet.cell(
            row=row,
            column=column,
        )

        cell.font = Font(
            bold=True,
            color="FFFFFF",
        )

        cell.fill = PatternFill(
            "solid",
            fgColor="6D28D9",
        )

        cell.alignment = Alignment(
            vertical="center",
            wrap_text=True,
        )


def _autosize(
    sheet,
    *,
    minimum: int = 12,
    maximum: int = 42,
) -> None:
    for column_cells in sheet.columns:
        maximum_length = 0

        column_letter = (
            get_column_letter(
                column_cells[0].column
            )
        )

        for cell in column_cells:
            value = cell.value

            if value is None:
                continue

            maximum_length = max(
                maximum_length,
                len(str(value)),
            )

        sheet.column_dimensions[
            column_letter
        ].width = min(
            maximum,
            max(
                minimum,
                maximum_length + 2,
            ),
        )


def build_profile_company_workbook(
    db: Session,
) -> bytes:

    # Import local para evitar acoplamento circular
    # durante a carga dos módulos.
    from app.argos.bm_admin import (
        list_bms,
    )

    rows = list_bms(
        db
    )

    workbook = Workbook()

    sheet = workbook.active

    sheet.title = (
        "Controle de BMs"
    )

    headers = [
        "Empresa",
        "CNPJ / PJ",
        "Business ID",
        "Login do Perfil Meta",
        "Disparos",
        "Status",
    ]

    _style_title(
        sheet,
        (
            "HARDT / ARGOS — "
            "Controle Administrativo de BMs"
        ),
        len(headers),
    )

    header_row = 3

    for index, header in enumerate(
        headers,
        start=1,
    ):
        sheet.cell(
            row=header_row,
            column=index,
            value=header,
        )

    _style_headers(
        sheet,
        header_row,
        len(headers),
    )

    status_labels = {
        "AVAILABLE":
            "EM ANÁLISE",
        "READY":
            "VERIFICADA",
        "DISCARDED":
            "CAIU / DESCARTADA",
        "SOLD":
            "VENDIDA",
        "IN_PROGRESS":
            "EM ANDAMENTO",
    }

    status_colors = {
        "AVAILABLE":
            "FEF3C7",
        "READY":
            "DCFCE7",
        "DISCARDED":
            "FECACA",
        "SOLD":
            "E5E7EB",
        "IN_PROGRESS":
            "FDE68A",
    }

    for item in rows:

        raw_status = str(
            item.get(
                "effective_status"
            )
            or "IN_PROGRESS"
        ).upper()

        capacity = item.get(
            "message_capacity"
        )

        sheet.append(
            [
                item.get(
                    "company_name"
                )
                or "",
                item.get(
                    "cnpj"
                )
                or "",
                item.get(
                    "business_id"
                )
                or "",
                item.get(
                    "profile_login"
                )
                or "",
                (
                    int(capacity)
                    if capacity
                    else ""
                ),
                status_labels.get(
                    raw_status,
                    raw_status,
                ),
            ]
        )

        current_row = (
            sheet.max_row
        )

        fill_color = (
            status_colors.get(
                raw_status
            )
        )

        if fill_color:
            row_fill = PatternFill(
                "solid",
                fgColor=fill_color,
            )

            for column in range(
                1,
                len(headers) + 1,
            ):
                sheet.cell(
                    row=current_row,
                    column=column,
                ).fill = row_fill

    sheet.freeze_panes = (
        "A4"
    )

    sheet.auto_filter.ref = (
        f"A3:F{max(3, sheet.max_row)}"
    )

    _autosize(
        sheet,
        minimum=14,
        maximum=48,
    )

    output = BytesIO()

    workbook.save(
        output
    )

    workbook.close()

    return output.getvalue()



def generate_profile_company_sheet(
    db: Session,
) -> bytes:
    content = (
        build_profile_company_workbook(
            db
        )
    )

    upload_private_object(
        PROFILE_COMPANY_SHEET_KEY,
        content=content,
        content_type=(
            "application/"
            "vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
    )

    return content


def finalize_operation(
    db: Session,
    *,
    operation: ArgosOperation,
    business_id: str | None = None,
    profile_login: str | None = None,
    message_capacity: int | None = None,
) -> ArgosOperation:

    # ==========================================================
    # MODO MANUAL
    #
    # Usado pelo novo fluxo:
    # BM criada manualmente na Meta.
    #
    # Não cria MetaProfile.
    # Não cria MetaAssignment.
    # Não executa qualquer automação Meta.
    # ==========================================================

    manual_requested = any(
        value is not None
        for value in (
            business_id,
            profile_login,
            message_capacity,
        )
    )

    if operation.status == "completed":
        generate_profile_company_sheet(
            db
        )
        return operation

    if manual_requested:
        manual_business_id = str(
            business_id or ""
        ).strip()

        manual_profile_login = str(
            profile_login or ""
        ).strip()

        try:
            manual_capacity = int(
                message_capacity
                if message_capacity is not None
                else 0
            )
        except Exception:
            manual_capacity = 0

        if not manual_business_id:
            raise ArgosFinalizationError(
                "BUSINESS_ID_REQUIRED_TO_FINALIZE"
            )

        if not manual_business_id.isdigit():
            raise ArgosFinalizationError(
                "BUSINESS_ID_INVALID_TO_FINALIZE"
            )

        if (
            not manual_profile_login
            or "@" not in manual_profile_login
            or manual_profile_login.startswith("@")
            or manual_profile_login.endswith("@")
        ):
            raise ArgosFinalizationError(
                "PROFILE_LOGIN_EMAIL_INVALID_TO_FINALIZE"
            )

        if manual_capacity <= 0:
            raise ArgosFinalizationError(
                "MESSAGE_CAPACITY_INVALID_TO_FINALIZE"
            )

        cnpj = _company_value(
            operation,
            "cnpj",
        )

        if not cnpj:
            raise ArgosFinalizationError(
                "CNPJ_REQUIRED_TO_FINALIZE"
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

        manual_bm.update(
            {
                "business_id":
                    manual_business_id,
                "profile_login":
                    manual_profile_login,
                "message_capacity":
                    manual_capacity,
                "source":
                    "manual_meta_flow",
            }
        )

        company_data[
            "manual_bm"
        ] = manual_bm

        operation.company_data = (
            company_data
        )

        operation.business_id = (
            manual_business_id
        )

        operation.status = "completed"

        operation.current_step = (
            "COMPLETED"
        )

        operation.last_message = (
            "BM finalizada manualmente. "
            "Business ID, perfil e capacidade "
            "registrados no controle administrativo."
        )

        db.commit()

        db.refresh(
            operation
        )

        generate_profile_company_sheet(
            db
        )

        return operation

    # ==========================================================
    # MODO LEGADO
    #
    # Mantido exatamente para operações antigas que possuem
    # ArgosMetaAssignment / ArgosMetaProfile.
    # ==========================================================

    legacy_business_id = str(
        operation.business_id
        or ""
    ).strip()

    if not legacy_business_id:
        raise ArgosFinalizationError(
            "BUSINESS_ID_REQUIRED_TO_FINALIZE"
        )

    cnpj = _company_value(
        operation,
        "cnpj",
    )

    if not cnpj:
        raise ArgosFinalizationError(
            "CNPJ_REQUIRED_TO_FINALIZE"
        )

    assignment = db.scalar(
        select(
            ArgosMetaAssignment
        )
        .where(
            ArgosMetaAssignment.operation_id
            == operation.id,
            ArgosMetaAssignment.status
            == "assigned",
        )
        .order_by(
            ArgosMetaAssignment
            .login_completed_at
            .desc()
        )
        .limit(1)
    )

    if assignment is None:
        raise ArgosFinalizationError(
            "META_ASSIGNMENT_REQUIRED_TO_FINALIZE"
        )

    profile = db.get(
        ArgosMetaProfile,
        assignment.meta_profile_id,
    )

    if profile is None:
        raise ArgosFinalizationError(
            "META_PROFILE_NOT_FOUND"
        )

    assignment.business_id = (
        legacy_business_id
    )

    operation.status = "completed"

    operation.current_step = (
        "COMPLETED"
    )

    operation.last_message = (
        "BM finalizada. Relação "
        "perfil x empresa registrada."
    )

    db.commit()

    db.refresh(
        operation
    )

    generate_profile_company_sheet(
        db
    )

    return operation
