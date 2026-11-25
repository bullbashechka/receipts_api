"""Этап OCR конвейера (PRD §6.5, §7.1, §7.3-§7.5): загрузка через API, обработка очереди как
worker, подменённая luna6 и настоящий Tesseract."""

import threading
import time

import httpx
import make_scans as scans
import psycopg
import pytest
from fakes import NEUTRAL_TEXT, FakeLuna6
from fastapi.testclient import TestClient
from make_files import jpeg, pdf

import config
import pipeline
import tesseract
import worker
from deps import job_queue, storage
from luna6 import Luna6Client
from resilience import CircuitBreaker

needs_tesseract = pytest.mark.skipif(
    not tesseract.is_available(), reason="Tesseract не установлен"
)

RECEIPT = scans.page(scans.RECEIPT_LINES, size=(1000, 1500))


def upload(client: TestClient, content: bytes, name: str = "check.png") -> int:
    response = client.post(
        "/documents/upload",
        files=[("files", (name, content, "application/octet-stream"))],
    )
    assert response.status_code == 202, response.text
    assert response.json()[0]["result"] == "created", response.json()
    return response.json()[0]["document_id"]


def drain() -> int:
    handled = 0
    while batch := job_queue.read("test-worker", count=10):
        for job in batch:
            worker.handle_job(job)
            handled += 1
    return handled


def pages_of(sql, document_id: int) -> list[tuple]:
    return sql(
        "SELECT page_number, ocr_engine, ocr_text, processed_key FROM document_pages "
        "WHERE document_id = %s ORDER BY page_number",
        (document_id,),
    )


def doc(client: TestClient, document_id: int) -> dict:
    response = client.get(f"/documents/{document_id}")
    assert response.status_code == 200
    return response.json()


def ocr_engine_of(sql, document_id: int) -> str | None:
    return sql("SELECT ocr_engine FROM documents WHERE id = %s", (document_id,))[0][0]


def real_luna6(handler, **overrides) -> Luna6Client:
    """Настоящий клиент luna6 с подменённым сервером: проверяет повторы и автомат защиты."""
    options = {
        "api_url": "https://luna6.example/v1",
        "api_key": "k",
        "model": "luna",
        "timeout": 20.0,
        "breaker": CircuitBreaker("luna6", client=job_queue.client),
        "transport": httpx.MockTransport(handler),
        "sleep": lambda seconds: None,
    }
    options.update(overrides)
    return Luna6Client(**options)  # type: ignore[arg-type]


