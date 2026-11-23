"""Тестовые файлы для загрузки: настоящие JPG, PNG, HEIC и PDF, собранные на лету."""

import io
import struct
import zlib

import pillow_heif
from PIL import Image
from pypdf import PdfWriter

pillow_heif.register_heif_opener()


def _image(width: int, height: int, color: tuple[int, int, int]) -> Image.Image:
    return Image.new("RGB", (width, height), color)


def jpeg(
    width: int = 64, height: int = 48, color: tuple[int, int, int] = (200, 30, 30)
) -> bytes:
    """Цвет задаёт содержимое: файлы с разным цветом имеют разный SHA-256."""
    buffer = io.BytesIO()
    _image(width, height, color).save(buffer, format="JPEG")
    return buffer.getvalue()


def png(
    width: int = 64, height: int = 48, color: tuple[int, int, int] = (30, 200, 30)
) -> bytes:
    buffer = io.BytesIO()
    _image(width, height, color).save(buffer, format="PNG")
    return buffer.getvalue()


def heic(
    width: int = 64, height: int = 48, color: tuple[int, int, int] = (30, 30, 200)
) -> bytes:
    buffer = io.BytesIO()
    _image(width, height, color).save(buffer, format="HEIF")
    return buffer.getvalue()


def pdf(pages: int = 1, width: int = 595) -> bytes:
    """PDF из пустых страниц. Ширина тоже меняет содержимое."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=width, height=842)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def encrypted_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("secret", algorithm="RC4-128")
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def huge_png_header(width: int, height: int) -> bytes:
    """PNG, в заголовке которого заявлены огромные размеры. Пикселей в файле нет: приём
    читает только заголовок и не должен их декодировать."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IEND", b"")


def truncated(data: bytes, keep: float = 0.6) -> bytes:
    """Файл, оборванный при передаче: заголовок цел, остальное потеряно."""
    return data[: int(len(data) * keep)]
