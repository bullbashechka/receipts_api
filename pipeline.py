"""Конвейер распознавания. На этапе 3 это заглушка: файл декодируется в страницы PNG, а
сами поля пока не извлекаются (предобработка, OCR и разбор появятся на этапе 4).

Декодирование здесь, а не при приёме файла: файлы обрабатывает только worker (PRD §8).
Всё, что не открывается, даёт CorruptFileError: «Файл повреждён».
"""

import io
import math
import threading
import warnings

import pillow_heif
import pypdfium2 as pdfium
from PIL import Image, ImageOps, UnidentifiedImageError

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
