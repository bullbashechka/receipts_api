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
from typing import Any

import psycopg
import redis
from botocore.exceptions import ClientError

import maintenance
import notifications
import pipeline
from config import LOG_LEVEL, WORKER_CONCURRENCY
from db import (
    ClaimedDocument,
    RecognizedDocument,
    claim_document,
    finish_processing,
    lock_user_recognition_results,
    release_for_retry,
    save_audit,
    save_result_notification,
    touch_documents,
)
from deps import (
    job_queue,
    llm_client,
    luna6_client,
    parse_cache,
    pool,
    storage,
    wait_for_schema,
)
from jobs import Job
from logging_setup import (
    bind_log_context,
    reset_log_context,
    setup_logging,
    start_log_context,
)
from review import recheck_after_recognition, recheck_dependents
from storage import ObjectNotFoundError, StorageUnavailableError, document_prefix
from tesseract import TesseractUnavailableError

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
TRANSIENT_ERRORS = (
    StorageUnavailableError,
    psycopg.OperationalError,
    TesseractUnavailableError,
)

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
    claimed: ClaimedDocument,
    *,
    failure: str | None = None,
    page_count: int | None = None,
    recognized: RecognizedDocument | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Записывает итог обработки одной транзакцией вместе с журналом и проверками."""
    document_id, user_id = claimed.id, claimed.user_id

    with pool.connection() as conn:
        lock_user_recognition_results(conn, user_id)
        written = finish_processing(
            conn,
            document_id,
            claimed.lease,
            failure=failure,
            page_count=page_count,
            recognized=recognized,
        )

        if not written:
            exists = conn.execute(
                "SELECT 1 FROM documents WHERE id = %s", (document_id,)
            ).fetchone()
        else:
            if failure:
                save_audit(
                    conn=conn,
                    owner_id=user_id,
                    action="processing_failed",
                    document_id=document_id,
                    actor="system",
                    details={"reason": failure},
                )
            else:
                save_audit(
                    conn=conn,
                    owner_id=user_id,
                    action="recognized",
                    document_id=document_id,
                    actor="system",
                    details={**(details or {}), "run_number": claimed.run_number},
                )
                # Выбранный человеком тип сохраняется: у документа с типом проверки
                # считаются.
                recheck_after_recognition(
                    conn=conn, document_id=document_id, user_id=user_id
                )
                # Более поздняя копия могла закончить раньше и не найти этот документ.
                recheck_dependents(conn=conn, document_id=document_id, user_id=user_id)
            # Уведомление появляется в той же транзакции, что и новый статус.
            save_result_notification(
                conn, document_id, "failed" if failure else "recognized"
            )

    if written:
        logger.info(
            "документ обработан",
            extra={"stage": "recognition", "document_id": document_id},
        )
        return

    if exists is None:
        # Документ удалили, пока его обрабатывали: страницы, которые успели записать, не нужны.
        _discard_pages(user_id, document_id)
    # Иначе документ отобрал другой обработчик: он пишет в те же ключи, их не трогаем.


def _discard_pages(user_id: int, document_id: int) -> None:
    try:
        storage.delete_prefix(f"{document_prefix(user_id, document_id)}pages/")
    except (StorageUnavailableError, ClientError):
        logger.warning("страницы удалённого документа не удалены")


def _retry_or_fail(claimed: ClaimedDocument) -> None:
    """Сбой внутреннего сервиса: документ возвращается в очередь с задержкой, а после
    шестой попытки становится «ошибкой обработки»."""
    attempts = claimed.attempts
    if attempts >= MAX_ATTEMPTS:
        _finish(claimed, failure=FAILURE_INTERNAL)
        return

    delay = RETRY_DELAYS[attempts - 1] * jitter()

    with pool.connection() as conn:
        released = release_for_retry(conn, claimed.id, claimed.lease, delay)

    if released:
        # Не вышло (Redis недоступен): документ и так «загружен» с отложенным временем,
        # его подберёт задача возврата.
        job_queue.schedule(claimed.id, attempt=attempts + 1, delay_seconds=delay)

    logger.warning(
        "обработка отложена",
        extra={"stage": "retry", "document_id": claimed.id},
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
            _process(claimed)
        finally:
            with _active_lock:
                _active_leases.discard(claimed.lease)

        _ack(job)
    finally:
        reset_log_context(token)


def _process(claimed: ClaimedDocument) -> None:
    if claimed.attempts > MAX_ATTEMPTS:
        # Документ брали в работу больше шести раз, и ни разу не дошло до результата:
        # скорее всего, он убивает обработчик. Больше не пробуем.
        _finish(claimed, failure=FAILURE_GIVEN_UP)
        return

    try:
        outcome = pipeline.run(
            claimed,
            pool=pool,
            storage=storage,
            luna6=luna6_client,
            llm=llm_client,
            cache=parse_cache,
        )
        if isinstance(outcome, pipeline.Failed):
            _finish(claimed, failure=outcome.reason, page_count=outcome.page_count)
        else:
            _finish(
                claimed,
                page_count=outcome.page_count,
                recognized=outcome.document,
                details=outcome.details,
            )
    except pipeline.CorruptFileError as error:
        _finish(claimed, failure=str(error))
    except ObjectNotFoundError:
        _finish(claimed, failure=FAILURE_NO_FILE)
    except pipeline.LeaseLostError:
        # Документ удалили или забрал другой обработчик: писать нечего.
        _discard_if_deleted(claimed)
    except TRANSIENT_ERRORS:
        _retry_or_fail(claimed)


def _discard_if_deleted(claimed: ClaimedDocument) -> None:
    with pool.connection() as conn:
        exists = conn.execute(
            "SELECT 1 FROM documents WHERE id = %s", (claimed.id,)
        ).fetchone()
    if exists is None:
        _discard_pages(claimed.user_id, claimed.id)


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

    def _every(self, interval: float, action: Callable[[], object], what: str) -> None:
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
                maintenance.delete_expired_link_codes()
                maintenance.delete_old_telegram_updates()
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
            threading.Thread(
                target=self._every,
                args=(
                    notifications.SEND_INTERVAL,
                    notifications.send_due,
                    "отправка уведомлений",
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


def main() -> int:
    setup_logging(service="worker", level=LOG_LEVEL)
    # Потоки заданий и служебные потоки берут соединения из общего пула.
    pool.resize(min_size=1, max_size=WORKER_CONCURRENCY + 7)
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
