"""GET /meta: настройки и описание полей документов для веб-интерфейса (задача 5.1).

Подписи, обязательность и порядок полей берутся из documents.py, чтобы интерфейс не держал
собственную копию: новое поле документа появляется в карточке без правки JavaScript.
Без авторизации, как справочники: данных пользователей здесь нет.
"""

from fastapi import APIRouter

import deps
from checks import CHECK_NAMES
from config import APP_TIMEZONE, CONFIDENCE_THRESHOLD
from documents import (
    HEADER_GROUPS,
    HEADER_INPUT_KINDS,
    HEADER_LABELS,
    LINE_INPUT_KINDS,
    LINE_LABELS,
    LINE_MODELS,
    REQUIRED_HEADER,
    REQUIRED_LINE,
    STATUS_NAMES,
)
from excel import PAYMENT_METHODS, SOURCE_NAMES, TYPE_NAMES
from intake import MAX_FILE_BYTES
from models import MetaDocumentTypeOut, MetaFieldOut, MetaOptionOut, MetaOut

router = APIRouter()

_ENUM_OPTIONS = {
    "payment_method": [
        MetaOptionOut(value=value, label=label)
        for value, label in PAYMENT_METHODS.items()
    ]
}


def _header_fields(doc_type: str) -> list[MetaFieldOut]:
    return [
        MetaFieldOut(
            code=code,
            label=HEADER_LABELS[doc_type][code],
            kind=HEADER_INPUT_KINDS[doc_type][code],
            required=code in REQUIRED_HEADER[doc_type],
            group=group,
            options=_ENUM_OPTIONS.get(code),
        )
        for group, codes in HEADER_GROUPS[doc_type].items()
        for code in codes
    ]


def _line_fields(doc_type: str) -> list[MetaFieldOut]:
    return [
        MetaFieldOut(
            code=code,
            label=LINE_LABELS[doc_type][code],
            kind=LINE_INPUT_KINDS[doc_type][code],
            required=code in REQUIRED_LINE[doc_type],
        )
        # Порядок граф как в схеме строки (для З-2 это порядок граф формы).
        for code in LINE_MODELS[doc_type].model_fields
    ]


@router.get("/meta")
def get_meta() -> MetaOut:
    return MetaOut(
        timezone=APP_TIMEZONE,
        confidence_threshold=CONFIDENCE_THRESHOLD,
        max_file_bytes=MAX_FILE_BYTES,
        statuses={status.value: name for status, name in STATUS_NAMES.items()},
        sources=dict(SOURCE_NAMES),
        checks=dict(CHECK_NAMES),
        document_types={
            doc_type: MetaDocumentTypeOut(
                name=TYPE_NAMES[doc_type],
                header=_header_fields(doc_type),
                line=_line_fields(doc_type),
            )
            for doc_type in HEADER_GROUPS
        },
        telegram_enabled=deps.telegram_enabled(),
    )
