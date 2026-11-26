"""Присоединение листа к документу: второй лист накладной, сфотографированный отдельно,
становится следующими страницами документа, а не отдельной записью. Подсказка «похоже на
продолжение» и действие POST /documents/{id}/attach."""

import struct
from dataclasses import replace
from datetime import timedelta

import pytest
from fakes import FakeLLM, FakeLuna6, extraction
from fastapi.testclient import TestClient
from make_files import jpeg
from test_recognition_ocr import drain

import limits
from deps import storage
from llm import Classification

# Первый лист: шапка формы З-2 с номером и датой.
FIRST_SHEET_TEXT = (
    "Форма З-2\nНАКЛАДНАЯ НА ОТПУСК ЗАПАСОВ НА СТОРОНУ\nНомер документа 0098\n"
    "Дата составления 15.12.2025\nподлежит отпуску\nотпущено"
)
# Второй лист: только хвост с подписями, ни номера, ни даты, ни суммы.
SECOND_SHEET_TEXT = "подпись расшифровка подписи"

FIRST_SHEET = (64, 48)
SECOND_SHEET = (90, 60)


def png_width(png: bytes) -> int:
    return struct.unpack(">I", png[16:20])[0]


@pytest.fixture
def sheets(fake_luna6: FakeLuna6, fake_llm: FakeLLM) -> None:
    """luna6 читает лист по его ширине: так тексты не зависят от порядка чтения страниц."""
    fake_luna6.responder = lambda png: (
        SECOND_SHEET_TEXT if png_width(png) == SECOND_SHEET[0] else FIRST_SHEET_TEXT
    )
    fake_llm.classification = Classification("unknown", 0.9)
    fake_llm.answer = extraction(
        "z2",
        {
            "org_name": ("ТОО Digital Steppe Systems", 0.9),
            "doc_number": ("0098", 0.9),
            "doc_date": ("2025-12-15", 0.9),
        },
    )


def upload(client: TestClient, size: tuple[int, int], color=(200, 30, 30)) -> int:
    response = client.post(
        "/documents/upload",
        files=[
            ("files", ("sheet.jpg", jpeg(*size, color), "application/octet-stream"))
        ],
    )
    assert response.json()[0]["result"] == "created", response.json()
    return response.json()[0]["document_id"]


@pytest.fixture
def pair(client: TestClient, sheets) -> tuple[int, int]:
    """Накладная и её второй лист, оба распознаны."""
    first = upload(client, FIRST_SHEET)
    second = upload(client, SECOND_SHEET)
    drain()
    return first, second


def doc(client: TestClient, document_id: int) -> dict:
    response = client.get(f"/documents/{document_id}")
    assert response.status_code == 200, response.text
    return response.json()


def attach(client: TestClient, sheet: int, target: int, version=None, headers=None):
    return client.post(
        f"/documents/{sheet}/attach",
        json={
            "version": version
            if version is not None
            else doc(client, sheet)["version"],
            "target_id": target,
        },
        headers=headers,
    )


def audit_actions(client: TestClient, document_id: int) -> list[str]:
    return [e["action"] for e in client.get(f"/documents/{document_id}/audit").json()]


# --- подсказка ---


def test_a_sheet_without_a_header_points_to_the_document_before_it(client, pair):
    first, second = pair

    assert doc(client, first)["type"] == "z2"
    assert doc(client, second)["type"] == "unknown"
    assert doc(client, second)["continuation_of"] == first
    assert doc(client, first)["continuation_of"] is None

    items = {item["id"]: item for item in client.get("/documents").json()["items"]}
    assert items[second]["continuation_of"] == first
    assert items[first]["continuation_of"] is None


def test_the_suggestion_skips_other_sheets_of_the_same_document(client, sheets):
    first = upload(client, FIRST_SHEET)
    second = upload(client, SECOND_SHEET)
    third = upload(client, SECOND_SHEET, color=(10, 200, 10))
    drain()

    assert doc(client, second)["continuation_of"] == first
    assert doc(client, third)["continuation_of"] == first


def test_a_sheet_uploaded_much_later_gets_no_suggestion(client, pair, sql):
    first, second = pair
    sql(
        "UPDATE documents SET created_at = created_at - %s WHERE id = %s",
        (timedelta(minutes=11), first),
    )

    assert doc(client, second)["continuation_of"] is None


def test_a_sheet_with_a_number_is_a_document_of_its_own(client, pair):
    _, second = pair
    current = doc(client, second)
    client.post(
        f"/documents/{second}/type", json={"version": current["version"], "type": "z2"}
    )
    drain()
    current = doc(client, second)
    response = client.patch(
        f"/documents/{second}",
        json={"version": current["version"], "fields": {"doc_number": "17"}},
    )
    assert response.status_code == 200, response.text

    assert doc(client, second)["continuation_of"] is None


def test_there_is_no_suggestion_while_the_document_before_is_confirmed(
    client, pair, sql
):
    first, second = pair
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (first,))

    assert doc(client, second)["continuation_of"] is None


# --- присоединение ---


