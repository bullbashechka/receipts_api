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


def _route_template(scope: Scope) -> str:
    """Шаблон пути (/receipts/{receipt_id}), а не настоящий адрес: в нём могут быть
    номера и прочие данные, а число разных значений в логах не ограничено."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else UNMATCHED_PATH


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
