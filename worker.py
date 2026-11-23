"""Фоновый обработчик очереди распознавания (PRD §7.1, §7.3). Запуск: python worker.py.

Работает в нескольких потоках одного процесса:
- основной цикл берёт задания из очереди и отдаёт их пулу из WORKER_CONCURRENCY потоков;
- планировщик раз в секунду переносит созревшие отложенные задания в поток;
- отметка активности раз в 30 секунд подтверждает, что документы в работе не зависли.

Источник истины это PostgreSQL. Документ захватывается условным переходом «загружен» →
«распознаётся» с меткой захвата (lease); результат записывается только с ней, поэтому
запоздавший обработчик, у которого документ уже отобрали или удалили, ничего не портит.
Сообщение подтверждается (ack) после записи результата. Если запись не удалась, сообщение
остаётся неподтверждённым, и через 5 минут его заберёт другой потребитель.
"""

import logging
import os
import random
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from types import FrameType

import psycopg
import redis
from botocore.exceptions import ClientError

import maintenance
import pipeline
from config import LOG_LEVEL, WORKER_CONCURRENCY
from db import (
    claim_document,
    finish_processing,
    release_for_retry,
    save_audit,
    touch_documents,
)
from deps import job_queue, pool, storage
from jobs import Job
from logging_setup import (
    bind_log_context,
    reset_log_context,
    setup_logging,
    start_log_context,
)
from review import recheck_document
from storage import (
    ObjectNotFoundError,
    StorageUnavailableError,
    document_prefix,
    original_key,
    page_key,
)

logger = logging.getLogger(__name__)

# Попыток обработки при сбоях PostgreSQL и хранилища и паузы между ними (PRD §7.3).
MAX_ATTEMPTS = 6
RETRY_DELAYS = (10, 20, 40, 80, 160)

# Через сколько секунд простоя сообщение забирает другой потребитель (PRD §7.1).
CLAIM_IDLE_MS = 5 * 60 * 1000
CLAIM_INTERVAL = 10.0

HEARTBEAT_INTERVAL = 30.0
SCHEDULER_INTERVAL = 1.0
STOP_TIMEOUT = 60.0

FAILURE_INTERNAL = (
    "Не удалось обработать документ: внутренние сервисы недоступны. "
    "Нажмите «Распознать заново»"
)
FAILURE_GIVEN_UP = (
    "Не удалось обработать документ: обработка не завершилась. "
    "Нажмите «Распознать заново»"
)
FAILURE_NO_FILE = "Исходный файл не найден в хранилище"

# Сбои внутренних сервисов: их стоит повторить позже.
TRANSIENT_ERRORS = (StorageUnavailableError, psycopg.OperationalError)

_active_leases: set[str] = set()
_active_lock = threading.Lock()


def jitter() -> float:
    """Случайное отклонение задержки ±20% (PRD §7.3)."""
    return random.uniform(0.8, 1.2)


def send_heartbeat(leases: list[str]) -> None:
    if not leases:
        return
    with pool.connection() as conn:
        touch_documents(conn, leases)


def _finish(
    claimed_id: int,
    user_id: int,
    lease: str,
    failure: str | None,
    pages: list[tuple[int, str]],
) -> None:
    """Записывает итог обработки одной транзакцией вместе с журналом и проверками."""
    with pool.connection() as conn:
        written = finish_processing(
            conn, claimed_id, lease, failure=failure, pages=pages
        )

        if written and failure:
            save_audit(
                conn=conn,
                owner_id=user_id,
                action="processing_failed",
                document_id=claimed_id,
                actor="system",
                details={"reason": failure},
            )
        elif written:
            save_audit(
                conn=conn,
                owner_id=user_id,
                action="recognized",
                document_id=claimed_id,
                actor="system",
                details={"stub": True, "pages": len(pages)},
            )
            # Выбранный человеком тип сохраняется: у документа с типом проверки считаются.
            recheck_document(conn=conn, document_id=claimed_id, user_id=user_id)
        else:
            exists = conn.execute(
                "SELECT 1 FROM documents WHERE id = %s", (claimed_id,)
            ).fetchone()

    if written:
        logger.info(
            "документ обработан",
            extra={"stage": "stub", "document_id": claimed_id},
        )
        return

    if exists is None:
        # Документ удалили, пока его обрабатывали: страницы, которые успели записать, не нужны.
        _discard_pages(user_id, claimed_id)
    # Иначе документ отобрал другой обработчик: он пишет в те же ключи, их не трогаем.


