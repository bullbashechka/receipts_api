"""Повторы и circuit breaker для внешних сервисов: luna6 и OpenAI (PRD §7.3, §7.4).

Повторяются только временные ошибки: таймаут, ошибка соединения, ответы 429 и 5xx. Остальные
4xx не повторяются и не считаются неудачей сервиса (он ответил). Ко всем паузам добавляется
случайное отклонение ±20%, пауза не меньше `Retry-After`, а бюджет времени на документ
(`Deadline`) обрывает повторы, когда следующая пауза в него не помещается.

Автомат защиты считает каждую неудачную попытку запроса: пять подряд открывают его на
30 секунд, пока он открыт, запросы не выполняются и вызывающий код сразу берёт резервный
компонент. Состояние лежит в Redis (`cb:<сервис>`) и общее для всех процессов, при
недоступном Redis каждый процесс ведёт его у себя.
"""

import logging
import random
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol, TypeVar

import httpx
import redis

logger = logging.getLogger(__name__)

T = TypeVar("T")

FAILURES_TO_OPEN = 5
OPEN_SECONDS = 30.0
# Пробный запрос, чей процесс умер, не должен держать автомат полуоткрытым вечно.
PROBE_TTL_SECONDS = 60
# Устаревший счётчик неудач в Redis не живёт дольше этого времени.
STATE_TTL_SECONDS = 3600

JITTER = 0.2


