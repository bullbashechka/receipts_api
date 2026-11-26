"""Основной OCR: модель luna6 по OpenAI-совместимому API Chat Completions (PRD §6.5).

Клиент синхронный: worker работает в потоках. Любой отказ (ошибка соединения, таймаут,
ответ с ошибкой, пустой или не тот формат, открытый автомат защиты, исчерпанный бюджет
времени) превращается в `Luna6Error`: вызывающий код в этом случае распознаёт страницу
запасным Tesseract. Повторы и автомат защиты общие, см. resilience.py.
"""

import base64
import logging
import time
from collections.abc import Callable, Sequence

import httpx

from handwriting import CLOSE, OPEN
from resilience import (
    CircuitBreaker,
    CircuitOpenError,
    Deadline,
    ServiceHTTPError,
    call_with_retries,
    check_status,
)

logger = logging.getLogger(__name__)

# Инструкция фиксирована (PRD §6.5): вернуть весь текст страницы построчно без комментариев.
# Таблица пишется по строке таблицы на строку, ячейки через « | »: иначе пробел разделял бы
# и ячейки, и разряды числа («Итого 87 79 550,00»), и ни модель разбора, ни поиск значения
# в тексте не знали бы, где кончается одно число и начинается другое.
INSTRUCTION = (
    "Распознай весь текст на изображении страницы и верни его построчно, без комментариев, "
    "пояснений и разметки Markdown. Сохраняй порядок строк, числа, даты и знаки как на "
    "странице. Таблицу пиши так: одна строка таблицы на одной строке текста, ячейки "
    "разделены знаком « | », пустая ячейка остаётся пустой между разделителями. Заголовок "
    "таблицы пиши так же. "
    f"Если фрагмент написан от руки, заключи его в метки {OPEN} и "
    f"{CLOSE}, например: {OPEN}Иванов И.И.{CLOSE}. "
    "Печатный текст метками не отмечай."
)

# Паузы между попытками: три попытки (PRD §7.3).
RETRY_DELAYS = (1.0, 2.0)


class Luna6Error(Exception):
    """luna6 не дала текст страницы: нужен резервный OCR."""


def _endpoint(api_url: str) -> str:
    base = api_url.rstrip("/")
    return base if base.endswith("/chat/completions") else f"{base}/chat/completions"


def _text_of(response: httpx.Response) -> str:
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise Luna6Error(
            "ответ luna6 не соответствует формату Chat Completions"
        ) from None

    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    if not isinstance(content, str) or not content.strip():
        raise Luna6Error("ответ luna6 пустой")

    return content.strip("\n")


class Luna6Client:
    def __init__(
        self,
        api_url: str,
        api_key: str,
        model: str,
        timeout: float,
        breaker: CircuitBreaker | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        delays: Sequence[float] = RETRY_DELAYS,
    ) -> None:
        self._url = _endpoint(api_url) if api_url else ""
        self._key = api_key
        self._model = model
        self._timeout = timeout
        self._breaker = breaker
        self._sleep = sleep
        self._delays = delays
        self._http = httpx.Client(transport=transport, timeout=timeout)

    @property
    def enabled(self) -> bool:
        return bool(self._url and self._key and self._model)

    def close(self) -> None:
        self._http.close()

    def recognize(self, png: bytes, deadline: Deadline | None = None) -> str:
        """Текст страницы. `Luna6Error`, если получить его не удалось."""
        if not self.enabled:
            raise Luna6Error("luna6 не настроена")

        body = {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": INSTRUCTION},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + base64.b64encode(png).decode()
                            },
                        },
                    ],
                }
            ],
        }
        headers = {"Authorization": f"Bearer {self._key}"}

        def attempt() -> httpx.Response:
            timeout = self._timeout
            if deadline is not None:
                # Запрос не должен выходить за бюджет времени документа.
                timeout = max(0.05, min(timeout, deadline.remaining()))
            response = self._http.post(
                self._url, json=body, headers=headers, timeout=timeout
            )
            check_status(response)
            return response

        started = time.monotonic()
        try:
            response = call_with_retries(
                attempt,
                delays=self._delays,
                deadline=deadline,
                breaker=self._breaker,
                sleep=self._sleep,
            )
        except CircuitOpenError:
            raise Luna6Error("автомат защиты luna6 открыт") from None
        except ServiceHTTPError as error:
            raise Luna6Error(f"luna6 ответила {error.status}") from None
        except TimeoutError:
            raise Luna6Error("бюджет времени на распознавание исчерпан") from None
        except httpx.HTTPError as error:
            raise Luna6Error(f"luna6 недоступна: {type(error).__name__}") from None

        logger.info(
            "luna6 распознала страницу",
            extra={
                "external_service": "luna6",
                "stage": "ocr",
                "duration_ms": round((time.monotonic() - started) * 1000, 1),
            },
        )
        return _text_of(response)