def test_an_attached_sheet_becomes_the_next_pages_of_the_document(client, pair, sql):
    first, second = pair

    response = attach(client, second, first)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == first
    assert response.json()["status"] == "uploaded"
    assert client.get(f"/documents/{second}").status_code == 404

    drain()

    body = doc(client, first)
    assert body["status"] == "needs_review"
    assert body["type"] == "z2"
    assert body["page_count"] == 2
    image = client.get(f"/documents/{first}/pages/2/image")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"

    assert audit_actions(client, first)[-3:] == [
        "sheet_attached",
        "reprocessed",
        "recognized",
    ]
    ((details,),) = sql(
        "SELECT details FROM document_audit WHERE document_id = %s "
        "AND action = 'attached'",
        (second,),
    )
    assert details["target_id"] == first
    assert details["snapshot"]["type"] == "unknown"


def test_the_sheets_keep_the_order_of_upload(client, sheets, sql):
    first = upload(client, FIRST_SHEET)
    second = upload(client, SECOND_SHEET)
    third = upload(client, SECOND_SHEET, color=(10, 200, 10))
    drain()

    assert attach(client, third, first).status_code == 200
    drain()
    assert attach(client, second, first).status_code == 200
    drain()

    assert sql(
        "SELECT from_document_id FROM document_sheets WHERE document_id = %s "
        "ORDER BY from_document_id",
        (first,),
    ) == [(second,), (third,)]
    assert doc(client, first)["page_count"] == 3


def test_an_edit_of_the_document_survives_attaching_a_sheet(client, pair):
    first, second = pair
    current = doc(client, first)
    client.patch(
        f"/documents/{first}",
        json={"version": current["version"], "fields": {"transport_org": "Жедел"}},
    )

    attach(client, second, first)
    drain()

    cell = doc(client, first)["fields"]["transport_org"]
    assert cell == {"value": "Жедел", "confidence": 1.0, "source": "user"}


def test_the_file_of_an_attached_sheet_is_a_duplicate_of_its_document(client, pair):
    first, second = pair
    attach(client, second, first)
    drain()

    response = client.post(
        "/documents/upload",
        files=[
            ("files", ("again.jpg", jpeg(*SECOND_SHEET), "application/octet-stream"))
        ],
    )

    assert response.json()[0]["result"] == "duplicate"
    assert response.json()[0]["document_id"] == first


def test_deleting_the_document_removes_the_files_of_its_sheets(client, pair):
    first, second = pair
    attach(client, second, first)
    drain()
    user_id = client.get("/me").json()["id"]

    assert client.delete(f"/documents/{first}").status_code == 204

    assert list(storage.iter_objects(f"{user_id}/{first}/")) == []
    assert list(storage.iter_objects(f"{user_id}/{second}/")) == []


# --- отказы ---


def test_a_document_cannot_be_attached_to_itself(client, pair):
    _, second = pair

    response = attach(client, second, second)

    assert response.status_code == 422
    assert response.json()["detail"] == "Нельзя присоединить документ к самому себе"


def test_a_stale_card_cannot_attach(client, pair):
    first, second = pair

    response = attach(client, second, first, version=doc(client, second)["version"] - 1)

    assert response.status_code == 409


def test_a_sheet_cannot_be_attached_to_a_confirmed_document(client, pair, sql):
    first, second = pair
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (first,))

    response = attach(client, second, first)

    assert response.status_code == 409
    assert response.json()["detail"] == (
        f"Нельзя присоединить к документу № {first} в статусе проверен"
    )
    assert doc(client, second)["status"] == "needs_review"


def test_a_sheet_cannot_be_attached_to_a_document_without_a_file(
    client, pair, make_document
):
    _, second = pair
    manual = make_document("z2")

    response = attach(client, second, manual["id"])

    assert response.status_code == 409
    assert response.json()["detail"] == "Нет исходного файла для распознавания"


def test_a_sheet_cannot_be_attached_to_a_foreign_document(
    client, pair, create_user_and_return_auth
):
    _, second = pair
    stranger = create_user_and_return_auth(email="other@mail.com")
    foreign = client.post(
        "/documents", json={"type": "z2", "fields": {}, "lines": []}, headers=stranger
    ).json()["id"]

    response = attach(client, second, foreign)

    assert response.status_code == 404
    assert response.json()["detail"] == f"Документ № {foreign} не найден"


def test_a_foreign_sheet_cannot_be_attached(client, pair, create_user_and_return_auth):
    first, second = pair
    stranger = create_user_and_return_auth(email="other@mail.com")

    response = attach(client, second, first, version=1, headers=stranger)

    assert response.status_code == 404


def test_attaching_spends_the_reprocessing_limit(client, sheets, monkeypatch):
    monkeypatch.setattr(limits, "REPROCESS", replace(limits.REPROCESS, max=1))
    first = upload(client, FIRST_SHEET)
    second = upload(client, SECOND_SHEET)
    third = upload(client, SECOND_SHEET, color=(10, 200, 10))
    drain()
    assert attach(client, second, first).status_code == 200
    drain()

    response = attach(client, third, first)

    assert response.status_code == 429
    assert doc(client, third)["status"] == "needs_review"


def test_when_the_storage_is_down_nothing_is_attached_and_the_limit_is_kept(
    client, pair, monkeypatch, request
):
    first, second = pair
    monkeypatch.setattr(limits, "REPROCESS", replace(limits.REPROCESS, max=1))
    request.getfixturevalue("storage_down")

    response = attach(client, second, first)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert doc(client, second)["status"] == "needs_review"
    assert doc(client, first)["status"] == "needs_review"

    # Хранилище вернулось: место в лимите из одного действия не потрачено.
    monkeypatch.undo()
    monkeypatch.setattr(limits, "REPROCESS", replace(limits.REPROCESS, max=1))
    assert attach(client, second, first).status_code == 200
