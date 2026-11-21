"""Документы: создание вручную, чтение, список и журнал (задачи 1.6, 1.7)."""

import pytest
from fastapi.testclient import TestClient

RECEIPT_CODES = {
    "seller_name",
    "seller_bin",
    "rnm",
    "znm",
    "fiscal_sign",
    "receipt_number",
    "issued_at",
    "total",
    "vat_total",
    "payment_method",
    "discount",
}
RECEIPT_LINE_CODES = {
    "name",
    "quantity",
    "price",
    "amount",
    "discount",
    "vat_rate",
    "vat_amount",
    "category_id",
}
Z2_CODES = {
    "org_name",
    "org_bin",
    "doc_number",
    "doc_date",
    "sender_name",
    "recipient_name",
    "responsible_person",
    "transport_org",
    "ttn_number",
    "ttn_date",
    "total_qty_to_release",
    "total_qty_released",
    "total_amount_with_vat",
    "total_vat",
    "qty_in_words",
    "amount_in_words",
    "release_permitted_position",
    "release_permitted_name",
    "chief_accountant_name",
    "released_by_name",
    "received_by_name",
    "poa_number",
    "poa_date",
    "poa_issued_to",
    "prices_include_vat",
}
Z2_LINE_CODES = {
    "line_no",
    "name",
    "nomenclature_number",
    "unit",
    "qty_to_release",
    "qty_released",
    "price",
    "amount_with_vat",
    "vat_amount",
    "vat_rate",
}

EMPTY_FIELD = {"value": None, "confidence": None, "source": None}


def user_field(value):
    return {"value": value, "confidence": 1.0, "source": "user"}


def receipt_payload(category_id: int) -> dict:
    return {
        "type": "receipt",
        "fields": {
            "seller_name": "ТОО Магнум",
            "seller_bin": "000 740 001 307",
            "rnm": "123456789012",
            "fiscal_sign": "1234567890",
            "receipt_number": "42",
            "issued_at": "2026-03-01T14:30:00",
            "total": 650,
            "vat_total": "69.64",
            "payment_method": "card",
            "discount": 0,
        },
        "lines": [
            {
                "name": "молоко",
                "quantity": 2,
                "price": 225,
                "amount": 450,
                "vat_rate": "vat16",
                "vat_amount": 62.07,
            },
            {"name": "хлеб", "price": 200, "amount": 200, "category_id": category_id},
        ],
    }


Z2_PAYLOAD = {
    "type": "z2",
    "fields": {
        "org_name": "ТОО Поставщик",
        "org_bin": "000740001307",
        "doc_number": "15",
        "doc_date": "2026-03-01",
        "recipient_name": "ИП Иванов",
        "total_amount_with_vat": "120000",
        "total_vat": "12857.14",
        "amount_in_words": "Сто двадцать тысяч тенге 00 тиын",
        "prices_include_vat": True,
    },
    "lines": [
        {
            "name": "Цемент",
            "unit": "меш",
            "qty_to_release": 10,
            "qty_released": 10,
            "price": 6000,
            "amount_with_vat": 60000,
            "vat_amount": 6428.57,
            "vat_rate": "vat16",
        },
        {"name": "Песок", "qty_released": 20, "price": 3000, "amount_with_vat": 60000},
        {"name": "Щебень", "line_no": 7, "qty_released": 1},
    ],
}


def test_create_receipt(client: TestClient, make_category):
    category_id = make_category(name="Продукты")["id"]

    response = client.post("/documents", json=receipt_payload(category_id))

    assert response.status_code == 201
    document = response.json()
    assert document["id"] > 0
    assert document["type"] == "receipt"
    assert document["status"] == "needs_review"
    assert document["status_name"] == "требует проверки"
    assert document["source"] == "manual"
    assert document["version"] == 1
    assert document["confirmed_at"] is None
    assert document["warnings_count"] == 0
    assert document["checks"] == []
    assert document["pages"] == []

    fields = document["fields"]
    assert set(fields) == RECEIPT_CODES
    assert fields["seller_name"] == user_field("ТОО Магнум")
    assert fields["seller_bin"] == user_field("000740001307")
    assert fields["total"] == user_field("650.00")
    assert fields["vat_total"] == user_field("69.64")
    assert fields["discount"] == user_field("0.00")
    assert fields["payment_method"] == user_field("card")
    assert fields["issued_at"] == user_field("2026-03-01T14:30:00+05:00")
    assert fields["znm"] == EMPTY_FIELD

    milk, bread = document["lines"]
    assert [milk["position"], bread["position"]] == [1, 2]
    assert milk["id"] != bread["id"]
    assert set(milk["fields"]) == RECEIPT_LINE_CODES
    assert milk["fields"]["name"] == user_field("молоко")
    assert milk["fields"]["quantity"] == user_field("2.000")
    assert milk["fields"]["price"] == user_field("225.00")
    assert milk["fields"]["amount"] == user_field("450.00")
    assert milk["fields"]["vat_rate"] == user_field("vat16")
    assert milk["fields"]["vat_amount"] == user_field("62.07")
    assert milk["fields"]["category_id"] == EMPTY_FIELD
    # Количество не указано: по умолчанию 1, и это не слова пользователя.
    assert bread["fields"]["quantity"] == {
        "value": "1.000",
        "confidence": 1.0,
        "source": "computed",
    }
    assert bread["fields"]["category_id"] == user_field(category_id)
    assert bread["fields"]["discount"] == EMPTY_FIELD


