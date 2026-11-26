"""Сквозной идентификатор запроса, журнал HTTP-запросов и защита от необработанных ошибок.

Написан как чистый ASGI-middleware, а не через BaseHTTPMiddleware: так контекст логов
надёжно доходит и до async-роутов, и до синхронных, которые выполняются в потоках.
"""

import logging
import re
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from logging_setup import reset_log_context, start_log_context

logger = logging.getLogger("app.http")

REQUEST_ID_HEADER = "X-Request-ID"

# Присланный клиентом идентификатор принимается, только если он безопасен для логов.
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9-]{1,64}")

UNMATCHED_PATH = "<unmatched>"

# Предел размера тела запроса по пути (байты). Загрузка: 20 файлов по 10 МБ и запас на служебные
# части multipart. Без предела клиент мог бы заставить сервер принять сколько угодно гигабайт,
# прежде чем роут проверит число и размер файлов.
BODY_LIMITS: dict[str, int] = {"/documents/upload": 20 * 10 * 1024 * 1024 + 1024 * 1024}


def _route_template(scope: Scope) -> str:
    """Шаблон пути (/receipts/{receipt_id}), а не настоящий адрес: в нём могут быть
    номера и прочие данные, а число разных значений в логах не ограничено."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else UNMATCHED_PATH


class BodyLimitMiddleware:
    """Отвечает 413 на тело больше предела BODY_LIMITS для пути. Размер берётся из
    Content-Length, и тело при этом не читается. Если заголовка нет (тело частями), тело
    считается по мере чтения и при превышении обрывается, как будто клиент отключился."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = (
            BODY_LIMITS.get(scope.get("path", "")) if scope["type"] == "http" else None
        )

        if limit is None or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            response = JSONResponse(
                {"detail": "Запрос слишком большой"}, status_code=413
            )
            await response(scope, receive, send)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    return {"type": "http.disconnect"}
            return message

        await self.app(scope, limited_receive, send)


# Политика для страниц интерфейса (PRD §8). Своих скриптов и стилей только файлами с этого же
# адреса: встроенные скрипты и атрибуты style запрещены. Swagger на /docs грузит скрипты с CDN,
# поэтому политика ставится только на интерфейс.
UI_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' blob: data:; object-src 'none'; "
    "frame-ancestors 'none'"
)


def _is_ui_path(path: str) -> bool:
    return path == "/" or path == "/ui" or path.startswith("/ui/")


class SecurityHeadersMiddleware:
    """Заголовки безопасности (PRD §8). Всем ответам: nosniff и Referrer-Policy. Страницам
    интерфейса (/ и /ui/…) ещё Content-Security-Policy и Cache-Control: no-cache: сборщика нет,
    у файлов нет имён с хэшем, и после обновления браузер держал бы старые модули. Файлы
    по-прежнему отдаются с ETag, поэтому неизменный файл не передаётся заново (ответ 304)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        is_ui = _is_ui_path(scope.get("path", ""))

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                if is_ui:
                    headers["Content-Security-Policy"] = UI_CONTENT_SECURITY_POLICY
                    headers["Cache-Control"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get(REQUEST_ID_HEADER)
        if incoming is not None and REQUEST_ID_PATTERN.fullmatch(incoming):
            request_id = incoming
        else:
            request_id = str(uuid.uuid4())

        token = start_log_context(request_id=request_id)
        started = time.perf_counter()
        status_code: int | None = None
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_with_request_id)
            except Exception:
                # Подробности (в том числе трассировка) только в лог. Клиент получает
                # короткий ответ с кодом, по которому запись легко найти.
                logger.exception("Необработанное исключение")
                if response_started:
                    raise
                response = JSONResponse(
                    {"detail": f"Внутренняя ошибка, код запроса {request_id}"},
                    status_code=500,
                )
                await response(scope, receive, send_with_request_id)
        finally:
            fields: dict[str, object] = {
                "method": scope["method"],
                "path": _route_template(scope),
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }
            if status_code is not None:
                fields["status"] = status_code
            level = (
                logging.ERROR
                if status_code is not None and status_code >= 500
                else logging.INFO
            )
            logger.log(level, "HTTP-запрос", extra=fields)
            reset_log_context(token)
