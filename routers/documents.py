"""Роуты /documents: ручной ввод, чтение, список и журнал.

Порядок важен: /documents/stats (задача 1.9) нужно объявлять раньше /documents/{document_id},
иначе «stats» будет принят за номер документа.
"""

import logging
from dataclasses import replace
from datetime import date
from typing import Annotated, Any, Literal

import psycopg
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime

from db import (
    RegistryFilter,
    apply_patch,
    delete_document,
    fetch_audit,
    fetch_document,
    fetch_document_stats,
    fetch_documents,
    fetch_line_states,
    lock_document,
    save_audit,
    save_document,
    transition_status,
)
from deps import get_current_user_id, pool, storage
from documents import (
    HEADER_MODELS,
    STALE_VERSION_MESSAGE,
    DocumentNotFoundError,
    PatchError,
    Status,
    StatusConflictError,
    new_fields,
    new_line_record,
    parse_patch,
    plan_patch,
    registry_columns,
    unavailable_in_status,
)
from logging_setup import bind_log_context
from models import (
    AuditEntryOut,
    ConfirmIn,
    DocumentIn,
    DocumentListOut,
    DocumentOut,
    DocumentPatch,
    Stat,
)
from review import (
    MissingFieldsError,
    WarningsNotAcknowledgedError,
    recheck_dependents,
    recheck_document,
    verify_document,
)
from storage import StorageUnavailableError, document_prefix

logger = logging.getLogger(__name__)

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


def missing_fields_error(error: MissingFieldsError) -> RequestValidationError:
    """422 со списком незаполненных обязательных полей: loc называет поле."""
    return RequestValidationError(
        [
            {
                "type": "missing",
                "loc": missing.location,
                "msg": f"Поле обязательно для подтверждения: {missing.label}",
            }
            for missing in error.missing
        ]
    )


def choose_type_error() -> RequestValidationError:
    """422: документ ещё без типа, поля и подтверждение появятся после выбора типа."""
    return RequestValidationError(
        [{"type": "missing", "loc": ("type",), "msg": "Выберите тип документа"}]
    )


def warnings_detail(error: WarningsNotAcknowledgedError) -> dict[str, Any]:
    """Тело 409: все непройденные проверки сейчас, чтобы диалог в интерфейсе собрался заново."""
    return {
        "message": "Есть непринятые замечания: проверьте и подтвердите с замечаниями",
        "warnings": [
            {"code": result.code, "message": result.message, "fields": result.fields}
            for result in error.failed
        ],
    }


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

        # Новый документ самый поздний, поэтому пересчитывать за ним некого. Если подтверждение
        # нарушает правила, исключение откатывает транзакцию вместе с самим документом.
        try:
            if payload.confirm:
                verify_document(
                    conn=conn,
                    document_id=document_id,
                    user_id=user_id,
                    acknowledged=payload.acknowledged_warnings,
                )
            else:
                recheck_document(conn=conn, document_id=document_id, user_id=user_id)
        except MissingFieldsError as e:
            raise missing_fields_error(e) from None
        except WarningsNotAcknowledgedError as e:
            raise HTTPException(status_code=409, detail=warnings_detail(e)) from None

        created = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

    if created is None:
        raise RuntimeError("документ не найден сразу после создания")

    return created


def registry_filters(
    doc_type: Annotated[
        Literal["receipt", "z2", "unknown"] | None, Query(alias="type")
    ] = None,
    source: Literal["web", "telegram", "manual"] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    counterparty: Annotated[str | None, Query(max_length=100)] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    has_warnings: bool | None = None,
    ids: Annotated[str | None, Query(pattern=r"^\d{1,18}(,\d{1,18}){0,99}$")] = None,
) -> RegistryFilter:
    """Фильтры реестра без статуса. Общие для списка документов и выгрузки в Excel."""
    return RegistryFilter(
        doc_type=doc_type,
        source=source,
        date_from=date_from,
        date_to=date_to,
        counterparty=counterparty.strip() if counterparty else None,
        q=q.strip() if q else None,
        has_warnings=has_warnings,
        ids=[int(item) for item in ids.split(",")] if ids else None,
    )


