"""Доставка исходящих сообщений outbox в Telegram (PRD §7.2, §7.3, §7.4).

Сообщение сначала записано в таблицу, потом отправляется: сбой Telegram или процесса его не
теряет. Ответы бота бот отправляет сразу, а не получилось, их досылает worker. Сводки о
документах worker строит в момент отправки по актуальному состоянию документа.

Доставка «хотя бы один раз»: если процесс упал после отправки, но до отметки, сообщение
уйдёт повторно. Несколько worker не берут одно уведомление: захват короткой транзакцией
(FOR UPDATE SKIP LOCKED) сдвигает время следующей попытки на срок аренды, отправка идёт
вне транзакции, результат записывается второй короткой транзакцией.
"""

import logging
import random
import time
from dataclasses import dataclass

import psycopg

import deps
import telegram_texts
from db import (
    Notification,
    claim_due_notifications,
    close_notification,
    delay_notification,
    fetch_document,
    fetch_notification,
    fetch_sheet_target,
    fetch_telegram_link,
    mark_notification_sent,
    save_audit,
)
from deps import pool
from documents import Status
from resilience import CircuitOpenError, Deadline
from telegram import TELEGRAM_FAILURES, TelegramError

logger = logging.getLogger(__name__)

# Пока бот отправляет ответ сам, отправитель worker его не берёт.
REPLY_LEASE_SECONDS = 60
# Сколько бот тратит на один ответ с повторами; дальше его доставляет worker.
REPLY_BUDGET_SECONDS = 10.0

# Раз в столько секунд worker берёт до BATCH уведомлений с наступившим временем.
SEND_INTERVAL = 2.0
BATCH = 20
LEASE_SECONDS = 120

# Повторы: 5 с × 2ⁿ, не больше 10 минут между попытками; через 72 часа «просрочено».
FIRST_DELAY = 5.0
MAX_DELAY = 600.0
EXPIRE_AFTER_SECONDS = 72 * 60 * 60
# Пока автомат защиты открыт, уведомление откладывается без расхода попытки.
BREAKER_DELAY = 30.0
# Сводка второго листа ждёт, пока распознается и будет сообщён его документ.
SHEET_WAIT = 5


def jitter() -> float:
    """Случайное отклонение задержки ±20% (PRD §7.3)."""
    return random.uniform(0.8, 1.2)


@dataclass(frozen=True)
class Outgoing:
    chat_id: int
    text: str
    link: str | None = None
    reply_to: int | None = None
    # Кнопки-действия: (текст, callback_data).
    actions: tuple[tuple[str, str], ...] = ()


class _Wait:
    """Сводку отправлять рано: она подождёт, не тратя попытку."""


_WAIT = _Wait()


def send_reply_now(notification_id: int) -> None:
    """Отправляет только что записанный ответ бота: до трёх попыток. Не вышло: сообщение
    остаётся в outbox, и его доставит worker. Сбой базы не мешает боту: то же сделает
    worker после окончания аренды."""
    try:
        with pool.connection() as conn:
            item = fetch_notification(conn, notification_id)
        if item is None or item.status != "pending":
            return
        _attempt(
            item,
            _reply_of(item),
            retry=True,
            deadline=Deadline(REPLY_BUDGET_SECONDS),
        )
    except psycopg.Error:
        logger.warning(
            "ответ бота не отмечен: база недоступна",
            extra={"external_service": "telegram", "stage": "reply"},
        )


def send_due() -> int:
    """Отправляет уведомления, время которых пришло. Возвращает число обработанных."""
    if not deps.telegram_client.enabled:
        return 0

    with pool.connection() as conn:
        items = claim_due_notifications(conn, BATCH, LEASE_SECONDS)

    started = time.monotonic()
    handled = 0
    for item in items:
        if time.monotonic() - started > LEASE_SECONDS / 2:
            # Аренда остальных скоро кончится: возвращаем их, пока их не взял другой.
            _release(items[handled:])
            break
        try:
            _deliver(item)
        except Exception:
            # Уведомление, которое ломает отправку, не должно останавливать остальные:
            # оно повторится после аренды и в конце концов станет «просрочено».
            logger.exception(
                "уведомление не отправлено",
                extra={"external_service": "telegram", "stage": "send"},
            )
        handled += 1
    return handled


def _release(items: list[Notification]) -> None:
    with pool.connection() as conn:
        for item in items:
            delay_notification(conn, item.id, 0, None, count_attempt=False)


def _deliver(item: Notification) -> None:
    if item.age_seconds >= EXPIRE_AFTER_SECONDS:
        _finish(item, "expired", None, count_attempt=False)
        return

    outgoing = _reply_of(item) if item.kind == "reply" else _summary_of(item)
    if isinstance(outgoing, _Wait):
        _postpone(item, SHEET_WAIT, None, count_attempt=False)
        return
    if outgoing is None:
        with pool.connection() as conn:
            close_notification(conn, item.id, "cancelled")
        return

    _attempt(item, outgoing, retry=False)


