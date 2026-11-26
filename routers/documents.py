"""Роуты /documents: ручной ввод, чтение, список и журнал.

Порядок важен: /documents/stats (задача 1.9) нужно объявлять раньше /documents/{document_id},
иначе «stats» будет принят за номер документа.
"""

import logging
from dataclasses import replace
from datetime import date, datetime
from typing import Annotated, Any, Literal

import psycopg
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime

import limits
from config import APP_TZ
from db import (
    DocumentSheet,
    RegistryFilter,
    apply_patch,
    cancel_document_notifications,
    change_type,
    delete_document,
    fetch_audit,
    fetch_degraded_document_ids,
    fetch_document,
    fetch_document_sheets,
    fetch_document_stats,
    fetch_documents,
    fetch_line_states,
    fetch_source_file,
    fetch_summary,
    lock_document,
    reopen_failed,
    restart_recognition,
    save_audit,
    save_document,
    save_document_sheets,
    transition_status,
)
from deps import get_current_user_id, job_queue, pool, storage
from documents import (
    HEADER_MODELS,
    STALE_VERSION_MESSAGE,
    STATUS_NAMES,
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
    ActionIn,
    AttachIn,
    AuditEntryOut,
    ConfirmIn,
    DocumentIn,
    DocumentListOut,
    DocumentOut,
    DocumentPatch,
    DocumentState,
    ReprocessDegradedOut,
    Stat,
    SummaryOut,
    TypeIn,
)
from review import (
    MissingFieldsError,
    WarningsNotAcknowledgedError,
    recheck_dependents,
    recheck_document,
    verify_document,
)
from storage import (
    ObjectNotFoundError,
    StorageUnavailableError,
    document_prefix,
    original_key,
    sheet_key,
)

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
    newer_than: Annotated[int | None, Query(ge=0, le=2**62)] = None,
) -> DocumentListOut:
    """Реестр документов (PRD §6.15). Параметры status и ids принимают несколько значений:
    ?status=needs_review&status=verified, ?ids=3,5,8. newer_than=<id> оставляет только
    документы с большим номером: по нему интерфейс считает новые поступления."""
    if statuses:
        filters = replace(filters, statuses=[status.value for status in statuses])
    if newer_than is not None:
        filters = replace(filters, newer_than=newer_than)

    with pool.connection() as conn:
        return fetch_documents(
            conn=conn,
            user_id=user_id,
            filters=filters,
            sort=sort,
            limit=limit,
            offset=offset,
        )


