"""Доставка исходящих сообщений outbox в Telegram (PRD §7.2, §7.3).

Сообщение сначала записано в таблицу, потом отправляется: сбой Telegram или процесса его не
теряет. Доставка «хотя бы один раз»: если процесс упал после отправки, но до отметки,
сообщение уйдёт повторно.
"""

import logging

import psycopg

import deps
import telegram_texts
from db import (
    Notification,
    close_notification,
    delay_notification,
    fetch_notification,
    mark_notification_sent,
)
from deps import pool
from resilience import CircuitOpenError, Deadline
from telegram import TELEGRAM_FAILURES, TelegramError

logger = logging.getLogger(__name__)

# Пока бот отправляет ответ сам, отправитель worker его не берёт.
REPLY_LEASE_SECONDS = 60
# Сколько бот тратит на один ответ с повторами; дальше его доставляет worker.
REPLY_BUDGET_SECONDS = 10.0


def send_reply_now(notification_id: int) -> None:
    """Отправляет только что записанный ответ бота: до трёх попыток. Не вышло: сообщение
    остаётся в outbox, и его доставит worker. Сбой базы не мешает боту: то же сделает
    worker после окончания аренды."""
    try:
        with pool.connection() as conn:
            item = fetch_notification(conn, notification_id)
        if item is None or item.status != "pending":
            return
        _reply(item)
    except psycopg.Error:
        logger.warning(
            "ответ бота не отмечен: база недоступна",
            extra={"external_service": "telegram", "stage": "reply"},
        )


def _reply(item: Notification) -> None:
    try:
        _send(item, retry=True, deadline=Deadline(REPLY_BUDGET_SECONDS))
    except CircuitOpenError:
        _postpone(item, 0, None, count_attempt=False)
    except TelegramError as error:
        if error.is_undeliverable:
            _close(item, "undeliverable", str(error))
        else:
            _postpone(item, 0, str(error), count_attempt=True)
    except TELEGRAM_FAILURES as error:
        _postpone(item, 0, type(error).__name__, count_attempt=True)
    else:
        with pool.connection() as conn:
            mark_notification_sent(conn, item.id)


def _send(item: Notification, *, retry: bool, deadline: Deadline | None = None) -> None:
    if item.chat_id is None or item.text is None:
        raise RuntimeError("у сообщения нет чата или текста")
    deps.telegram_client.send_message(
        item.chat_id,
        item.text,
        reply_to=item.reply_to_message_id,
        link=item.button_url,
        link_as_button=telegram_texts.links_as_buttons(),
        retry=retry,
        deadline=deadline,
    )


def _postpone(
    item: Notification, delay: float, error: str | None, *, count_attempt: bool
) -> None:
    with pool.connection() as conn:
        delay_notification(conn, item.id, delay, error, count_attempt=count_attempt)
    logger.warning(
        "сообщение Telegram отложено",
        extra={"external_service": "telegram", "stage": "send"},
    )


def _close(item: Notification, status: str, error: str | None) -> None:
    with pool.connection() as conn:
        close_notification(conn, item.id, status, error, count_attempt=True)
    logger.warning(
        "сообщение Telegram не доставлено",
        extra={"external_service": "telegram", "stage": "send"},
    )
