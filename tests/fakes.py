"""Подмены внешних сервисов распознавания для тестов: luna6 и OpenAI не вызываются, ответы
задаёт тест."""

from collections.abc import Callable, Mapping, Sequence

import llm as llm_module
from llm import Classification, Extraction, LLMError
from luna6 import Luna6Error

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
