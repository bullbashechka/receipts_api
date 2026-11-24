"""Сводка реестра GET /documents/summary (задача 5.4): плитки по статусам, месяц, резервный режим."""

from datetime import datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient

from config import APP_TZ


def month_start() -> datetime:
    now = datetime.now(APP_TZ)
    return datetime(now.year, now.month, 1, tzinfo=APP_TZ)


def test_summary_counts_documents_by_status(client: TestClient, insert_document, sql):
    for status in ("uploaded", "processing", "needs_review", "needs_review", "failed"):
        insert_document(status=status)
    insert_document(status="verified")
    sql(
        "UPDATE documents SET warnings_count = 2 "
        "WHERE id = (SELECT min(id) FROM documents WHERE status = 'needs_review')"
    )

    summary = client.get("/documents/summary").json()

    assert summary["total"] == 6
    assert summary["by_status"] == {
        "uploaded": 1,
        "processing": 1,
        "needs_review": 2,
        "verified": 1,
        "failed": 1,
    }
    assert summary["needs_review_with_warnings"] == 1
    # Номер самого свежего документа, какие бы фильтры ни стояли в реестре: от него
    # интерфейс считает новые поступления.
    assert summary["latest_id"] == sql("SELECT max(id) FROM documents")[0][0]


def test_summary_of_a_new_user_is_zeroes(client: TestClient):
    summary = client.get("/documents/summary").json()

    assert summary["total"] == 0
    assert summary["latest_id"] == 0
    assert set(summary["by_status"].values()) == {0}
    assert Decimal(summary["verified_month_total"]) == 0
    assert summary["degraded_count"] == 0


def test_summary_counts_documents_confirmed_this_month_in_the_app_time_zone(
    client: TestClient, make_document, sql
):
    start = month_start()
    inside = [make_document("receipt", {"total": "100"}) for _ in range(2)]
    last_moment_before = make_document("receipt", {"total": "1000"})
    unconfirmed = make_document("receipt", {"total": "5000"})
    moments = [start, start + timedelta(days=3), start - timedelta(seconds=1)]
    for document, moment in zip([*inside, last_moment_before], moments, strict=True):
        sql(
            "UPDATE documents SET status = 'verified', confirmed_at = %s WHERE id = %s",
            (moment, document["id"]),
        )
    assert unconfirmed["id"]

    summary = client.get("/documents/summary").json()

    # Граница месяца считается по часам системы, а не по UTC: полночь по Алматы входит.
    assert summary["verified_month"] == start.strftime("%Y-%m")
    assert summary["verified_month_count"] == 2
    assert Decimal(summary["verified_month_total"]) == Decimal(200)


def test_summary_degraded_count_matches_what_bulk_reprocess_takes(
    client: TestClient, insert_document, sql
):
    def reviewed(**columns) -> int:
        document_id = insert_document(
            status="needs_review", source="web", file_format="jpg"
        )
        for name, value in columns.items():
            sql(f"UPDATE documents SET {name} = %s WHERE id = %s", (value, document_id))
        return document_id

    reviewed(ocr_engine="tesseract")
    reviewed(parse_mode="rules")
    reviewed(ocr_engine="luna6", parse_mode="llm")
    verified = reviewed(ocr_engine="tesseract")
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (verified,))

    summary = client.get("/documents/summary").json()
    bulk = client.post("/documents/reprocess-degraded").json()

    assert summary["degraded_count"] == 2
    assert bulk["count"] == summary["degraded_count"]


def test_summary_covers_only_own_documents(
    client: TestClient, insert_document, create_user_and_return_auth
):
    insert_document(status="needs_review")
    headers = client.headers.copy()
    client.headers.update(create_user_and_return_auth(email="other@mail.com"))
    try:
        theirs = client.get("/documents/summary").json()
    finally:
        client.headers.clear()
        client.headers.update(headers)

    assert theirs["total"] == 0
    assert client.get("/documents/summary").json()["total"] == 1
