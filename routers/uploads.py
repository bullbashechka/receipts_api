"""Веб-загрузка документов: POST /documents/upload (задача 3.4, PRD §6.1)."""

from dataclasses import asdict
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from deps import get_current_user_id, pool
from intake import (
    ERROR_STORAGE,
    MAX_FILE_BYTES,
    AcceptResult,
    accept_file,
    enqueue_created,
    is_storage_failure,
)
from models import UploadResultOut

router = APIRouter()

MAX_FILES_PER_REQUEST = 20

# Через столько секунд клиенту стоит повторить загрузку, если хранилище не отвечало.
RETRY_AFTER_SECONDS = 30


@router.post(
    "/documents/upload",
    status_code=202,
    responses={
        401: {"description": "пользователь не найден"},
        422: {"description": "нет файлов или их больше 20"},
        429: {
            "description": "все файлы отклонены по лимиту; тело то же, что у 202, "
            "заголовок Retry-After"
        },
        503: {
            "description": "хранилище недоступно, ни один файл не принят; "
            "тело то же, что у 202, заголовок Retry-After"
        },
    },
)
def upload_documents(
    files: Annotated[list[UploadFile], File()],
    user_id: Annotated[int, Depends(get_current_user_id)],
) -> list[UploadResultOut]:
    if not 1 <= len(files) <= MAX_FILES_PER_REQUEST:
        raise RequestValidationError(
            [
                {
                    "type": "too_long" if files else "missing",
                    "loc": ("body", "files"),
                    "msg": f"Нужно от 1 до {MAX_FILES_PER_REQUEST} файлов за запрос",
                }
            ]
        )

    results: list[AcceptResult] = []
    storage_failed = False

    for upload in files:
        name = upload.filename or ""

        if storage_failed:
            # Хранилище уже не ответило после всех повторов: остальные файлы не ждут своих.
            results.append(
                AcceptResult(filename=name, result="rejected", error=ERROR_STORAGE)
            )
            continue

        # Лишний байт позволяет заметить файл больше предела, не читая его целиком.
        content = upload.file.read(MAX_FILE_BYTES + 1)

        try:
            with pool.connection() as conn:
                result = accept_file(
                    conn,
                    user_id=user_id,
                    filename=name,
                    content=content,
                    source="web",
                )
        except psycopg.errors.ForeignKeyViolation:
            raise HTTPException(
                status_code=401, detail="пользователь не найден"
            ) from None

        # Транзакция приёма уже зафиксирована: worker увидит документ.
        enqueue_created([result])

        storage_failed = storage_failed or is_storage_failure(result)
        results.append(result)

    body = [UploadResultOut(**asdict(result)) for result in results]

    if storage_failed and all(item.result == "rejected" for item in body):
        return _refused(503, body, RETRY_AFTER_SECONDS)

    waits = [item.retry_after for item in body if item.retry_after is not None]
    if len(waits) == len(body):
        return _refused(429, body, max(waits))

    return body


def _refused(
    status_code: int, body: list[UploadResultOut], retry_after: int
) -> list[UploadResultOut]:
    """Не принят ни один файл по общей причине: код ответа говорит о ней, а тело остаётся
    списком результатов по файлам."""
    return JSONResponse(  # type: ignore[return-value]
        status_code=status_code,
        content=[item.model_dump() for item in body],
        headers={"Retry-After": str(retry_after)},
    )