@router.get("/documents/summary")
def get_documents_summary(
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> SummaryOut:
    """Сводка реестра для плиток и счётчиков: документы по статусам, проверенные в текущем
    месяце по часам системы, число прочитанных в резервном режиме. Объявлена раньше
    /documents/{document_id}, иначе «summary» был бы принят за номер документа."""
    now = datetime.now(APP_TZ)
    month_start = datetime(now.year, now.month, 1, tzinfo=APP_TZ)
    month_end = datetime(
        now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=APP_TZ
    )
    with pool.connection() as conn:
        return fetch_summary(
            conn=conn, user_id=user_id, month_start=month_start, month_end=month_end
        )


@router.post(
    "/documents/reprocess-degraded",
    responses={
        401: {"description": "нет или неверный токен"},
        429: {
            "description": "превышен лимит повторного распознавания или очередь полна"
        },
    },
)
def reprocess_degraded_documents(
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> ReprocessDegradedOut:
    """«Распознать заново все из резервного режима»: документы «на проверке», прочитанные
    резервным OCR или разобранные правилами, уходят на повторное распознавание. Исправленное
    человеком сохраняется, как при «Распознать заново». Выбирает человек, когда сервисы
    восстановились: документ, который меняется сам, пока его правят, сбивал бы с толку.
    Всё действие расходует лимит повторного распознавания один раз. Отправляется столько,
    сколько помещается в предел обработки, начиная с самых старых."""
    queued: list[int] = []

    with pool.connection() as conn:
        candidates = fetch_degraded_document_ids(conn=conn, user_id=user_id)
        if candidates:
            limits.ensure_room(conn, user_id)
            room = limits.room_left(conn, user_id)
            limits.take(limits.REPROCESS, user_id)

            # Документы блокируются по возрастанию номера, как и везде (зависимые копии
            # новее).
            for document_id in candidates:
                if len(queued) >= room:
                    break
                state = lock_document(
                    conn=conn, document_id=document_id, user_id=user_id
                )
                if state is None or state.status != Status.NEEDS_REVIEW:
                    continue
                _restart(conn, state, document_id, user_id, bulk=True)
                queued.append(document_id)

    for document_id in queued:
        _requeue(user_id, document_id)

    return ReprocessDegradedOut(
        count=len(queued), total=len(candidates), document_ids=queued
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
        cancel_document_notifications(conn, document_id)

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


NO_SOURCE_FILE = "Нет исходного файла для распознавания"


def _lock_for_action(
    conn: psycopg.Connection, document_id: int, user_id: int, version: int
) -> DocumentState:
    """Документ под блокировкой для действия по статусу: 404, если его нет или он чужой,
    и 409, если карточка устарела."""
    state = lock_document(conn=conn, document_id=document_id, user_id=user_id)

    if state is None:
        raise HTTPException(status_code=404, detail="документ не найден")

    bind_log_context(document_id=document_id)

    if version != state.version:
        raise HTTPException(status_code=409, detail=STALE_VERSION_MESSAGE)

    return state


def _refuse_status(state: DocumentState) -> HTTPException:
    return HTTPException(status_code=409, detail=unavailable_in_status(state.status))


def _reread(conn: psycopg.Connection, document_id: int, user_id: int) -> DocumentOut:
    document = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

    if document is None:
        raise RuntimeError("документ не найден сразу после изменения")

    return document


_ACTION_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"description": "документ не найден"},
    409: {"description": "карточка устарела или действие недоступно в этом статусе"},
}

# Действия, после которых документ снова идёт на распознавание.
_RECOGNITION_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_ACTION_RESPONSES,
    429: {"description": "превышен лимит повторного распознавания или очередь полна"},
}


