"""Привязка Telegram к аккаунту веб-приложения (PRD §6.2): общая для API и бота.

Транзакцией управляет вызывающий код: привязка, отмена уведомлений и запись журнала идут
вместе. Без HTTP и без обращений к Telegram.
"""

import secrets
from datetime import datetime

import psycopg

from db import (
    TelegramLink,
    cancel_chat_notifications,
    delete_telegram_link,
    save_audit,
    save_link_code,
)
from security import hash_token

# Код действует 15 минут и срабатывает один раз.
CODE_LIFETIME_MINUTES = 15


def create_code(conn: psycopg.Connection, user_id: int) -> tuple[str, datetime]:
    """Новый код привязки и срок его действия. В базе только хэш кода."""
    code = secrets.token_urlsafe(24)
    expires_at = save_link_code(conn, user_id, hash_token(code), CODE_LIFETIME_MINUTES)
    return code, expires_at


def unlink(conn: psycopg.Connection, user_id: int) -> TelegramLink | None:
    """Отвязывает Telegram и отменяет неотправленные уведомления. Возвращает прежнюю
    привязку или None, если её не было. Документы остаются в аккаунте."""
    link = delete_telegram_link(conn, user_id)
    if link is None:
        return None

    cancel_chat_notifications(conn, user_id, link.chat_id)
    save_audit(
        conn=conn,
        owner_id=user_id,
        action="telegram_unlinked",
        details={"telegram_username": link.username},
    )
    return link
