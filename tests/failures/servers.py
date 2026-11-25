"""Внешние сервисы по HTTP для тестов отказов: luna6 и OpenAI (Chat Completions) и Telegram
Bot API (обёртка над подделкой из tests/fakes.py, общей с остальными тестами)."""

import hashlib
import json
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import make_scans as scans
from fakes import FakeTelegram

from llm import header_codes, line_codes

RECEIPT_TEXT = "\n".join(scans.RECEIPT_LINES)

HEADER = {
    "seller_name": "ТОО Магнум Кэш энд Керри",
    "seller_bin": "000740001307",
    "receipt_number": "1234567",
    "issued_at": "2025-12-15T14:32:10",
    "total": "1050.00",
}
LINES = [
    {
        "name": "Молоко 3,2% 1 л",
        "quantity": "2",
        "price": "450.00",
        "amount": "900.00",
    },
    {"name": "Хлеб белый", "quantity": "1", "price": "150.00", "amount": "150.00"},
]

# Столько держится «зависший» запрос, если тест его не отпустил.
_HANG_LIMIT = 60.0
# Пустой getUpdates отвечает не сразу, иначе бот крутился бы вхолостую.
_EMPTY_POLL_DELAY = 0.2


class _Server:
    """HTTP-сервер в фоновом потоке на свободном порту 127.0.0.1."""

    def __init__(self, handle: Callable[[str, str, bytes], tuple[int, bytes]]):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._answer(b"")

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                self._answer(self.rfile.read(length))

            def _answer(self, body: bytes) -> None:
                status, content = handle(self.command, self.path, body)
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                except OSError:
                    # Клиент не дождался: его убили или связь оборвали.
                    pass

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port: int = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@dataclass(frozen=True)
class ModelRequest:
    # Хэш изображения страницы (у запросов luna6), по нему страницы различаются.
    image: str | None


class FakeOpenAI:
    """Chat Completions: отвечает `answer(тело запроса)`, по просьбе отказывает или
    «зависает» на запросе с заданным номером."""

    def __init__(self, answer: Callable[[dict], str]) -> None:
        self.requests: list[ModelRequest] = []
        self.hang_at: int | None = None
        self._answer = answer
        self._failures: deque[int] = deque()
        self._lock = threading.Lock()
        self._released = threading.Event()
        self._server = _Server(self._handle)
        self.port = self._server.port

    def fail_next(self, count: int, status: int = 503) -> None:
        self._failures.extend([status] * count)

    def close(self) -> None:
        self._released.set()
        self._server.close()

    def _handle(self, method: str, path: str, raw: bytes) -> tuple[int, bytes]:
        body = json.loads(raw)
        with self._lock:
            self.requests.append(ModelRequest(_image_hash(body)))
            number = len(self.requests)
            status = self._failures.popleft() if self._failures else None
        if status is not None:
            return status, b"{}"
        if number == self.hang_at:
            self._released.wait(_HANG_LIMIT)
        message = {"role": "assistant", "content": self._answer(body)}
        return 200, json.dumps({"choices": [{"message": message}]}).encode()


def _image_hash(body: dict) -> str | None:
    content = body["messages"][-1]["content"]
    if not isinstance(content, list):
        return None
    for part in content:
        if part.get("type") == "image_url":
            return hashlib.sha256(part["image_url"]["url"].encode()).hexdigest()
    return None


def luna6_answer(body: dict) -> str:
    return RECEIPT_TEXT


def llm_answer(body: dict) -> str:
    """Ответ по строгой схеме приложения: тип «чек» и его поля."""
    if body["response_format"]["json_schema"]["name"] == "classify":
        return json.dumps({"type": "receipt", "confidence": 0.9})

    def cells(codes: list[str], values: dict[str, str]) -> dict:
        return {code: {"value": values.get(code), "confidence": 0.9} for code in codes}

    return json.dumps(
        {
            "header": cells(header_codes("receipt"), HEADER),
            "lines": [cells(line_codes("receipt"), line) for line in LINES],
            "is_return": False,
        },
        ensure_ascii=False,
    )


class TelegramServer:
    """Bot API по HTTP поверх `FakeTelegram`: обновления, файлы и журнал отправленного те же."""

    def __init__(self, fake: FakeTelegram) -> None:
        self._fake = fake
        self._lock = threading.Lock()
        self._server = _Server(self._handle)
        self.port = self._server.port

    def close(self) -> None:
        self._server.close()

    def _handle(self, method: str, path: str, raw: bytes) -> tuple[int, bytes]:
        request = httpx.Request(method, f"https://telegram.test{path}", content=raw)
        with self._lock:
            response = self._fake._handle(request)
        content = response.read()
        if path.endswith("/getUpdates") and json.loads(content).get("result") == []:
            time.sleep(_EMPTY_POLL_DELAY)
        return response.status_code, content
