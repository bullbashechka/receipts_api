"""Подмены внешних сервисов для тестов: luna6, OpenAI и Telegram Bot API не вызываются,
ответы задаёт тест."""

import itertools
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

import httpx

import llm as llm_module
from llm import Classification, Extraction, LLMError
from luna6 import Luna6Error
from resilience import CircuitBreaker
from telegram import TelegramClient

# Нейтральный текст страницы: у него нет признаков ни чека, ни накладной.
NEUTRAL_TEXT = "Тестовая страница"


class FakeLuna6:
    """Подмена `Luna6Client`. Ответ задаёт `responder(png)`; он может бросить `Luna6Error`,
    как это делает настоящий клиент при отказе."""

    enabled = True

    def __init__(self) -> None:
        self.calls: list[bytes] = []
        self.deadlines: list[object] = []
        self.responder: Callable[[bytes], str] = lambda png: NEUTRAL_TEXT

    def recognize(self, png: bytes, deadline=None) -> str:
        self.calls.append(png)
        self.deadlines.append(deadline)
        return self.responder(png)

    def fail(self, reason: str = "luna6 недоступна") -> None:
        def responder(png: bytes) -> str:
            raise Luna6Error(reason)

        self.responder = responder

    def say(self, *texts: str) -> None:
        """Отвечает заданными текстами по очереди, последний повторяет."""
        queue = list(texts)

        def responder(png: bytes) -> str:
            return queue.pop(0) if len(queue) > 1 else queue[0]

        self.responder = responder


def extraction(
    doc_type: str = "receipt",
    header: Mapping[str, tuple[str | None, float]] | None = None,
    lines: Sequence[Mapping[str, tuple[str | None, float]]] = (),
    is_return: bool = False,
) -> Extraction:
    """Ответ LLM: заданные поля, остальные пустые."""
    full: dict[str, llm_module.Raw] = {
        code: (None, 0.0) for code in llm_module.header_codes(doc_type)
    }
    full.update(header or {})

    built = []
    for line in lines:
        row: dict[str, llm_module.Raw] = {
            code: (None, 0.0) for code in llm_module.line_codes(doc_type)
        }
        row.update(line)
        built.append(row)

    return Extraction(header=full, lines=built, is_return=is_return)


class FakeLLM:
    """Подмена `LLMClient`. По умолчанию тип «не удалось определить» и пустое извлечение; тест
    задаёт `classification` и `answer`, любой из них может быть исключением `LLMError`."""

    enabled = True
    model = "fake-llm"

    def __init__(self) -> None:
        self.classify_calls: list[str] = []
        self.extract_calls: list[tuple[str, str]] = []
        self.classification: Classification | Exception = Classification("unknown", 0.9)
        self.answer: Extraction | Exception | Callable[[str], Extraction] | None = None

    def classify(self, text: str, deadline=None) -> Classification:
        self.classify_calls.append(text)
        if isinstance(self.classification, Exception):
            raise self.classification
        return self.classification

    def extract(self, doc_type, text, *, categories=(), vat_rates=(), deadline=None):
        self.extract_calls.append((doc_type, text))
        answer = self.answer
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer(doc_type)
        return answer if answer is not None else extraction(doc_type)

    def fail(self) -> None:
        self.classification = LLMError("LLM недоступна")
        self.answer = LLMError("LLM недоступна")

    def says_type(self, doc_type: str, confidence: float = 0.9) -> None:
        self.classification = Classification(doc_type, confidence)


@dataclass
class SentMessage:
    chat_id: int
    text: str
    reply_to: int | None
    button_url: str | None
    # Кнопки-действия: (текст, callback_data).
    actions: list[tuple[str, str]] = field(default_factory=list)


