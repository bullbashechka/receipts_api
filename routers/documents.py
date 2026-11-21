"""Роуты /documents: ручной ввод, чтение, список и журнал.

Порядок важен: /documents/stats (задача 1.9) нужно объявлять раньше /documents/{document_id},
иначе «stats» будет принят за номер документа.
"""

from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query

from db import (
    fetch_audit,
    fetch_document,
    fetch_documents,
    save_audit,
    save_document,
)
from deps import get_current_user_id, pool
from documents import Status, new_fields, new_line_record, registry_columns
from logging_setup import bind_log_context
from models import AuditEntryOut, DocumentIn, DocumentListOut, DocumentOut

router = APIRouter()


def foreign_key_error(error: psycopg.errors.ForeignKeyViolation) -> HTTPException:
    """Какая ссылка не сошлась, видно по имени ограничения (как при создании чека)."""
    match error.diag.constraint_name:
        case "fk_documents_users":
            return HTTPException(status_code=401, detail="пользователь не найден")
        case "fk_document_lines_categories":
            return HTTPException(
                status_code=400, detail="указанной категории не существует"
            )
        case "fk_document_lines_vat_rates":
            return HTTPException(
                status_code=400, detail="указанной ставки НДС не существует"
            )

    raise error


@router.post(
    "/documents",
    status_code=201,
    responses={
        400: {"description": "указанной категории или ставки НДС не существует"},
        401: {"description": "пользователь не найден"},
    },
)
def create_document(
    payload: DocumentIn, user_id: Annotated[int, Depends(get_current_user_id)]
) -> DocumentOut:
    fields = new_fields(payload.fields)
    lines = [
        new_line_record(payload.type, line, position)
        for position, line in enumerate(payload.lines, start=1)
    ]

    with pool.connection() as conn:
        try:
            document_id = save_document(
                conn=conn,
                user_id=user_id,
                doc_type=payload.type,
                source="manual",
                status=Status.NEEDS_REVIEW,
                fields=fields,
                registry=registry_columns(payload.type, fields),
                lines=lines,
            )
        except psycopg.errors.ForeignKeyViolation as e:
            raise foreign_key_error(e) from None

        bind_log_context(document_id=document_id)

        save_audit(
            conn=conn,
            owner_id=user_id,
            action="created",
            document_id=document_id,
            details={"source": "manual"},
        )

        created = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

    if created is None:
        raise RuntimeError("документ не найден сразу после создания")

    return created


@router.get("/documents")
def list_documents(
    user_id: Annotated[int, Depends(get_current_user_id)],
    doc_type: Annotated[
        Literal["receipt", "z2", "unknown"] | None, Query(alias="type")
    ] = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> DocumentListOut:
    with pool.connection() as conn:
        return fetch_documents(
            conn=conn, user_id=user_id, doc_type=doc_type, limit=limit, offset=offset
        )


@router.get(
    "/documents/{document_id}", responses={404: {"description": "документ не найден"}}
)
def get_document(
    document_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> DocumentOut:
    with pool.connection() as conn:
        document = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

    if document is None:
        raise HTTPException(status_code=404, detail="документ не найден")

    bind_log_context(document_id=document_id)

    return document


@router.get(
    "/documents/{document_id}/audit",
    responses={404: {"description": "документ не найден"}},
)
def get_document_audit(
    document_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> list[AuditEntryOut]:
    with pool.connection() as conn:
        entries = fetch_audit(conn=conn, document_id=document_id, user_id=user_id)

    if entries is None:
        raise HTTPException(status_code=404, detail="документ не найден")

    bind_log_context(document_id=document_id)

    return entries
