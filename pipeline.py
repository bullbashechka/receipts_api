"""Конвейер распознавания (PRD §6.4-§6.9, §7.1).

Страницы файла декодируются (`render_pages`), предобрабатываются и читаются OCR: luna6, а при её
отказе Tesseract. Результат каждого этапа записывается сразу, под меткой захвата документа
(страницы и их тексты в document_pages, остальное в document_stage_results). Поэтому повторная
обработка после сбоя начинает с первого незавершённого этапа и не вызывает luna6 и LLM для
готовых.

Декодирование здесь, а не при приёме файла: файлы обрабатывает только worker (PRD §8).
Всё, что не открывается, даёт CorruptFileError: «Файл повреждён».
"""

import contextvars
import io
import logging
import math
import threading
import warnings
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import pillow_heif
import pypdfium2 as pdfium
from PIL import Image, ImageOps, UnidentifiedImageError
from psycopg_pool import ConnectionPool

import classify
import config
import extraction
import ocr
import preprocess
import qr
import recognition
from cache import ParseCache
from confidence import Page
from db import (
    ClaimedDocument,
    PageState,
    RecognizedDocument,
    fetch_categories,
    fetch_document_sheets,
    fetch_page_states,
    fetch_stage_results,
    fetch_vat_rates,
    save_page,
    save_page_text,
    save_stage_result,
)
from documents import registry_columns
from handwriting import plain_text
from llm import Extraction, LLMClient
from luna6 import Luna6Client
from resilience import Deadline
from storage import Storage, original_key, page_key

logger = logging.getLogger(__name__)

pillow_heif.register_heif_opener()

MAX_PIXELS = 50_000_000

# Длинная сторона сохраняемой страницы (PRD §6.4): так страница остаётся удобной для просмотра,
# а PNG не разрастается до десятков мегабайт.
MAX_SIDE = 3000

# Разрешение растеризации PDF (PRD §6.4) и предел размера отрисованной страницы: лист
# огромного формата не должен занять всю память.
PDF_DPI = 300
MAX_RENDER_PIXELS = 40_000_000

# PDFium не потокобезопасен: страницы PDF рисует один поток за раз.
_pdfium_lock = threading.Lock()


class CorruptFileError(Exception):
    """Файл не декодируется. Текст это причина для пользователя."""


def _to_png(image: Image.Image) -> bytes:
    image = image.convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    buffer = io.BytesIO()
    # Низкое сжатие: страница читается и пишется быстро, а размер не главное.
    image.save(buffer, format="PNG", compress_level=3)
    return buffer.getvalue()


def _render_image(content: bytes) -> bytes:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(io.BytesIO(content)) as image:
                if image.width * image.height > MAX_PIXELS:
                    raise CorruptFileError("Изображение больше 50 мегапикселей")
                image.load()
                # Поворот по EXIF: снимок с телефона лежит боком, пока его не развернуть.
                upright = ImageOps.exif_transpose(image)
                return _to_png(upright)
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
    ):
        raise CorruptFileError("Файл повреждён") from None


def _render_pdf(content: bytes) -> list[bytes]:
    pages: list[bytes] = []

    with _pdfium_lock:
        try:
            document = pdfium.PdfDocument(content)
        except (pdfium.PdfiumError, ValueError):
            raise CorruptFileError("Файл повреждён") from None

        try:
            for index in range(len(document)):
                page = document[index]
                try:
                    width, height = page.get_size()
                    scale = PDF_DPI / 72
                    if width * height * scale * scale > MAX_RENDER_PIXELS:
                        scale = math.sqrt(MAX_RENDER_PIXELS / (width * height))
                    pages.append(_to_png(page.render(scale=scale).to_pil()))
                finally:
                    page.close()
        except (pdfium.PdfiumError, OSError, ValueError):
            raise CorruptFileError("Файл повреждён") from None
        finally:
            document.close()

    return pages


def render_pages(content: bytes, file_format: str | None) -> list[bytes]:
    """Страницы документа в PNG, по одной на страницу. CorruptFileError, если файл не
    открывается или в нём нет страниц."""
    if file_format == "pdf":
        pages = _render_pdf(content)
    elif file_format in {"jpg", "png", "heic"}:
        pages = [_render_image(content)]
    else:
        raise CorruptFileError("Файл повреждён")

    if not pages:
        raise CorruptFileError("Файл повреждён")

    return pages


# --- оркестрация ---

NO_TEXT = "На изображении не найден текст"

# Страницы одного документа читает не больше стольких потоков одновременно (PRD §6.5).
PAGE_CONCURRENCY = 3


class LeaseLostError(Exception):
    """Документ удалили или забрал другой обработчик: результат писать нельзя."""


