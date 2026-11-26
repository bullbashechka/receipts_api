"""Действия над документом, общие для API и Telegram-бота: повторное распознавание и
присоединение листа (PRD §6.10). Без HTTP: отказ это ActionRefused с кодом и текстом, роут
переводит его в ответ, а бот в сообщение. Транзакцией управляет вызывающий код, а то, что
делается после коммита, вызывается отдельно (requeue, finish_attach)."""

import logging
from dataclasses import replace
from typing import Any

import psycopg
from botocore.exceptions import ClientError

import limits
from db import (
    DocumentSheet,
    cancel_document_notifications,
    delete_document,
    fetch_document,
    fetch_document_sheets,
    fetch_source_file,
    lock_document,
    restart_recognition,
    save_audit,
    save_document_sheets,
)
from deps import job_queue, storage
from documents import STALE_VERSION_MESSAGE, STATUS_NAMES, Status, unavailable_in_status
from models import DocumentState
from review import recheck_dependents
from storage import (
    ObjectNotFoundError,
    StorageUnavailableError,
    document_prefix,
    original_key,
    sheet_key,
)

logger = logging.getLogger(__name__)

NO_SOURCE_FILE = "Нет исходного файла для распознавания"
SELF_ATTACH = "Нельзя присоединить документ к самому себе"
STORAGE_DOWN = "Хранилище временно недоступно"

# Статусы, из которых документ можно отправить на распознавание заново.
RESTARTABLE = (Status.NEEDS_REVIEW, Status.FAILED)


class ActionRefused(Exception):
    """Действие не выполнено: status это код ответа API, detail текст для человека."""

    def __init__(
        self, status: int, detail: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.headers = headers


class SheetNotFoundError(ActionRefused):
    """Присоединяемого документа нет: его уже присоединили, удалили или он чужой."""

    def __init__(self) -> None:
        super().__init__(404, "документ не найден")


def restart(
    conn: psycopg.Connection,
    state: DocumentState,
    document_id: int,
    user_id: int,
    **extra: Any,
) -> None:
    """Общая часть «Распознать заново», массового действия и присоединения листа: документ
    снова «загружен», в журнал идёт запись «распознан заново» с тем, что сохранено из правок
    человека, и `extra`."""
    result = restart_recognition(conn=conn, document_id=document_id)

    save_audit(
        conn=conn,
        owner_id=user_id,
        action="reprocessed",
        document_id=document_id,
        details={
            "run_number": result.run_number,
            "previous_status": state.status.value,
            "type_kept": state.type_source == "user",
            "kept_fields": result.kept_fields,
            "kept_lines": result.kept_lines,
            **extra,
        },
    )

    recheck_dependents(conn=conn, document_id=document_id, user_id=user_id)


def requeue(user_id: int, document_id: int) -> None:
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


def attach(
    conn: psycopg.Connection,
    user_id: int,
    sheet_id: int,
    target_id: int,
    version: int | None,
    **extra: Any,
) -> None:
    """«Присоединить к документу»: документ sheet_id (обычно второй лист накладной, снятый
    отдельно) становится следующими страницами документа target_id. Его файлы переезжают к
    цели, сам он удаляется (в журнале остаётся снимок), а цель распознаётся заново со всеми
    страницами; правки человека в цели сохраняются. `version` листа защищает от действия по
    устаревшей карточке; бот карточки не видит и передаёт None. `extra` попадает в запись
    журнала «распознан заново». После коммита нужен finish_attach."""
    if target_id == sheet_id:
        raise ActionRefused(422, SELF_ATTACH)

    # Блокировки по возрастанию номера, как везде.
    if target_id < sheet_id:
        target = _lock_target(conn, target_id, user_id)
        state = _lock_sheet(conn, sheet_id, user_id, version)
    else:
        state = _lock_sheet(conn, sheet_id, user_id, version)
        target = _lock_target(conn, target_id, user_id)

    if state.file_format is None:
        raise ActionRefused(409, NO_SOURCE_FILE)
    if state.status not in RESTARTABLE:
        raise ActionRefused(409, unavailable_in_status(state.status))

    limits.ensure_room(conn, user_id)
    limits.take(limits.REPROCESS, user_id)

    moved = [fetch_source_file(conn, sheet_id)]
    moved += fetch_document_sheets(conn, sheet_id)
    try:
        sheets = _copy_sheets(user_id, sheet_id, target_id, moved)
    except BaseException:
        limits.release(limits.REPROCESS, user_id)
        raise

    document = fetch_document(conn=conn, document_id=sheet_id, user_id=user_id)
    if document is None:
        raise RuntimeError("документ исчез под блокировкой")

    save_audit(
        conn=conn,
        owner_id=user_id,
        action="attached",
        document_id=sheet_id,
        details={"target_id": target_id, "snapshot": document.snapshot()},
    )
    delete_document(conn=conn, document_id=sheet_id, user_id=user_id)
    cancel_document_notifications(conn, sheet_id)
    recheck_dependents(conn=conn, document_id=sheet_id, user_id=user_id, deleted=True)

    save_document_sheets(conn, target_id, user_id, sheets)
    save_audit(
        conn=conn,
        owner_id=user_id,
        action="sheet_attached",
        document_id=target_id,
        details={"document_id": sheet_id, "files": len(sheets)},
    )
    restart(conn, target, target_id, user_id, attached_document_id=sheet_id, **extra)


def finish_attach(user_id: int, sheet_id: int, target_id: int) -> None:
    """После коммита присоединения: объекты листа удаляются (не вышло, их уберёт ежедневная
    чистка), документ-цель уходит в очередь."""
    try:
        storage.delete_prefix(document_prefix(user_id, sheet_id))
    except (StorageUnavailableError, ClientError):
        logger.warning(
            "объекты присоединённого документа не удалены", extra={"stage": "attach"}
        )
    requeue(user_id, target_id)


def _lock_sheet(
    conn: psycopg.Connection, sheet_id: int, user_id: int, version: int | None
) -> DocumentState:
    state = lock_document(conn=conn, document_id=sheet_id, user_id=user_id)
    if state is None:
        raise SheetNotFoundError
    if version is not None and version != state.version:
        raise ActionRefused(409, STALE_VERSION_MESSAGE)
    return state


def _lock_target(
    conn: psycopg.Connection, target_id: int, user_id: int
) -> DocumentState:
    """Документ, к которому присоединяют, под блокировкой: у него должен быть файл, и он
    должен ждать проверки или быть «ошибкой обработки»."""
    target = lock_document(conn=conn, document_id=target_id, user_id=user_id)

    if target is None:
        raise ActionRefused(404, f"Документ № {target_id} не найден")
    if target.file_format is None:
        raise ActionRefused(409, NO_SOURCE_FILE)
    if target.status not in RESTARTABLE:
        raise ActionRefused(
            409,
            f"Нельзя присоединить к документу № {target_id} "
            f"в статусе {STATUS_NAMES[target.status]}",
        )

    return target


def _copy_sheets(
    user_id: int, sheet_id: int, target_id: int, moved: list[DocumentSheet]
) -> list[DocumentSheet]:
    """Копирует файлы присоединяемого документа под префикс цели и возвращает листы с новыми
    ключами. Первый из moved это исходный файл документа (ключа у него ещё нет), остальные
    его прежние листы. Сбой хранилища: скопированное убирается, отказ 503."""
    copied: list[DocumentSheet] = []
    try:
        for sheet in moved:
            source = sheet.object_key or original_key(
                user_id, sheet_id, sheet.file_format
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
        raise ActionRefused(503, STORAGE_DOWN, {"Retry-After": "30"}) from None

    return copied
