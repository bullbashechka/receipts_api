"""DELETE /documents/{id} (задача 1.7) и журнал удалённого документа (задача 1.6)."""

from fastapi.testclient import TestClient


def test_delete_document(client: TestClient, make_document):
    document = make_document(fields={"seller_name": "ТОО Магнум"})

    response = client.delete(f"/documents/{document['id']}")

    assert response.status_code == 204
    assert response.content == b""
    assert client.get(f"/documents/{document['id']}").status_code == 404
    remaining = client.get("/documents").json()
    assert (remaining["items"], remaining["total_count"]) == ([], 0)


def test_verified_document_can_be_deleted(client: TestClient, make_document, sql):
    document = make_document()
    sql("UPDATE documents SET status = 'verified' WHERE id = %s", (document["id"],))

    assert client.delete(f"/documents/{document['id']}").status_code == 204


def test_journal_of_a_deleted_document_stays_with_a_snapshot(
    client: TestClient, make_document, sql
):
    document = make_document(
        fields={"seller_name": "ТОО Магнум", "total": 650},
        lines=[{"name": "молоко", "price": 225, "amount": 450}],
    )
    client.patch(
        f"/documents/{document['id']}", json={"version": 1, "fields": {"total": 700}}
    )

    response = client.delete(
        f"/documents/{document['id']}", headers={"X-Request-ID": "bye-1"}
    )

    assert response.status_code == 204
    rows = sql(
        "SELECT action, actor, request_id, details FROM document_audit "
        "WHERE document_id = %s ORDER BY id",
        (document["id"],),
    )
    assert [row[0] for row in rows] == ["created", "field_changed", "deleted"]
    _, actor, request_id, snapshot = rows[-1]
    assert (actor, request_id) == ("user", "bye-1")
    assert snapshot["type"] == "receipt"
    assert snapshot["status"] == "needs_review"
    assert snapshot["source"] == "manual"
    # Снимок отражает документ на момент удаления, а не создания.
    assert snapshot["version"] == 2
    # Только заполненные поля, с уверенностью и источником: по снимку документ восстановить.
    assert snapshot["fields"] == {
        "seller_name": {"value": "ТОО Магнум", "confidence": 1.0, "source": "user"},
        "total": {"value": "700.00", "confidence": 1.0, "source": "user"},
    }
    assert snapshot["lines"] == [
        {
            "position": 1,
            "fields": {
                "name": {"value": "молоко", "confidence": 1.0, "source": "user"},
                "quantity": {"value": "1.000", "confidence": 1.0, "source": "computed"},
                "price": {"value": "225.00", "confidence": 1.0, "source": "user"},
                "amount": {"value": "450.00", "confidence": 1.0, "source": "user"},
            },
        }
    ]


def test_delete_foreign_document(
    client: TestClient, make_document, create_user_and_return_auth
):
    document = make_document()
    stranger = create_user_and_return_auth(email="stranger@mail.com")

    response = client.delete(f"/documents/{document['id']}", headers=stranger)

    assert response.status_code == 404
    assert client.get(f"/documents/{document['id']}").json() == document