class ServiceHTTPError(Exception):
    """Внешний сервис ответил кодом ошибки."""

    def __init__(self, status: int, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class CircuitOpenError(Exception):
    """Автомат сервиса открыт: запрос не выполнялся."""

    def __init__(self, service: str) -> None:
        super().__init__(f"circuit breaker {service} открыт")
        self.service = service


def check_status(response: httpx.Response) -> None:
    """Превращает ответ с кодом ошибки в `ServiceHTTPError` (с учётом `Retry-After`)."""
    if response.status_code < 400:
        return

    retry_after: float | None = None
    header = response.headers.get("Retry-After")
    if header is not None:
        try:
            retry_after = max(0.0, float(header))
        except ValueError:
            retry_after = None

    raise ServiceHTTPError(response.status_code, retry_after)


def is_transient(error: BaseException) -> bool:
    """Временная ошибка: стоит повторить и считать неудачей сервиса."""
    if isinstance(error, ServiceHTTPError):
        return error.status == 429 or error.status >= 500
    return isinstance(error, httpx.TransportError)


class Deadline:
    """Бюджет времени на этап документа (PRD §7.5): по его исчерпании включается резервный
    компонент, даже если попытки ещё остались."""

    def __init__(
        self, seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0


# --- состояние автомата ---


class _Store(Protocol):
    def read(self) -> tuple[int, float]: ...

    def add_failure(self) -> int: ...

    def open_until(self, until: float) -> None: ...

    def reset(self) -> None: ...

    def take_probe(self, now: float) -> bool: ...

    def drop_probe(self) -> None: ...


class _LocalStore:
    """Состояние в памяти процесса: запасной вариант на время недоступности Redis."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_until = 0.0
        self._probe_until = 0.0

    def read(self) -> tuple[int, float]:
        with self._lock:
            return self._failures, self._opened_until

    def add_failure(self) -> int:
        with self._lock:
            self._failures += 1
            return self._failures

    def open_until(self, until: float) -> None:
        with self._lock:
            self._opened_until = until
            self._probe_until = 0.0

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_until = 0.0
            self._probe_until = 0.0

    def take_probe(self, now: float) -> bool:
        with self._lock:
            if now < self._probe_until:
                return False
            self._probe_until = now + PROBE_TTL_SECONDS
            return True

    def drop_probe(self) -> None:
        with self._lock:
            self._probe_until = 0.0


class _RedisStore:
    def __init__(self, client: Any, service: str) -> None:
        self._client = client
        self._key = f"cb:{service}"
        self._probe_key = f"cb:{service}:probe"

    def read(self) -> tuple[int, float]:
        failures, opened_until = self._client.hmget(
            self._key, "failures", "opened_until"
        )
        return int(failures or 0), float(opened_until or 0)

    def add_failure(self) -> int:
        failures = int(self._client.hincrby(self._key, "failures", 1))
        self._client.expire(self._key, STATE_TTL_SECONDS)
        return failures

    def open_until(self, until: float) -> None:
        self._client.hset(self._key, "opened_until", until)
        self._client.expire(self._key, STATE_TTL_SECONDS)
        self._client.delete(self._probe_key)

    def reset(self) -> None:
        self._client.delete(self._key, self._probe_key)

    def take_probe(self, now: float) -> bool:
        return bool(
            self._client.set(self._probe_key, "1", nx=True, ex=PROBE_TTL_SECONDS)
        )

    def drop_probe(self) -> None:
        self._client.delete(self._probe_key)


class CircuitBreaker:
    """Автомат защиты одного сервиса: закрыт → открыт → полуоткрыт → закрыт."""

    def __init__(
        self,
        service: str,
        client: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.service = service
        self._clock = clock
        self._local = _LocalStore()
        self._remote: _Store | None = _RedisStore(client, service) if client else None

    def _run(self, operation: Callable[[_Store], T]) -> T:
        """Выполняет операцию над общим состоянием, а при сбое Redis над локальным."""
        if self._remote is not None:
            try:
                return operation(self._remote)
            except redis.RedisError:
                pass
        return operation(self._local)

    @property
    def state(self) -> str:
        """`closed`, `open` или `half_open`. Ничего не меняет."""
        _, opened_until = self._run(lambda store: store.read())
        if opened_until == 0:
            return "closed"
        return "open" if self._clock() < opened_until else "half_open"

    def allow(self) -> bool:
        """Можно ли выполнять запрос. В полуоткрытом состоянии пропускает ровно один пробный."""
        _, opened_until = self._run(lambda store: store.read())
        if opened_until == 0:
            return True
        now = self._clock()
        if now < opened_until:
            return False

        if self._run(lambda store: store.take_probe(now)):
            self._log("полуоткрыт")
            return True
        return False

    def success(self) -> None:
        failures, opened_until = self._run(lambda store: store.read())
        if failures == 0 and opened_until == 0:
            return

        self._run(lambda store: store.reset())
        if opened_until != 0:
            self._log("закрыт")

    def failure(self) -> None:
        _, opened_until = self._run(lambda store: store.read())
        now = self._clock()

        if opened_until != 0:
            if now >= opened_until:
                # Неудачный пробный запрос: снова открываем на 30 секунд.
                self._open(now)
            # Пока автомат открыт, запоздавшие неудачи уже идущих запросов не считаются.
            return

        failures = self._run(lambda store: store.add_failure())
        if failures >= FAILURES_TO_OPEN:
            self._open(now)

    def _open(self, now: float) -> None:
        self._run(lambda store: store.open_until(now + OPEN_SECONDS))
        self._log("открыт")

    def _log(self, state: str) -> None:
        logger.warning(
            f"circuit breaker {self.service}: {state}",
            extra={"external_service": self.service, "stage": "circuit_breaker"},
        )


def call_with_retries(
    operation: Callable[[], T],
    *,
    delays: Sequence[float],
    deadline: Deadline | None = None,
    breaker: CircuitBreaker | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[float, float], float] = random.uniform,
) -> T:
    """Вызывает операцию, повторяя временные ошибки с паузами `delays` (попыток на одну больше).

    Бросает последнюю ошибку, когда попытки или бюджет времени кончились, `CircuitOpenError`,
    если автомат закрыл сервис, и `TimeoutError`, если бюджет исчерпан до первой попытки."""
    attempt = 0

    while True:
        if deadline is not None and deadline.expired:
            raise TimeoutError("бюджет времени исчерпан")
        if breaker is not None and not breaker.allow():
            raise CircuitOpenError(breaker.service)

        try:
            result = operation()
        except Exception as error:
            if not is_transient(error):
                if breaker is not None and isinstance(error, ServiceHTTPError):
                    # Сервис ответил, просто отказал в запросе: это не его сбой.
                    breaker.success()
                raise

            if breaker is not None:
                breaker.failure()
            if attempt >= len(delays):
                raise

            delay = delays[attempt] * rng(1 - JITTER, 1 + JITTER)
            if isinstance(error, ServiceHTTPError) and error.retry_after is not None:
                delay = max(delay, error.retry_after)
            if deadline is not None and delay >= deadline.remaining():
                raise

            sleep(delay)
            attempt += 1
            continue

        if breaker is not None:
            breaker.success()
        return result
