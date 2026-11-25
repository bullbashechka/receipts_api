"""Telegram-бот: long polling, привязка и команды (PRD §6.2, §7.2). Запуск: python bot.py.

Работает в одном экземпляре: Telegram отдаёт обновления бота только одному получателю.
Обновления обрабатываются по одному. Обработанный update_id и смещение записываются в одной
транзакции с тем, что сделано (привязка, документ, ответ), поэтому после перезапуска
сообщения не обрабатываются дважды. Ответ сначала записывается в outbox, затем
отправляется: перезапуск между записью и отправкой его не теряет.

Если PostgreSQL недоступен, смещение не сдвигается и Telegram присылает те же сообщения
снова (он хранит их до суток).
"""

import logging
import random
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import FrameType
from typing import Any, TypeGuard

import psycopg
import redis

import deps
import linking
import notifications
import telegram_texts
from config import LOG_LEVEL, METRICS_PORT
from db import (
    RegistryFilter,
    TelegramLink,
    fetch_bot_offset,
    fetch_documents,
    fetch_telegram_link_by_telegram_id,
    get_user_by_id,
    is_update_processed,
    save_bot_offset,
    save_reply,
    save_telegram_update,
)
from deps import job_queue, pool, wait_for_schema
from intake import (
    ERROR_TOO_BIG,
    MAX_FILE_BYTES,
    AcceptResult,
    accept_file,
    enqueue_created,
)
from logging_setup import (
    bind_log_context,
    reset_log_context,
    setup_logging,
    start_log_context,
)
from telegram import TELEGRAM_FAILURES, FileTooLargeError

logger = logging.getLogger(__name__)

# Сколько Telegram ждёт новых сообщений в одном запросе getUpdates.
POLL_TIMEOUT = 30
# Наибольшая пауза после сбоя getUpdates: 1, 2, 4, 8, 16, 30 секунд.
MAX_ERROR_DELAY = 30.0
# Сколько /health считает бота живым после последнего успешного getUpdates.
STALE_AFTER = 120.0
# Не чаще одного ответа за это время в чат, которому нечего ответить по существу.
NOTICE_PERIOD = 60

STATUS_COUNT = 5

Message = dict[str, Any]


@dataclass(frozen=True)
class Attachment:
    """Файл сообщения: фото или «документ» Telegram. У фото имени нет."""

    file_id: str
    file_size: int | None
    file_name: str | None


def jitter() -> float:
    """Случайное отклонение паузы ±20% (PRD §7.3)."""
    return random.uniform(0.8, 1.2)