@dataclass(frozen=True)
class Failed:
    """Конвейер не смог обработать документ; reason это причина для пользователя."""

    reason: str
    page_count: int | None = None


@dataclass(frozen=True)
class Recognized:
    document: RecognizedDocument
    page_count: int
    details: dict[str, Any]


def _prepare_pages(
    doc: ClaimedDocument, pool: ConnectionPool, storage: Storage
) -> list[PageState]:
    """Страницы в хранилище: как загружены и обработанные. Сначала страницы исходного файла,
    затем присоединённых листов по порядку. Если они уже готовы (повторная обработка после
    сбоя), файлы заново не разбираются."""
    with pool.connection() as conn:
        states = fetch_page_states(conn, doc.id)
        sheets = fetch_document_sheets(conn, doc.id)

    if (
        doc.page_count
        and len(states) >= doc.page_count
        and all(state.processed_key for state in states[: doc.page_count])
    ):
        return states[: doc.page_count]

    if doc.file_format is None:
        raise CorruptFileError("Файл повреждён")

    files = [(original_key(doc.user_id, doc.id, doc.file_format), doc.file_format)]
    files += [(sheet.object_key, sheet.file_format) for sheet in sheets]
    rendered = (
        data
        for key, file_format in files
        for data in render_pages(storage.get(key), file_format)
    )

    for number, data in enumerate(rendered, start=1):
        original = page_key(doc.user_id, doc.id, number, original=True)
        storage.put(original, data, "image/png")

        try:
            processed = preprocess.preprocess_page(data)
        except ValueError:
            raise CorruptFileError("Файл повреждён") from None

        processed_key = page_key(doc.user_id, doc.id, number)
        storage.put(processed_key, processed.png, "image/png")

        with pool.connection() as conn:
            saved = save_page(
                conn,
                doc.id,
                doc.lease,
                number=number,
                original_key=original,
                processed_key=processed_key,
                warnings=processed.warnings,
            )
        if not saved:
            raise LeaseLostError

    with pool.connection() as conn:
        return fetch_page_states(conn, doc.id)


def _read_pages(
    doc: ClaimedDocument,
    pages: list[PageState],
    pool: ConnectionPool,
    storage: Storage,
    luna6: Luna6Client | None,
) -> list[PageState]:
    """Читает страницы, у которых ещё нет текста (не больше трёх одновременно), и сразу
    записывает каждую: сбой на одной странице не отнимает готовые."""
    deadline = Deadline(config.OCR_BUDGET_SECONDS)

    def read(state: PageState) -> None:
        assert state.processed_key is not None
        png = storage.get(state.processed_key)
        result = ocr.read_page(png, luna6=luna6, deadline=deadline)
        with pool.connection() as conn:
            saved = save_page_text(
                conn,
                doc.id,
                doc.lease,
                number=state.number,
                text=result.text,
                engine=result.engine,
            )
        if not saved:
            raise LeaseLostError

    todo = [state for state in pages if state.ocr_engine is None]
    if todo:
        with ThreadPoolExecutor(
            max_workers=min(PAGE_CONCURRENCY, len(todo)), thread_name_prefix="page"
        ) as executor:
            futures = [
                executor.submit(contextvars.copy_context().run, read, state)
                for state in todo
            ]
            # Ошибку любой страницы поднимаем после того, как остальные закончили.
            errors = [future.exception() for future in futures]
        for error in errors:
            if error is not None:
                raise error

    with pool.connection() as conn:
        return fetch_page_states(conn, doc.id)


def _stage(
    doc: ClaimedDocument,
    pool: ConnectionPool,
    stages: dict[str, Any],
    name: str,
    compute: Callable[[], dict[str, Any]],
    *,
    valid: Callable[[dict[str, Any]], bool] = lambda result: True,
) -> dict[str, Any]:
    """Результат этапа: готовый из прошлой попытки (если он ещё годится) или вычисленный и
    сразу сохранённый под меткой захвата."""
    ready = stages.get(name)
    if ready is not None and valid(ready):
        return ready

    result = compute()
    with pool.connection() as conn:
        saved = save_stage_result(
            conn,
            doc.id,
            doc.lease,
            run_number=doc.run_number,
            stage=name,
            result=result,
        )
    if not saved:
        raise LeaseLostError
    stages[name] = result
    return result


def _qr_stage(
    doc: ClaimedDocument, pages: list[PageState], storage: Storage
) -> dict[str, Any]:
    """QR-коды на обработанных и исходных страницах (PRD §6.8). Ссылки не открываются."""
    images: list[bytes] = []
    for state in pages:
        for key in (state.processed_key, state.original_key):
            if key:
                images.append(storage.get(key))
    return qr.scan(images).to_json()