@router.post("/documents/{document_id}/type", responses=_RECOGNITION_RESPONSES)
def choose_document_type(
    document_id: int,
    body: TypeIn,
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> DocumentOut:
    """Тип документа выбирает человек (PRD §6.6). Ранее извлечённые и исправленные значения
    заменяются полями нового типа. Если у документа есть распознанный текст, документ уходит
    в очередь и worker извлекает поля из него без нового OCR (на это время статус «загружен»);
    иначе поля остаются пустыми, и заполняет их человек."""
    with pool.connection() as conn:
        state = _lock_for_action(conn, document_id, user_id, body.version)

        if state.status not in (Status.NEEDS_REVIEW, Status.FAILED):
            raise _refuse_status(state)

        if state.status == Status.NEEDS_REVIEW and state.type == body.type:
            return _reread(conn, document_id, user_id)

        queued = change_type(conn=conn, document_id=document_id, new_type=body.type)
        if queued:
            # Отказ откатывает транзакцию вместе со сменой типа.
            limits.ensure_room(conn, user_id, excluding=document_id)
            limits.take(limits.REPROCESS, user_id)

        save_audit(
            conn=conn,
            owner_id=user_id,
            action="type_changed",
            document_id=document_id,
            field_path="type",
            old_value=state.type,
            new_value=body.type,
            details={"previous_status": state.status.value, "re_extract": queued},
        )

        if not queued:
            recheck_document(conn=conn, document_id=document_id, user_id=user_id)
        # Документ потерял поля: копии, которые на него ссылались, надо перепроверить.
        recheck_dependents(conn=conn, document_id=document_id, user_id=user_id)

        document = _reread(conn, document_id, user_id)

    if queued:
        # После коммита, иначе worker мог бы не найти строку. Недоставленное задание безопасно:
        # документ «загружен», его подберёт задача возврата.
        job_queue.enqueue(document_id)

    return document


def _restart(
    conn: psycopg.Connection,
    state: DocumentState,
    document_id: int,
    user_id: int,
    **extra: Any,
) -> None:
    """Общая часть «Распознать заново» и массового действия: документ снова «загружен», в
    журнал идёт запись «распознан заново» с тем, что сохранено из правок человека."""
    restart = restart_recognition(conn=conn, document_id=document_id)

    save_audit(
        conn=conn,
        owner_id=user_id,
        action="reprocessed",
        document_id=document_id,
        details={
            "run_number": restart.run_number,
            "previous_status": state.status.value,
            "type_kept": state.type_source == "user",
            "kept_fields": restart.kept_fields,
            "kept_lines": restart.kept_lines,
            **extra,
        },
    )

    recheck_dependents(conn=conn, document_id=document_id, user_id=user_id)


def _requeue(user_id: int, document_id: int) -> None:
    """После коммита. Сначала убираются страницы прошлого прогона, потом задание: иначе
    быстрый worker успел бы записать новые страницы, и мы стёрли бы их."""
    try:
        storage.delete_prefix(f"{document_prefix(user_id, document_id)}pages/")
    except (StorageUnavailableError, ClientError):
        logger.warning(
            "страницы прошлого прогона не удалены", extra={"stage": "reprocess"}
        )

    # Redis недоступен: документ «загружен», его поставит в очередь задача возврата.
    job_queue.enqueue(document_id)


@router.post("/documents/{document_id}/reprocess", responses=_RECOGNITION_RESPONSES)
def reprocess_document(
    document_id: int,
    body: ActionIn,
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> DocumentOut:
    """«Распознать заново» (PRD §6.10): документ снова уходит в очередь. Исправленное человеком
    сохраняется (поля, а если он менял строки, то и они), остальное извлекается заново. Тип,
    который выбрал человек, сохраняется."""
    with pool.connection() as conn:
        state = _lock_for_action(conn, document_id, user_id, body.version)

        if state.file_format is None:
            raise HTTPException(status_code=409, detail=NO_SOURCE_FILE)

        if state.status not in (Status.NEEDS_REVIEW, Status.FAILED):
            raise _refuse_status(state)

        limits.ensure_room(conn, user_id)
        limits.take(limits.REPROCESS, user_id)
        _restart(conn, state, document_id, user_id)
        document = _reread(conn, document_id, user_id)

    _requeue(user_id, document_id)

    return document


@router.post("/documents/{document_id}/manual", responses=_ACTION_RESPONSES)
def fill_document_manually(
    document_id: int,
    body: ActionIn,
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> DocumentOut:
    """«Заполнить вручную» (PRD §6.10): документ в «ошибке обработки» открывается для
    ввода с пустыми полями. Тип пользователь выбирает отдельно."""
    with pool.connection() as conn:
        state = _lock_for_action(conn, document_id, user_id, body.version)

        if state.status != Status.FAILED:
            raise _refuse_status(state)

        reopen_failed(conn=conn, document_id=document_id)

        save_audit(
            conn=conn,
            owner_id=user_id,
            action="filled_manually",
            document_id=document_id,
        )

        return _reread(conn, document_id, user_id)


@router.post(
    "/documents/{document_id}/attach",
    responses={
        **_RECOGNITION_RESPONSES,
        404: {
            "description": "документ или документ, к которому присоединяют, не найден"
        },
        422: {"description": "документ присоединяют к самому себе"},
        503: {"description": "хранилище недоступно"},
    },
)
def attach_document(
    document_id: int,
    body: AttachIn,
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> DocumentOut:
    """«Присоединить к документу»: документ (обычно второй лист накладной, снятый отдельно)
    становится следующими страницами документа target_id. Его файл переезжает к цели, сам он
    удаляется (в журнале остаётся снимок), а цель распознаётся заново со всеми страницами;
    правки человека в цели сохраняются, как при «Распознать заново». Ответ: документ-цель."""
    target_id = body.target_id
    if target_id == document_id:
        raise HTTPException(
            status_code=422, detail="Нельзя присоединить документ к самому себе"
        )

    with pool.connection() as conn:
        # Блокировки по возрастанию номера, как везде.
        if target_id < document_id:
            target = _lock_attach_target(conn, target_id, user_id)
            state = _lock_for_action(conn, document_id, user_id, body.version)
        else:
            state = _lock_for_action(conn, document_id, user_id, body.version)
            target = _lock_attach_target(conn, target_id, user_id)

        if state.file_format is None:
            raise HTTPException(status_code=409, detail=NO_SOURCE_FILE)
        if state.status not in (Status.NEEDS_REVIEW, Status.FAILED):
            raise _refuse_status(state)

        limits.ensure_room(conn, user_id)
        limits.take(limits.REPROCESS, user_id)

        moved = [fetch_source_file(conn, document_id)]
        moved += fetch_document_sheets(conn, document_id)
        try:
            sheets = _copy_sheets(user_id, document_id, target_id, moved)
        except BaseException:
            limits.release(limits.REPROCESS, user_id)
            raise

        document = fetch_document(conn=conn, document_id=document_id, user_id=user_id)
        if document is None:
            raise RuntimeError("документ исчез под блокировкой")

        save_audit(
            conn=conn,
            owner_id=user_id,
            action="attached",
            document_id=document_id,
            details={"target_id": target_id, "snapshot": document.snapshot()},
        )
        delete_document(conn=conn, document_id=document_id, user_id=user_id)
        cancel_document_notifications(conn, document_id)
        recheck_dependents(
            conn=conn, document_id=document_id, user_id=user_id, deleted=True
        )

        save_document_sheets(conn, target_id, user_id, sheets)
        save_audit(
            conn=conn,
            owner_id=user_id,
            action="sheet_attached",
            document_id=target_id,
            details={"document_id": document_id, "files": len(sheets)},
        )
        _restart(conn, target, target_id, user_id, attached_document_id=document_id)
        result = _reread(conn, target_id, user_id)

    # После коммита, как при удалении: не вышло, объекты без документа уберёт чистка.
    try:
        storage.delete_prefix(document_prefix(user_id, document_id))
    except (StorageUnavailableError, ClientError):
        logger.warning(
            "объекты присоединённого документа не удалены", extra={"stage": "attach"}
        )
    _requeue(user_id, target_id)

    return result


def _lock_attach_target(
    conn: psycopg.Connection, target_id: int, user_id: int
) -> DocumentState:
    """Документ, к которому присоединяют, под блокировкой: у него должен быть файл, и он
    должен ждать проверки или быть «ошибкой обработки»."""
    target = lock_document(conn=conn, document_id=target_id, user_id=user_id)

    if target is None:
        raise HTTPException(status_code=404, detail=f"Документ № {target_id} не найден")
    if target.file_format is None:
        raise HTTPException(status_code=409, detail=NO_SOURCE_FILE)
    if target.status not in (Status.NEEDS_REVIEW, Status.FAILED):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Нельзя присоединить к документу № {target_id} "
                f"в статусе {STATUS_NAMES[target.status]}"
            ),
        )

    return target


def _copy_sheets(
    user_id: int, document_id: int, target_id: int, moved: list[DocumentSheet]
) -> list[DocumentSheet]:
    """Копирует файлы присоединяемого документа под префикс цели и возвращает листы с новыми
    ключами. Первый из moved это исходный файл документа (ключа у него ещё нет), остальные
    его прежние листы. Сбой хранилища: скопированное убирается, ответ 503."""
    copied: list[DocumentSheet] = []
    try:
        for sheet in moved:
            source = sheet.object_key or original_key(
                user_id, document_id, sheet.file_format
            )
            target = sheet_key(
                user_id, target_id, sheet.from_document_id, sheet.file_format
            )
            storage.copy(source, target)
            copied.append(replace(sheet, object_key=target))
    except (StorageUnavailableError, ClientError, ObjectNotFoundError):
        try:
            storage.delete_keys([sheet.object_key for sheet in copied])
        except (StorageUnavailableError, ClientError):
            logger.warning("скопированные листы не удалены", extra={"stage": "attach"})
        raise HTTPException(
            status_code=503,
            detail="Хранилище временно недоступно",
            headers={"Retry-After": "30"},
        ) from None

    return copied