@router.get("/documents")
def list_documents(
    user_id: Annotated[int, Depends(get_current_user_id)],
    filters: Annotated[RegistryFilter, Depends(registry_filters)],
    statuses: Annotated[list[Status] | None, Query(alias="status")] = None,
    sort: Literal[
        "date", "-date", "uploaded_at", "-uploaded_at", "total", "-total"
    ] = "-uploaded_at",
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> DocumentListOut:
    """Реестр документов (PRD §6.15). Параметры status и ids принимают несколько значений:
    ?status=needs_review&status=verified, ?ids=3,5,8."""
    if statuses:
        filters = replace(filters, statuses=[status.value for status in statuses])

    with pool.connection() as conn:
        return fetch_documents(
            conn=conn,
            user_id=user_id,
            filters=filters,
            sort=sort,
            limit=limit,
            offset=offset,
        )


@router.get(
    "/documents/stats", responses={422: {"description": "указан неверный период"}}
)
def list_documents_stats(
    user_id: Annotated[int, Depends(get_current_user_id)],
    period_start: AwareDatetime | None = None,
    period_end: AwareDatetime | None = None,
    include_unverified: bool = False,
) -> list[Stat]:
    if (
        period_start is not None
        and period_end is not None
        and period_end < period_start
    ):
        raise HTTPException(status_code=422, detail="указан неверный период")

    with pool.connection() as conn:
        return fetch_document_stats(
            conn=conn,
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
            include_unverified=include_unverified,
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


@router.patch(
    "/documents/{document_id}",
    responses={
        400: {"description": "указанной категории или ставки НДС не существует"},
        404: {"description": "документ не найден"},
        409: {
            "description": "документ изменён в другом окне или недоступен для правки"
        },
    },
)
def edit_document(
    document_id: int,
    changes: DocumentPatch,
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> DocumentOut:
    with pool.connection() as conn:
        state = lock_document(conn=conn, document_id=document_id, user_id=user_id)

        if state is None:
            raise HTTPException(status_code=404, detail="документ не найден")

        bind_log_context(document_id=document_id)

        if changes.version != state.version:
            raise HTTPException(status_code=409, detail=STALE_VERSION_MESSAGE)

        if state.status != Status.NEEDS_REVIEW:
            raise HTTPException(
                status_code=409, detail=unavailable_in_status(state.status)
            )

        if state.type not in HEADER_MODELS:
            raise choose_type_error()

        current_lines = fetch_line_states(conn=conn, document_id=document_id)

        try:
            fields_patch, line_patches = parse_patch(
                doc_type=state.type,
                fields=changes.fields,
                lines=changes.lines,
                current_line_ids={line.id for line in current_lines},
            )
        except PatchError as e:
            raise RequestValidationError(e.errors) from None

        plan = plan_patch(
            doc_type=state.type,
            stored_fields=state.fields,
            current_lines=current_lines,
            fields_patch=fields_patch,
            line_patches=line_patches,
        )

        if plan.changed:
            try:
                apply_patch(
                    conn=conn,
                    document_id=document_id,
                    plan=plan,
                    registry=registry_columns(state.type, plan.fields),
                )
            except psycopg.errors.ForeignKeyViolation as e:
                raise foreign_key_error(e) from None

            for entry in plan.audit:
                save_audit(
                    conn=conn,
                    owner_id=user_id,
                    action=entry.action,
                    document_id=document_id,
                    field_path=entry.field_path,
                    old_value=entry.old_value,
                    new_value=entry.new_value,
                    details=entry.details,
                )

            recheck_document(conn=conn, document_id=document_id, user_id=user_id)
            recheck_dependents(conn=conn, document_id=document_id, user_id=user_id)

        updated = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

    if updated is None:
        raise RuntimeError("документ не найден сразу после изменения")

    return updated


@router.delete(
    "/documents/{document_id}",
    status_code=204,
    responses={404: {"description": "документ не найден"}},
)
def remove_document(
    document_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> None:
    with pool.connection() as conn:
        # Блокировка нужна, чтобы снимок в журнале не разошёлся с документом, если его
        # в этот момент правят в другом окне.
        if lock_document(conn=conn, document_id=document_id, user_id=user_id) is None:
            raise HTTPException(status_code=404, detail="документ не найден")

        bind_log_context(document_id=document_id)

        document = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

        if document is None:
            raise RuntimeError("документ исчез под блокировкой")

        delete_document(conn=conn, document_id=document_id, user_id=user_id)

        save_audit(
            conn=conn,
            owner_id=user_id,
            action="deleted",
            document_id=document_id,
            details=document.snapshot(),
        )

        # Копии удалённого документа больше не на что ссылаться.
        recheck_dependents(
            conn=conn, document_id=document_id, user_id=user_id, deleted=True
        )

    # Объекты удаляются после коммита: откат не должен оставить документ без файла. Не вышло,
    # объекты без документа уберёт ежедневная чистка (PRD §6.3).
    try:
        storage.delete_prefix(document_prefix(user_id, document_id))
    except (StorageUnavailableError, ClientError):
        logger.warning(
            "объекты удалённого документа не удалены", extra={"stage": "delete"}
        )


@router.post(
    "/documents/{document_id}/confirm",
    responses={
        404: {"description": "документ не найден"},
        409: {
            "description": "документ изменён в другом окне, недоступен для подтверждения "
            "или есть непринятые замечания (detail.warnings)"
        },
        422: {"description": "не заполнены обязательные поля или нет типа документа"},
    },
)
def confirm_document(
    document_id: int,
    body: ConfirmIn,
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> DocumentOut:
    blocked: dict[str, Any] | None = None
    document: DocumentOut | None = None

    with pool.connection() as conn:
        state = lock_document(conn=conn, document_id=document_id, user_id=user_id)

        if state is None:
            raise HTTPException(status_code=404, detail="документ не найден")

        bind_log_context(document_id=document_id)

        if body.version != state.version:
            raise HTTPException(status_code=409, detail=STALE_VERSION_MESSAGE)

        if state.status != Status.NEEDS_REVIEW:
            raise HTTPException(
                status_code=409, detail=unavailable_in_status(state.status)
            )

        if state.type not in HEADER_MODELS:
            raise choose_type_error()

        try:
            verify_document(
                conn=conn,
                document_id=document_id,
                user_id=user_id,
                acknowledged=body.acknowledged_warnings,
            )
        except MissingFieldsError as e:
            raise missing_fields_error(e) from None
        except WarningsNotAcknowledgedError as e:
            # Свежие результаты проверок уже записаны: транзакцию завершаем без ошибки,
            # а 409 отвечаем после, чтобы они не откатились.
            blocked = warnings_detail(e)
        else:
            document = fetch_document(
                conn=conn, document_id=document_id, user_id=user_id
            )

    if blocked is not None:
        raise HTTPException(status_code=409, detail=blocked)

    if document is None:
        raise RuntimeError("документ не найден сразу после подтверждения")

    return document


@router.post(
    "/documents/{document_id}/unconfirm",
    responses={
        404: {"description": "документ не найден"},
        409: {"description": "действие недоступно в текущем статусе"},
    },
)
def unconfirm_document(
    document_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> DocumentOut:
    with pool.connection() as conn:
        try:
            transition_status(
                conn=conn,
                document_id=document_id,
                user_id=user_id,
                to_status=Status.NEEDS_REVIEW,
                from_statuses=[Status.VERIFIED],
            )
        except DocumentNotFoundError:
            raise HTTPException(status_code=404, detail="документ не найден") from None
        except StatusConflictError as e:
            raise HTTPException(
                status_code=409, detail=unavailable_in_status(e.status)
            ) from None

        bind_log_context(document_id=document_id)

        save_audit(
            conn=conn,
            owner_id=user_id,
            action="unconfirmed",
            document_id=document_id,
        )

        # Проверки подтверждённого документа были заморожены: заново считаем по данным сейчас.
        recheck_document(conn=conn, document_id=document_id, user_id=user_id)

        document = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

    if document is None:
        raise RuntimeError("документ не найден сразу после изменения статуса")

    return document