def _discard_pages(user_id: int, document_id: int) -> None:
    try:
        storage.delete_prefix(f"{document_prefix(user_id, document_id)}pages/")
    except (StorageUnavailableError, ClientError):
        logger.warning("страницы удалённого документа не удалены")


def _render_and_store(
    user_id: int, document_id: int, file_format: str | None
) -> list[tuple[int, str]]:
    if file_format is None:
        raise pipeline.CorruptFileError("Файл повреждён")

    content = storage.get(original_key(user_id, document_id, file_format))
    rendered = pipeline.render_pages(content, file_format)

    pages = []
    for number, data in enumerate(rendered, start=1):
        key = page_key(user_id, document_id, number, original=True)
        storage.put(key, data, "image/png")
        pages.append((number, key))

    return pages


def _retry_or_fail(document_id: int, user_id: int, lease: str, attempts: int) -> None:
    """Сбой внутреннего сервиса: документ возвращается в очередь с задержкой, а после
    шестой попытки становится «ошибкой обработки»."""
    if attempts >= MAX_ATTEMPTS:
        _finish(document_id, user_id, lease, FAILURE_INTERNAL, [])
        return

    delay = RETRY_DELAYS[attempts - 1] * jitter()

    with pool.connection() as conn:
        released = release_for_retry(conn, document_id, lease, delay)

    if released:
        # Не вышло (Redis недоступен): документ и так «загружен» с отложенным временем,
        # его подберёт задача возврата.
        job_queue.schedule(document_id, attempt=attempts + 1, delay_seconds=delay)

    logger.warning(
        "обработка отложена",
        extra={"stage": "retry", "document_id": document_id},
    )


def handle_job(job: Job) -> None:
    """Обрабатывает одно задание: захват, обработка, запись итога, подтверждение."""
    token = start_log_context(
        request_id=job.request_id, job_id=job.message_id, document_id=job.document_id
    )
    try:
        try:
            with pool.connection() as conn:
                claimed = claim_document(conn, job.document_id)
        except psycopg.OperationalError:
            # Базы нет: сообщение остаётся неподтверждённым и вернётся через XAUTOCLAIM.
            logger.warning("не удалось взять документ: база недоступна")
            return

        if claimed is None:
            # Уже обработан, удалён или в работе у другого обработчика (PRD §7.1).
            _ack(job)
            return

        bind_log_context(user_id=claimed.user_id)

        with _active_lock:
            _active_leases.add(claimed.lease)
        try:
            _process(
                claimed.id,
                claimed.user_id,
                claimed.lease,
                claimed.file_format,
                claimed.attempts,
            )
        finally:
            with _active_lock:
                _active_leases.discard(claimed.lease)

        _ack(job)
    finally:
        reset_log_context(token)


def _process(
    document_id: int,
    user_id: int,
    lease: str,
    file_format: str | None,
    attempts: int,
) -> None:
    if attempts > MAX_ATTEMPTS:
        # Документ брали в работу больше шести раз, и ни разу не дошло до результата:
        # скорее всего, он убивает обработчик. Больше не пробуем.
        _finish(document_id, user_id, lease, FAILURE_GIVEN_UP, [])
        return

    try:
        pages = _render_and_store(user_id, document_id, file_format)
    except pipeline.CorruptFileError as error:
        _finish(document_id, user_id, lease, str(error), [])
        return
    except ObjectNotFoundError:
        _finish(document_id, user_id, lease, FAILURE_NO_FILE, [])
        return
    except TRANSIENT_ERRORS:
        _retry_or_fail(document_id, user_id, lease, attempts)
        return

    try:
        _finish(document_id, user_id, lease, None, pages)
    except psycopg.OperationalError:
        _retry_or_fail(document_id, user_id, lease, attempts)


def _ack(job: Job) -> None:
    try:
        job_queue.ack(job.message_id)
    except redis.RedisError:
        # Задание доставят ещё раз, и второй захват не удастся: это безвредно.
        logger.warning("задание не подтверждено: Redis недоступен")


