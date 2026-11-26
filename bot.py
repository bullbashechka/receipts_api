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
import document_actions
import limits
import linking
import notifications
import telegram_texts
from config import LOG_LEVEL, METRICS_PORT
from db import (
    RegistryFilter,
    TelegramLink,
    fetch_album_results,
    fetch_bot_offset,
    fetch_document,
    fetch_documents,
    fetch_telegram_link_by_telegram_id,
    get_user_by_id,
    is_update_processed,
    mark_album_replied,
    save_bot_offset,
    save_reply,
    save_telegram_update,
    save_update_result,
)
from deps import job_queue, pool, wait_for_schema
from document_actions import ActionRefused, SheetNotFoundError
from intake import (
    ERROR_TOO_BIG,
    MAX_FILE_BYTES,
    AcceptResult,
    accept_file,
    enqueue_created,
    limit_refusal,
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

# Альбом собирается это время после первого его сообщения (или до десяти файлов).
ALBUM_WAIT = 2.0
ALBUM_LIMIT = 10
# Пока альбом копится, getUpdates отдаёт его сообщения сразу: пауза, чтобы не стучать зря.
ALBUM_PAUSE = 0.5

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


@dataclass
class Album:
    started: float
    # update_id -> обновление; обработанные убираются.
    items: dict[int, dict[str, Any]]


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
        # Что сделать после коммита (присоединённый лист, ответ на нажатие кнопки).
        self.after_commit: list[Callable[[], None]] = []

    def reply(
        self,
        text: str,
        *,
        user_id: int | None = None,
        link: str | None = None,
        chat_id: int | None = None,
        key: int | None = None,
        reply_to: int | None = None,
    ) -> None:
        """Ответ на это сообщение, а с `chat_id` отдельное сообщение в другой чат. `key` и
        `reply_to` задают ответ на альбом: он называется по первому его сообщению."""
        other = chat_id is not None
        if reply_to is None and not other:
            reply_to = self.message_id
        notification = save_reply(
            self.conn,
            event_key=f"reply:{key or self.update_id}" + (":other" if other else ""),
            user_id=user_id,
            chat_id=chat_id if chat_id is not None else self.chat_id,
            reply_to=reply_to,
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
        # Наибольший обработанный update_id: смещение, когда не ждёт ни один альбом.
        self._highest = 0
        self._albums: dict[tuple[int, str], Album] = {}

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
        """Один запрос getUpdates, обработка того, что он вернул, и альбомы, которые
        собирались достаточно долго."""
        timeout = 0 if self._albums else POLL_TIMEOUT
        updates = deps.telegram_client.get_updates(self._offset(), timeout=timeout)
        self.health.success()

        fresh = False
        for update in updates:
            if update["update_id"] not in self._pending_ids():
                # Не `fresh or ...`: обновление обрабатывается, даже когда новое уже было.
                fresh = self.handle_update(update) or fresh

        self._flush_albums()
        if self._albums and not fresh:
            self._sleep(ALBUM_PAUSE)

    def _pending_ids(self) -> set[int]:
        return {
            update_id for album in self._albums.values() for update_id in album.items
        }

    def _offset(self) -> int | None:
        if not self._watermark_loaded:
            with pool.connection() as conn:
                self._watermark = fetch_bot_offset(conn)
            self._watermark_loaded = True

        pending = self._pending_ids()
        if pending:
            # Telegram не должен считать полученными сообщения альбома, пока он не принят:
            # после перезапуска он пришлёт их снова.
            return min(pending)
        return None if self._watermark is None else self._watermark + 1

    def handle_update(self, update: dict[str, Any]) -> bool:
        """Обрабатывает обновление. False, если оно уже было обработано раньше."""
        update_id = update["update_id"]
        token = start_log_context(request_id=str(uuid.uuid4()))
        try:
            with pool.connection() as conn:
                done = is_update_processed(conn, update_id)
            if done:
                with pool.connection() as conn:
                    watermark = self._save_offset(conn, update_id)
                self._remember(update_id, watermark)
                return False

            self._handle_safely(
                update,
                lambda: self._process(update),
                lambda: self._give_up(update),
                "сообщение не обработано",
            )
            return True
        finally:
            reset_log_context(token)

    def _handle_safely(
        self,
        update: dict[str, Any],
        action: Callable[[], None],
        fallback: Callable[[], None],
        failure: str,
    ) -> None:
        """Сообщение, которое ломает обработку, не должно останавливать бота: после сбоя
        выполняется запасной путь, а если падает и он, обновление просто отмечается
        обработанным. Сбой базы (OperationalError) поднимается: смещение не сдвигается и
        всё повторится."""
        for step in (action, fallback):
            try:
                step()
                return
            except psycopg.OperationalError:
                raise
            except Exception:
                logger.exception(failure, extra={"stage": "update"})
        self._skip(update)

    def _skip(self, update: dict[str, Any]) -> None:
        update_id = update["update_id"]
        with pool.connection() as conn:
            save_telegram_update(conn, update_id, chat_id=0)
            watermark = self._save_offset(conn, update_id)
        self._remember(update_id, watermark)

    def _save_offset(self, conn: psycopg.Connection, update_id: int) -> int:
        """Записывает смещение после обработанного обновления и возвращает его: до первого
        сообщения ждущих альбомов или до наибольшего обработанного. В память оно попадает
        только после коммита (_remember): иначе при сбое Telegram получил бы
        подтверждение сообщения, которого мы не обработали."""
        pending = self._pending_ids() - {update_id}
        if pending:
            watermark = min(pending) - 1
        else:
            watermark = max(self._highest, self._watermark or 0, update_id)
        save_bot_offset(conn, watermark)
        return watermark

    def _remember(self, update_id: int, watermark: int) -> None:
        self._highest = max(self._highest, update_id)
        self._watermark = max(self._watermark or 0, watermark)

    def _process(self, update: dict[str, Any]) -> None:
        update_id = update["update_id"]
        callback = update.get("callback_query")
        if isinstance(callback, dict) and _is_message(callback.get("message")):
            self._commit(
                update_id,
                callback["message"],
                lambda chat, message: self._press(chat, callback),
            )
            return

        message = update.get("message")
        if not _is_message(message):
            with pool.connection() as conn:
                save_telegram_update(conn, update_id, chat_id=0)
                watermark = self._save_offset(conn, update_id)
            self._remember(update_id, watermark)
            return

        if message["chat"].get("type") == "private":
            attachment = _attachment_of(message)
            if attachment is not None:
                with pool.connection() as conn:
                    link = fetch_telegram_link_by_telegram_id(
                        conn, message["from"]["id"]
                    )
                if link is not None:
                    if message.get("media_group_id"):
                        self._collect(update, message)
                    else:
                        self._receive(update_id, message, attachment)
                    return

        self._commit(update_id, message, self._answer)

    def _collect(self, update: dict[str, Any], message: Message) -> None:
        """Откладывает файл альбома, пока не соберутся остальные."""
        key = (message["chat"]["id"], str(message["media_group_id"]))
        if key not in self._albums:
            self._albums[key] = Album(self._clock(), {})
        self._albums[key].items[update["update_id"]] = update

    def _flush_albums(self) -> None:
        now = self._clock()
        for key, album in list(self._albums.items()):
            if len(album.items) >= ALBUM_LIMIT or now - album.started >= ALBUM_WAIT:
                # Сбой базы оставляет непринятые файлы в альбоме: он повторится.
                for update_id in sorted(album.items):
                    self._receive_item(
                        album.items[update_id], last=len(album.items) == 1
                    )
                    del album.items[update_id]
                del self._albums[key]

    def _receive_item(self, update: dict[str, Any], *, last: bool) -> None:
        """Принимает один файл альбома. С последним уходит общий ответ."""
        token = start_log_context(request_id=str(uuid.uuid4()))
        failure = AcceptResult(
            filename="", result="rejected", error=telegram_texts.FILE_FAILED
        )
        try:
            self._handle_safely(
                update,
                lambda: self._accept_item(update, last=last),
                lambda: self._accept_item(update, last=last, failure=failure),
                "файл альбома не обработан",
            )
        finally:
            reset_log_context(token)

    def _accept_item(
        self,
        update: dict[str, Any],
        *,
        last: bool,
        failure: AcceptResult | None = None,
    ) -> None:
        update_id = update["update_id"]
        message = update["message"]
        attachment = _attachment_of(message)
        if attachment is None:
            raise RuntimeError("в альбоме сообщение без файла")
        content = failure or self._download(message["from"]["id"], attachment)

        def accept(chat: Chat, message: Message) -> None:
            link = fetch_telegram_link_by_telegram_id(chat.conn, message["from"]["id"])
            if link is None:
                if self._may_notify(chat.chat_id):
                    chat.reply(telegram_texts.instruction())
                return
            result = self._accept(chat, link, attachment, content)
            save_update_result(
                chat.conn,
                update_id,
                {
                    "outcome": result.result,
                    "document_id": result.document_id,
                    "status": result.document_status,
                    "error": result.error,
                    "retry_after": result.retry_after,
                    "name": attachment.file_name,
                    "photo": "photo" in message,
                    "message_id": message.get("message_id"),
                },
            )
            if last:
                self._reply_album(chat, link, str(message["media_group_id"]))

        self._commit(update_id, message, accept)

    def _reply_album(self, chat: Chat, link: TelegramLink, media_group_id: str) -> None:
        results = fetch_album_results(chat.conn, chat.chat_id, media_group_id)
        if not results:
            return

        entries = []
        for position, (_, item) in enumerate(results, start=1):
            kind = "Фото" if item["photo"] else "Файл"
            entries.append(
                telegram_texts.AlbumEntry(
                    label=item["name"] or f"{kind} {position}",
                    outcome=item["outcome"],
                    document_id=item["document_id"],
                    document_status=item["status"],
                    error=item["error"],
                    retry_after=item.get("retry_after"),
                )
            )

        first_id, first = results[0]
        chat.reply(
            telegram_texts.album(entries),
            user_id=link.user_id,
            key=first_id,
            reply_to=first["message_id"],
        )
        mark_album_replied(chat.conn, [update_id for update_id, _ in results])

    def _receive(
        self, update_id: int, message: Message, attachment: Attachment
    ) -> None:
        """Скачивает файл (вне транзакции) и принимает его."""
        content = self._download(message["from"]["id"], attachment)

        def accept(chat: Chat, message: Message) -> None:
            # Пока файл скачивался, Telegram могли отключить или подключить к другому.
            link = fetch_telegram_link_by_telegram_id(chat.conn, message["from"]["id"])
            if link is None:
                if self._may_notify(chat.chat_id):
                    chat.reply(telegram_texts.instruction())
                return
            self._reply_single(
                chat, link, self._accept(chat, link, attachment, content)
            )

        self._commit(update_id, message, accept)

    def _download(
        self, telegram_user_id: int, attachment: Attachment
    ) -> bytes | AcceptResult:
        """Содержимое файла или отказ, если получить его нельзя."""
        name = attachment.file_name or ""
        too_big = AcceptResult(filename=name, result="rejected", error=ERROR_TOO_BIG)
        if attachment.file_size is not None and attachment.file_size > MAX_FILE_BYTES:
            return too_big

        # Известный заранее отказ по лимиту: файл тогда не скачивается впустую.
        with pool.connection() as conn:
            link = fetch_telegram_link_by_telegram_id(conn, telegram_user_id)
            refusal = limit_refusal(conn, link.user_id, name) if link else None
        if refusal is not None:
            return refusal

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
    ) -> AcceptResult:
        bind_log_context(user_id=link.user_id)
        if isinstance(content, AcceptResult):
            return content

        result = accept_file(
            chat.conn,
            user_id=link.user_id,
            filename=attachment.file_name or "",
            content=content,
            source="telegram",
        )
        if result.result == "created":
            chat.accepted.append(result)
        return result

    def _reply_single(
        self, chat: Chat, link: TelegramLink, result: AcceptResult
    ) -> None:
        if result.result == "created":
            chat.reply(telegram_texts.ACCEPTED, user_id=link.user_id)
        elif result.result == "duplicate" and result.document_id is not None:
            chat.reply(
                telegram_texts.duplicate(result.document_status),
                user_id=link.user_id,
                link=telegram_texts.document_url(result.document_id),
            )
        else:
            chat.reply(
                telegram_texts.rejected(result.error or "", result.retry_after),
                user_id=link.user_id,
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
            media_group_id = message.get("media_group_id")
            if not save_telegram_update(conn, update_id, chat.chat_id, media_group_id):
                return
            action(chat, message)
            watermark = self._save_offset(conn, update_id)
        self._remember(update_id, watermark)

        # Транзакция зафиксирована: worker увидит принятый документ.
        enqueue_created(chat.accepted)
        for after in chat.after_commit:
            try:
                after()
            except Exception:
                logger.exception("действие после коммита не выполнено")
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

    def _press(self, chat: Chat, callback: dict[str, Any]) -> None:
        """Нажатие кнопки под сообщением бота. Сейчас кнопка одна: «Присоединить» под
        сводкой второго листа (attach:<лист>:<документ>)."""
        callback_id = str(callback.get("id", ""))
        chat.after_commit.append(lambda: self._answer_press(callback_id))

        link = fetch_telegram_link_by_telegram_id(chat.conn, callback["from"]["id"])
        if link is None:
            chat.reply(telegram_texts.instruction())
            return

        parsed = _parse_attach(str(callback.get("data", "")))
        if parsed is None:
            return
        sheet_id, target_id = parsed
        bind_log_context(user_id=link.user_id, document_id=sheet_id)

        # Название берётся до присоединения: после него поля документа распознаются заново.
        target = fetch_document(chat.conn, target_id, link.user_id)
        try:
            # Точка сохранения: отказ не должен ломать транзакцию обновления.
            with chat.conn.transaction():
                document_actions.attach(
                    chat.conn, link.user_id, sheet_id, target_id, None, via="telegram"
                )
        except SheetNotFoundError:
            chat.reply(telegram_texts.SHEET_GONE, user_id=link.user_id)
        except (ActionRefused, limits.RateLimited) as error:
            chat.reply(error.detail, user_id=link.user_id)
        else:
            chat.after_commit.insert(
                0,
                lambda: document_actions.finish_attach(
                    link.user_id, sheet_id, target_id
                ),
            )
            chat.reply(telegram_texts.sheet_attached(target), user_id=link.user_id)

    def _answer_press(self, callback_id: str) -> None:
        """Гасит часики на кнопке. Не вышло: кнопка сама погаснет через несколько секунд."""
        try:
            deps.telegram_client.answer_callback(callback_id)
        except TELEGRAM_FAILURES:
            logger.warning(
                "ответ на нажатие кнопки не отправлен",
                extra={"external_service": "telegram", "stage": "callback"},
            )

    def _link(self, chat: Chat, sender: dict[str, Any], code: str) -> None:
        # Место в лимите занято заранее и возвращается, если код не оказался неверным.
        try:
            limits.take(limits.BAD_START, sender["id"])
        except limits.RateLimited as error:
            if self._may_notify(chat.chat_id):
                chat.reply(error.detail)
            return

        invalid = False
        try:
            result = linking.redeem_code(
                chat.conn,
                code=code,
                telegram_user_id=sender["id"],
                chat_id=chat.chat_id,
                username=sender.get("username"),
            )
            invalid = result.outcome == "invalid"
        finally:
            if not invalid:
                limits.release(limits.BAD_START, sender["id"])

        if invalid:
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


def _parse_attach(data: str) -> tuple[int, int] | None:
    """callback_data кнопки «Присоединить»: attach:<лист>:<документ>."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "attach":
        return None
    if not (parts[1].isdecimal() and parts[2].isdecimal()):
        return None
    return int(parts[1]), int(parts[2])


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
