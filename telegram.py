"""Клиент Telegram Bot API (PRD §6.2, §7.3, §7.4).

Синхронный: бот и worker работают в потоках. Повторы и автомат защиты общие с другими
внешними сервисами (resilience.py): повторяются таймаут, обрыв соединения, 429 (не раньше
`retry_after`) и 5xx. `getUpdates` не повторяется и не проходит через автомат защиты: long
polling сам повторяет запрос с задержкой.

Токен бота входит в адрес каждого запроса. Адреса не пишутся в лог (httpx в логах заглушён),
а в тексты исключений этого модуля попадают только код и описание ответа Telegram.
"""

import html
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

import httpx

from resilience import (
    CircuitBreaker,
    CircuitOpenError,
    Deadline,
    ServiceHTTPError,
    call_with_retries,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Паузы между попытками: три попытки (PRD §7.3).
RETRY_DELAYS = (1.0, 2.0)

# Таймаут обычного запроса. У getUpdates он длиннее на время ожидания обновлений.
REQUEST_TIMEOUT = 20.0

OPEN_IN_APP = "Открыть в веб-приложении"


class TelegramError(ServiceHTTPError):
    """Bot API ответил ошибкой."""

    def __init__(
        self, status: int, description: str = "", retry_after: float | None = None
    ) -> None:
        super().__init__(status, retry_after)
        self.description = description
        self.args = (f"Telegram {status}: {description}",)

    @property
    def is_undeliverable(self) -> bool:
        """Сообщение в этот чат не доставить никогда: бота заблокировали или чата нет."""
        return self.status == 403 or (
            self.status == 400 and "chat not found" in self.description.lower()
        )

    @property
    def is_button_rejected(self) -> bool:
        """Telegram не принял inline-кнопку (например, адрес в локальной сети)."""
        return self.status == 400 and "button" in self.description.lower()


class FileTooLargeError(Exception):
    """Файл из Telegram больше допустимого размера."""


# Всё, чем может закончиться обращение к Bot API: ошибка ответа, сеть, открытый автомат
# защиты и исчерпанный бюджет времени.
TELEGRAM_FAILURES = (TelegramError, httpx.HTTPError, CircuitOpenError, TimeoutError)


def _result_of(response: httpx.Response) -> Any:
    try:
        body = response.json()
    except ValueError:
        body = None

    if not isinstance(body, dict):
        if response.status_code >= 400:
            raise TelegramError(response.status_code, "ответ без описания")
        raise TelegramError(502, "ответ не похож на ответ Bot API")

    if body.get("ok") is True and response.status_code < 400:
        return body.get("result")

    parameters = body.get("parameters")
    retry_after = (
        parameters.get("retry_after") if isinstance(parameters, dict) else None
    )
    code = body.get("error_code")
    status = code if isinstance(code, int) else response.status_code
    raise TelegramError(
        status if status >= 400 else 502,
        str(body.get("description", "")),
        float(retry_after) if isinstance(retry_after, (int, float)) else None,
    )


class TelegramClient:
    def __init__(
        self,
        token: str,
        base_url: str,
        breaker: CircuitBreaker | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        delays: Sequence[float] = RETRY_DELAYS,
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        self._token = token
        self._api = f"{base_url.rstrip('/')}/bot{token}"
        self._files = f"{base_url.rstrip('/')}/file/bot{token}"
        self._breaker = breaker
        self._sleep = sleep
        self._delays = delays
        self._timeout = timeout
        self._http = httpx.Client(transport=transport, timeout=timeout)

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    @property
    def breaker(self) -> CircuitBreaker | None:
        return self._breaker

    def close(self) -> None:
        self._http.close()

    def _post(
        self, method: str, body: dict[str, Any], timeout: float | None = None
    ) -> Any:
        response = self._http.post(
            f"{self._api}/{method}", json=body, timeout=timeout or self._timeout
        )
        return _result_of(response)

    def _guarded(
        self,
        operation: Callable[[], T],
        *,
        retry: bool = True,
        deadline: Deadline | None = None,
    ) -> T:
        return call_with_retries(
            operation,
            delays=self._delays if retry else (),
            deadline=deadline,
            breaker=self._breaker,
            sleep=self._sleep,
        )

    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        """Новые сообщения боту. Ждёт их до `timeout` секунд. Подтверждает Telegram всё,
        что раньше `offset`."""
        body: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            body["offset"] = offset
        result = self._post("getUpdates", body, timeout=timeout + self._timeout)
        if not isinstance(result, list):
            raise TelegramError(502, "список обновлений не получен")
        return result

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        link: str | None = None,
        link_as_button: bool = False,
        actions: Sequence[tuple[str, str]] = (),
        retry: bool = True,
        deadline: Deadline | None = None,
    ) -> int | None:
        """Отправляет сообщение с разметкой HTML (значения в `text` уже экранированы).
        Ссылка идёт кнопкой или текстом; отклонённую кнопку заменяет ссылка в тексте.
        `actions` это кнопки-действия (текст, callback_data) первым рядом: адрес им не нужен,
        поэтому они остаются и тогда, когда ссылка идёт текстом. Возвращает номер сообщения в
        чате (на него потом можно ответить)."""
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_to is not None:
            body["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        with_link_in_text = body | (
            {"text": f"{text}\n\n{OPEN_IN_APP}:\n{html.escape(link, quote=False)}"}
            if link is not None
            else {}
        )

        def send(payload: dict[str, Any]) -> int | None:
            result = self._guarded(
                lambda: self._post("sendMessage", payload),
                retry=retry,
                deadline=deadline,
            )
            message_id = result.get("message_id") if isinstance(result, dict) else None
            return message_id if isinstance(message_id, int) else None

        rows: list[list[dict[str, str]]] = []
        if actions:
            rows.append(
                [{"text": label, "callback_data": data} for label, data in actions]
            )
        if rows:
            with_link_in_text |= {"reply_markup": {"inline_keyboard": rows}}

        if link is None or not link_as_button:
            return send(with_link_in_text)

        button = {
            "inline_keyboard": [*rows, [{"text": OPEN_IN_APP, "url": link}]],
        }
        try:
            return send(body | {"reply_markup": button})
        except TelegramError as error:
            if not error.is_button_rejected:
                raise
            logger.warning(
                "Telegram не принял кнопку, ссылка отправлена текстом",
                extra={"external_service": "telegram", "stage": "send"},
            )
            return send(with_link_in_text)

    def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        """Ответ на нажатие кнопки: без него у человека крутятся часики на кнопке. Без
        повторов: ответ нужен сразу, через несколько секунд Telegram его уже не примет."""
        body: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            body["text"] = text
        self._guarded(lambda: self._post("answerCallbackQuery", body), retry=False)

    def fetch_file(self, file_id: str, *, limit: int) -> bytes:
        """Содержимое файла сообщения: getFile и скачивание, всё вместе до трёх попыток.
        `FileTooLargeError`, если файл больше `limit` байт."""

        def attempt() -> bytes:
            info = self._post("getFile", {"file_id": file_id})
            if not isinstance(info, dict) or not info.get("file_path"):
                raise TelegramError(502, "getFile не вернул путь к файлу")
            if info.get("file_size", 0) > limit:
                raise FileTooLargeError(file_id)
            return self._download(str(info["file_path"]), limit)

        return self._guarded(attempt)

    def _download(self, file_path: str, limit: int) -> bytes:
        url = f"{self._files}/{file_path.lstrip('/')}"
        with self._http.stream("GET", url) as response:
            if response.status_code >= 400:
                raise TelegramError(response.status_code, "файл не скачивается")
            content = bytearray()
            for chunk in response.iter_bytes():
                content += chunk
                if len(content) > limit:
                    raise FileTooLargeError(file_path)
        return bytes(content)
