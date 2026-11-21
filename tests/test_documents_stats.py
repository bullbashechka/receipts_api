"""GET /documents/stats: расходы по категориям (задача 1.9, PRD §6.14)."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def make_receipt_document(make_document, sql) -> Callable[..., dict]:
    """Чек с заданным статусом. Подтверждение появится в задаче 2.4, пока статус ставится в базе."""

    def _make(
        status: str = "verified",
        issued_at: str = "2026-03-10T12:00:00+00:00",
        lines: list[dict] | None = None,
        doc_type: str = "receipt",
    ) -> dict:
        fields = {"issued_at": issued_at} if doc_type == "receipt" else {}
        document = make_document(
            type=doc_type,
            fields=fields,
            lines=[{"name": "товар", "amount": 100}] if lines is None else lines,
        )
        sql("UPDATE documents SET status = %s WHERE id = %s", (status, document["id"]))
        return document

    return _make


def get_stats(client: TestClient, **params) -> list[dict]:
    response = client.get("/documents/stats", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_stats_sum_lines_by_category(
    client: TestClient, make_category, make_receipt_document
):
    first = make_category(name="первая")["id"]
    second = make_category(name="вторая")["id"]
    make_receipt_document(
        lines=[
            {"name": "т", "amount": 333, "category_id": first},
            {"name": "т", "amount": 333, "category_id": first},
            {"name": "т", "amount": 1000, "category_id": second},
            {"name": "т", "amount": 50},
        ]
    )
    # Другой чек: суммы по одной категории складываются между документами.
    make_receipt_document(
        lines=[
            {"name": "т", "amount": 333, "category_id": first},
            {"name": "т", "amount": 1000, "category_id": second},
            {"name": "т", "amount": 50},
        ]
    )

    data = get_stats(client)

    assert data == [
        {"category_name": "вторая", "total_expenses": "2000.00", "items_count": 2},
        {"category_name": "первая", "total_expenses": "999.00", "items_count": 3},
        {"category_name": None, "total_expenses": "100.00", "items_count": 2},
    ]


def test_stats_are_empty_without_documents(client: TestClient):
    assert get_stats(client) == []


def test_stats_use_the_line_amount_after_the_discount(
    client: TestClient, make_receipt_document
):
    make_receipt_document(
        lines=[
            {"name": "т", "quantity": 2, "price": 100, "discount": 20, "amount": 180}
        ]
    )

    assert get_stats(client) == [
        {"category_name": None, "total_expenses": "180.00", "items_count": 1}
    ]


def test_stats_skip_lines_without_an_amount(client: TestClient, make_receipt_document):
    make_receipt_document(
        lines=[{"name": "без суммы"}, {"name": "с суммой", "amount": 70}]
    )

    assert get_stats(client) == [
        {"category_name": None, "total_expenses": "70.00", "items_count": 1}
    ]


def test_stats_by_period_include_the_start_and_exclude_the_end(
    client: TestClient, make_receipt_document
):
    make_receipt_document(issued_at=datetime(2026, 9, 25, tzinfo=UTC).isoformat())

    ends_at_the_receipt = get_stats(
        client,
        period_start=datetime(2026, 9, 24, tzinfo=UTC).isoformat(),
        period_end=datetime(2026, 9, 25, tzinfo=UTC).isoformat(),
    )
    ends_after_the_receipt = get_stats(
        client,
        period_start=datetime(2026, 9, 24, tzinfo=UTC).isoformat(),
        period_end=datetime(2026, 9, 25, 23, tzinfo=UTC).isoformat(),
    )
    starts_at_the_receipt = get_stats(
        client, period_start=datetime(2026, 9, 25, tzinfo=UTC).isoformat()
    )

    assert ends_at_the_receipt == []
    assert [row["items_count"] for row in ends_after_the_receipt] == [1]
    assert [row["items_count"] for row in starts_at_the_receipt] == [1]


def test_stats_with_only_one_bound(client: TestClient, make_receipt_document):
    make_receipt_document(issued_at=datetime(2026, 5, 1, tzinfo=UTC).isoformat())
    make_receipt_document(issued_at=datetime(2026, 9, 1, tzinfo=UTC).isoformat())

    def count(**params) -> int:
        return sum(row["items_count"] for row in get_stats(client, **params))

    after = datetime(2026, 8, 31, tzinfo=UTC).isoformat()
    long_ago = datetime(2026, 4, 30, tzinfo=UTC).isoformat()
    before = datetime(2026, 8, 1, tzinfo=UTC).isoformat()
    far_ahead = datetime(2026, 10, 1, tzinfo=UTC).isoformat()

    assert count(period_start=after) == 1
    assert count(period_start=long_ago) == 2
    assert count(period_end=before) == 1
    assert count(period_end=far_ahead) == 2


def test_period_is_compared_as_a_moment_not_as_a_date(
    client: TestClient, make_receipt_document
):
    # 02:00 по Алматы 1 марта это ещё 21:00 по UTC 28 февраля.
    make_receipt_document(issued_at="2026-03-01T02:00:00+05:00")

    in_almaty = get_stats(client, period_start="2026-03-01T00:00:00+05:00")
    in_utc = get_stats(client, period_start="2026-03-01T00:00:00+00:00")

    assert [row["items_count"] for row in in_almaty] == [1]
    assert in_utc == []


def test_stats_with_an_end_before_the_start(client: TestClient):
    response = client.get(
        "/documents/stats",
        params={
            "period_start": datetime.now(UTC).isoformat(),
            "period_end": (datetime.now(UTC) - timedelta(1)).isoformat(),
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "указан неверный период"


def test_stats_period_without_a_timezone(client: TestClient):
    response = client.get(
        "/documents/stats",
        params={
            "period_start": datetime.now().isoformat(),
            "period_end": datetime.now().isoformat(),
        },
    )

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert [error["loc"] for error in errors] == [
        ["query", "period_start"],
        ["query", "period_end"],
    ]
    assert {error["type"] for error in errors} == {"timezone_aware"}


def test_only_verified_receipts_count_by_default(
    client: TestClient, make_receipt_document
):
    make_receipt_document(status="verified", lines=[{"name": "т", "amount": 10}])
    for status in ("needs_review", "uploaded", "processing", "failed"):
        make_receipt_document(status=status, lines=[{"name": "т", "amount": 1000}])

    assert get_stats(client) == [
        {"category_name": None, "total_expenses": "10.00", "items_count": 1}
    ]


def test_include_unverified_adds_receipts_that_wait_for_review(
    client: TestClient, make_receipt_document
):
    make_receipt_document(status="verified", lines=[{"name": "т", "amount": 10}])
    make_receipt_document(status="needs_review", lines=[{"name": "т", "amount": 5}])
    # Ещё не разобранные и неудавшиеся документы не показывают ничего достоверного.
    for status in ("uploaded", "processing", "failed"):
        make_receipt_document(status=status, lines=[{"name": "т", "amount": 1000}])

    assert get_stats(client, include_unverified="true") == [
        {"category_name": None, "total_expenses": "15.00", "items_count": 2}
    ]


def test_include_unverified_must_be_a_flag(client: TestClient):
    response = client.get("/documents/stats", params={"include_unverified": "maybe"})

    assert response.status_code == 422


def test_stats_ignore_z2_documents(client: TestClient, make_receipt_document):
    make_receipt_document(
        doc_type="z2", lines=[{"name": "цемент", "amount_with_vat": 999}]
    )
    make_receipt_document(lines=[{"name": "т", "amount": 10}])

    assert get_stats(client, include_unverified="true") == [
        {"category_name": None, "total_expenses": "10.00", "items_count": 1}
    ]


def test_stats_do_not_include_foreign_receipts(
    client: TestClient, make_receipt_document, create_user_and_return_auth
):
    make_receipt_document(lines=[{"name": "т", "amount": 10}])
    stranger = create_user_and_return_auth(email="stranger@mail.com")

    response = client.get("/documents/stats", headers=stranger)

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.no_auth
def test_stats_require_authorization(client: TestClient):
    assert client.get("/documents/stats").status_code == 401
