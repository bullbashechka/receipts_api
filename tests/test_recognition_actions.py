"""Действия над распознанными документами (PRD §6.6, §6.10 и решения по продукту этапа 4):
смена типа по сохранённому тексту без нового OCR, «Распознать заново» с сохранением правок,
«Распознать заново все из резервного режима»."""

import time

import make_scans as scans
from fakes import FakeLLM, FakeLuna6, extraction
from fastapi.testclient import TestClient
from make_files import jpeg
from test_recognition_ocr import doc, drain, upload
from test_recognition_pipeline import HEADER, LINES, RECEIPT_TEXT, field

from deps import job_queue

Z2_TEXT = "Форма З-2\nНакладная на отпуск запасов на сторону\nНомер документа 45"
Z2_HEADER = {
    "org_name": ("ТОО Альфа Трейд", 0.9),
    "doc_number": ("45", 0.9),
    "doc_date": ("2025-12-15", 0.9),
}


def recognized_receipt(client: TestClient, fake_luna6, fake_llm, content=None) -> dict:
    fake_luna6.say(RECEIPT_TEXT)
    fake_llm.answer = extraction("receipt", HEADER, LINES)
    document_id = upload(client, content or jpeg())
    drain()
    return doc(client, document_id)


def act(client: TestClient, document: dict, action: str, **body) -> dict:
    response = client.post(
        f"/documents/{document['id']}/{action}",
        json={"version": document["version"], **body},
    )
    assert response.status_code == 200, response.text
    return response.json()


def run_due_jobs() -> None:
    job_queue.move_due(now=time.time() + 1000)
    drain()


# --- смена типа по тексту, который уже есть ---


