"""Проверки, которые появились вместе с распознаванием: сверка с QR, чек возврата и «несколько
документов» (PRD §6.8, §6.9 и решения по продукту этапа 4). Признаки хранит
documents.recognition, их записывает конвейер; тест кладёт их напрямую и запускает пересчёт
сохранением правки."""

import json

import pytest
from fastapi.testclient import TestClient

ISSUED = "2025-12-15T14:32:10+05:00"
RECEIPT = {
    "issued_at": ISSUED,
    "total": "1050.00",
    "fiscal_sign": "9876543210",
    "rnm": "600400123456",
}
QR_DATA = {
    "fiscal_sign": "9876543210",
    "rnm": "600400123456",
    "total": "1050.00",
    "issued_at": ISSUED,
}


LINE = {"name": "Товар", "quantity": "1", "price": "1050", "amount": "1050"}


def recognized(
    client: TestClient, sql, make_document, recognition: dict, **fields
) -> dict:
    """Чек с заданными признаками распознавания; проверки пересчитаны."""
    document = make_document("receipt", {**RECEIPT, **fields}, [LINE])
    sql(
        "UPDATE documents SET recognition = %s WHERE id = %s",
        (json.dumps(recognition), document["id"]),
    )
    return touch(client, document["id"])


def touch(client: TestClient, document_id: int, **changes) -> dict:
    """Сохраняет правку, чтобы проверки посчитались заново."""
    current = client.get(f"/documents/{document_id}").json()
    if not changes:
        # Любая правка, которая не трогает сверяемые поля; у З-2 нет продавца.
        field = "seller_name" if current["type"] == "receipt" else "transport_org"
        changes = {field: f"ТОО {current['version']}"}
    response = client.patch(
        f"/documents/{document_id}",
        json={"version": current["version"], "fields": changes},
    )
    assert response.status_code == 200, response.text
    return response.json()


def check(document: dict, code: str) -> dict:
    return next(item for item in document["checks"] if item["code"] == code)


def qr(status="read", data=None, replaced=None) -> dict:
    return {"qr": {"status": status, "data": data or {}, "replaced": replaced or {}}}


# --- QR_MATCH ---


def test_without_qr_data_the_check_is_skipped(client, sql, make_document):
    document = recognized(client, sql, make_document, qr("absent"))

    result = check(document, "QR_MATCH")
    assert result["result"] == "skipped"
    assert result["message"] == "QR-код не найден"


def test_an_unreadable_qr_is_reported(client, sql, make_document):
    document = recognized(client, sql, make_document, qr("unreadable"))

    result = check(document, "QR_MATCH")
    assert result["result"] == "skipped"
    assert result["message"] == "QR-код найден, но не прочитан"


def test_several_qr_codes_are_not_compared(client, sql, make_document):
    document = recognized(client, sql, make_document, qr("multiple"))

    result = check(document, "QR_MATCH")
    assert result["result"] == "skipped"
    assert "несколько" in result["message"]


def test_fields_that_agree_with_the_qr_pass(client, sql, make_document):
    document = recognized(client, sql, make_document, qr("read", QR_DATA))

    result = check(document, "QR_MATCH")
    assert result["result"] == "passed"
    assert result["message"] is None


def test_values_replaced_by_the_qr_are_reported_but_do_not_fail(
    client, sql, make_document
):
    document = recognized(
        client, sql, make_document, qr("read", QR_DATA, replaced={"total": "1060.00"})
    )

    result = check(document, "QR_MATCH")
    assert result["result"] == "passed"
    assert result["message"] == "Значения заменены данными QR: Итог"
    assert document["warnings_count"] == 0


def test_a_value_the_user_changed_against_the_qr_fails_the_check(
    client, sql, make_document
):
    document = recognized(
        client, sql, make_document, qr("read", QR_DATA), total="1060.00"
    )

    result = check(document, "QR_MATCH")
    assert result["result"] == "failed"
    assert "Итог" in result["message"]
    assert "1 050,00" in result["message"]
    assert result["fields"] == ["fields.total"]
    assert result["details"]["qr"]["total"] == "1050.00"


