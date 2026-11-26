"""Обёртка над консольным Tesseract (резервный OCR и определение ориентации, PRD §6.4, §6.5).

Изображение передаётся через stdin, результат читается из stdout: временных файлов нет.
Tesseract запускается отдельным процессом, поэтому зависший или упавший распознаватель не
роняет worker, а таймаут просто убивает процесс.
"""

import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

import config

logger = logging.getLogger(__name__)

# Где искать Tesseract на Windows, если его нет в PATH (установщик UB Mannheim не добавляет).
_WINDOWS_PLACES = (
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)

_ROTATE = re.compile(r"^Rotate:\s*(\d+)\s*$", re.MULTILINE)
_CONFIDENCE = re.compile(r"^Orientation confidence:\s*([\d.]+)\s*$", re.MULTILINE)


class TesseractError(Exception):
    """Tesseract не смог обработать изображение."""


class TesseractUnavailableError(TesseractError):
    """Tesseract не установлен или не запускается."""


@dataclass(frozen=True)
class Orientation:
    """Сколько градусов по часовой стрелке надо повернуть страницу, чтобы текст встал прямо,
    и уверенность определения по шкале Tesseract (PRD §6.4 применяет поворот от 2,0)."""

    rotate: int
    confidence: float


def _find() -> str | None:
    if config.TESSERACT_CMD:
        return shutil.which(config.TESSERACT_CMD)

    found = shutil.which("tesseract")
    if found:
        return found

    if sys.platform == "win32":
        for place in _WINDOWS_PLACES:
            if os.path.isfile(place):
                return place

    return None


def is_available() -> bool:
    return _find() is not None


def _run(args: list[str], image: bytes, timeout: float) -> str:
    program = _find()
    if program is None:
        raise TesseractUnavailableError("Tesseract не найден")

    # Один поток OpenMP: worker обрабатывает несколько страниц одновременно, и Tesseract,
    # занявший все ядра, только мешал бы соседям.
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    # Условие отдельным if: так mypy видит атрибут только на Windows, где он есть.
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW

    try:
        result = subprocess.run(
            [program, "stdin", "stdout", *args],
            input=image,
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=flags,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TesseractError(f"Tesseract не уложился в {timeout:g} с") from None
    except OSError as error:
        raise TesseractUnavailableError(f"Tesseract не запускается: {error}") from None

    if result.returncode != 0:
        raise TesseractError(f"Tesseract завершился с кодом {result.returncode}")

    return result.stdout.decode("utf-8", errors="replace")


def recognize(png: bytes, *, langs: str | None = None, timeout: float = 60.0) -> str:
    """Текст страницы: языки по умолчанию из TESSERACT_LANGS, `--oem 1 --psm 6` (PRD §6.5)."""
    text = _run(
        ["-l", langs or config.TESSERACT_LANGS, "--oem", "1", "--psm", "6"],
        png,
        timeout,
    )
    return text.replace("\x0c", "").replace("\r\n", "\n").strip("\n")


def detect_orientation(png: bytes, *, timeout: float = 30.0) -> Orientation | None:
    """Ориентация страницы (`--psm 0`). None, если Tesseract не смог её определить: на пустой
    странице или на странице с малым числом символов он отвечает ошибкой."""
    try:
        report = _run(["--psm", "0"], png, timeout)
    except TesseractUnavailableError:
        raise
    except TesseractError:
        return None

    rotate = _ROTATE.search(report)
    confidence = _CONFIDENCE.search(report)
    if rotate is None or confidence is None:
        return None

    return Orientation(
        rotate=int(rotate.group(1)), confidence=float(confidence.group(1))
    )
