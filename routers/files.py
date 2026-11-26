"""Исходные файлы и страницы документов (задача 3.5, PRD §6.3).

Бакет закрыт: ни публичного доступа, ни подписанных ссылок. Браузер получает файлы только
отсюда, после проверки владельца. Чужой, несуществующий и ручной документ одинаково дают 404.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response

from confidence import locate_values
from db import fetch_document, fetch_document_file, fetch_ocr_text, fetch_page_key
from deps import get_current_user_id, pool, storage
from excel import content_disposition
from intake import CONTENT_TYPES
from logging_setup import bind_log_context
from models import OcrMatchOut, OcrTextOut
from storage import ObjectNotFoundError, StorageUnavailableError, original_key

router = APIRouter()

NOT_FOUND = HTTPException(status_code=404, detail="файл не найден")

SECURITY_HEADERS = {"X-Content-Type-Options": "nosniff"}


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Хранилище временно недоступно",
        headers={"Retry-After": "30"},
    )


@router.get(
    "/documents/{document_id}/file",
    responses={
        200: {"description": "исходный файл", "content": {"*/*": {}}},
        404: {"description": "документ не найден или у него нет файла"},
        503: {"description": "хранилище недоступно"},
    },
)
def download_file(
    document_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> Response:
    with pool.connection() as conn:
        found = fetch_document_file(conn=conn, document_id=document_id, user_id=user_id)

    if found is None or found.file_format is None:
        raise NOT_FOUND

    bind_log_context(document_id=document_id)

    try:
        content = storage.get(original_key(user_id, document_id, found.file_format))
    except ObjectNotFoundError:
        raise NOT_FOUND from None
    except StorageUnavailableError:
        raise _unavailable() from None

    # Фото из Telegram приходят без имени: имя собирается из источника и номера.
    fallback = f"{found.source}_{document_id}.{found.file_format}"
    file_name = found.file_name or fallback

    return Response(
        content=content,
        media_type=CONTENT_TYPES[found.file_format],
        headers={
            "Content-Disposition": content_disposition(file_name, fallback),
            **SECURITY_HEADERS,
        },
    )


@router.get(
    "/documents/{document_id}/pages/{page_number}/image",
    responses={
        200: {"description": "изображение страницы", "content": {"image/png": {}}},
        404: {"description": "документ или страница не найдены"},
        503: {"description": "хранилище недоступно"},
    },
)
def download_page_image(
    document_id: int,
    page_number: int,
    user_id: Annotated[int, Depends(get_current_user_id)],
    variant: Literal["original", "processed"] = "original",
) -> Response:
    with pool.connection() as conn:
        key = fetch_page_key(
            conn=conn,
            document_id=document_id,
            user_id=user_id,
            page_number=page_number,
            variant=variant,
        )

    if key is None:
        raise NOT_FOUND

    bind_log_context(document_id=document_id)

    try:
        content = storage.get(key)
    except ObjectNotFoundError:
        raise NOT_FOUND from None
    except StorageUnavailableError:
        raise _unavailable() from None

    return Response(content=content, media_type="image/png", headers=SECURITY_HEADERS)


@router.get(
    "/documents/{document_id}/ocr-text",
    responses={404: {"description": "документ не найден"}},
)
def get_ocr_text(
    document_id: int, user_id: Annotated[int, Depends(get_current_user_id)]
) -> OcrTextOut:
    """Распознанный текст по страницам, без меток рукописных фрагментов (PRD §6.5), и места,
    где в нём лежат текущие значения полей (matches)."""
    with pool.connection() as conn:
        found = fetch_ocr_text(conn=conn, document_id=document_id, user_id=user_id)
        document = fetch_document(conn=conn, document_id=document_id, user_id=user_id)

    if found is None or document is None:
        raise HTTPException(status_code=404, detail="документ не найден")

    # Интерфейс подсвечивает эти места, не повторяя поиск значений в JavaScript.
    found.matches = [
        OcrMatchOut(**match)
        for match in locate_values(
            document.type,
            {code: item.value for code, item in document.fields.items()},
            [
                (line.id, {code: item.value for code, item in line.fields.items()})
                for line in document.lines
            ],
            [(page.page_number, page.text) for page in found.pages],
        )
    ]
    return found