def says(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


# --- luna6 читает страницы ---


def test_luna6_reads_the_pages_and_the_text_is_kept_per_page(
    client: TestClient, sql, fake_luna6: FakeLuna6
):
    fake_luna6.say("ИТОГО 100,00")
    document_id = upload(client, jpeg())

    drain()

    assert doc(client, document_id)["status"] == "needs_review"
    ((number, engine, text, key),) = pages_of(sql, document_id)
    assert (number, engine, text) == (1, "luna6", "ИТОГО 100,00")
    assert ocr_engine_of(sql, document_id) == "luna6"
    assert key is not None


def test_a_multipage_document_is_read_page_by_page(
    client: TestClient, sql, fake_luna6: FakeLuna6
):
    fake_luna6.say("текст страницы")
    document_id = upload(client, pdf(pages=3))

    drain()

    rows = pages_of(sql, document_id)
    assert [row[0] for row in rows] == [1, 2, 3]
    assert {row[1] for row in rows} == {"luna6"}
    assert len(fake_luna6.calls) == 3


def test_processed_pages_are_stored_and_served(
    client: TestClient, fake_luna6: FakeLuna6
):
    document_id = upload(client, jpeg())
    drain()

    response = client.get(f"/documents/{document_id}/pages/1/image?variant=processed")

    assert response.status_code == 200
    assert response.content.startswith(b"\x89PNG")
    original = client.get(f"/documents/{document_id}/pages/1/image?variant=original")
    assert original.status_code == 200


def test_a_poor_photo_keeps_its_warning_on_the_page(client: TestClient):
    small = scans.page(scans.RECEIPT_LINES, size=(600, 840), font_size=22)
    document_id = upload(client, scans.as_png(small))

    drain()

    (page,) = doc(client, document_id)["pages"]
    assert "Низкое разрешение, точность распознавания снижена" in page["warnings"]


# --- резервный OCR ---


@needs_tesseract
def test_when_luna6_is_down_tesseract_reads_the_document(
    client: TestClient, sql, fake_luna6: FakeLuna6
):
    fake_luna6.fail()
    document_id = upload(client, scans.as_png(RECEIPT))

    drain()

    assert doc(client, document_id)["status"] == "needs_review"
    ((_, engine, text, _),) = pages_of(sql, document_id)
    assert engine == "tesseract"
    assert "ИТОГО" in text
    assert ocr_engine_of(sql, document_id) == "tesseract"


@needs_tesseract
def test_one_page_from_each_engine_makes_the_document_mixed(
    client: TestClient, sql, fake_luna6: FakeLuna6
):
    lock = threading.Lock()
    answers = iter(["страница от luna6"])

    def one_page_only(png: bytes) -> str:
        with lock:
            try:
                return next(answers)
            except StopIteration:
                from luna6 import Luna6Error

                raise Luna6Error("down") from None

    fake_luna6.responder = one_page_only
    document_id = upload(client, pdf(pages=2))

    drain()

    engines = {row[1] for row in pages_of(sql, document_id)}
    assert engines == {"luna6", "tesseract"}
    assert ocr_engine_of(sql, document_id) == "mixed"


def test_a_document_without_any_text_is_a_processing_error_that_keeps_its_pages(
    client: TestClient, sql, fake_luna6: FakeLuna6
):
    fake_luna6.say("   ")
    document_id = upload(client, jpeg())

    drain()

    body = doc(client, document_id)
    assert body["status"] == "failed"
    assert body["failure_reason"] == "На изображении не найден текст"
    assert len(body["pages"]) == 1


@needs_tesseract
def test_a_blank_page_read_by_tesseract_is_a_processing_error(
    client: TestClient, fake_luna6: FakeLuna6
):
    fake_luna6.fail()
    blank = scans.as_png(scans.page([""], size=(1000, 1100)))
    document_id = upload(client, blank)

    drain()

    body = doc(client, document_id)
    assert body["status"] == "failed"
    assert body["failure_reason"] == "На изображении не найден текст"


# --- повторы, автомат защиты, бюджет времени (настоящий клиент luna6) ---


@pytest.mark.scenario(
    "luna6 дважды отвечает 503, затем успешно",
    "Страница распознана luna6 за одну обработку",
    prd="7.3",
)
def test_two_503_and_a_third_success_are_one_luna6_recognition(
    client: TestClient, sql, monkeypatch
):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503) if len(calls) < 3 else says("ответ luna6")

    monkeypatch.setattr(worker, "luna6_client", real_luna6(handler))
    document_id = upload(client, jpeg())

    drain()

    assert len(calls) == 3
    assert pages_of(sql, document_id)[0][1:3] == ("luna6", "ответ luna6")


@needs_tesseract
def test_a_400_from_luna6_goes_to_tesseract_without_retries(
    client: TestClient, sql, monkeypatch
):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(400, json={"error": "bad"})

    monkeypatch.setattr(worker, "luna6_client", real_luna6(handler))
    document_id = upload(client, scans.as_png(RECEIPT))

    drain()

    assert len(calls) == 1
    assert pages_of(sql, document_id)[0][1] == "tesseract"


@needs_tesseract
def test_after_five_failures_the_next_documents_skip_luna6_entirely(
    client: TestClient, sql, monkeypatch
):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    monkeypatch.setattr(worker, "luna6_client", real_luna6(handler))
    ids = [
        upload(client, scans.as_png(scans.rotate(RECEIPT, 0.01 * n)))
        for n in range(1, 4)
    ]

    drain()

    # Три попытки первого документа и две второго открывают автомат; третий идёт мимо luna6.
    assert len(calls) == 5
    assert [pages_of(sql, i)[0][1] for i in ids] == ["tesseract"] * 3


@needs_tesseract
def test_an_exhausted_time_budget_sends_the_page_straight_to_tesseract(
    client: TestClient, sql, monkeypatch
):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return says("не должна быть вызвана")

    monkeypatch.setattr(worker, "luna6_client", real_luna6(handler))
    monkeypatch.setattr(config, "OCR_BUDGET_SECONDS", 0.001)
    monkeypatch.setattr(pipeline.config, "OCR_BUDGET_SECONDS", 0.001)
    document_id = upload(client, scans.as_png(RECEIPT))
    time.sleep(0.01)

    drain()

    assert calls == []
    assert pages_of(sql, document_id)[0][1] == "tesseract"


# --- возобновление после сбоя ---


