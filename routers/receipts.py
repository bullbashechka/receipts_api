"""Роуты /receipts/*. Временный роутер: его заменят роуты /documents (задача 1.8).

Порядок важен: /receipts/stats объявлен раньше /receipts/{receipt_id}.
Если поменять их местами, «stats» будет принят за номер чека.
"""

import logging
from typing import Annotated

import psycopg
import redis.exceptions
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, ValidationError
from starlette.concurrency import run_in_threadpool

from cache import get_cached_parse, set_cached_parse
from db import (
    delete_receipt,
    fetch_categories,
    fetch_categories_stats,
    fetch_receipt,
    fetch_receipts,
    patch_receipt_fields,
    patch_receipt_items,
    save_receipt,
)
from deps import get_current_user_id, llm_client, pool
from llm import LLMServiceError, ReceiptParseError
from models import (
    CategoryOut,
    ReceiptIn,
    ReceiptOut,
    ReceiptPatch,
    ReceiptTextIn,
    Stat,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def read_categories() -> list[CategoryOut]:
    with pool.connection() as conn:
        categories = fetch_categories(conn=conn)
    return categories


@router.post(
    "/receipts/parse",
    responses={
        422: {"description": "не удалось разобрать текст как чек"},
        503: {"description": "сервис модели недоступен или вернул ошибку"},
    },
    dependencies=[Depends(get_current_user_id)],
)
async def parse_receipt(payload: ReceiptTextIn) -> ReceiptIn:
    categories = await run_in_threadpool(read_categories)

    categories_dict: dict[str, int] = {
        category.name: category.id for category in categories
    }

    try:
        cached_response = await get_cached_parse(
            text=payload.text, categories=categories_dict
        )

        if cached_response is not None:
            return cached_response
    except (redis.exceptions.RedisError, ValidationError) as e:
        # Кэш необязателен: при сбое разбираем текст заново. Но сбой должен быть виден.
        logger.warning(
            "Кэш разбора недоступен или повреждён, читаем без него",
            extra={"external_service": "redis", "error": type(e).__name__},
        )

    try:
        response = await llm_client.parse_receipt_text(
            payload.text, categories=categories_dict
        )
    except ReceiptParseError as e:
        raise HTTPException(
            status_code=422, detail="не удалось разобрать текст как чек"
        ) from e
    except LLMServiceError as e:
        raise HTTPException(
            status_code=503, detail="сервис модели недоступен или вернул ошибку"
        ) from e
    else:
        try:
            await set_cached_parse(
                text=payload.text, categories=categories_dict, receipt=response
            )
        except redis.exceptions.RedisError as e:
            logger.warning(
                "Не удалось сохранить разбор в кэш",
                extra={"external_service": "redis", "error": type(e).__name__},
            )

        return response


@router.post(
    "/receipts",
    status_code=201,
    responses={
        400: {"description": "указанной категории не существует"},
        401: {"description": "пользователь не найден"},
    },
)
def create_receipt(
    receipt: ReceiptIn, user_id: Annotated[int, Depends(get_current_user_id)]
) -> ReceiptOut:

    items = [(item.name, item.price, item.category_id) for item in receipt.items]

    with pool.connection() as conn:
        try:
            receipt_id = save_receipt(
                conn=conn,
                items=items,
                total=receipt.total,
                shop=receipt.shop,
                purchased_at=receipt.purchased_at,
                user_id=user_id,
            )
        except psycopg.errors.ForeignKeyViolation as e:
            if e.diag.constraint_name == "fk_receipts_users":
                raise HTTPException(
                    status_code=401,
                    detail="пользователь не найден",
                ) from None

            raise HTTPException(
                status_code=400,
                detail="указанной категории не существует",
            ) from None
        created_receipt = fetch_receipt(
            conn=conn, receipt_id=receipt_id, user_id=user_id
        )

    if created_receipt is None:
        raise RuntimeError("чек не найден сразу после создания")

    return created_receipt


@router.get(
    "/receipts/stats", responses={422: {"description": "указан неверный период"}}
)
def list_categories_stats(
    user_id: Annotated[int, Depends(get_current_user_id)],
    period_start: AwareDatetime | None = None,
    period_end: AwareDatetime | None = None,
) -> list[Stat]:
    if (
        period_start is not None
        and period_end is not None
        and period_end < period_start
    ):
        raise HTTPException(422, detail="указан неверный период")

    with pool.connection() as conn:
        result = fetch_categories_stats(
            conn=conn, period_start=period_start, period_end=period_end, user_id=user_id
        )

    return result


@router.get("/receipts")
def list_receipts(
    user_id: Annotated[int, Depends(get_current_user_id)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> list[ReceiptOut]:
    with pool.connection() as conn:
        result_list = fetch_receipts(
            conn=conn, limit=limit, offset=offset, user_id=user_id
        )

    return result_list


@router.get("/receipts/{receipt_id}", responses={404: {"description": "Чек не найден"}})
def get_receipt(
    receipt_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> ReceiptOut:
    with pool.connection() as conn:
        receipt = fetch_receipt(conn=conn, receipt_id=receipt_id, user_id=user_id)

    if receipt is None:
        raise HTTPException(status_code=404, detail="чек не найден")

    return receipt


@router.patch(
    "/receipts/{receipt_id}",
    responses={
        404: {"description": "чек не найден"},
        400: {"description": "указанной категории не существует"},
    },
)
def edit_receipt(
    receipt_change: ReceiptPatch,
    receipt_id: int,
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> ReceiptOut:
    with pool.connection() as conn:
        patched = patch_receipt_fields(
            conn=conn,
            user_id=user_id,
            receipt_id=receipt_id,
            fields=receipt_change.model_dump(exclude_unset=True, exclude={"items"}),
        )
        if not patched:
            raise HTTPException(status_code=404, detail="чек не найден")

        if receipt_change.items is not None:
            items = [
                (item.name, item.price, item.category_id)
                for item in receipt_change.items
            ]

            try:
                patch_receipt_items(conn=conn, receipt_id=receipt_id, items=items)
            except psycopg.errors.ForeignKeyViolation:
                raise HTTPException(
                    status_code=400, detail="указанной категории не существует"
                ) from None

        fetched = fetch_receipt(conn=conn, receipt_id=receipt_id, user_id=user_id)

    if fetched is None:
        raise RuntimeError("чек не найден сразу после изменения")

    return fetched


@router.delete(
    "/receipts/{receipt_id}",
    status_code=204,
    responses={404: {"description": "чек не найден"}},
)
def remove_receipt(
    receipt_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> None:
    with pool.connection() as conn:
        deleted = delete_receipt(
            conn=conn,
            receipt_id=receipt_id,
            user_id=user_id,
        )

        if not deleted:
            raise HTTPException(status_code=404, detail="чек не найден")
