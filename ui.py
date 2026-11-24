"""Раздача веб-интерфейса (задача 5.1, PRD §6.18).

Интерфейс это файлы каталога static/: ES-модули без сборщика и без отдельного фронтенд-проекта.
Заголовки безопасности для него ставит middleware.SecurityHeadersMiddleware.
"""

import mimetypes
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

STATIC_DIR = Path(__file__).resolve().parent / "static"

# С X-Content-Type-Options: nosniff браузер не запускает модуль с типом text/plain, а Windows
# по реестру может отдать .js именно так. Типы заданы явно, а не берутся из системы.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("font/woff2", ".woff2")

router = APIRouter()


@router.get("/", include_in_schema=False)
def open_ui() -> RedirectResponse:
    """Корень сайта ведёт в интерфейс."""
    return RedirectResponse("/ui/")


def mount_ui(app: FastAPI) -> None:
    """Подключает каталог static/ на /ui/ (html=True: /ui/ отдаёт index.html)."""
    app.mount("/ui", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
