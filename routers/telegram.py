"""Подключение Telegram из веб-приложения (PRD §6.2): код привязки, состояние и отключение."""

from typing import Annotated

import psycopg
import segno
from fastapi import APIRouter, Depends, HTTPException

import deps
import limits
import linking
from config import TELEGRAM_BOT_USERNAME
from db import fetch_telegram_link
from deps import get_current_user_id, pool
from models import TelegramLinkCodeOut, TelegramLinkOut

router = APIRouter()


def _qr_data_uri(text: str) -> str:
    """QR-код ссылки картинкой `data:`. Светлый фон нужен и в тёмной теме."""
    return segno.make(text, error="m").svg_data_uri(scale=6, border=4, light="#fff")


@router.post(
    "/telegram/link-code",
    responses={
        401: {"description": "пользователь не найден"},
        429: {"description": "слишком много кодов привязки"},
        503: {"description": "Telegram-бот не настроен"},
    },
)
def create_link_code(
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> TelegramLinkCodeOut:
    if not deps.telegram_enabled():
        raise HTTPException(status_code=503, detail="Telegram-бот не настроен")

    limits.take(limits.LINK_CODE, user_id)

    try:
        with pool.connection() as conn:
            code, expires_at = linking.create_code(conn, user_id)
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(status_code=401, detail="пользователь не найден") from None

    deep_link = f"https://t.me/{TELEGRAM_BOT_USERNAME}?start={code}"
    return TelegramLinkCodeOut(
        deep_link=deep_link,
        expires_at=expires_at,
        expires_in=linking.CODE_LIFETIME_MINUTES * 60,
        qr=_qr_data_uri(deep_link),
    )


@router.get("/telegram/link")
def get_link(
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> TelegramLinkOut:
    with pool.connection() as conn:
        link = fetch_telegram_link(conn, user_id)

    if link is None:
        return TelegramLinkOut(linked=False)
    return TelegramLinkOut(
        linked=True, telegram_username=link.username, linked_at=link.linked_at
    )


@router.delete("/telegram/link", status_code=204)
def remove_link(user_id: Annotated[int, Depends(get_current_user_id)]) -> None:
    with pool.connection() as conn:
        linking.unlink(conn, user_id)
