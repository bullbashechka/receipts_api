"""PATCH /documents/{id} (задача 1.7): правка полей и строк, версия, журнал, откат."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient


def user_field(value):
    return {"value": value, "confidence": 1.0, "source": "user"}


def computed_field(value):
    return {"value": value, "confidence": 1.0, "source": "computed"}


EMPTY_FIELD = {"value": None, "confidence": None, "source": None}


@pytest.fixture
def receipt(make_document) -> dict:
    return make_document(
        fields={
            "seller_name": "ТОО Магнум",
            "total": 650,
            "issued_at": "2026-03-01T14:30:00",
        },
        lines=[
            {"name": "молоко", "quantity": 2, "price": 225, "amount": 450},
            {"name": "хлеб", "price": 200, "amount": 200},
        ],
    )


def patch(client: TestClient, document: dict, *, fields=None, lines=None, **extra):
    body: dict = {"version": document["version"], **extra}
    if fields is not None:
        body["fields"] = fields
    if lines is not None:
        body["lines"] = lines
    return client.patch(f"/documents/{document['id']}", json=body)


def audit_of(client: TestClient, document_id: int) -> list[dict]:
    response = client.get(f"/documents/{document_id}/audit")
    assert response.status_code == 200
    return response.json()


def line_ids(document: dict) -> list[int]:
    return [line["id"] for line in document["lines"]]


def seed_header_provenance(sql, document_id: int, fields: dict) -> None:
    """Имитирует поля, пришедшие из распознавания, а не от человека."""
    sql(
        "UPDATE documents SET fields = fields || %s::jsonb WHERE id = %s",
        (json.dumps(fields), document_id),
    )


# --- поля шапки ---


def test_patch_changes_a_field_and_journals_it(client: TestClient, receipt):
    response = patch(client, receipt, fields={"total": 700})

    assert response.status_code == 200
    document = response.json()
    assert document["version"] == 2
    assert document["fields"]["total"] == user_field("700.00")
    # Остальное не тронуто.
    assert document["fields"]["seller_name"] == receipt["fields"]["seller_name"]
    assert document["lines"] == receipt["lines"]
    assert client.get(f"/documents/{receipt['id']}").json() == document

    created, changed = audit_of(client, receipt["id"])
    assert created["action"] == "created"
    assert changed["action"] == "field_changed"
    assert changed["actor"] == "user"
    assert changed["field_path"] == "fields.total"
    assert changed["old_value"] == "650.00"
    assert changed["new_value"] == "700.00"


def test_patch_null_clears_a_field(client: TestClient, receipt):
    response = patch(client, receipt, fields={"seller_name": None})

    document = response.json()
    assert document["fields"]["seller_name"] == EMPTY_FIELD
    entry = audit_of(client, receipt["id"])[-1]
    assert (entry["field_path"], entry["old_value"], entry["new_value"]) == (
        "fields.seller_name",
        "ТОО Магнум",
        None,
    )


def test_patch_changed_field_becomes_a_user_value(client: TestClient, sql, receipt):
    seed_header_provenance(
        sql,
        receipt["id"],
        {
            "seller_name": {
                "value": "ТОО Магнум",
                "confidence": 0.5,
                "source": "ocr_llm",
            },
            "total": {"value": "650.00", "confidence": 0.6, "source": "ocr_llm"},
        },
    )

    document = patch(client, receipt, fields={"total": 700}).json()

    assert document["fields"]["total"] == user_field("700.00")
    # Не изменённое поле сохраняет свою уверенность и источник.
    assert document["fields"]["seller_name"] == {
        "value": "ТОО Магнум",
        "confidence": 0.5,
        "source": "ocr_llm",
    }


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"total": 650}, id="same_number"),
        pytest.param(
            {"issued_at": "2026-03-01T09:30:00Z"}, id="same_moment_other_zone"
        ),
        pytest.param({"znm": None}, id="empty_stays_empty"),
    ],
)
def test_patch_without_real_changes_is_not_a_change(
    client: TestClient, receipt, fields
):
    response = patch(client, receipt, fields=fields)

    assert response.status_code == 200
    assert response.json() == receipt
    assert [entry["action"] for entry in audit_of(client, receipt["id"])] == ["created"]


def test_patch_with_only_a_version_is_not_a_change(client: TestClient, receipt):
    response = patch(client, receipt)

    assert response.status_code == 200
    assert response.json() == receipt


def test_patch_recomputes_registry_columns(client: TestClient, sql, receipt):
    patch(
        client,
        receipt,
        fields={"seller_name": "ИП Новый", "issued_at": "2026-04-05T23:30:00"},
    )

    assert sql(
        "SELECT counterparty_name, doc_date FROM documents WHERE id = %s",
        (receipt["id"],),
    ) == [("ИП Новый", __import__("datetime").date(2026, 4, 5))]


# --- версия и статус ---


def test_second_tab_with_a_stale_version_gets_409(client: TestClient, receipt):
    first = patch(client, receipt, fields={"seller_name": "из первой вкладки"})
    second = patch(client, receipt, fields={"total": 999})  # та же версия 1

    assert first.status_code == 200
    assert second.status_code == 409
    assert (
        second.json()["detail"] == "Документ изменён в другом окне, обновите страницу"
    )
    current = client.get(f"/documents/{receipt['id']}").json()
    assert current["fields"]["seller_name"]["value"] == "из первой вкладки"
    assert current["fields"]["total"] == receipt["fields"]["total"]
    assert current["version"] == 2


def test_simultaneous_edits_with_one_version_let_exactly_one_through(
    client: TestClient, receipt
):
    def edit(total: int) -> int:
        return patch(client, receipt, fields={"total": total}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(edit, [111, 222]))

    assert statuses == [200, 409]
    assert client.get(f"/documents/{receipt['id']}").json()["version"] == 2


@pytest.mark.parametrize(
    "status, name",
    [
        pytest.param("verified", "проверен", id="verified"),
    ],
)
def test_patch_is_only_allowed_while_needs_review(
    client: TestClient, sql, receipt, status, name
):
    sql("UPDATE documents SET status = %s WHERE id = %s", (status, receipt["id"]))

    response = patch(client, receipt, fields={"total": 1})

    assert response.status_code == 409
    assert response.json()["detail"] == f"Действие недоступно в статусе {name}"
    assert sql("SELECT version FROM documents WHERE id = %s", (receipt["id"],)) == [
        (1,)
    ]


# --- замена строк ---


def test_patch_lines_changes_keeps_adds_and_deletes(client: TestClient, sql, receipt):
    milk_id, bread_id = line_ids(receipt)
    # Имитируем строку из распознавания: название и цену прислал OCR.
    sql(
        "UPDATE document_lines SET confidence = %s::jsonb, sources = %s::jsonb "
        "WHERE id = %s",
        (
            json.dumps({"name": 0.7, "quantity": 1.0, "price": 0.6, "amount": 0.9}),
            json.dumps(
                {
                    "name": "ocr_llm",
                    "quantity": "user",
                    "price": "ocr_llm",
                    "amount": "ocr_llm",
                }
            ),
            milk_id,
        ),
    )

    response = patch(
        client,
        receipt,
        lines=[
            {
                "id": milk_id,
                "name": "молоко",
                "quantity": 2,
                "price": 230,
                "amount": 450,
            },
            {"name": "сыр", "price": 500, "amount": 500},
        ],
    )

    assert response.status_code == 200
    document = response.json()
    assert document["version"] == 2
    milk, cheese = document["lines"]
    assert [milk["position"], cheese["position"]] == [1, 2]
    assert milk["id"] == milk_id
    assert milk["fields"]["price"] == user_field("230.00")
    assert milk["fields"]["name"] == {
        "value": "молоко",
        "confidence": 0.7,
        "source": "ocr_llm",
    }
    assert milk["fields"]["amount"] == {
        "value": "450.00",
        "confidence": 0.9,
        "source": "ocr_llm",
    }
    assert cheese["id"] not in (milk_id, bread_id)
    assert cheese["fields"]["name"] == user_field("сыр")
    assert cheese["fields"]["quantity"] == computed_field("1.000")
    assert client.get(f"/documents/{receipt['id']}").json() == document

    entries = {
        (entry["action"], entry["field_path"]): entry
        for entry in audit_of(client, receipt["id"])[1:]
    }
    assert set(entries) == {
        ("field_changed", "lines[1].price"),
        ("line_deleted", "lines[2]"),
        ("line_added", "lines[2]"),
    }
    price = entries[("field_changed", "lines[1].price")]
    assert (price["old_value"], price["new_value"]) == ("225.00", "230.00")
    assert price["details"] == {"line_id": milk_id}
    deleted = entries[("line_deleted", "lines[2]")]
    assert deleted["old_value"] == {
        "name": "хлеб",
        "quantity": "1.000",
        "price": "200.00",
        "amount": "200.00",
    }
    assert deleted["new_value"] is None
    assert deleted["details"] == {"line_id": bread_id}
    added = entries[("line_added", "lines[2]")]
    assert added["old_value"] is None
    assert added["new_value"] == {
        "name": "сыр",
        "quantity": "1.000",
        "price": "500.00",
        "amount": "500.00",
    }


def test_line_values_that_are_not_sent_become_empty(client: TestClient, receipt):
    milk_id, _ = line_ids(receipt)

    response = patch(
        client,
        receipt,
        lines=[
            {"id": milk_id, "name": "молоко", "quantity": 2, "price": 225},
            {"id": line_ids(receipt)[1], "name": "хлеб", "price": 200, "amount": 200},
        ],
    )

    milk = response.json()["lines"][0]
    assert milk["fields"]["amount"] == EMPTY_FIELD
    changed = audit_of(client, receipt["id"])[-1]
    assert (changed["field_path"], changed["old_value"], changed["new_value"]) == (
        "lines[1].amount",
        "450.00",
        None,
    )


def test_patch_with_an_empty_list_deletes_all_lines(client: TestClient, receipt):
    milk_id, bread_id = line_ids(receipt)

    document = patch(client, receipt, lines=[]).json()

    assert document["lines"] == []
    deleted = audit_of(client, receipt["id"])[1:]
    assert [(e["action"], e["field_path"]) for e in deleted] == [
        ("line_deleted", "lines[1]"),
        ("line_deleted", "lines[2]"),
    ]
    assert [e["details"] for e in deleted] == [
        {"line_id": milk_id},
        {"line_id": bread_id},
    ]


def test_patch_with_the_same_lines_is_not_a_change(client: TestClient, receipt):
    milk_id, bread_id = line_ids(receipt)

    response = patch(
        client,
        receipt,
        lines=[
            {
                "id": milk_id,
                "name": "молоко",
                "quantity": 2,
                "price": 225,
                "amount": 450,
            },
            {"id": bread_id, "name": "хлеб", "price": 200, "amount": 200},
        ],
    )

    assert response.json() == receipt
    assert [e["action"] for e in audit_of(client, receipt["id"])] == ["created"]


def test_lines_can_be_reordered(client: TestClient, receipt):
    milk_id, bread_id = line_ids(receipt)

    response = patch(
        client,
        receipt,
        lines=[
            {"id": bread_id, "name": "хлеб", "price": 200, "amount": 200},
            {
                "id": milk_id,
                "name": "молоко",
                "quantity": 2,
                "price": 225,
                "amount": 450,
            },
        ],
    )

    document = response.json()
    assert document["version"] == 2
    assert line_ids(document) == [bread_id, milk_id]
    assert [line["position"] for line in document["lines"]] == [1, 2]
    (entry,) = audit_of(client, receipt["id"])[1:]
    assert entry["action"] == "field_changed"
    assert entry["field_path"] == "lines.order"
    assert entry["old_value"] == [milk_id, bread_id]
    assert entry["new_value"] == [bread_id, milk_id]


def test_patch_z2_uses_form_codes_in_the_journal(client: TestClient, make_document):
    z2 = make_document(
        type="z2",
        fields={"org_name": "ТОО Поставщик", "total_amount_with_vat": 1000},
        lines=[
            {
                "name": "Цемент",
                "qty_released": 10,
                "price": 100,
                "amount_with_vat": 1000,
            }
        ],
    )
    (line_id,) = line_ids(z2)

    document = patch(
        client,
        z2,
        fields={"total_amount_with_vat": 1200},
        lines=[
            {
                "id": line_id,
                "name": "Цемент",
                "qty_released": 12,
                "price": 100,
                "amount_with_vat": 1200,
            }
        ],
    ).json()

    line = document["lines"][0]["fields"]
    assert line["qty_released"] == user_field("12.000")
    assert line["amount_with_vat"] == user_field("1200.00")
    # Номер по порядку не прислали: остаётся позицией документа.
    assert line["line_no"] == computed_field(1)
    paths = {e["field_path"] for e in audit_of(client, z2["id"])[1:]}
    assert paths == {
        "fields.total_amount_with_vat",
        "lines[1].qty_released",
        "lines[1].amount_with_vat",
    }


@pytest.mark.parametrize(
    "line_id_of, loc_check",
    [
        pytest.param(lambda own, other: 999999, "unknown_id", id="unknown_id"),
        pytest.param(
            lambda own, other: other, "foreign_document", id="line_of_another_document"
        ),
    ],
)
def test_patch_rejects_line_ids_that_do_not_belong_to_the_document(
    client: TestClient, make_document, receipt, line_id_of, loc_check
):
    other = make_document(lines=[{"name": "чужая"}])
    other_line = line_ids(other)[0]
    own_line = line_ids(receipt)[0]

    response = patch(
        client, receipt, lines=[{"id": line_id_of(own_line, other_line), "name": "x"}]
    )

    assert response.status_code == 422
    assert ["body", "lines", 0, "id"] in [e["loc"] for e in response.json()["detail"]]
    assert client.get(f"/documents/{receipt['id']}").json() == receipt
    assert client.get(f"/documents/{other['id']}").json() == other


def test_patch_rejects_the_same_line_twice(client: TestClient, receipt):
    milk_id = line_ids(receipt)[0]

    response = patch(
        client,
        receipt,
        lines=[{"id": milk_id, "name": "а"}, {"id": milk_id, "name": "б"}],
    )

    assert response.status_code == 422
    assert ["body", "lines", 1, "id"] in [e["loc"] for e in response.json()["detail"]]


# --- ошибки ---


@pytest.mark.parametrize(
    "body, loc",
    [
        pytest.param(
            {"fields": {"total": "1.234"}},
            ["body", "fields", "total"],
            id="money_3_decimals",
        ),
        pytest.param(
            {"lines": [{"amount_with_vat": 1}]},
            ["body", "lines", 0, "amount_with_vat"],
            id="z2_field_in_receipt_line",
        ),
        pytest.param(
            {"lines": [{"name": "ok"}, {"quantity": 0}]},
            ["body", "lines", 1, "quantity"],
            id="zero_quantity",
        ),
        pytest.param(
            {"lines": [{"name": "x"}] * 501}, ["body", "lines"], id="too_many_lines"
        ),
        pytest.param(
            {"fields": "total"}, ["body", "fields"], id="fields_not_an_object"
        ),
        pytest.param({"lines": ["x"]}, ["body", "lines", 0], id="line_not_an_object"),
    ],
)
def test_patch_rejects_invalid_body_and_changes_nothing(
    client: TestClient, receipt, body, loc
):
    response = client.patch(f"/documents/{receipt['id']}", json={"version": 1, **body})

    assert response.status_code == 422
    assert loc in [e["loc"] for e in response.json()["detail"]]
    assert client.get(f"/documents/{receipt['id']}").json() == receipt


@pytest.mark.parametrize(
    "line, message",
    [
        pytest.param({"category_id": 999}, "категории", id="unknown_category"),
        pytest.param({"vat_rate": "vat99"}, "ставки", id="unknown_vat_rate"),
    ],
)
def test_patch_with_unknown_reference_rolls_everything_back(
    client: TestClient, sql, receipt, line, message
):
    milk_id = line_ids(receipt)[0]

    response = patch(
        client,
        receipt,
        fields={"total": 999, "seller_name": "не должно сохраниться"},
        lines=[
            {"id": milk_id, "name": "молоко", "price": 1},
            {"name": "новая", **line},
        ],
    )

    assert response.status_code == 400
    assert message in response.json()["detail"]
    # Ни поля, ни строки, ни запись журнала, ни версия не изменились.
    assert client.get(f"/documents/{receipt['id']}").json() == receipt
    assert [e["action"] for e in audit_of(client, receipt["id"])] == ["created"]
    assert sql("SELECT count(*) FROM document_lines") == [(2,)]


def test_patch_foreign_document(
    client: TestClient, receipt, create_user_and_return_auth
):
    stranger = create_user_and_return_auth(email="stranger@mail.com")

    response = client.patch(
        f"/documents/{receipt['id']}",
        json={"version": 1, "fields": {"total": 1}},
        headers=stranger,
    )

    assert response.status_code == 404
    assert client.get(f"/documents/{receipt['id']}").json() == receipt


def test_patch_of_a_document_without_a_type_asks_to_choose_one(
    client: TestClient, insert_document
):
    document_id = insert_document(status="needs_review")

    response = client.patch(
        f"/documents/{document_id}", json={"version": 1, "fields": {"total": "10.00"}}
    )

    assert response.status_code == 422
    assert "тип" in response.text


def test_document_tells_whether_the_lines_were_edited_by_a_person(
    client: TestClient, receipt
):
    # Интерфейс по этому признаку пишет в предупреждении «Распознать заново», сохранятся ли строки.
    assert receipt["lines_edited"] is False

    only_header = patch(client, receipt, fields={"total": 700}).json()
    assert only_header["lines_edited"] is False

    first_line = receipt["lines"][0]
    edited = patch(
        client, only_header, lines=[{"id": first_line["id"], "name": "иначе"}]
    ).json()
    assert edited["lines_edited"] is True
    assert client.get(f"/documents/{receipt['id']}").json()["lines_edited"] is True
