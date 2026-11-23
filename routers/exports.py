"""Выгрузка в Excel (PRD §6.16): один документ и реестр. Выгружаются только проверенные
документы: файл уходит в учётную систему, а данные в нём должен был подтвердить человек."""

from dataclasses import replace
from datetime import datetime
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Response

from amounts import format_date, format_datetime
from config import APP_TZ
from db import (
    RegistryFilter,
    fetch_categories,
    fetch_document,
    fetch_documents,
    fetch_vat_rates,
)
from deps import get_current_user_id, pool
from documents import Status, unavailable_in_status
from excel import (
    SOURCE_NAMES,
    TYPE_NAMES,
    XLSX_MEDIA_TYPE,
    Lookups,
    content_disposition,
    document_file_name,
    document_workbook,
    registry_workbook,
)
from logging_setup import bind_log_context
from routers.documents import registry_filters

router = APIRouter()

# Больше документов в один файл не выгружается (PRD §6.16): нужно сузить период.
EXPORT_LIMIT = 5000


def load_lookups(conn: psycopg.Connection) -> Lookups:
    return Lookups(
        rate_names={rate.code: rate.name for rate in fetch_vat_rates(conn=conn)},
        category_names={
            category.id: category.name for category in fetch_categories(conn=conn)
        },
    )


def _file(content: bytes, file_name: str, fallback: str) -> Response:
    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": content_disposition(file_name, fallback)},
    )


@router.get(
    "/documents/{document_id}/export.xlsx",
    responses={
        200: {"content": {XLSX_MEDIA_TYPE: {}}, "description": "файл Excel"},
        404: {"description": "документ не найден"},
        409: {"description": "документ не проверен"},
    },
)
def export_document(
    document_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> Response:
    with pool.connection() as conn:
        document = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

        if document is None:
            raise HTTPException(status_code=404, detail="документ не найден")

        bind_log_context(document_id=document_id)

        if document.status != Status.VERIFIED:
            raise HTTPException(
                status_code=409, detail=unavailable_in_status(document.status)
            )

        lookups = load_lookups(conn)

    return _file(
        document_workbook(document, lookups),
        document_file_name(document),
        f"document_{document.id}.xlsx",
    )


def _summary(
    filters: RegistryFilter, exported: int, skipped: int
) -> list[tuple[str, str | int]]:
    """Лист «Сведения»: что выгружено и по каким фильтрам, чтобы было видно, почему
    документов меньше, чем на экране реестра."""
    rows: list[tuple[str, str | int]] = [
        ("Дата выгрузки", format_datetime(datetime.now(APP_TZ)))
    ]

    if filters.doc_type:
        rows.append(
            ("Тип документа", TYPE_NAMES.get(filters.doc_type, filters.doc_type))
        )
    if filters.source:
        rows.append(("Источник", SOURCE_NAMES.get(filters.source, filters.source)))
    if filters.date_from:
        rows.append(("Дата документа с", format_date(filters.date_from)))
    if filters.date_to:
        rows.append(("Дата документа по", format_date(filters.date_to)))
    if filters.counterparty:
        rows.append(("Контрагент", filters.counterparty))
    if filters.q:
        rows.append(("Поиск", filters.q))
    if filters.has_warnings is not None:
        rows.append(("Есть замечания", "Да" if filters.has_warnings else "Нет"))
    if filters.ids:
        rows.append(("Номера документов", ", ".join(str(i) for i in filters.ids)))

    rows.append(("Выгружено проверенных документов", exported))
    rows.append(("Не выгружено, не проверены", skipped))
    return rows


@router.get(
    "/exports/registry.xlsx",
    responses={
        200: {"content": {XLSX_MEDIA_TYPE: {}}, "description": "файл Excel"},
        422: {"description": "нет проверенных документов или их больше 5000"},
    },
)
def export_registry(
    user_id: Annotated[int, Depends(get_current_user_id)],
    filters: Annotated[RegistryFilter, Depends(registry_filters)],
) -> Response:
    """Реестр по тем же фильтрам, что на экране (кроме статуса: берутся только проверенные)."""
    with pool.connection() as conn:
        counts = fetch_documents(
            conn=conn,
            user_id=user_id,
            filters=filters,
            sort="date",
            limit=1,
            offset=0,
        )

        if counts.verified_count == 0:
            raise HTTPException(
                status_code=422, detail="В выборке нет проверенных документов"
            )
        if counts.verified_count > EXPORT_LIMIT:
            raise HTTPException(
                status_code=422,
                detail=f"Сузьте период: в выборке больше {EXPORT_LIMIT} документов",
            )

        page = fetch_documents(
            conn=conn,
            user_id=user_id,
            filters=replace(filters, statuses=[Status.VERIFIED.value]),
            sort="date",
            limit=EXPORT_LIMIT,
            offset=0,
        )
        lookups = load_lookups(conn)

    content = registry_workbook(
        page.items,
        lookups,
        _summary(
            filters,
            exported=len(page.items),
            skipped=counts.total_count - counts.verified_count,
        ),
    )

    if filters.date_from or filters.date_to:
        period = f"{filters.date_from or ''}_{filters.date_to or ''}".strip("_")
    else:
        period = datetime.now(APP_TZ).date().isoformat()

    return _file(content, f"Реестр_{period}.xlsx", "registry.xlsx")