def test_a_retry_does_not_call_luna6_again_for_pages_already_read(
    client: TestClient, sql, fake_luna6: FakeLuna6, monkeypatch
):
    fake_luna6.say("текст")
    real_save = pipeline.save_page_text
    failed: list[int] = []

    def flaky_save(conn, document_id, lease, *, number, text, engine):
        if number == 2 and not failed:
            failed.append(number)
            raise psycopg.OperationalError("database went away")
        return real_save(
            conn, document_id, lease, number=number, text=text, engine=engine
        )

    monkeypatch.setattr(pipeline, "save_page_text", flaky_save)
    document_id = upload(client, pdf(pages=2))

    drain()

    # Первая обработка прочитала обе страницы, но записать успела только первую.
    assert doc(client, document_id)["status"] == "uploaded"
    assert len(fake_luna6.calls) == 2
    assert [row[1] for row in pages_of(sql, document_id)] == ["luna6", None]

    job_queue.move_due(now=time.time() + 1000)
    sql("UPDATE documents SET queued_at = now() WHERE id = %s", (document_id,))
    drain()

    assert doc(client, document_id)["status"] == "needs_review"
    assert len(fake_luna6.calls) == 3
    assert {row[1] for row in pages_of(sql, document_id)} == {"luna6"}


def test_a_missing_tesseract_is_an_environment_failure_that_is_retried_later(
    client: TestClient, sql, fake_luna6: FakeLuna6, monkeypatch
):
    fake_luna6.fail()
    monkeypatch.setattr(tesseract, "_find", lambda: None)
    document_id = upload(client, jpeg())

    drain()

    body = doc(client, document_id)
    assert body["status"] == "uploaded"
    assert body["failure_reason"] is None


def test_a_document_deleted_while_it_is_read_leaves_nothing_behind(
    client: TestClient, sql, fake_luna6: FakeLuna6
):
    document_id = upload(client, jpeg())

    def read_then_the_user_deletes(png: bytes) -> str:
        client.delete(f"/documents/{document_id}")
        return NEUTRAL_TEXT

    fake_luna6.responder = read_then_the_user_deletes

    drain()

    assert sql("SELECT count(*) FROM document_pages")[0][0] == 0
    assert sql("SELECT count(*) FROM document_stage_results")[0][0] == 0
    assert list(storage.iter_objects()) == []


# --- GET /documents/{id}/ocr-text ---


def test_ocr_text_is_served_per_page_without_handwriting_marks(
    client: TestClient, fake_luna6: FakeLuna6
):
    fake_luna6.say("Номер документа ⟦45⟧\nИтого 100")
    document_id = upload(client, jpeg())
    drain()

    response = client.get(f"/documents/{document_id}/ocr-text")

    assert response.status_code == 200
    assert response.json() == {
        "ocr_engine": "luna6",
        "pages": [
            {
                "page_number": 1,
                "ocr_engine": "luna6",
                "text": "Номер документа 45\nИтого 100",
            }
        ],
        "matches": [],
    }


def test_ocr_text_tells_where_the_current_values_are_found(
    client: TestClient, make_document, sql
):
    document = make_document(
        "receipt",
        {"total": "1280", "seller_name": "ТОО Ромашка"},
        [{"name": "Молоко", "amount": "1280"}],
    )
    text = "ТОО Ромашка\nМолоко  1 280,00\nИТОГО 1 280,00"
    sql(
        "INSERT INTO document_pages (document_id, page_number, ocr_text, ocr_engine) "
        "VALUES (%s, 1, %s, 'luna6')",
        (document["id"], text),
    )

    matches = client.get(f"/documents/{document['id']}/ocr-text").json()["matches"]

    def found(scope, code):
        return [
            text[m["start"] : m["end"]]
            for m in matches
            if m["scope"] == scope and m["code"] == code and m["page_number"] == 1
        ]

    # Все вхождения суммы: из шапки и из строки подсвечиваются обе.
    assert found("header", "total") == ["1 280,00", "1 280,00"]
    assert found("header", "seller_name") == ["ТОО Ромашка"]
    assert found("line", "name") == ["Молоко"]
    line_id = document["lines"][0]["id"]
    assert {m["line_id"] for m in matches if m["scope"] == "line"} == {line_id}
    assert all(m["line_id"] is None for m in matches if m["scope"] == "header")


def test_ocr_text_of_someone_elses_document_is_not_found(
    client: TestClient, create_user_and_return_auth, fake_luna6: FakeLuna6
):
    document_id = upload(client, jpeg())
    drain()
    other = create_user_and_return_auth("other@example.com")

    response = client.get(f"/documents/{document_id}/ocr-text", headers=other)

    assert response.status_code == 404
