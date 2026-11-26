"""Приём файла документа: общий для веб-загрузки и Telegram-бота (PRD §6.1, §7.6).

accept_file проверяет файл, находит дубликат, кладёт исходник в хранилище и создаёт документ
в статусе «загружен». Транзакцией управляет вызывающий код: бот записывает `update_id`
в ту же транзакцию, что и документ (PRD §7.2). Задание в очередь вызывающий код ставит
**после** коммита (enqueue_created), иначе worker мог бы не увидеть строку документа.

Проверки читают только заголовки файла, без декодирования пикселей и растеризации: файлы
обрабатывает worker (PRD §8, открытый вопрос 3 в TASKS.md). Повреждение, которое видно
только при декодировании, выявляет worker и переводит документ в «ошибку обработки».
"""

import hashlib
import io
import logging
import re
import warnings
from dataclasses import dataclass
from typing import Literal

import pillow_heif
import psycopg
from botocore.exceptions import ClientError
from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

import limits
from db import save_audit
from deps import job_queue, storage
from storage import StorageUnavailableError, original_key

logger = logging.getLogger(__name__)

pillow_heif.register_heif_opener()

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 10
MAX_PIXELS = 50_000_000
MAX_FILE_NAME_LENGTH = 255

# Сигнатуры форматов. У HEIC после смещения 4 идёт «ftyp» и бренд файла.
_JPEG = b"\xff\xd8\xff"
_PNG = b"\x89PNG\r\n\x1a\n"
_HEIC_BRANDS = {
    b"heic",
    b"heix",
    b"hevc",
    b"hevx",
    b"heim",
    b"heis",
    b"hevm",
    b"hevs",
    b"mif1",
    b"msf1",
}
# Читатели PDF терпят мусор перед заголовком, но не дальше первого килобайта.
_PDF_HEADER_WINDOW = 1024

CONTENT_TYPES = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "heic": "image/heic",
    "pdf": "application/pdf",
}

ERROR_EMPTY = "Файл пустой"
ERROR_TOO_BIG = "Файл больше 10 МБ"
ERROR_FORMAT = "Неподдерживаемый формат файла"
ERROR_PDF_PAGES = "PDF содержит больше 10 страниц"
ERROR_PDF_ENCRYPTED = "PDF защищён паролем"
ERROR_PIXELS = "Изображение больше 50 мегапикселей"
ERROR_BROKEN = "Файл повреждён"
ERROR_STORAGE = "Хранилище временно недоступно"
ERROR_UPLOAD_LIMIT = "Превышен лимит загрузок"

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

Result = Literal["created", "duplicate", "rejected"]


@dataclass(frozen=True)
class AcceptResult:
    filename: str
    result: Result
    document_id: int | None = None
    # Статус существующего документа у дубликата: по нему интерфейс и бот подсказывают,
    # что делать с документом в «ошибке обработки».
    document_status: str | None = None
    error: str | None = None
    # Отказ по лимиту: через сколько секунд тот же файл можно отправить снова.
    retry_after: int | None = None


class _Rejected(Exception):
    """Файл не принят: текст причины для пользователя."""


@dataclass(frozen=True)
class _Inspected:
    file_format: str
    page_count: int


def clean_file_name(raw: str | None) -> str | None:
    """Имя без пути и управляющих символов, не длиннее 255 символов. None, если имени нет."""
    if not raw:
        return None

    name = _CONTROL.sub("", raw)
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()

    if name in {"", ".", ".."}:
        return None

    return name[:MAX_FILE_NAME_LENGTH]


def _detect_format(content: bytes) -> str:
    if content.startswith(_JPEG):
        return "jpg"
    if content.startswith(_PNG):
        return "png"
    if content[4:8] == b"ftyp" and content[8:12] in _HEIC_BRANDS:
        return "heic"
    if b"%PDF-" in content[:_PDF_HEADER_WINDOW]:
        return "pdf"
    raise _Rejected(ERROR_FORMAT)


def _check_image(content: bytes) -> None:
    try:
        # DecompressionBombWarning Pillow выдаёт на 89 Мп, а мы отказываем уже с 50 Мп.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(io.BytesIO(content)) as image:
                width, height = image.size
    except Image.DecompressionBombError:
        raise _Rejected(ERROR_PIXELS) from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        raise _Rejected(ERROR_BROKEN) from None

    if width * height > MAX_PIXELS:
        raise _Rejected(ERROR_PIXELS)


def _check_pdf(content: bytes) -> int:
    try:
        reader = PdfReader(io.BytesIO(content), strict=False)
        if reader.is_encrypted:
            raise _Rejected(ERROR_PDF_ENCRYPTED)
        pages = len(reader.pages)
    except _Rejected:
        raise
    except (PyPdfError, OSError, ValueError, KeyError, RecursionError, TypeError):
        raise _Rejected(ERROR_BROKEN) from None

    if pages < 1:
        raise _Rejected(ERROR_BROKEN)
    if pages > MAX_PDF_PAGES:
        raise _Rejected(ERROR_PDF_PAGES)

    return pages


def inspect_file(content: bytes) -> _Inspected:
    """Проверяет размер, формат по сигнатуре и заголовок. _Rejected с текстом причины."""
    if not content:
        raise _Rejected(ERROR_EMPTY)
    if len(content) > MAX_FILE_BYTES:
        raise _Rejected(ERROR_TOO_BIG)

    file_format = _detect_format(content)

    if file_format == "pdf":
        return _Inspected(file_format, _check_pdf(content))

    _check_image(content)
    return _Inspected(file_format, 1)


