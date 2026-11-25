"""Привязка Telegram к аккаунту веб-приложения (PRD §6.2): общая для API и бота.

Транзакцией управляет вызывающий код: привязка, отмена уведомлений и запись журнала идут
вместе. Без HTTP и без обращений к Telegram.
"""

import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import psycopg

from db import (
    TelegramLink,
    cancel_chat_notifications,
    delete_telegram_link,
    fetch_link_code_owner,
    fetch_telegram_link,
    fetch_telegram_link_by_telegram_id,
    get_user_by_id,
    pop_link_code,
    save_audit,
    save_link_code,
    save_telegram_link,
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


@dataclass(frozen=True)
class Redeemed:
    """Итог перехода по ссылке: привязано, код не работает или Telegram занят другим
    аккаунтом (тогда код остаётся действительным)."""

    outcome: Literal["linked", "invalid", "taken"]
    user_id: int | None = None
    email: str | None = None
    # Чат прежней привязки аккаунта, если он другой: туда идёт сообщение об отключении.
    old_chat_id: int | None = None


def redeem_code(
    conn: psycopg.Connection,
    *,
    code: str,
    telegram_user_id: int,
    chat_id: int,
    username: str | None,
) -> Redeemed:
    """Привязывает Telegram по коду из ссылки. Код срабатывает один раз."""
    code_hash = hash_token(code)
    user_id = fetch_link_code_owner(conn, code_hash)
    if user_id is None:
        return Redeemed("invalid")

    holder = fetch_telegram_link_by_telegram_id(conn, telegram_user_id)
    if holder is not None and holder.user_id != user_id:
        return Redeemed("taken")

    try:
        # Точка сохранения: если Telegram тем временем занял другой аккаунт, откат вернёт
        # и погашенный код.
        with conn.transaction():
            if pop_link_code(conn, code_hash) is None:
                return Redeemed("invalid")
            previous = fetch_telegram_link(conn, user_id)
            save_telegram_link(
                conn,
                user_id=user_id,
                telegram_user_id=telegram_user_id,
                chat_id=chat_id,
                username=username,
            )
            save_audit(
                conn=conn,
                owner_id=user_id,
                action="telegram_linked",
                details={
                    "telegram_username": username,
                    "replaced": previous is not None,
                },
            )
    except psycopg.errors.UniqueViolation:
        return Redeemed("taken")

    old_chat_id = None
    if previous is not None and previous.chat_id != chat_id:
        old_chat_id = previous.chat_id

    return Redeemed(
        "linked",
        user_id=user_id,
        email=get_user_by_id(conn, user_id).email,
        old_chat_id=old_chat_id,
    )