def _reply_of(item: Notification) -> Outgoing:
    if item.chat_id is None or item.text is None:
        raise RuntimeError("у ответа нет чата или текста")
    return Outgoing(item.chat_id, item.text, item.button_url, item.reply_to_message_id)


def _summary_of(item: Notification) -> Outgoing | _Wait | None:
    """Сводка по состоянию документа сейчас в чат привязки. None, если она уже не нужна:
    Telegram отключён, документ удалён, подтверждён или снова распознаётся.

    Лист без шапки (второй лист накладной, снятый отдельно) сообщается после своего
    документа: пока тот распознаётся или его сводка не ушла, сводка листа ждёт (_WAIT). Потом
    вместо пустой сводки приходит вопрос с кнопкой «Присоединить»."""
    if item.user_id is None or item.document_id is None:
        raise RuntimeError("у сводки нет владельца или документа")

    with pool.connection() as conn:
        link = fetch_telegram_link(conn, item.user_id)
        document = fetch_document(
            conn=conn, document_id=item.document_id, user_id=item.user_id
        )
        sheet_of = (
            fetch_sheet_target(conn, item.document_id) if document is not None else None
        )
        target = (
            fetch_document(
                conn=conn, document_id=sheet_of.target_id, user_id=item.user_id
            )
            if sheet_of is not None
            else None
        )

    if link is None or document is None:
        return None
    if document.status not in (Status.NEEDS_REVIEW, Status.FAILED):
        return None

    if sheet_of is not None and target is not None:
        if sheet_of.summary_pending or target.status in (
            Status.UPLOADED,
            Status.PROCESSING,
        ):
            return _WAIT
        if target.status in (Status.NEEDS_REVIEW, Status.FAILED):
            return Outgoing(
                link.chat_id,
                telegram_texts.sheet_message(document, target),
                telegram_texts.document_url(target.id),
                actions=(telegram_texts.attach_button(document.id, target),),
                reply_to=sheet_of.summary_message_id,
            )

    return Outgoing(
        link.chat_id,
        telegram_texts.result_message(document),
        telegram_texts.document_url(document.id),
    )


def _attempt(
    item: Notification,
    outgoing: Outgoing,
    *,
    retry: bool,
    deadline: Deadline | None = None,
) -> None:
    """Одна отправка (с `retry` это три попытки подряд) и запись её итога."""
    try:
        message_id = deps.telegram_client.send_message(
            outgoing.chat_id,
            outgoing.text,
            reply_to=outgoing.reply_to,
            link=outgoing.link,
            link_as_button=telegram_texts.links_as_buttons(),
            actions=outgoing.actions,
            retry=retry,
            deadline=deadline,
        )
    except CircuitOpenError:
        _postpone(item, 0.0 if retry else BREAKER_DELAY, None, count_attempt=False)
    except TELEGRAM_FAILURES as error:
        if isinstance(error, TelegramError) and (
            error.is_undeliverable or error.status == 400
        ):
            _finish(item, "undeliverable", str(error), count_attempt=True)
            return
        # Ответ, который бот только что не отправил, worker пробует сразу.
        delay = 0.0 if retry else _backoff(item.attempts, error)
        _postpone(item, delay, _describe(error), count_attempt=True)
    else:
        with pool.connection() as conn:
            mark_notification_sent(conn, item.id, message_id)
            _log_delivery(conn, item, "sent")


def _backoff(attempts: int, error: Exception) -> float:
    delay = min(FIRST_DELAY * 2 ** min(attempts, 20) * jitter(), MAX_DELAY)
    if isinstance(error, TelegramError) and error.retry_after is not None:
        delay = max(delay, error.retry_after)
    return delay


def _describe(error: Exception) -> str:
    return str(error) if isinstance(error, TelegramError) else type(error).__name__


def _postpone(
    item: Notification, delay: float, error: str | None, *, count_attempt: bool
) -> None:
    with pool.connection() as conn:
        delay_notification(conn, item.id, delay, error, count_attempt=count_attempt)
    logger.warning(
        "сообщение Telegram отложено",
        extra={"external_service": "telegram", "stage": "send"},
    )


def _finish(
    item: Notification, status: str, error: str | None, *, count_attempt: bool
) -> None:
    with pool.connection() as conn:
        if not close_notification(
            conn, item.id, status, error, count_attempt=count_attempt
        ):
            return
        _log_delivery(conn, item, status)
    logger.warning(
        "сообщение Telegram не доставлено",
        extra={"external_service": "telegram", "stage": "send"},
    )


def _log_delivery(conn: psycopg.Connection, item: Notification, outcome: str) -> None:
    """Журнал документа «уведомление отправлено» с итогом доставки. Ответы бота в журнал
    не идут."""
    if item.kind == "reply" or item.user_id is None:
        return
    save_audit(
        conn=conn,
        owner_id=item.user_id,
        action="notification_sent",
        document_id=item.document_id,
        actor="system",
        details={"delivery": outcome, "kind": item.kind},
    )
