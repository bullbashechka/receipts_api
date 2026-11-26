"""Реестр документов GET /documents: фильтры, поиск, сортировка (PRD §6.15, задача 2.5)."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def add(make_document, sql) -> Callable[..., dict]:
    """Чек с заданными полями и, при необходимости, статусом и источником (их через API
    сейчас не выставить: распознавание появится на этапах 3 и 4)."""

    def _add(
        issued_at="2026-03-10T12:00:00+05:00",
        total="100",
        status=None,
        source=None,
        lines=None,
        **fields,
    ) -> dict:
        document = make_document(
            "receipt",
            {"issued_at": issued_at, "total": total, **fields},
            [{"name": "товар", "amount": total}] if lines is None else lines,
        )
        if status:
            sql(
                "UPDATE documents SET status = %s WHERE id = %s",
                (status, document["id"]),
            )
        if source:
            sql(
                "UPDATE documents SET source = %s WHERE id = %s",
                (source, document["id"]),
            )
        return document

    return _add


def ids_of(client: TestClient, **params) -> list[int]:
    response = client.get("/documents", params=params)
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


def test_registry_block_has_the_columns_for_the_table(client, add):
    add(
        total="1250.5",
        seller_name="ТОО Ромашка",
        seller_bin="000740001307",
        receipt_number="55",
    )

    item = client.get("/documents").json()["items"][0]

    assert item["registry"] == {
        "doc_number": "55",
        "doc_date": "2026-03-10",
        "counterparty_name": "ТОО Ромашка",
        "counterparty_bin": "000740001307",
        "total": "1250.50",
        "vat_total": None,
    }


def test_filter_by_status_and_period(client, add):
    march_review = add(issued_at="2026-03-10T12:00:00+05:00")
    add(issued_at="2026-04-02T12:00:00+05:00")  # другой месяц
    add(issued_at="2026-03-20T12:00:00+05:00", status="verified")  # другой статус

    result = ids_of(
        client,
        status="needs_review",
        date_from="2026-03-01",
        date_to="2026-03-31",
    )

    assert result == [march_review["id"]]


def test_date_to_includes_the_last_day(client, add):
    last_day = add(issued_at="2026-03-31T23:30:00+05:00")
    add(issued_at="2026-04-01T00:30:00+05:00")

    assert ids_of(client, date_to="2026-03-31") == [last_day["id"]]
    assert ids_of(client, date_from="2026-03-31", date_to="2026-03-31") == [
        last_day["id"]
    ]


def test_status_can_be_repeated(client, add):
    review = add()
    verified = add(status="verified")
    add(status="failed")

    result = ids_of(client, status=["needs_review", "verified"])

    assert sorted(result) == sorted([review["id"], verified["id"]])


def test_filter_by_source(client, add):
    add()
    telegram = add(source="telegram")

    assert ids_of(client, source="telegram") == [telegram["id"]]


def test_counterparty_is_an_exact_bin_or_a_name_part(client, add):
    by_name = add(seller_name="ТОО Ромашка", seller_bin="000740001307")
    other = add(seller_name="ИП Иванов", seller_bin="050240000099")

    assert ids_of(client, counterparty="000740001307") == [by_name["id"]]
    assert ids_of(client, counterparty="ромашк") == [by_name["id"]]
    assert ids_of(client, counterparty="ИВАНОВ") == [other["id"]]
    # Часть БИНа это не БИН: 12 цифр ищут точное совпадение.
    assert ids_of(client, counterparty="0007400013") == []


def test_search_finds_a_line_name_part_number_and_bin(client, add):
    milk = add(lines=[{"name": "Молоко 3,2%", "amount": "100"}], receipt_number="A-17")
    bread = add(seller_bin="050240000099")

    assert ids_of(client, q="молок") == [milk["id"]]
    assert ids_of(client, q="a-17") == [milk["id"]]
    assert ids_of(client, q="0502400") == [bread["id"]]


def test_search_treats_wildcards_literally(client, add):
    discount = add(lines=[{"name": "скидка 100%", "amount": "100"}])
    add(lines=[{"name": "хлеб", "amount": "100"}])

    assert ids_of(client, q="%") == [discount["id"]]
    assert ids_of(client, q="_") == []


def test_filter_by_warnings(client, add):
    clean = add()
    flawed = add(total="90", lines=[{"name": "т", "price": "100", "amount": "100"}])

    assert flawed["warnings_count"] > 0
    assert ids_of(client, has_warnings="true") == [flawed["id"]]
    assert ids_of(client, has_warnings="false") == [clean["id"]]


def test_filter_by_ids(client, add):
    first, _, third = add(), add(), add()

    result = ids_of(client, ids=f"{first['id']},{third['id']},999")

    assert sorted(result) == [first["id"], third["id"]]


def test_default_order_is_the_newest_upload_first_and_sort_can_change_it(client, add):
    cheap = add(total="100", issued_at="2026-03-12T12:00:00+05:00")
    dear = add(total="900", issued_at="2026-03-10T12:00:00+05:00")
    middle = add(total="500", issued_at="2026-03-11T12:00:00+05:00")

    assert ids_of(client) == [middle["id"], dear["id"], cheap["id"]]
    assert ids_of(client, sort="total") == [cheap["id"], middle["id"], dear["id"]]
    assert ids_of(client, sort="-total") == [dear["id"], middle["id"], cheap["id"]]
    assert ids_of(client, sort="-date") == [cheap["id"], middle["id"], dear["id"]]
    assert ids_of(client, sort="uploaded_at") == [cheap["id"], dear["id"], middle["id"]]


def test_pagination_keeps_the_total_of_the_filter(client, add):
    for _ in range(5):
        add()
    add(status="verified")

    response = client.get(
        "/documents", params={"status": "needs_review", "limit": 2, "offset": 4}
    ).json()

    assert len(response["items"]) == 1
    assert response["total_count"] == 5


def test_verified_count_ignores_the_status_filter(client, add):
    add(status="verified")
    add(status="verified", seller_name="другой")
    add()

    response = client.get("/documents", params={"status": "needs_review"}).json()
    narrowed = client.get(
        "/documents", params={"status": "needs_review", "counterparty": "другой"}
    ).json()

    # Сколько документов ушло бы в Excel: те же фильтры без статуса, только проверенные.
    assert (response["total_count"], response["verified_count"]) == (1, 2)
    assert (narrowed["total_count"], narrowed["verified_count"]) == (0, 1)


def test_registry_shows_only_own_documents(client, add, create_user_and_return_auth):
    add()
    client.headers.update(create_user_and_return_auth(email="other@mail.com"))

    response = client.get("/documents").json()

    assert (response["items"], response["total_count"]) == ([], 0)


def test_newer_than_lists_only_later_documents_and_combines_with_filters(client, add):
    first = add(status="needs_review")
    second = add(status="needs_review")
    third = add(status="verified")

    assert sorted(ids_of(client, newer_than=first["id"])) == sorted(
        [second["id"], third["id"]]
    )
    assert ids_of(client, newer_than=first["id"], status="needs_review") == [
        second["id"]
    ]
    assert ids_of(client, newer_than=third["id"]) == []
