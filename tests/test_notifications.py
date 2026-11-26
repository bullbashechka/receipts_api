"""Уведомления о результате: запись в outbox и доставка (PRD §6.2, §7.2)."""

import itertools
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from conftest import FIRST_SHEET, SECOND_SHEET
from fakes import FakeTelegram, extraction
from fastapi.testclient import TestClient
from make_files import jpeg, pdf
from test_bot import Clock, link
from test_recognition_pipeline import HEADER, LINES, jobs_by_document

import bot
import deps
import notifications
import telegram_texts
import worker
from amounts import format_money
from db import claim_document
from deps import pool, storage
from resilience import CircuitBreaker


@pytest.fixture
def telegram_bot(client: TestClient, fake_telegram: FakeTelegram) -> bot.Bot:
    runner = bot.Bot(clock=Clock(), sleep=lambda seconds: None)
    link(client, fake_telegram, runner)
    return runner


def send_photo(fake: FakeTelegram, telegram_bot: bot.Bot, sql, color: int = 1) -> int:
    """Фото боту, принятое как документ. Возвращает id документа."""
    fake.photo(jpeg(64, 48, color=(color, 100, 100)))
    telegram_bot.poll_once()
    ((document_id,),) = sql(
        "SELECT id FROM documents WHERE source = 'telegram' ORDER BY id DESC LIMIT 1"
    )
    return document_id


def outbox(sql) -> list[tuple]:
    return sql(
        "SELECT document_id, event_key, kind, status, chat_id FROM notifications_outbox "
        "WHERE kind <> 'reply' ORDER BY id"
    )


def test_the_first_recognition_queues_one_summary(
    fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)

    process_jobs()

    # Чат берётся из привязки в момент отправки, поэтому здесь его нет.
    assert outbox(sql) == [(document_id, "result", "recognized", "pending", None)]