class FakeTelegram:
    """Bot API целиком в памяти: очередь обновлений, файлы и журнал отправленного.
    `client()` даёт настоящий `TelegramClient`, обращающийся к этой подмене."""

    token = "123456:test-token-for-pytest"

    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.sent: list[SentMessage] = []
        self.calls: list[tuple[str, dict]] = []
        # Метод или «download» -> очередь ответов, которые уйдут вместо настоящих.
        self.failures: dict[str, list[httpx.Response | Exception]] = {}
        self.reject_buttons = False
        # Ответы на нажатия кнопок: (callback_query_id, текст).
        self.answered: list[tuple[str, str | None]] = []
        self._callback_ids = itertools.count(1)
        # Выполняется на каждый sendMessage до записи: тесты останавливают отправку.
        self.on_send: Callable[[dict], None] = lambda body: None
        self._update_ids = itertools.count(1)
        self._message_ids = itertools.count(100)
        self._file_ids = itertools.count(1)

    def client(self, breaker: CircuitBreaker | None = None) -> TelegramClient:
        return TelegramClient(
            token=self.token,
            base_url="https://telegram.test",
            breaker=breaker,
            transport=httpx.MockTransport(self._handle),
            sleep=lambda seconds: None,
        )

    # Сообщения пользователя боту

    def message(
        self,
        text: str | None = None,
        *,
        user_id: int = 500,
        chat_id: int | None = None,
        chat_type: str = "private",
        username: str | None = "nurlan",
        media_group_id: str | None = None,
        **content: object,
    ) -> dict:
        """Ставит в очередь обновление с сообщением и возвращает его. `content` это
        дополнительные поля сообщения: photo, document, sticker и так далее."""
        message: dict = {
            "message_id": next(self._message_ids),
            "date": 1_764_000_000,
            "chat": {"id": chat_id or user_id, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "username": username},
            **content,
        }
        if text is not None:
            message["text"] = text
        if media_group_id is not None:
            message["media_group_id"] = media_group_id
        update = {"update_id": next(self._update_ids), "message": message}
        self.updates.append(update)
        return update

    def callback(
        self, data: str, *, user_id: int = 500, message_id: int = 1001
    ) -> dict:
        """Нажатие кнопки-действия под сообщением бота message_id."""
        update = {
            "update_id": next(self._update_ids),
            "callback_query": {
                "id": f"cb{next(self._callback_ids)}",
                "from": {"id": user_id, "is_bot": False, "username": "nurlan"},
                "message": {
                    "message_id": message_id,
                    "date": 1_764_000_000,
                    "chat": {"id": user_id, "type": "private"},
                    "from": {"id": 1, "is_bot": True, "username": "receipts_bot"},
                },
                "data": data,
            },
        }
        self.updates.append(update)
        return update

    def photo(self, content: bytes, **options: object) -> dict:
        """Фото (сжатое изображение): Telegram присылает несколько размеров."""
        number = next(self._file_ids)
        small = self.add_file(f"small{number}", b"thumbnail")
        large = self.add_file(f"photo{number}", content)
        sizes = [
            {"file_id": small, "width": 90, "height": 90, "file_size": 9},
            {"file_id": large, "width": 960, "height": 1280, "file_size": len(content)},
        ]
        return self.message(photo=sizes, **options)  # type: ignore[arg-type]

    def file(
        self,
        content: bytes,
        name: str | None = "check.jpg",
        size: int | None = None,
        **options: object,
    ) -> dict:
        """Файл («документ» в терминах Telegram). `size` подменяет заявленный размер."""
        number = next(self._file_ids)
        file_id = self.add_file(f"file{number}", content)
        document: dict = {
            "file_id": file_id,
            "file_size": len(content) if size is None else size,
        }
        if name is not None:
            document["file_name"] = name
        return self.message(document=document, **options)  # type: ignore[arg-type]

    # Настройка ответов

    def add_file(self, file_id: str, content: bytes) -> str:
        self.files[file_id] = content
        return file_id

    def fail(
        self, method: str, answer: httpx.Response | Exception, times: int = 1
    ) -> None:
        self.failures.setdefault(method, []).extend([answer] * times)

    def refuse(
        self, method: str, status: int, description: str, times: int = 1, **extra: int
    ) -> None:
        body: dict = {"ok": False, "error_code": status, "description": description}
        if extra:
            body["parameters"] = extra
        self.fail(method, httpx.Response(status, json=body), times)

    def down(self, method: str = "sendMessage", times: int = 1000) -> None:
        self.fail(method, httpx.ConnectError("Telegram недоступен"), times)

    def restore(self) -> None:
        self.failures.clear()

    # Что получил Telegram

    def texts(self, chat_id: int | None = None) -> list[str]:
        return [m.text for m in self.sent if chat_id in (None, m.chat_id)]

    def count(self, method: str) -> int:
        return sum(1 for name, _ in self.calls if name == method)

    # Сам Bot API

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(f"/file/bot{self.token}/"):
            method, body = "download", {"file_path": path.rsplit("/", 1)[-1]}
        else:
            assert path.startswith(f"/bot{self.token}/"), path
            method = path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
        self.calls.append((method, body))

        queued = self.failures.get(method)
        if queued:
            answer = queued.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        if method == "download":
            return httpx.Response(200, content=self.files[body["file_path"]])
        return getattr(self, f"_{method}")(body)

    @staticmethod
    def _ok(result: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": result})

    def _getUpdates(self, body: dict) -> httpx.Response:
        offset = body.get("offset")
        if offset is not None:
            # Как настоящий Telegram: смещение подтверждает всё, что раньше него. Старые
            # убираются по одному: тест может в это время добавлять новые (сервер в потоке).
            for update in [u for u in self.updates if u["update_id"] < offset]:
                self.updates.remove(update)
        return self._ok(list(self.updates))

    def _getFile(self, body: dict) -> httpx.Response:
        file_id = body["file_id"]
        if file_id not in self.files:
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: invalid file_id",
                },
            )
        return self._ok(
            {
                "file_id": file_id,
                "file_path": f"docs/{file_id}",
                "file_size": len(self.files[file_id]),
            }
        )

    def _answerCallbackQuery(self, body: dict) -> httpx.Response:
        self.answered.append((body["callback_query_id"], body.get("text")))
        return self._ok(True)

    def _sendMessage(self, body: dict) -> httpx.Response:
        self.on_send(body)
        button = None
        actions: list[tuple[str, str]] = []
        for buttons in body.get("reply_markup", {}).get("inline_keyboard", []):
            for item in buttons:
                if "url" in item:
                    button = item["url"]
                else:
                    actions.append((item["text"], item["callback_data"]))
        if button is not None and self.reject_buttons:
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: inline keyboard button URL is invalid",
                },
            )
        self.sent.append(
            SentMessage(
                chat_id=body["chat_id"],
                text=body["text"],
                reply_to=body.get("reply_parameters", {}).get("message_id"),
                button_url=button,
                actions=actions,
            )
        )
        return self._ok({"message_id": 1000 + len(self.sent)})