def run(
    doc: ClaimedDocument,
    *,
    pool: ConnectionPool,
    storage: Storage,
    luna6: Luna6Client | None,
    llm: LLMClient | None = None,
    cache: ParseCache | None = None,
) -> Failed | Recognized:
    """Прогоняет документ по этапам конвейера. Бросает CorruptFileError, ObjectNotFoundError,
    сбои хранилища, базы и Tesseract (их обрабатывает worker) и LeaseLostError."""
    pages = _prepare_pages(doc, pool, storage)
    pages = _read_pages(doc, pages, pool, storage, luna6)
    page_count = len(pages)

    texts = [plain_text(state.ocr_text or "") for state in pages]
    if not any(text.strip() for text in texts):
        return Failed(NO_TEXT, page_count)

    engine = ocr.document_engine([state.ocr_engine or "" for state in pages])
    text = "\f".join(texts)
    details: dict[str, Any] = {"ocr_engine": engine, "pages": page_count}

    with pool.connection() as conn:
        stages = fetch_stage_results(conn, doc.id, doc.run_number)

    # Бюджет времени на определение типа и разбор: когда он исчерпан, LLM пропускается.
    deadline = Deadline(config.PARSE_BUDGET_SECONDS)

    scan = qr.QrScan.from_json(
        _stage(doc, pool, stages, "qr", lambda: _qr_stage(doc, pages, storage))
    )

    # Тип, который выбрал человек, не определяется заново (PRD §6.10).
    detected: classify.Detected | None = None
    doc_type = doc.type
    if doc.type_source != "user" or doc.type == "unknown":
        found = _stage(
            doc,
            pool,
            stages,
            "type",
            lambda: vars(
                classify.classify(
                    text, fiscal_qr=bool(scan.fiscal), llm=llm, deadline=deadline
                )
            ),
        )
        detected = classify.Detected(**found)
        doc_type = detected.type
        details["type_method"] = detected.method

    details["type"] = doc_type
    type_meta = None if detected is None else vars(detected)

    if doc_type not in ("receipt", "z2"):
        document = RecognizedDocument(
            type=doc_type,
            fields={},
            registry=registry_columns(doc_type, {}),
            lines=[],
            ocr_engine=engine,
            parse_mode=None,
            recognition={"type_detection": type_meta},
        )
        return Recognized(document, page_count, {**details, "parse_mode": None})

    with pool.connection() as conn:
        categories = fetch_categories(conn)
        rates = fetch_vat_rates(conn)

    def compute_extraction() -> dict[str, Any]:
        extracted = extraction.extract(
            doc_type,
            text,
            llm=llm,
            cache=cache,
            categories=[category.name for category in categories],
            vat_rates=[(rate.code, rate.name) for rate in rates],
            deadline=deadline,
        )
        return {
            "type": doc_type,
            "mode": extracted.mode,
            "extraction": extracted.extraction.to_json(),
        }

    # Результат разбора годится, только если он для того же типа: после смены типа поля
    # извлекаются заново, но тот же текст не перечитывается.
    stored = _stage(
        doc,
        pool,
        stages,
        "extract",
        compute_extraction,
        valid=lambda result: result.get("type") == doc_type,
    )

    assembled = recognition.assemble(
        doc_type=doc_type,
        detected=detected,
        extraction=Extraction.from_json(stored["extraction"]),
        parse_mode=stored["mode"],
        pages=[
            Page(text=state.ocr_text or "", engine=state.ocr_engine or "")
            for state in pages
        ],
        qr=scan,
        categories={
            category.name.strip().lower(): category.id for category in categories
        },
        vat_codes={rate.code for rate in rates},
    )

    # Исправленное человеком до «Распознать заново» остаётся, если тип тот же. Правка
    # сильнее QR: расхождение покажет проверка QR_MATCH.
    fields = assembled.fields
    lines = assembled.lines
    lines_edited = False
    kept = stages.get("kept")
    if kept and kept.get("type") == doc_type:
        fields = {**fields, **kept["fields"]}
        if kept.get("lines") is not None:
            lines = recognition.restore_kept_lines(doc_type, kept["lines"])
            lines_edited = True

    document = RecognizedDocument(
        type=doc_type,
        fields=fields,
        registry=registry_columns(doc_type, fields),
        lines=lines,
        ocr_engine=engine,
        parse_mode=stored["mode"],
        recognition={**assembled.recognition, "type_detection": type_meta},
        lines_edited=lines_edited,
    )
    return Recognized(document, page_count, {**details, "parse_mode": stored["mode"]})
