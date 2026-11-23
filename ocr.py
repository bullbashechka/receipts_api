"""Распознавание текста страницы: luna6, а при любом её отказе Tesseract (PRD §6.5)."""

import logging
from dataclasses import dataclass

import preprocess
import tesseract
from luna6 import Luna6Client, Luna6Error
from resilience import Deadline

logger = logging.getLogger(__name__)

TESSERACT_TIMEOUT_SECONDS = 60.0

ENGINE_LUNA6 = "luna6"
ENGINE_TESSERACT = "tesseract"
ENGINE_MIXED = "mixed"


@dataclass(frozen=True)
class PageText:
    text: str
    engine: str


def read_page(
    processed_png: bytes,
    *,
    luna6: Luna6Client | None,
    deadline: Deadline | None = None,
) -> PageText:
    """Читает страницу. luna6, если она настроена и отвечает; иначе Tesseract на бинаризованной
    странице. Если и он не справился, у страницы пустой текст; `TesseractUnavailableError`,
    если Tesseract не установлен (сбой окружения, документ повторят позже)."""
    if luna6 is not None and luna6.enabled:
        try:
            return PageText(luna6.recognize(processed_png, deadline), ENGINE_LUNA6)
        except Luna6Error as error:
            logger.warning(
                "luna6 не распознала страницу, берём Tesseract: %s",
                error,
                extra={"external_service": "luna6", "stage": "ocr"},
            )

    try:
        text = tesseract.recognize(
            preprocess.binarize(processed_png), timeout=TESSERACT_TIMEOUT_SECONDS
        )
    except tesseract.TesseractUnavailableError:
        raise
    except tesseract.TesseractError as error:
        # Сбой на одной странице не должен ронять документ: считаем, что текста на ней нет.
        logger.warning(
            "Tesseract не распознал страницу: %s",
            error,
            extra={"stage": "ocr"},
        )
        text = ""
    return PageText(text, ENGINE_TESSERACT)


def document_engine(engines: list[str]) -> str:
    """Движок документа по движкам его страниц: `luna6`, `tesseract` или `mixed`."""
    unique = set(engines)
    return unique.pop() if len(unique) == 1 else ENGINE_MIXED
