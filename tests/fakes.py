"""Подмены внешних сервисов распознавания для тестов: luna6 и OpenAI не вызываются, ответы
задаёт тест."""

from collections.abc import Callable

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