def test_a_cleared_field_is_not_a_mismatch(client, sql, make_document):
    document = make_document(
        "receipt", {"issued_at": ISSUED, "total": "1050.00"}, [LINE]
    )
    sql(
        "UPDATE documents SET recognition = %s WHERE id = %s",
        (json.dumps(qr("read", QR_DATA)), document["id"]),
    )

    result = check(touch(client, document["id"]), "QR_MATCH")

    assert result["result"] == "passed"


def test_a_difference_below_a_kopeck_and_within_the_minute_is_no_mismatch(
    client, sql, make_document
):
    document = recognized(
        client,
        sql,
        make_document,
        qr("read", QR_DATA),
        total="1050.01",
        issued_at="2025-12-15T14:32:59+05:00",
        fiscal_sign="0009876543210",
    )

    assert check(document, "QR_MATCH")["result"] == "passed"


def test_a_manual_document_has_no_qr_to_compare(client, make_document):
    document = make_document("receipt", RECEIPT, [LINE])

    assert check(document, "QR_MATCH")["result"] == "skipped"


# --- RETURN_RECEIPT ---


def test_a_return_receipt_fails_the_check_and_must_be_acknowledged(
    client, sql, make_document
):
    document = recognized(client, sql, make_document, {"is_return": True})

    result = check(document, "RETURN_RECEIPT")
    assert result["result"] == "failed"
    assert result["message"] == "Это чек возврата, его сумма будет учтена как расход"

    confirm = client.post(
        f"/documents/{document['id']}/confirm",
        json={"version": document["version"], "acknowledged_warnings": []},
    )
    assert confirm.status_code == 409

    accepted = client.post(
        f"/documents/{document['id']}/confirm",
        json={
            "version": document["version"],
            "acknowledged_warnings": ["RETURN_RECEIPT"],
        },
    )
    assert accepted.status_code == 200


def test_an_ordinary_receipt_passes_the_return_check(client, sql, make_document):
    document = recognized(client, sql, make_document, {"is_return": False})

    assert check(document, "RETURN_RECEIPT")["result"] == "passed"


def test_a_z2_has_no_return_check(make_document):
    document = make_document(
        "z2",
        {"org_name": "ТОО", "doc_number": "7", "doc_date": "2025-12-15"},
        [],
    )

    assert "RETURN_RECEIPT" not in {item["code"] for item in document["checks"]}


# --- MULTIPLE_DOCUMENTS ---


@pytest.mark.parametrize("doc_type", ["receipt", "z2"])
def test_several_documents_in_one_file_fail_the_check(
    client, sql, make_document, doc_type
):
    fields = (
        RECEIPT
        if doc_type == "receipt"
        else {"org_name": "ТОО", "doc_number": "7", "doc_date": "2025-12-15"}
    )
    document = make_document(doc_type, fields, [])
    sql(
        "UPDATE documents SET recognition = %s WHERE id = %s",
        (json.dumps({"multiple_documents": True}), document["id"]),
    )

    result = check(touch(client, document["id"]), "MULTIPLE_DOCUMENTS")

    assert result["result"] == "failed"
    assert (
        result["message"]
        == "Похоже, в файле несколько документов, загрузите их по отдельности"
    )


def test_one_document_per_file_passes(client, sql, make_document):
    document = recognized(client, sql, make_document, {"multiple_documents": False})

    assert check(document, "MULTIPLE_DOCUMENTS")["result"] == "passed"


def test_a_manual_document_passes_both_new_checks(make_document):
    document = make_document("receipt", RECEIPT, [])

    assert check(document, "MULTIPLE_DOCUMENTS")["result"] == "passed"
    assert check(document, "RETURN_RECEIPT")["result"] == "passed"


# --- категория не считается замечанием ---


def test_a_doubtful_category_is_not_a_warning(client, sql, make_document):
    document = make_document(
        "receipt",
        {"issued_at": ISSUED, "total": "100.00"},
        [{"name": "Хлеб", "quantity": "1", "price": "100", "amount": "100"}],
    )
    sql(
        'UPDATE document_lines SET confidence = confidence || \'{"category_id": 0.3, '
        '"name": 0.3}\'::jsonb WHERE document_id = %s',
        (document["id"],),
    )

    refreshed = touch(client, document["id"])

    # Название с низкой уверенностью считается, категория нет.
    assert refreshed["warnings_count"] == 1