def test_create_z2(client: TestClient):
    response = client.post("/documents", json=Z2_PAYLOAD)

    assert response.status_code == 201
    document = response.json()
    assert document["type"] == "z2"
    assert document["status"] == "needs_review"

    fields = document["fields"]
    assert set(fields) == Z2_CODES
    assert fields["org_name"] == user_field("ТОО Поставщик")
    assert fields["doc_date"] == user_field("2026-03-01")
    assert fields["total_amount_with_vat"] == user_field("120000.00")
    assert fields["prices_include_vat"] == user_field(True)
    assert fields["ttn_number"] == EMPTY_FIELD

    cement, sand, gravel = document["lines"]
    assert set(cement["fields"]) == Z2_LINE_CODES
    # Графы формы называются по PRD, а не по колонкам базы.
    assert cement["fields"]["qty_released"] == user_field("10.000")
    assert cement["fields"]["qty_to_release"] == user_field("10.000")
    assert cement["fields"]["amount_with_vat"] == user_field("60000.00")
    assert cement["fields"]["unit"] == user_field("меш")
    # Номер по порядку: не указан, значит позиция документа. Указанный не меняется.
    computed = {"confidence": 1.0, "source": "computed"}
    assert cement["fields"]["line_no"] == {"value": 1, **computed}
    assert sand["fields"]["line_no"] == {"value": 2, **computed}
    assert gravel["fields"]["line_no"] == user_field(7)


def test_created_document_is_returned_by_get(client: TestClient, make_category):
    created = client.post(
        "/documents", json=receipt_payload(make_category()["id"])
    ).json()

    response = client.get(f"/documents/{created['id']}")

    assert response.status_code == 200
    assert response.json() == created


@pytest.mark.parametrize("doc_type", ["receipt", "z2"])
def test_create_empty_draft(client: TestClient, doc_type):
    response = client.post("/documents", json={"type": doc_type})

    assert response.status_code == 201
    document = response.json()
    assert document["status"] == "needs_review"
    assert document["lines"] == []
    assert all(field == EMPTY_FIELD for field in document["fields"].values())


@pytest.mark.parametrize(
    "payload, leaf",
    [
        pytest.param({"type": "unknown"}, "body", id="unknown_type"),
        pytest.param({}, "body", id="no_type"),
        pytest.param(
            {"type": "receipt", "fields": {"total": "1.234"}},
            "total",
            id="money_3_decimals",
        ),
        pytest.param(
            {"type": "receipt", "fields": {"org_name": "x"}},
            "org_name",
            id="z2_field_in_receipt",
        ),
        pytest.param(
            {"type": "receipt", "fields": {"seller_bin": "123"}},
            "seller_bin",
            id="short_bin",
        ),
        pytest.param(
            {"type": "receipt", "fields": {"issued_at": "2026-02-31T10:00:00"}},
            "issued_at",
            id="february_31",
        ),
        pytest.param(
            {"type": "receipt", "fields": {"seller_name": "a\u0000b"}},
            "seller_name",
            id="nul_in_text",
        ),
        pytest.param({"type": "receipt", "confirm": True}, "confirm", id="confirm"),
        pytest.param(
            {"type": "receipt", "lines": [{"price": -1}]}, "price", id="negative_price"
        ),
        pytest.param(
            {"type": "z2", "lines": [{"category_id": 1}]},
            "category_id",
            id="category_in_z2_line",
        ),
        pytest.param(
            {"type": "receipt", "lines": [{"name": "x"}] * 501},
            "lines",
            id="too_many_lines",
        ),
    ],
)
def test_create_rejects_invalid(client: TestClient, payload, leaf):
    response = client.post("/documents", json=payload)

    assert response.status_code == 422
    assert leaf in [error["loc"][-1] for error in response.json()["detail"]]


@pytest.mark.parametrize(
    "line, message",
    [
        pytest.param({"category_id": 999}, "категории", id="unknown_category"),
        pytest.param({"vat_rate": "vat99"}, "ставки", id="unknown_vat_rate"),
    ],
)
def test_create_with_unknown_reference_saves_nothing(
    client: TestClient, sql, line, message
):
    # Ошибка во второй строке: первая уже записана и должна откатиться вместе с документом.
    response = client.post(
        "/documents",
        json={"type": "receipt", "lines": [{"name": "хлеб"}, line]},
    )

    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert sql("SELECT count(*) FROM documents") == [(0,)]
    assert sql("SELECT count(*) FROM document_lines") == [(0,)]
    assert sql("SELECT count(*) FROM document_audit") == [(0,)]