class Worker:
    def __init__(
        self,
        consumer: str,
        concurrency: int,
        poll_interval: float = 0.5,
        handler: Callable[[Job], None] = handle_job,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
    ) -> None:
        self.consumer = consumer
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.handler = handler
        self.heartbeat_interval = heartbeat_interval
        self._stopping = threading.Event()

    def stop(self) -> None:
        """Перестаёт брать задания; текущие дорабатываются (до STOP_TIMEOUT)."""
        self._stopping.set()

    def _every(self, interval: float, action: Callable[[], None], what: str) -> None:
        while not self._stopping.wait(interval):
            try:
                action()
            except (
                redis.RedisError,
                psycopg.Error,
                StorageUnavailableError,
                ClientError,
            ):
                logger.warning(f"{what}: сбой, повтор позже")

    def _daily(self) -> None:
        """Ежедневная очистка: при запуске и затем раз в сутки."""
        while True:
            try:
                maintenance.delete_expired_tokens()
                maintenance.delete_orphan_objects()
            except (
                redis.RedisError,
                psycopg.Error,
                StorageUnavailableError,
                ClientError,
            ):
                logger.warning("ежедневная очистка: сбой, повтор через сутки")
            if self._stopping.wait(maintenance.DAILY_INTERVAL):
                return

    def _beat(self) -> None:
        with _active_lock:
            leases = list(_active_leases)
        send_heartbeat(leases)

    def run(self) -> None:
        self._wait_for_queue()
        executor = ThreadPoolExecutor(self.concurrency, thread_name_prefix="job")
        helpers = [
            threading.Thread(
                target=self._every,
                args=(SCHEDULER_INTERVAL, job_queue.move_due, "планировщик"),
                daemon=True,
            ),
            threading.Thread(
                target=self._every,
                args=(self.heartbeat_interval, self._beat, "отметка активности"),
                daemon=True,
            ),
        ]
        helpers += [
            threading.Thread(
                target=self._every,
                args=(
                    maintenance.REQUEUE_INTERVAL,
                    maintenance.requeue_stale,
                    "возврат зависших документов",
                ),
                daemon=True,
            ),
            threading.Thread(target=self._daily, daemon=True),
        ]
        for thread in helpers:
            thread.start()

        running: set[Future[None]] = set()
        last_claim = 0.0

        while not self._stopping.is_set():
            running = {future for future in running if not future.done()}
            free = self.concurrency - len(running)

            if free <= 0:
                self._stopping.wait(self.poll_interval)
                continue

            try:
                batch: list[Job] = []
                if time.monotonic() - last_claim >= CLAIM_INTERVAL:
                    batch += job_queue.autoclaim(self.consumer, CLAIM_IDLE_MS, free)
                    last_claim = time.monotonic()
                if len(batch) < free:
                    batch += job_queue.read(self.consumer, free - len(batch))
            except redis.RedisError:
                logger.warning("очередь недоступна, повтор позже")
                self._stopping.wait(2.0)
                continue

            for job in batch:
                future = executor.submit(self.handler, job)
                future.add_done_callback(_log_failure)
                running.add(future)

            if not batch:
                self._stopping.wait(self.poll_interval)

        logger.info("остановка: дорабатываю документы в работе")
        wait(running, timeout=STOP_TIMEOUT)
        executor.shutdown(wait=False, cancel_futures=True)

    def _wait_for_queue(self) -> None:
        """Ждёт, пока доступны Redis (группа очереди) и хранилище (бакет): без них брать
        задания рано. Бакет создаёт и api, но worker может подняться раньше него."""
        while not self._stopping.is_set():
            try:
                job_queue.ensure_group()
                storage.ensure_bucket()
                return
            except (redis.RedisError, StorageUnavailableError, ClientError):
                logger.warning("Redis или хранилище недоступны, жду")
                self._stopping.wait(2.0)


def _log_failure(future: "Future[None]") -> None:
    error = future.exception()
    if error is not None:
        logger.error("необработанная ошибка задания", exc_info=error)


def wait_for_schema(timeout: float = 120.0) -> None:
    """Миграции выполняет api при запуске: worker ждёт, пока появится нужная колонка."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with pool.connection() as conn:
                ready = conn.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'documents' AND column_name = 'processing_lease'"
                ).fetchone()
            if ready is not None:
                return
        except psycopg.OperationalError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError("схема базы не готова: миграции не выполнены")
        time.sleep(2.0)


def main() -> int:
    setup_logging(service="worker", level=LOG_LEVEL)
    # Потоки заданий и служебные потоки берут соединения из общего пула.
    pool.resize(min_size=1, max_size=WORKER_CONCURRENCY + 6)
    pool.open(wait=True, timeout=60)
    wait_for_schema()

    worker = Worker(
        consumer=f"{socket.gethostname()}-{os.getpid()}", concurrency=WORKER_CONCURRENCY
    )

    def on_signal(signum: int, frame: FrameType | None) -> None:
        worker.stop()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)

    logger.info("worker запущен", extra={"stage": "start"})
    worker.run()
    pool.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