def test_a_failed_processing_queues_a_failure_notice(
    fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    storage.delete_prefix("")

    process_jobs()

    assert outbox(sql) == [(document_id, "result", "failed", "pending", None)]


def test_a_web_document_notifies_nobody(
    fake_telegram, telegram_bot, upload_document, sql, process_jobs
):
    upload_document()

    process_jobs()

    assert outbox(sql) == []


def test_without_a_link_there_is_no_notification(
    client: TestClient, fake_telegram, telegram_bot, sql, process_jobs
):
    send_photo(fake_telegram, telegram_bot, sql)
    client.delete("/telegram/link")

    process_jobs()

    assert outbox(sql) == []


@pytest.mark.parametrize("first_linked", [True, False], ids=["sent", "unlinked"])
@pytest.mark.parametrize("action", ["reprocess", "type"])
def test_actions_in_the_web_app_never_add_a_summary(
    client: TestClient,
    fake_telegram,
    telegram_bot,
    fake_llm,
    sql,
    process_jobs,
    action,
    first_linked,
):
    fake_llm.says_type("receipt")
    fake_llm.answer = extraction("receipt")
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    if not first_linked:
        client.delete("/telegram/link")
    process_jobs()
    if not first_linked:
        link(client, fake_telegram, telegram_bot)
    before = outbox(sql)

    version = client.get(f"/documents/{document_id}").json()["version"]
    body = (
        {"version": version, "type": "z2"} if action == "type" else {"version": version}
    )
    response = client.post(f"/documents/{document_id}/{action}", json=body)
    assert response.status_code == 200, response.text
    assert process_jobs() == 1

    assert outbox(sql) == before


@pytest.mark.scenario(
    "Один прогон распознавания завершён дважды",
    "Второго уведомления нет",
    prd="7.6",
)
def test_finishing_the_same_run_twice_does_not_notify_twice(
    fake_telegram, telegram_bot, sql
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    with pool.connection() as conn:
        claimed = claim_document(conn, document_id)
    assert claimed is not None

    worker._finish(claimed, failure="Файл повреждён")
    worker._finish(claimed, failure="Файл повреждён")

    assert len(outbox(sql)) == 1


def test_deleting_a_document_cancels_its_notification(
    client: TestClient, fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    process_jobs()

    assert client.delete(f"/documents/{document_id}").status_code == 204

    assert outbox(sql) == [(document_id, "result", "recognized", "cancelled", None)]


# --- Отправитель ---


@pytest.fixture(autouse=True)
def no_jitter(monkeypatch) -> None:
    monkeypatch.setattr(notifications, "jitter", lambda: 1.0)


@pytest.fixture
def recognized(fake_luna6, fake_llm, process_jobs, fake_telegram, telegram_bot, sql):
    """Документ из бота, распознанный как чек, и ещё не отправленная сводка."""
    colors = itertools.count(1)

    def _make(header=None, lines=None, doc_type="receipt", content=None) -> int:
        fake_llm.says_type(doc_type)
        fake_llm.answer = extraction(
            doc_type,
            HEADER if header is None else header,
            LINES if lines is None else lines,
        )
        if content is None:
            document_id = send_photo(fake_telegram, telegram_bot, sql, next(colors))
        else:
            fake_telegram.file(content, name="check.pdf")
            telegram_bot.poll_once()
            ((document_id,),) = sql("SELECT max(id) FROM documents")
        process_jobs()
        fake_telegram.sent.clear()
        fake_telegram.calls.clear()
        return document_id

    return _make


def row(sql) -> tuple:
    ((status, attempts, wait),) = sql(
        "SELECT status, attempts, "
        "extract(epoch FROM next_attempt_at - now())::float "
        "FROM notifications_outbox WHERE kind <> 'reply'"
    )
    return status, attempts, round(wait)


def make_due(sql) -> None:
    sql("UPDATE notifications_outbox SET next_attempt_at = now()")


def delivery_log(sql) -> list[tuple]:
    return sql(
        "SELECT document_id, actor, details ->> 'delivery' FROM document_audit "
        "WHERE action = 'notification_sent' ORDER BY id"
    )


def test_the_summary_shows_what_was_recognized(
    client: TestClient, fake_telegram, recognized, sql
):
    document_id = recognized()

    assert notifications.send_due() == 1

    (message,) = fake_telegram.sent
    assert message.chat_id == 500
    for part in [
        "<b>Чек</b>",
        "Номер: 1234567",
        "Дата: 15.12.2025",
        "Продавец: ТОО Магнум Кэш энд Керри (БИН/ИИН 000740001307)",
        f"Итог: {format_money(Decimal('1050.00'))}",
        f"НДС: {format_money(Decimal('112.50'))}",
        "Строк: 2",
        "Статус: требует проверки",
        f"http://localhost:8000/ui/#/documents/{document_id}",
    ]:
        assert part in message.text
    assert "Распознано в резервном режиме" not in message.text
    assert sql("SELECT status FROM notifications_outbox WHERE kind = 'recognized'") == [
        ("sent",)
    ]
    assert delivery_log(sql) == [(document_id, "system", "sent")]
    assert notifications.send_due() == 0


def test_the_summary_counts_fields_that_need_review(
    client: TestClient, fake_telegram, recognized
):
    header = {**HEADER, "seller_name": ("ТОО А", 0.3), "rnm": ("1", 0.2)}
    document_id = recognized(header=header, lines=LINES[:1])
    document = client.get(f"/documents/{document_id}").json()
    doubtful = {
        f"fields.{code}"
        for code, item in document["fields"].items()
        if item["value"] is not None and (item["confidence"] or 1) < 0.8
    } | {
        f"lines[{line['position']}].{code}"
        for line in document["lines"]
        for code, item in line["fields"].items()
        if code != "category_id"
        and item["value"] is not None
        and (item["confidence"] or 1) < 0.8
    }
    doubtful |= {
        path
        for check in document["checks"]
        if check["result"] == "failed"
        for path in check["fields"]
    }

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert len(doubtful) >= 2
    assert f"Полей для проверки: {len(doubtful)}" in text


def test_empty_fields_are_dashes_and_values_are_escaped(fake_telegram, recognized):
    recognized(header={"seller_name": ("ТОО <Альфа> & Ко", 0.9)}, lines=[])

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert "Продавец: ТОО &lt;Альфа&gt; &amp; Ко" in text
    for part in ["Номер: —", "Дата: —", "Итог: —", "НДС: —", "Строк: 0"]:
        assert part in text
    assert "БИН/ИИН" not in text


def test_a_waybill_names_the_supplier(fake_telegram, recognized):
    recognized(
        doc_type="z2",
        header={"org_name": ("ТОО Альфа Трейд", 0.9), "doc_number": ("45", 0.9)},
        lines=[],
    )

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert "<b>Накладная З-2</b>" in text
    assert "Поставщик: ТОО Альфа Трейд" in text


def test_an_unknown_type_asks_to_choose_it(
    fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    process_jobs()
    fake_telegram.sent.clear()

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert "<b>Тип не определён</b>" in text
    assert "Тип документа не определён, выберите его в веб-приложении" in text
    assert f"/ui/#/documents/{document_id}" in text
    assert "Строк:" not in text


@pytest.mark.parametrize(
    "change",
    ["ocr_engine = 'tesseract'", "parse_mode = 'rules'"],
    ids=["reserve ocr", "reserve parse"],
)
def test_a_fallback_mode_is_mentioned(fake_telegram, recognized, sql, change):
    document_id = recognized()
    sql(f"UPDATE documents SET {change} WHERE id = %s", (document_id,))

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert "Распознано в резервном режиме, проверьте все поля" in text


@pytest.mark.parametrize(
    ("as_photo", "hint"), [(True, True), (False, False)], ids=["photo", "file"]
)
def test_a_poor_compressed_photo_gets_a_hint_to_send_a_file(
    fake_telegram, recognized, as_photo, hint
):
    # Крошечный снимок: предобработка предупреждает о низком разрешении.
    recognized(content=None if as_photo else pdf(width=600))

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert ("отправьте документ файлом" in text) is hint


def test_a_failure_names_the_reason_and_asks_to_retake(
    fake_telegram, telegram_bot, sql, process_jobs
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    storage.delete_prefix("")
    process_jobs()
    fake_telegram.sent.clear()

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert text.startswith(
        "Не удалось обработать документ: Исходный файл не найден в хранилище. "
        "Переснимите документ: ровно, при хорошем освещении, весь лист в кадре, — "
        "и отправьте снова"
    )
    assert f"/ui/#/documents/{document_id}" in text


def test_an_internal_failure_is_not_blamed_on_the_photo(
    fake_telegram, telegram_bot, sql
):
    document_id = send_photo(fake_telegram, telegram_bot, sql)
    with pool.connection() as conn:
        claimed = claim_document(conn, document_id)
    assert claimed is not None
    worker._finish(claimed, failure=worker.FAILURE_INTERNAL)
    fake_telegram.sent.clear()

    notifications.send_due()

    (text,) = fake_telegram.texts()
    assert text.count("Не удалось обработать документ") == 1
    assert "Распознать заново" in text
    assert "Переснимите" not in text


def test_a_public_address_makes_the_link_a_button(
    fake_telegram, recognized, monkeypatch
):
    monkeypatch.setattr(telegram_texts, "links_as_buttons", lambda *args: True)
    document_id = recognized()

    notifications.send_due()

    (message,) = fake_telegram.sent
    assert message.button_url == f"http://localhost:8000/ui/#/documents/{document_id}"
    assert "http://" not in message.text


def verify(client: TestClient, sql, document_id: int) -> None:
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (document_id,))


def back_to_queue(client: TestClient, sql, document_id: int) -> None:
    sql("UPDATE documents SET status = 'uploaded' WHERE id = %s", (document_id,))


def processing(client: TestClient, sql, document_id: int) -> None:
    sql("UPDATE documents SET status = 'processing' WHERE id = %s", (document_id,))


def unlinked(client: TestClient, sql, document_id: int) -> None:
    # Отвязка из веба сама отменяет уведомления; здесь привязка исчезла без отмены.
    sql("DELETE FROM telegram_links")


@pytest.mark.parametrize("change", [verify, back_to_queue, processing, unlinked])
def test_a_summary_that_no_longer_matters_is_cancelled(
    client: TestClient, fake_telegram, recognized, sql, change
):
    document_id = recognized()
    change(client, sql, document_id)

    notifications.send_due()

    assert fake_telegram.sent == []
    assert row(sql)[0] == "cancelled"
    assert delivery_log(sql) == []


def test_the_summary_follows_the_account_to_a_new_chat(
    client: TestClient, fake_telegram, telegram_bot, recognized
):
    recognized()
    link(client, fake_telegram, telegram_bot, user_id=600)

    notifications.send_due()

    assert [m.chat_id for m in fake_telegram.sent] == [600]


@pytest.mark.scenario(
    "Telegram не принимает уведомление",
    "Паузы между попытками растут до 10 минут",
    prd="7.3",
)
def test_failures_are_retried_with_growing_pauses_up_to_ten_minutes(
    fake_telegram, recognized, sql
):
    recognized()
    fake_telegram.down("sendMessage")

    waits = []
    for _ in range(10):
        notifications.send_due()
        status, attempts, wait = row(sql)
        waits.append(wait)
        make_due(sql)

    assert status == "pending"
    assert attempts == 10
    assert waits == [5, 10, 20, 40, 80, 160, 320, 600, 600, 600]
    assert fake_telegram.count("sendMessage") == 10


def test_a_429_waits_at_least_the_retry_after(fake_telegram, recognized, sql):
    recognized()
    fake_telegram.refuse("sendMessage", 429, "Too Many Requests", retry_after=40)

    notifications.send_due()

    assert row(sql) == ("pending", 1, 40)


@pytest.mark.parametrize(
    ("status", "description"),
    [
        (403, "Forbidden: bot was blocked by the user"),
        (400, "Bad Request: chat not found"),
    ],
    ids=["blocked", "no chat"],
)
@pytest.mark.scenario(
    "Пользователь заблокировал бота",
    "Уведомление не отправляется повторно",
    prd="7.2",
)
def test_a_chat_that_cannot_be_reached_is_not_retried(
    fake_telegram, recognized, sql, status, description
):
    document_id = recognized()
    fake_telegram.refuse("sendMessage", status, description)

    notifications.send_due()
    make_due(sql)
    notifications.send_due()

    assert row(sql)[0] == "undeliverable"
    assert fake_telegram.count("sendMessage") == 1
    assert delivery_log(sql) == [(document_id, "system", "undeliverable")]


def test_a_rejected_token_is_not_a_reason_to_give_up(fake_telegram, recognized, sql):
    recognized()
    fake_telegram.refuse("sendMessage", 401, "Unauthorized")

    notifications.send_due()

    assert row(sql)[:2] == ("pending", 1)


def test_after_72_hours_the_notification_expires_unsent(fake_telegram, recognized, sql):
    document_id = recognized()
    sql("UPDATE notifications_outbox SET created_at = now() - interval '73 hours'")

    notifications.send_due()

    assert fake_telegram.sent == []
    assert row(sql)[0] == "expired"
    assert delivery_log(sql) == [(document_id, "system", "expired")]


@pytest.mark.scenario(
    "Автомат защиты Telegram открыт",
    "Отправка откладывается без расхода попыток",
    prd="7.4",
)
def test_an_open_circuit_breaker_postpones_without_spending_attempts(
    fake_telegram, recognized, sql, monkeypatch
):
    recognized()
    breaker = CircuitBreaker("telegram-test")
    for _ in range(5):
        breaker.failure()
    monkeypatch.setattr(deps, "telegram_client", fake_telegram.client(breaker))

    notifications.send_due()

    assert fake_telegram.count("sendMessage") == 0
    assert row(sql) == ("pending", 0, 30)


def test_two_senders_never_send_the_same_notification(fake_telegram, recognized, sql):
    for _ in range(6):
        recognized()
    started = threading.Barrier(2)
    gate = threading.Event()

    def slow(body: dict) -> None:
        gate.wait(timeout=2)

    fake_telegram.on_send = slow

    def run() -> int:
        started.wait(timeout=5)
        return notifications.send_due()

    with ThreadPoolExecutor(2) as executor:
        futures = [executor.submit(run) for _ in range(2)]
        gate.set()
        for future in futures:
            future.result(timeout=30)

    assert len(fake_telegram.sent) == 6
    assert sql(
        "SELECT status, attempts, count(*) FROM notifications_outbox "
        "WHERE kind <> 'reply' GROUP BY 1, 2"
    ) == [("sent", 1, 6)]


def test_during_an_outage_notifications_wait_and_then_arrive_once(
    fake_telegram, recognized, sql
):
    for _ in range(3):
        recognized()
    fake_telegram.down("sendMessage")
    for _ in range(3):
        notifications.send_due()
        make_due(sql)
    assert fake_telegram.sent == []

    fake_telegram.restore()
    notifications.send_due()
    make_due(sql)
    notifications.send_due()

    assert len(fake_telegram.sent) == 3


def test_a_reply_the_bot_could_not_send_is_delivered_later(
    client: TestClient, fake_telegram, telegram_bot, sql
):
    fake_telegram.down("sendMessage")
    update = fake_telegram.message("/help")
    telegram_bot.poll_once()
    fake_telegram.restore()

    notifications.send_due()

    (message,) = fake_telegram.sent
    assert message.reply_to == update["message"]["message_id"]
    assert "Команды" in message.text


def test_nothing_is_sent_without_a_bot(fake_telegram, recognized, monkeypatch, sql):
    recognized()
    monkeypatch.setattr(
        deps,
        "telegram_client",
        deps.TelegramClient(token="", base_url="https://t.test"),
    )

    assert notifications.send_due() == 0
    assert row(sql)[0] == "pending"


def test_the_worker_sends_notifications_while_it_runs(fake_telegram, recognized):
    recognized()
    runner = worker.Worker(consumer="notify-test", concurrency=1, poll_interval=0.05)
    thread = threading.Thread(target=runner.run, daemon=True)
    thread.start()
    try:
        deadline = datetime.now(UTC).timestamp() + 15
        while not fake_telegram.sent and datetime.now(UTC).timestamp() < deadline:
            threading.Event().wait(0.1)
    finally:
        runner.stop()
        thread.join(timeout=30)

    assert len(fake_telegram.sent) == 1


# --- второй лист накладной: сводка ждёт накладную и предлагает присоединить лист ---


def send_sheet(
    fake: FakeTelegram, telegram_bot: bot.Bot, sql, size: tuple[int, int]
) -> int:
    fake.photo(jpeg(size[0], size[1], color=(9, 9, 9)))
    telegram_bot.poll_once()
    ((document_id,),) = sql("SELECT max(id) FROM documents")
    return document_id


@pytest.fixture
def invoice_and_sheet(fake_telegram, telegram_bot, sql, sheets) -> tuple[int, int]:
    """Накладная и её второй лист из Telegram, оба ещё в очереди."""
    invoice = send_sheet(fake_telegram, telegram_bot, sql, FIRST_SHEET)
    sheet = send_sheet(fake_telegram, telegram_bot, sql, SECOND_SHEET)
    fake_telegram.sent.clear()
    return invoice, sheet


def sheet_row(sql, document_id: int) -> tuple:
    ((status, attempts, wait),) = sql(
        "SELECT status, attempts, extract(epoch FROM next_attempt_at - now())::float "
        "FROM notifications_outbox WHERE kind <> 'reply' AND document_id = %s",
        (document_id,),
    )
    return status, attempts, round(wait)


def test_the_summary_of_a_sheet_waits_until_its_document_is_reported(
    fake_telegram, invoice_and_sheet, sql
):
    invoice, sheet = invoice_and_sheet
    jobs = jobs_by_document()

    # Лист распознан раньше накладной: его сводка ждёт.
    worker.handle_job(jobs[sheet])
    notifications.send_due()
    assert fake_telegram.sent == []
    assert sheet_row(sql, sheet) == ("pending", 0, notifications.SHEET_WAIT)

    worker.handle_job(jobs[invoice])
    for _ in range(3):
        make_due(sql)
        notifications.send_due()

    first, second = fake_telegram.sent
    assert "Номер: 0098" in first.text
    # Накладная названа так, как на бумаге, а не внутренним номером записи.
    assert "второй лист накладной № 0098 от 15.12.2025" in second.text
    assert "ТОО Digital Steppe Systems" in second.text
    assert f"№ {invoice} " not in second.text
    assert second.actions == [
        ("Присоединить к накладной № 0098", f"attach:{sheet}:{invoice}")
    ]
    # Вопрос приходит ответом на сводку накладной: в Telegram над ним её цитата.
    assert second.reply_to == 1001
    # Ожидание попыток не тратит: на счету только сама отправка.
    assert sheet_row(sql, sheet)[:2] == ("sent", 1)


def test_a_sheet_next_to_a_confirmed_document_gets_an_ordinary_summary(
    fake_telegram, invoice_and_sheet, sql, process_jobs
):
    invoice, _ = invoice_and_sheet
    process_jobs()
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (invoice,))
    sql(
        "UPDATE notifications_outbox SET status = 'sent' WHERE document_id = %s",
        (invoice,),
    )

    notifications.send_due()

    (message,) = fake_telegram.sent
    assert "Тип документа не определён" in message.text
    assert message.actions == []