def _find_duplicate(
    conn: psycopg.Connection, user_id: int, sha256: str
) -> tuple[int, str] | None:
    """Документ с этим файлом: свой исходный или присоединённый лист."""
    row = conn.execute(
        """
        SELECT id, status FROM documents WHERE user_id = %s AND sha256 = %s
        UNION ALL
        SELECT d.id, d.status FROM document_sheets s JOIN documents d ON d.id = s.document_id
        WHERE s.user_id = %s AND s.sha256 = %s
        LIMIT 1
        """,
        (user_id, sha256, user_id, sha256),
    ).fetchone()
    return None if row is None else (row[0], row[1])


def _duplicate(filename: str, found: tuple[int, str]) -> AcceptResult:
    return AcceptResult(
        filename=filename,
        result="duplicate",
        document_id=found[0],
        document_status=found[1],
    )


def _rejected(
    filename: str, error: str, retry_after: int | None = None
) -> AcceptResult:
    return AcceptResult(
        filename=filename, result="rejected", error=error, retry_after=retry_after
    )


def accept_file(
    conn: psycopg.Connection,
    *,
    user_id: int,
    filename: str,
    content: bytes,
    source: str,
) -> AcceptResult:
    """Принимает один файл. Не поднимает исключений из-за самого файла: отказ это результат
    rejected с причиной. Недоступное хранилище тоже rejected («Хранилище временно
    недоступно»); отличить его от остальных отказов можно через is_storage_failure.
    Принятый файл расходует лимит загрузок пользователя: при отказе по лимиту у результата
    есть retry_after. Дубликат и отклонённый файл лимит не тратят."""
    try:
        inspected = inspect_file(content)
    except _Rejected as error:
        return _rejected(filename, str(error))

    sha256 = hashlib.sha256(content).hexdigest()

    found = _find_duplicate(conn, user_id, sha256)
    if found is not None:
        return _duplicate(filename, found)

    refusal = limit_refusal(conn, user_id, filename, reserve=True)
    if refusal is not None:
        return refusal

    # Место в лимите занято: если документ не появится, оно возвращается.
    result = None
    try:
        result = _store(
            conn,
            user_id=user_id,
            filename=filename,
            content=content,
            source=source,
            inspected=inspected,
            sha256=sha256,
        )
    finally:
        if result is None or result.result != "created":
            limits.release(limits.UPLOADS, user_id)
    return result


def limit_refusal(
    conn: psycopg.Connection, user_id: int, filename: str, *, reserve: bool = False
) -> AcceptResult | None:
    """Отказ по лимитам или None. С reserve занимает место в лимите загрузок (его нужно
    вернуть, если документ не появится). Без него ничего не расходует: так бот узнаёт об
    отказе ещё до того, как скачает файл."""
    try:
        limits.ensure_room(conn, user_id)
    except limits.RateLimited as error:
        return _rejected(filename, error.detail, error.retry_after)

    spend = limits.take if reserve else limits.check
    try:
        spend(limits.UPLOADS, user_id)
    except limits.RateLimited as error:
        return _rejected(filename, ERROR_UPLOAD_LIMIT, error.retry_after)
    return None


def _store(
    conn: psycopg.Connection,
    *,
    user_id: int,
    filename: str,
    content: bytes,
    source: str,
    inspected: _Inspected,
    sha256: str,
) -> AcceptResult:
    """Объект в хранилище и строка документа для проверенного нового файла."""
    # Номер документа нужен заранее: он входит в ключ объекта в хранилище.
    row = conn.execute(
        "SELECT nextval(pg_get_serial_sequence('documents', 'id'))"
    ).fetchone()
    if row is None:
        raise RuntimeError("nextval не вернул номер")
    document_id: int = row[0]

    key = original_key(user_id, document_id, inspected.file_format)

    try:
        storage.put(key, content, CONTENT_TYPES[inspected.file_format])
    except StorageUnavailableError:
        return _rejected(filename, ERROR_STORAGE)

    stored_name = clean_file_name(filename)

    try:
        # Точка сохранения: нарушение уникального индекса не должно ломать транзакцию
        # вызывающего кода (бот записывает в неё и другие данные).
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO documents (
                    id, user_id, type, status, source, sha256, file_name, file_format,
                    page_count, queued_at
                )
                VALUES (%s, %s, 'unknown', 'uploaded', %s, %s, %s, %s, %s, now())
                """,
                (
                    document_id,
                    user_id,
                    source,
                    sha256,
                    stored_name,
                    inspected.file_format,
                    inspected.page_count,
                ),
            )
            save_audit(
                conn=conn,
                owner_id=user_id,
                action="created",
                document_id=document_id,
                details={"source": source, "file_name": stored_name},
            )
    except psycopg.errors.UniqueViolation:
        # Гонка: тот же файл принят параллельным запросом, победил его документ.
        _discard(key)
        winner = _find_duplicate(conn, user_id, sha256)
        if winner is None:
            raise
        return _duplicate(filename, winner)

    return AcceptResult(filename=filename, result="created", document_id=document_id)


def _discard(key: str) -> None:
    """Убирает объект проигравшего гонку приёма. Не получилось: уберёт ежедневная чистка."""
    try:
        storage.delete_keys([key])
    except (StorageUnavailableError, ClientError):
        logger.warning("объект не удалён", extra={"stage": "intake"})


def is_storage_failure(result: AcceptResult) -> bool:
    return result.result == "rejected" and result.error == ERROR_STORAGE


def enqueue_created(results: list[AcceptResult]) -> None:
    """Ставит задания для принятых файлов. Вызывать после коммита транзакции приёма.
    Недоступный Redis не мешает: документ остаётся «загружен», его подберёт задача возврата."""
    for result in results:
        if result.result == "created" and result.document_id is not None:
            job_queue.enqueue(result.document_id)