def test_create_with_unknown_vat_rate_in_z2(client: TestClient):
    response = client.post(
        "/documents", json={"type": "z2", "lines": [{"vat_rate": "vat99"}]}
    )

    assert response.status_code == 400


def test_create_for_a_user_that_no_longer_exists(client: TestClient, sql):
    sql("DELETE FROM users")

    response = client.post("/documents", json={"type": "receipt"})

    assert response.status_code == 401


def test_get_unknown_document(client: TestClient):
    response = client.get("/documents/999")

    assert response.status_code == 404
    assert "detail" in response.json()


def test_document_id_must_be_a_number(client: TestClient):
    assert client.get("/documents/abc").status_code == 422


def test_list_documents_newest_first_with_lines(client: TestClient, make_document):
    first = make_document(fields={"seller_name": "первый"}, lines=[{"name": "молоко"}])
    second = make_document(type="z2", fields={"org_name": "второй"})
    third = make_document(fields={"seller_name": "третий"})

    response = client.get("/documents")

    assert response.status_code == 200
    body = response.json()
    assert body["total_count"] == 3
    assert [item["id"] for item in body["items"]] == [
        third["id"],
        second["id"],
        first["id"],
    ]
    assert body["items"][2] == first
    assert body["items"][2]["lines"][0]["fields"]["name"] == user_field("молоко")


def test_list_documents_is_paginated(client: TestClient, make_document):
    ids = [make_document()["id"] for _ in range(3)]

    first_page = client.get("/documents", params={"limit": 2}).json()
    second_page = client.get("/documents", params={"limit": 2, "offset": 2}).json()
    beyond = client.get("/documents", params={"offset": 10}).json()

    assert [item["id"] for item in first_page["items"]] == [ids[2], ids[1]]
    assert [item["id"] for item in second_page["items"]] == [ids[0]]
    assert beyond["items"] == []
    # Общее число не зависит от страницы.
    assert first_page["total_count"] == second_page["total_count"] == 3
    assert beyond["total_count"] == 3


def test_list_documents_filters_by_type(client: TestClient, make_document):
    receipt = make_document(type="receipt")
    z2 = make_document(type="z2")

    only_z2 = client.get("/documents", params={"type": "z2"}).json()
    only_receipts = client.get("/documents", params={"type": "receipt"}).json()

    assert [item["id"] for item in only_z2["items"]] == [z2["id"]]
    assert only_z2["total_count"] == 1
    assert [item["id"] for item in only_receipts["items"]] == [receipt["id"]]


def test_list_documents_empty(client: TestClient):
    assert client.get("/documents").json() == {"items": [], "total_count": 0}


@pytest.mark.parametrize(
    "params",
    [
        pytest.param({"limit": 0}, id="limit_zero"),
        pytest.param({"limit": 101}, id="limit_over_100"),
        pytest.param({"offset": -1}, id="negative_offset"),
        pytest.param({"type": "invoice"}, id="unknown_type"),
    ],
)
def test_list_documents_invalid_params(client: TestClient, params):
    assert client.get("/documents", params=params).status_code == 422


@pytest.mark.parametrize("params", [{"limit": 1}, {"limit": 100}, {"offset": 0}])
def test_list_documents_valid_params(client: TestClient, params):
    assert client.get("/documents", params=params).status_code == 200


def test_foreign_documents_are_invisible(
    client: TestClient, make_document, create_user_and_return_auth
):
    mine = make_document(fields={"seller_name": "мой"})
    stranger = create_user_and_return_auth(email="stranger@mail.com")

    assert client.get(f"/documents/{mine['id']}", headers=stranger).status_code == 404
    assert (
        client.get(f"/documents/{mine['id']}/audit", headers=stranger).status_code
        == 404
    )
    assert client.get("/documents", headers=stranger).json() == {
        "items": [],
        "total_count": 0,
    }
    # У владельца всё на месте.
    assert client.get(f"/documents/{mine['id']}").status_code == 200


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "method, path",
    [
        pytest.param("POST", "/documents", id="create"),
        pytest.param("GET", "/documents", id="list"),
        pytest.param("GET", "/documents/1", id="get"),
        pytest.param("GET", "/documents/1/audit", id="audit"),
    ],
)
def test_documents_require_authorization(client: TestClient, method, path):
    response = client.request(
        method, path, json={"type": "receipt"} if method == "POST" else None
    )

    assert response.status_code == 401


def test_created_document_is_journaled(client: TestClient):
    response = client.post(
        "/documents", json={"type": "receipt"}, headers={"X-Request-ID": "create-1"}
    )
    document_id = response.json()["id"]

    audit = client.get(f"/documents/{document_id}/audit")

    assert audit.status_code == 200
    (entry,) = audit.json()
    assert entry["action"] == "created"
    assert entry["actor"] == "user"
    assert entry["details"] == {"source": "manual"}
    assert entry["field_path"] is None
    assert entry["old_value"] is None
    assert entry["new_value"] is None
    assert entry["request_id"] == "create-1"
    assert entry["created_at"]


def test_audit_of_unknown_document(client: TestClient):
    assert client.get("/documents/999/audit").status_code == 404
