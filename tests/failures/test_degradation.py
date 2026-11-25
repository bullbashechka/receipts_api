"""Деградация вместо отказа (PRD §7.5): по тесту на строку таблицы. Настоящие api, worker и
bot, отказ сервиса это выключенный посредник перед ним."""

import time

import pytest
import redis

import telegram_texts
import tesseract
from config import REDIS_URL
from failures.stand import Stand, receipt_scan, wait_until

pytestmark = pytest.mark.failures

needs_tesseract = pytest.mark.skipif(
    not tesseract.is_available(), reason="Tesseract не установлен"
)

# Чек ручного ввода, который можно подтвердить без замечаний.
MANUAL_RECEIPT = {
    "type": "receipt",
    "fields": {"issued_at": "2026-03-15T12:00:00+05:00", "total": "100"},
    "lines": [{"name": "Товар", "quantity": "1", "price": "100", "amount": "100"}],
}


def recognized_confidences(document: dict) -> list[float]:
    """Уверенности значений, которые прочитала система."""
    return [
        cell["confidence"]
        for cell in document["fields"].values()
        if cell["value"] is not None and cell["source"].startswith("ocr")
    ]


def create_manual(stand: Stand) -> int:
    response = stand.api.post("/documents", json=MANUAL_RECEIPT)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def edit_confirm_and_export(stand: Stand, document_id: int) -> None:
    """Просмотр, правка, подтверждение и Excel."""
    url = f"/documents/{document_id}"
    document = stand.document(document_id)
    edited = stand.api.patch(
        url,
        json={"version": document["version"], "fields": {"seller_name": "ТОО Тест"}},
    )
    assert edited.status_code == 200, edited.text
    confirmed = stand.api.post(
        f"{url}/confirm",
        json={"version": edited.json()["version"], "acknowledged_warnings": []},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert stand.api.get(f"{url}/export.xlsx").status_code == 200
    assert stand.api.get("/documents").status_code == 200


def document_count(sql) -> int:
    return sql("SELECT count(*) FROM documents")[0][0]


def summaries(stand: Stand) -> list[str]:
    """Сообщения о результате распознавания (всё, кроме ответа о приёме)."""
    return [text for text in stand.telegram.texts() if text != telegram_texts.ACCEPTED]


# ---------- распознавание ----------


@needs_tesseract
@pytest.mark.scenario(
    "luna6 недоступна",
    "Страницы читает Tesseract, пометка «Резервный OCR», уверенность не выше 0,7",
    prd="7.5",
)
def test_without_luna6_tesseract_reads_the_document(stand: Stand):
    stand.luna6_net.cut()
    stand.start_api()
    stand.start_worker()

    document = stand.wait_status(stand.upload(receipt_scan()))

    assert document["ocr_engine"] == "tesseract"
    assert (document["fallback_ocr"], document["fallback_parse"]) == (True, False)
    confidences = recognized_confidences(document)
    assert confidences and max(confidences) <= 0.7


@pytest.mark.scenario(
    "LLM недоступна",
    "Поля разбирают правила, пометка «Резервный разбор», уверенность 0,5, "
    "строки вводит человек",
    prd="7.5",
)
def test_without_the_llm_the_rules_extract_the_fields(stand: Stand):
    stand.llm_net.cut()
    stand.start_api()
    stand.start_worker()

    document = stand.wait_status(stand.upload(receipt_scan()))

    assert document["parse_mode"] == "rules"
    assert (document["fallback_ocr"], document["fallback_parse"]) == (False, True)
    assert document["lines"] == []
    assert document["fields"]["total"]["value"] == "1050.00"
    confidences = recognized_confidences(document)
    assert confidences and max(confidences) <= 0.5


@needs_tesseract
@pytest.mark.scenario(
    "luna6 и LLM недоступны вместе",
    "Документ всё равно доходит до проверки с обеими пометками",
    prd="7.5",
)
def test_without_both_models_the_document_still_reaches_review(stand: Stand):
    stand.luna6_net.cut()
    stand.llm_net.cut()
    stand.start_api()
    stand.start_worker()

    document = stand.wait_status(stand.upload(receipt_scan()))

    assert (document["fallback_ocr"], document["fallback_parse"]) == (True, True)


# ---------- Telegram ----------


@pytest.mark.scenario(
    "Telegram Bot API недоступен",
    "Веб работает, принятые ботом документы распознаются, уведомления ждут и после "
    "восстановления приходят по одному разу",
    prd="7.5",
)
def test_without_telegram_the_web_works_and_notifications_wait(stand: Stand, sql):
    stand.start_api()
    stand.start_bot()
    stand.link_telegram()
    stand.telegram.photo(receipt_scan(1))
    wait_until(
        lambda: stand.telegram.texts() == [telegram_texts.ACCEPTED], "ответ о приёме"
    )

    stand.telegram_net.cut()
    stand.start_worker()
    ((from_telegram,),) = sql("SELECT id FROM documents")
    stand.wait_status(from_telegram)
    stand.wait_status(stand.upload(receipt_scan(2)))
    # Сообщение, отправленное боту во время отказа.
    stand.telegram.photo(receipt_scan(3))

    assert sql(
        "SELECT document_id, status FROM notifications_outbox WHERE kind <> 'reply'"
    ) == [(from_telegram, "pending")]
    assert stand.telegram.texts() == [telegram_texts.ACCEPTED]

    stand.telegram_net.restore()
    # Вместо пауз автомата защиты и outbox.
    redis.Redis.from_url(REDIS_URL).delete("cb:telegram", "cb:telegram:probe")
    sql("UPDATE notifications_outbox SET next_attempt_at = now()")

    wait_until(lambda: len(summaries(stand)) == 2, "обе сводки", timeout=90)
    # Отправитель работает раз в 2 секунды: повтор успел бы прийти.
    time.sleep(3)
    assert len(summaries(stand)) == 2
    assert sql(
        "SELECT status, count(*) FROM notifications_outbox "
        "WHERE kind <> 'reply' GROUP BY status"
    ) == [("sent", 2)]


@pytest.mark.scenario(
    "Сервис bot остановлен",
    "Веб работает, уведомления отправляет worker, сообщения обрабатываются после "
    "запуска бота",
    prd="7.5",
)
def test_with_the_bot_stopped_the_worker_notifies_and_messages_wait(stand: Stand, sql):
    stand.start_api()
    bot = stand.start_bot()
    stand.link_telegram()
    stand.telegram.photo(receipt_scan(1))
    wait_until(
        lambda: stand.telegram.texts() == [telegram_texts.ACCEPTED], "ответ о приёме"
    )

    bot.stop()
    stand.telegram.photo(receipt_scan(2))
    stand.start_worker()
    stand.wait_status(stand.upload(receipt_scan(3)))
    wait_until(lambda: len(summaries(stand)) == 1, "сводка без бота")
    assert document_count(sql) == 2

    stand.start_bot()

    wait_until(lambda: len(summaries(stand)) == 2, "сводка о втором фото")
    assert document_count(sql) == 3


# ---------- внутренние компоненты ----------


@pytest.mark.scenario(
    "Redis недоступен",
    "Загрузка, бот, правка, подтверждение и Excel работают, лимиты не действуют, "
    "распознавание догоняет после восстановления",
    prd="7.5",
)
def test_without_redis_people_keep_working_and_recognition_waits(stand: Stand, sql):
    stand.start_api()
    stand.start_worker()
    stand.start_bot()
    stand.link_telegram()
    manual = create_manual(stand)

    stand.redis.cut()
    uploaded = stand.upload(receipt_scan(1))
    stand.telegram.photo(receipt_scan(2))
    wait_until(
        lambda: telegram_texts.ACCEPTED in stand.telegram.texts(), "ответ о приёме"
    )
    edit_confirm_and_export(stand, manual)
    logins = {
        stand.api.post(
            "/auth/login",
            json={"email": "nobody@mail.com", "password": "wrong-password"},
        ).status_code
        for _ in range(8)
    }
    assert logins == {401}
    statuses = "SELECT status FROM documents WHERE source <> 'manual'"
    assert sql(statuses) == [("uploaded",), ("uploaded",)]

    stand.redis.restore()
    stand.requeue_now()

    stand.wait_status(uploaded)
    wait_until(
        lambda: sql(statuses) == [("needs_review",), ("needs_review",)],
        "оба документа распознаны",
    )


@pytest.mark.scenario(
    "MinIO (хранилище файлов) недоступно",
    "Загрузка отвечает 503, бот просит отправить позже, правка, подтверждение и "
    "Excel работают, изображения не показываются",
    prd="7.5",
)
def test_without_minio_new_files_are_refused_and_documents_stay_usable(
    stand: Stand, sql
):
    stand.start_api()
    stand.start_worker()
    stand.start_bot()
    stand.link_telegram()
    recognized = stand.upload(receipt_scan(1))
    stand.wait_status(recognized)
    manual = create_manual(stand)

    stand.minio.cut()
    response = stand.api.post(
        "/documents/upload",
        files=[("files", ("late.png", receipt_scan(2), "image/png"))],
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    stand.telegram.photo(receipt_scan(3))
    wait_until(
        lambda: telegram_texts.STORAGE_UNAVAILABLE in stand.telegram.texts(),
        "ответ бота про хранилище",
    )
    # Документов без файла не появилось.
    assert document_count(sql) == 2
    edit_confirm_and_export(stand, manual)
    assert stand.document(recognized)["fields"]
    image = stand.api.get(f"/documents/{recognized}/pages/1/image")
    assert image.status_code == 503


@pytest.mark.scenario(
    "PostgreSQL недоступен",
    "API отвечает 503, бот не принимает файл и не сдвигает смещение, после "
    "восстановления обрабатывает сообщение один раз",
    prd="7.5",
)
def test_without_postgresql_the_api_answers_503_and_the_bot_keeps_the_message(
    stand: Stand, sql
):
    stand.start_api()
    stand.start_bot()
    stand.link_telegram()

    stand.db.cut()
    started = time.monotonic()
    response = stand.api.get("/documents")
    assert response.status_code == 503, response.text
    assert time.monotonic() - started < 7
    update = stand.telegram.photo(receipt_scan(1))
    time.sleep(8)
    assert stand.telegram.sent == []
    # Смещение не сдвинуто: Telegram всё ещё хранит сообщение.
    assert update in stand.telegram.updates

    stand.db.restore()

    wait_until(
        lambda: stand.telegram.texts() == [telegram_texts.ACCEPTED],
        "ответ после восстановления",
        timeout=60,
    )
    wait_until(
        lambda: stand.api.get("/documents").status_code == 200, "API снова работает"
    )
    time.sleep(2)
    assert stand.telegram.texts() == [telegram_texts.ACCEPTED]
    assert document_count(sql) == 1
