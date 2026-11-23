"""Проверка и подтверждение документа: единственное место, где SQL встречается с проверками
(задачи 2.3 и 2.4).

recheck_document читает документ, запускает проверки (checks.py) и записывает результат
и число замечаний. Вызывается в той же транзакции, что и изменение документа, поэтому
откат убирает и то, и другое. Версию документа проверки не поднимают: это не правка.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

import psycopg

from checks import (
    FAILED,
    CheckContext,
    CheckResult,
    Missing,
    count_doubtful,
    missing_required,
    run_checks,
    snapshot_of,
)
from config import APP_TZ, CONFIDENCE_THRESHOLD
from db import (
    fetch_dependent_ids,
    fetch_duplicate_ids,
    fetch_line_states,
    fetch_vat_rates,
    lock_document,
    replace_checks,
    save_audit,
    save_derived,
    transition_status,
)
from derive import derive
from documents import HEADER_MODELS, Status, registry_columns


@dataclass(frozen=True)
class CheckRun:
    results: list[CheckResult]
    warnings_count: int
    missing: list[Missing]

    @property
    def failed(self) -> list[CheckResult]:
        return [result for result in self.results if result.result == FAILED]


class MissingFieldsError(Exception):
    """Не заполнены обязательные поля: документ нельзя подтвердить (422)."""

    def __init__(self, missing: list[Missing]) -> None:
        super().__init__(f"не заполнено обязательных полей: {len(missing)}")
        self.missing = missing


class WarningsNotAcknowledgedError(Exception):
    """Есть замечания, которые пользователь не принял: документ нельзя подтвердить (409).
    failed это все непройденные проверки сейчас, а не только непринятые: диалог в
    интерфейсе строится заново по свежему списку."""

    def __init__(self, failed: list[CheckResult]) -> None:
        super().__init__(f"непройденных проверок: {len(failed)}")
        self.failed = failed


def recheck_document(
    conn: psycopg.Connection, document_id: int, user_id: int
) -> CheckRun | None:
    """Пересчитывает проверки документа «на проверке». None, если документа нет или он
    чужой, подтверждён (его проверки заморожены на момент подтверждения) или без типа."""
    state = lock_document(conn=conn, document_id=document_id, user_id=user_id)

    if state is None or state.status != Status.NEEDS_REVIEW:
        return None
    if state.type not in HEADER_MODELS:
        return None

    rates = fetch_vat_rates(conn=conn)
    fields = state.fields
    lines = fetch_line_states(conn=conn, document_id=document_id)

    derived = derive(state.type, fields, lines, rates)
    if derived.changed:
        save_derived(
            conn=conn,
            document_id=document_id,
            fields=derived.fields,
            registry=registry_columns(state.type, derived.fields),
            line_updates=derived.line_updates,
        )
        fields = derived.fields
        lines = fetch_line_states(conn=conn, document_id=document_id)

    snapshot = snapshot_of(state.type, fields, lines)
    context = CheckContext(
        vat_rates=rates,
        today=datetime.now(APP_TZ).date(),
        duplicate_ids=fetch_duplicate_ids(conn=conn, document_id=document_id),
    )

    results = run_checks(snapshot, context)
    warnings_count = sum(result.result == FAILED for result in results)
    warnings_count += count_doubtful(fields, lines, CONFIDENCE_THRESHOLD)

    replace_checks(
        conn=conn,
        document_id=document_id,
        results=results,
        warnings_count=warnings_count,
    )

    return CheckRun(
        results=results,
        warnings_count=warnings_count,
        missing=missing_required(snapshot),
    )


def verify_document(
    conn: psycopg.Connection,
    document_id: int,
    user_id: int,
    acknowledged: Collection[str],
) -> None:
    """Подтверждает документ «на проверке» (PRD §6.12). Вызывается под блокировкой
    lock_document и после проверки версии и статуса.

    Проверки запускаются заново: пользователь подтверждает то, что сервер видит сейчас.
    MissingFieldsError: не заполнены обязательные поля. WarningsNotAcknowledgedError: есть
    непройденная проверка, которую пользователь не принял. Поломка идёт исключением, чтобы
    при создании документа сразу подтверждённым откатилось и само создание."""
    run = recheck_document(conn=conn, document_id=document_id, user_id=user_id)

    if run is None:
        raise RuntimeError("документ нельзя подтвердить: нет типа или не на проверке")
    if run.missing:
        raise MissingFieldsError(run.missing)

    failed = run.failed
    if any(result.code not in acknowledged for result in failed):
        raise WarningsNotAcknowledgedError(failed)

    transition_status(
        conn=conn,
        document_id=document_id,
        user_id=user_id,
        to_status=Status.VERIFIED,
        from_statuses=[Status.NEEDS_REVIEW],
    )

    save_audit(
        conn=conn,
        owner_id=user_id,
        action="confirmed",
        document_id=document_id,
        details={
            "acknowledged_warnings": [
                {"code": result.code, "message": result.message} for result in failed
            ]
        },
    )


def recheck_waiting_documents(conn: psycopg.Connection) -> int:
    """Пересчитывает все документы «на проверке» всех пользователей: после изменения
    справочника ставок НДС (manage.py) их замечания могли устареть. Подтверждённые не
    трогает. Возвращает число пересчитанных документов."""
    rows = conn.execute(
        """
        SELECT id, user_id FROM documents
        WHERE status = 'needs_review' AND type IN ('receipt', 'z2')
        ORDER BY id
        """
    ).fetchall()

    return sum(
        recheck_document(conn=conn, document_id=document_id, user_id=user_id)
        is not None
        for document_id, user_id in rows
    )


def recheck_dependents(
    conn: psycopg.Connection, document_id: int, user_id: int, deleted: bool = False
) -> None:
    """Пересчитывает документы, у которых результат DUPLICATE зависит от этого: после
    изменения документа или его удаления (тогда замечание «копия №N» устарело).

    Дальше по цепочке пересчёт не идёт. Блокировки берутся по возрастанию номера, потому
    что зависимый документ всегда новее, поэтому двух ждущих друг друга сохранений нет."""
    for dependent_id in fetch_dependent_ids(
        conn=conn, document_id=document_id, user_id=user_id, deleted=deleted
    ):
        recheck_document(conn=conn, document_id=dependent_id, user_id=user_id)