class Health:
    """Живость бота: был ли успешный getUpdates за последние две минуты."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._last: float | None = None

    def success(self) -> None:
        self._last = self._clock()

    def ok(self) -> bool:
        return self._last is not None and self._clock() - self._last <= STALE_AFTER


class Chat:
    """Ответы в чат того сообщения, которое сейчас обрабатывается. Пишет их в outbox
    внутри транзакции и запоминает номера, чтобы отправить после коммита."""

    def __init__(self, conn: psycopg.Connection, update_id: int, message: Message):
        self.conn = conn
        self.update_id = update_id
        self.chat_id: int = message["chat"]["id"]
        self.message_id: int | None = message.get("message_id")
        self.queued: list[int] = []
        # Принятые файлы: их задания ставятся в очередь после коммита.
        self.accepted: list[AcceptResult] = []

    def reply(
        self,
        text: str,
        *,
        user_id: int | None = None,
        link: str | None = None,
        chat_id: int | None = None,
    ) -> None:
        """Ответ на это сообщение, а с `chat_id` отдельное сообщение в другой чат."""
        other = chat_id is not None
        notification = save_reply(
            self.conn,
            event_key=f"reply:{self.update_id}" + (":other" if other else ""),
            user_id=user_id,
            chat_id=chat_id if chat_id is not None else self.chat_id,
            reply_to=None if other else self.message_id,
            text=text,
            link=link,
            lease_seconds=notifications.REPLY_LEASE_SECONDS,
        )
        if notification is not None:
            self.queued.append(notification)


class Bot:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        self._stopping = threading.Event()
        self._sleep = sleep or self._stopping.wait
        self._clock = clock
        self.health = Health(clock)
        self._watermark: int | None = None
        self._watermark_loaded = False

    def stop(self) -> None:
        self._stopping.set()

    def run(self) -> None:
        if not deps.telegram_client.enabled:
            logger.warning(
                "бот не настроен: задайте TELEGRAM_BOT_TOKEN",
                extra={"stage": "start"},
            )
            self._stopping.wait()
            return

        failures = 0
        while not self._stopping.is_set():
            try:
                self.poll_once()
            except Exception as error:
                # Процесс не завершается ни при каком сбое: повторяет с растущей паузой.
                delay = min(2.0**failures, MAX_ERROR_DELAY) * jitter()
                failures = min(failures + 1, 10)
                logger.warning(
                    "бот: сбой, повтор позже",
                    extra={
                        "external_service": "telegram",
                        "stage": "poll",
                        "error": type(error).__name__,
                    },
                    exc_info=not isinstance(error, (*TELEGRAM_FAILURES, psycopg.Error)),
                )
                self._sleep(delay)
                continue
            failures = 0

    def poll_once(self) -> None:
        """Один запрос getUpdates и обработка того, что он вернул."""
        updates = deps.telegram_client.get_updates(self._offset(), timeout=POLL_TIMEOUT)
        self.health.success()
        for update in updates:
            self.handle_update(update)

    def _offset(self) -> int | None:
        if not self._watermark_loaded:
            with pool.connection() as conn:
                self._watermark = fetch_bot_offset(conn)
            self._watermark_loaded = True
        return None if self._watermark is None else self._watermark + 1

    def handle_update(self, update: dict[str, Any]) -> None:
        update_id = update["update_id"]
        token = start_log_context(request_id=str(uuid.uuid4()))
        try:
            with pool.connection() as conn:
                done = is_update_processed(conn, update_id)
            if done:
                with pool.connection() as conn:
                    watermark = self._save_offset(conn, update_id)
                self._watermark = watermark
                return

            try:
                self._process(update)
            except psycopg.OperationalError:
                raise
            except Exception:
                # Сообщение, которое ломает обработку, не должно останавливать бота.
                logger.exception("сообщение не обработано", extra={"stage": "update"})
                self._give_up(update)
        finally:
            reset_log_context(token)

    def _save_offset(self, conn: psycopg.Connection, update_id: int) -> int:
        """Записывает смещение после обработанного обновления и возвращает его. В память
        оно попадает только после коммита: иначе при сбое Telegram получил бы подтверждение
        сообщения, которого мы не обработали."""
        watermark = max(self._watermark or 0, update_id)
        save_bot_offset(conn, watermark)
        return watermark

    def _process(self, update: dict[str, Any]) -> None:
        update_id = update["update_id"]
        message = update.get("message")
        if not _is_message(message):
            with pool.connection() as conn:
                save_telegram_update(conn, update_id, chat_id=0)
                watermark = self._save_offset(conn, update_id)
            self._watermark = watermark
            return

        if message["chat"].get("type") == "private":
            attachment = _attachment_of(message)
            if attachment is not None:
                with pool.connection() as conn:
                    link = fetch_telegram_link_by_telegram_id(
                        conn, message["from"]["id"]
                    )
                if link is not None:
                    self._receive(update_id, message, attachment)
                    return

        self._commit(update_id, message, self._answer)

    def _receive(
        self, update_id: int, message: Message, attachment: Attachment
    ) -> None:
        """Скачивает файл (вне транзакции) и принимает его."""
        content = self._download(attachment)

        def accept(chat: Chat, message: Message) -> None:
            # Пока файл скачивался, Telegram могли отключить или подключить к другому.
            link = fetch_telegram_link_by_telegram_id(chat.conn, message["from"]["id"])
            if link is None:
                if self._may_notify(chat.chat_id):
                    chat.reply(telegram_texts.instruction())
                return
            self._accept(chat, link, attachment, content)

        self._commit(update_id, message, accept)

    def _download(self, attachment: Attachment) -> bytes | AcceptResult:
        """Содержимое файла или отказ, если получить его нельзя."""
        name = attachment.file_name or ""
        too_big = AcceptResult(filename=name, result="rejected", error=ERROR_TOO_BIG)
        if attachment.file_size is not None and attachment.file_size > MAX_FILE_BYTES:
            return too_big

        try:
            return deps.telegram_client.fetch_file(
                attachment.file_id, limit=MAX_FILE_BYTES
            )
        except FileTooLargeError:
            return too_big
        except TELEGRAM_FAILURES as error:
            logger.warning(
                "файл не получен из Telegram",
                extra={
                    "external_service": "telegram",
                    "stage": "download",
                    "error": type(error).__name__,
                },
            )
            return AcceptResult(
                filename=name,
                result="rejected",
                error=telegram_texts.DOWNLOAD_FAILED,
            )

    def _accept(
        self,
        chat: Chat,
        link: TelegramLink,
        attachment: Attachment,
        content: bytes | AcceptResult,
    ) -> None:
        bind_log_context(user_id=link.user_id)
        if isinstance(content, AcceptResult):
            result = content
        else:
            result = accept_file(
                chat.conn,
                user_id=link.user_id,
                filename=attachment.file_name or "",
                content=content,
                source="telegram",
            )

        if result.result == "created":
            chat.accepted.append(result)
            chat.reply(telegram_texts.ACCEPTED, user_id=link.user_id)
        elif result.result == "duplicate" and result.document_id is not None:
            chat.reply(
                telegram_texts.duplicate(result.document_status),
                user_id=link.user_id,
                link=telegram_texts.document_url(result.document_id),
            )
        else:
            chat.reply(
                telegram_texts.rejected(result.error or ""), user_id=link.user_id
            )

    def _commit(
        self,
        update_id: int,
        message: Message,
        action: Callable[[Chat, Message], None],
    ) -> None:
        """Одной транзакцией отмечает обновление, делает `action` и сдвигает смещение;
        после коммита отправляет записанные ответы."""
        with pool.connection() as conn:
            chat = Chat(conn, update_id, message)
            if not save_telegram_update(conn, update_id, chat.chat_id):
                return
            action(chat, message)
            watermark = self._save_offset(conn, update_id)
        self._watermark = watermark

        # Транзакция зафиксирована: worker увидит принятый документ.
        enqueue_created(chat.accepted)
        for notification in chat.queued:
            notifications.send_reply_now(notification)

    def _give_up(self, update: dict[str, Any]) -> None:
        message = update.get("message")
        if not _is_message(message):
            return

        def apologize(chat: Chat, message: Message) -> None:
            chat.reply(telegram_texts.INTERNAL_FAILURE)

        self._commit(update["update_id"], message, apologize)

    def _answer(self, chat: Chat, message: Message) -> None:
        if message["chat"].get("type") != "private":
            if self._may_notify(chat.chat_id):
                chat.reply(telegram_texts.PRIVATE_ONLY)
            return

        sender = message["from"]
        command, argument = _parse_command(message.get("text"))

        if command == "/start" and argument:
            self._link(chat, sender, argument)
            return

        link = fetch_telegram_link_by_telegram_id(chat.conn, sender["id"])
        if link is None:
            if self._may_notify(chat.chat_id):
                chat.reply(
                    telegram_texts.greeting(is_linked=False)
                    if command == "/start"
                    else telegram_texts.instruction()
                )
            return

        if command == "/start":
            chat.reply(telegram_texts.greeting(is_linked=True), user_id=link.user_id)
        elif command == "/help":
            chat.reply(telegram_texts.help_text(), user_id=link.user_id)
        elif command == "/status":
            self._status(chat, link)
        elif command == "/unlink":
            self._unlink(chat, link)
        else:
            chat.reply(telegram_texts.NO_FILE, user_id=link.user_id)

    def _link(self, chat: Chat, sender: dict[str, Any], code: str) -> None:
        result = linking.redeem_code(
            chat.conn,
            code=code,
            telegram_user_id=sender["id"],
            chat_id=chat.chat_id,
            username=sender.get("username"),
        )
        if result.outcome == "invalid":
            chat.reply(telegram_texts.LINK_INVALID)
        elif result.outcome == "taken":
            chat.reply(telegram_texts.LINK_TAKEN)
        else:
            chat.reply(
                telegram_texts.linked(result.email or ""), user_id=result.user_id
            )
            if result.old_chat_id is not None:
                chat.reply(
                    telegram_texts.LINK_MOVED,
                    user_id=result.user_id,
                    chat_id=result.old_chat_id,
                )

    def _status(self, chat: Chat, link: TelegramLink) -> None:
        recent = fetch_documents(
            chat.conn,
            link.user_id,
            RegistryFilter(),
            sort="-uploaded_at",
            limit=STATUS_COUNT,
            offset=0,
        )
        chat.reply(telegram_texts.status(recent.items), user_id=link.user_id)

    def _unlink(self, chat: Chat, link: TelegramLink) -> None:
        email = get_user_by_id(chat.conn, link.user_id).email
        linking.unlink(chat.conn, link.user_id)
        chat.reply(telegram_texts.unlinked_done(email), user_id=link.user_id)

    def _may_notify(self, chat_id: int) -> bool:
        """Не чаще раза в минуту на чат. Без Redis ограничения не действуют (§7.10)."""
        try:
            return bool(
                job_queue.client.set(
                    f"bot:notice:{chat_id}", "1", nx=True, ex=NOTICE_PERIOD
                )
            )
        except redis.RedisError:
            logger.warning("лимит ответов не проверен: Redis недоступен")
            return True


def _is_message(message: object) -> TypeGuard[Message]:
    return isinstance(message, dict) and "chat" in message and "from" in message


def _attachment_of(message: Message) -> Attachment | None:
    photo = message.get("photo")
    if photo:
        # Telegram присылает несколько размеров: берётся самый большой.
        largest = max(
            photo,
            key=lambda size: (
                size.get("width", 0) * size.get("height", 0),
                size.get("file_size", 0),
            ),
        )
        return Attachment(largest["file_id"], largest.get("file_size"), None)

    document = message.get("document")
    if document:
        return Attachment(
            document["file_id"], document.get("file_size"), document.get("file_name")
        )
    return None


def _parse_command(text: str | None) -> tuple[str | None, str]:
    """Команда без имени бота и её аргумент: `/start@bot abc` даёт `/start` и `abc`."""
    if not text or not text.startswith("/"):
        return None, ""
    head, _, argument = text.partition(" ")
    return head.split("@", 1)[0].lower(), argument.strip()


def start_health_server(health: Health, port: int) -> ThreadingHTTPServer:
    """GET /health: 200, пока бот получает обновления, иначе 503."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/health":
                self.send_error(404)
                return
            alive = health.ok()
            body = b'{"status": "ok"}' if alive else b'{"status": "stale"}'
            self.send_response(200 if alive else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            """Проверки живости в лог не пишутся."""

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    setup_logging(service="bot", level=LOG_LEVEL)
    pool.open(wait=True, timeout=60)
    wait_for_schema()

    bot = Bot()
    server = start_health_server(bot.health, METRICS_PORT)

    def on_signal(signum: int, frame: FrameType | None) -> None:
        bot.stop()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)

    logger.info("bot запущен", extra={"stage": "start"})
    bot.run()
    server.shutdown()
    pool.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