def test_changing_the_type_extracts_the_fields_again_from_the_saved_text(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, sql
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    fake_llm.answer = extraction("z2", Z2_HEADER)

    changed = act(client, document, "type", type="z2")

    # Документ в очереди: поля старого типа уже убраны, новые ещё не извлечены.
    assert changed["status"] == "uploaded"
    assert changed["type"] == "z2"
    assert changed["type_source"] == "user"

    drain()

    body = doc(client, document["id"])
    assert body["status"] == "needs_review"
    assert body["type"] == "z2"
    assert field(body, "org_name")["value"] == "ТОО Альфа Трейд"
    assert field(body, "org_name")["source"] == "ocr_llm"
    # Тип выбрал человек, потолка по типу нет, а OCR не повторялся.
    assert field(body, "org_name")["confidence"] == 0.9
    assert len(fake_luna6.calls) == 1
    assert fake_llm.classify_calls == []
    assert [call[0] for call in fake_llm.extract_calls] == ["receipt", "z2"]
    assert body["pages"][0]["ocr_engine"] == "luna6"


def test_the_type_change_is_in_the_audit_log(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, sql
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    fake_llm.answer = extraction("z2", Z2_HEADER)

    act(client, document, "type", type="z2")
    drain()

    actions = [
        row[0]
        for row in sql(
            "SELECT action FROM document_audit WHERE document_id = %s ORDER BY id",
            (document["id"],),
        )
    ]
    assert actions == ["created", "recognized", "type_changed", "recognized"]


def test_a_type_change_without_any_text_works_as_before(
    client: TestClient, insert_document
):
    document_id = insert_document(type="unknown", status="needs_review")
    body = client.get(f"/documents/{document_id}").json()

    changed = act(client, body, "type", type="receipt")

    assert changed["status"] == "needs_review"
    assert changed["type"] == "receipt"


def test_the_extraction_is_not_cached_across_types(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    fake_llm.answer = extraction("z2", Z2_HEADER)
    act(client, document, "type", type="z2")
    drain()
    body = doc(client, document["id"])
    fake_llm.answer = extraction("receipt", HEADER, LINES)

    act(client, body, "type", type="receipt")
    drain()

    again = doc(client, document["id"])
    assert again["type"] == "receipt"
    assert field(again, "total")["value"] == "1050.00"
    assert "org_name" not in again["fields"]


# --- «Распознать заново» сохраняет правки ---


def edit(client: TestClient, document: dict, **fields) -> dict:
    response = client.patch(
        f"/documents/{document['id']}",
        json={"version": document["version"], "fields": fields},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_reprocess_keeps_what_the_user_corrected_and_refreshes_the_rest(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, sql
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    document = edit(client, document, total="999.00", seller_name="ТОО Моё")
    # Ответ LLM на тот же текст берётся из кэша, поэтому при повторном чтении текст другой.
    fake_luna6.say(RECEIPT_TEXT + "\nПовторное чтение")
    fake_llm.answer = extraction(
        "receipt",
        {**HEADER, "seller_name": ("ТОО Чужое", 0.9), "znm": ("NEW0001", 0.9)},
        LINES,
    )

    act(client, document, "reprocess")
    drain()

    body = doc(client, document["id"])
    assert body["status"] == "needs_review"
    assert body["run_number"] == 2
    assert field(body, "total") == {
        "value": "999.00",
        "confidence": 1.0,
        "source": "user",
    }
    assert field(body, "seller_name")["value"] == "ТОО Моё"
    assert field(body, "seller_name")["source"] == "user"
    # Не правленное человеком заполнено заново.
    assert field(body, "znm")["value"] == "NEW0001"
    assert len(fake_luna6.calls) == 2


def test_the_log_says_how_much_was_kept(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, sql
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    document = edit(client, document, total="999.00", seller_name="ТОО Моё")

    act(client, document, "reprocess")

    ((details,),) = sql(
        "SELECT details FROM document_audit WHERE document_id = %s AND action = 'reprocessed'",
        (document["id"],),
    )
    assert details["kept_fields"] == 2
    assert details["kept_lines"] is False


def test_lines_the_user_changed_are_kept_and_untouched_lines_are_replaced(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, make_category
):
    make_category("Продукты")
    document = recognized_receipt(client, fake_luna6, fake_llm)
    lines = [
        {
            "id": line["id"],
            **{
                code: item["value"]
                for code, item in line["fields"].items()
                if item["value"] is not None
            },
        }
        for line in document["lines"]
    ]
    lines[0]["name"] = "Молоко (исправлено)"
    client.patch(
        f"/documents/{document['id']}",
        json={"version": document["version"], "lines": lines},
    )
    document = doc(client, document["id"])
    fake_llm.answer = extraction(
        "receipt", HEADER, [{**LINES[0], "name": ("Совсем другое", 0.9)}]
    )

    act(client, document, "reprocess")
    drain()

    body = doc(client, document["id"])
    assert [line["fields"]["name"]["value"] for line in body["lines"]] == [
        "Молоко (исправлено)",
        "Хлеб белый",
    ]


def test_lines_nobody_touched_come_from_the_new_recognition(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    document = edit(client, document, seller_name="ТОО Моё")
    fake_luna6.say(RECEIPT_TEXT + "\nПовторное чтение")
    fake_llm.answer = extraction(
        "receipt", HEADER, [{**LINES[0], "name": ("Новое имя", 0.9)}]
    )

    act(client, document, "reprocess")
    drain()

    body = doc(client, document["id"])
    assert [line["fields"]["name"]["value"] for line in body["lines"]] == ["Новое имя"]


def test_a_type_the_system_found_differently_drops_the_old_edits(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM
):
    fake_luna6.say("Документ с одним признаком: РНМ 123")
    fake_llm.says_type("receipt", 0.9)
    fake_llm.answer = extraction("receipt", HEADER, [])
    document_id = upload(client, jpeg())
    drain()
    document = edit(client, doc(client, document_id), total="999.00")
    # Во второй раз система решила, что это накладная: правки чека ей не нужны.
    fake_llm.says_type("z2", 0.9)
    fake_llm.answer = extraction("z2", Z2_HEADER)

    act(client, document, "reprocess")
    drain()

    body = doc(client, document_id)
    assert body["type"] == "z2"
    assert field(body, "org_name")["value"] == "ТОО Альфа Трейд"
    assert "total" not in body["fields"]


def test_the_type_the_user_chose_and_the_edits_stay(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    fake_llm.answer = extraction("z2", Z2_HEADER)
    changed = act(client, document, "type", type="z2")
    drain()
    document = doc(client, changed["id"])
    document = edit(client, document, doc_number="777")

    act(client, document, "reprocess")
    drain()

    body = doc(client, document["id"])
    assert body["type"] == "z2"
    assert field(body, "doc_number") == {
        "value": "777",
        "confidence": 1.0,
        "source": "user",
    }
    assert field(body, "org_name")["value"] == "ТОО Альфа Трейд"


def test_a_qr_value_is_replaced_by_what_the_user_wrote_and_the_check_says_so(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM
):
    link = "https://consumer.oofd.kz/?i=9876543210&f=600400123456&s=1050.00&t=20251215T143210"
    page = scans.as_png(
        scans.with_qr(scans.page(scans.RECEIPT_LINES, size=(1000, 1500)), link)
    )
    document = recognized_receipt(client, fake_luna6, fake_llm, content=page)
    document = edit(client, document, total="1060.00")

    act(client, document, "reprocess")
    drain()

    body = doc(client, document["id"])
    assert field(body, "total")["source"] == "user"
    result = next(item for item in body["checks"] if item["code"] == "QR_MATCH")
    assert result["result"] == "failed"


# --- «Распознать заново все из резервного режима» ---


def mark(
    sql, document_id: int, ocr_engine: str | None = None, parse_mode: str | None = None
):
    sql(
        "UPDATE documents SET ocr_engine = COALESCE(%s, ocr_engine), "
        "parse_mode = COALESCE(%s, parse_mode) WHERE id = %s",
        (ocr_engine, parse_mode, document_id),
    )


def test_only_documents_from_a_fallback_mode_are_sent_again(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, sql
):
    good = recognized_receipt(client, fake_luna6, fake_llm)
    ocr_fallback = recognized_receipt(
        client, fake_luna6, fake_llm, content=jpeg(65, 48)
    )
    parse_fallback = recognized_receipt(
        client, fake_luna6, fake_llm, content=jpeg(66, 48)
    )
    mark(sql, ocr_fallback["id"], ocr_engine="tesseract")
    mark(sql, parse_fallback["id"], parse_mode="rules")

    response = client.post("/documents/reprocess-degraded")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "count": 2,
        "total": 2,
        "document_ids": [ocr_fallback["id"], parse_fallback["id"]],
    }
    assert doc(client, good["id"])["run_number"] == 1
    assert doc(client, ocr_fallback["id"])["status"] == "uploaded"
    assert doc(client, parse_fallback["id"])["run_number"] == 2


def test_the_documents_come_back_recognised_by_the_main_components(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, sql
):
    first = recognized_receipt(client, fake_luna6, fake_llm)
    mark(sql, first["id"], ocr_engine="tesseract", parse_mode="rules")

    client.post("/documents/reprocess-degraded")
    drain()

    body = doc(client, first["id"])
    assert (body["ocr_engine"], body["parse_mode"]) == ("luna6", "llm")
    assert body["fallback_ocr"] is False and body["fallback_parse"] is False


def test_the_users_edits_survive_the_bulk_action_too(
    client: TestClient, fake_luna6: FakeLuna6, fake_llm: FakeLLM, sql
):
    document = recognized_receipt(client, fake_luna6, fake_llm)
    document = edit(client, document, total="999.00")
    mark(sql, document["id"], parse_mode="rules")

    client.post("/documents/reprocess-degraded")
    drain()

    assert field(doc(client, document["id"]), "total")["value"] == "999.00"


def test_confirmed_and_foreign_documents_are_left_alone(
    client: TestClient,
    fake_luna6: FakeLuna6,
    fake_llm: FakeLLM,
    sql,
    create_user_and_return_auth,
):
    mine = recognized_receipt(client, fake_luna6, fake_llm)
    verified = recognized_receipt(client, fake_luna6, fake_llm, content=jpeg(65, 48))
    mark(sql, mine["id"], parse_mode="rules")
    mark(sql, verified["id"], parse_mode="rules")
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (verified["id"],))
    other = create_user_and_return_auth("other@example.com")
    foreign = client.post(
        "/documents",
        headers=other,
        json={"type": "receipt", "fields": {"total": "5"}, "lines": []},
    ).json()
    mark(sql, foreign["id"], parse_mode="rules")

    response = client.post("/documents/reprocess-degraded")

    assert response.json()["document_ids"] == [mine["id"]]
    assert (
        sql("SELECT run_number FROM documents WHERE id = %s", (foreign["id"],))[0][0]
        == 1
    )


def test_with_nothing_to_redo_the_answer_is_empty(client: TestClient):
    response = client.post("/documents/reprocess-degraded")

    assert response.status_code == 200
    assert response.json() == {"count": 0, "total": 0, "document_ids": []}


def test_a_manual_document_is_not_a_candidate(client: TestClient, make_document, sql):
    document = make_document("receipt", {"total": "5"}, [])
    mark(sql, document["id"], parse_mode="rules")

    assert client.post("/documents/reprocess-degraded").json()["count"] == 0
