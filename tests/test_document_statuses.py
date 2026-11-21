"""Статусы документа и переходы между ними (задача 1.5, PRD §6.10)."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from documents import (
    TRANSITIONS,
    Status,
)

# Таблица переходов из PRD §6.10, записанная отдельно от кода: тест сверяет код с ней.
ALLOWED = {
    (Status.UPLOADED, Status.PROCESSING),  # обработчик взял задание
    (Status.PROCESSING, Status.NEEDS_REVIEW),  # конвейер завершился
    (Status.PROCESSING, Status.FAILED),  # неустранимая ошибка или исчерпаны повторы
    (Status.PROCESSING, Status.UPLOADED),  # задача возврата вернула в очередь
    (Status.NEEDS_REVIEW, Status.PROCESSING),  # смена типа
    (Status.NEEDS_REVIEW, Status.UPLOADED),  # «Распознать заново»
    (Status.FAILED, Status.UPLOADED),  # «Распознать заново»
    (Status.FAILED, Status.NEEDS_REVIEW),  # «Заполнить вручную»
    (Status.NEEDS_REVIEW, Status.VERIFIED),  # «Подтвердить»
    (Status.VERIFIED, Status.NEEDS_REVIEW),  # «Снять подтверждение»
}


def current_user_id(client: TestClient) -> int:
    return client.get("/me").json()["id"]


def status_and_version(sql, document_id: int) -> tuple[str, int]:
    ((status, version),) = sql(
        "SELECT status, version FROM documents WHERE id = %s", (document_id,)
    )
    return status, version


def test_transition_table_matches_the_prd():
    assert set(TRANSITIONS) == ALLOWED


# --- «Снять подтверждение» ---


def verify(sql, client: TestClient, document_id: int) -> None:
    sql(
        "UPDATE documents SET status = 'verified', confirmed_at = now(), "
        "confirmed_by = %s, version = version + 1 WHERE id = %s",
        (current_user_id(client), document_id),
    )


def test_unconfirm_returns_the_document_to_review(
    client: TestClient, make_document, sql
):
    document = make_document(fields={"seller_name": "ТОО Магнум"})
    verify(sql, client, document["id"])

    response = client.post(
        f"/documents/{document['id']}/unconfirm", headers={"X-Request-ID": "undo-1"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "needs_review"
    assert body["status_name"] == "требует проверки"
    assert body["confirmed_at"] is None
    assert body["version"] == 3
    assert body["fields"] == document["fields"]
    assert client.get(f"/documents/{document['id']}").json() == body

    entry = client.get(f"/documents/{document['id']}/audit").json()[-1]
    assert entry["action"] == "unconfirmed"
    assert entry["actor"] == "user"
    assert entry["request_id"] == "undo-1"
    assert sql(
        "SELECT confirmed_by FROM documents WHERE id = %s", (document["id"],)
    ) == [(None,)]


def test_document_can_be_edited_again_after_unconfirm(
    client: TestClient, make_document, sql
):
    document = make_document(fields={"total": 100})
    verify(sql, client, document["id"])
    stale_version = 2

    unconfirmed = client.post(f"/documents/{document['id']}/unconfirm").json()
    edit = client.patch(
        f"/documents/{document['id']}",
        json={"version": unconfirmed["version"], "fields": {"total": 200}},
    )
    stale_edit = client.patch(
        f"/documents/{document['id']}",
        json={"version": stale_version, "fields": {"total": 300}},
    )

    assert edit.status_code == 200
    assert edit.json()["fields"]["total"]["value"] == "200.00"
    # Окно, открытое до снятия подтверждения, видит, что документ уже изменился.
    assert stale_edit.status_code == 409


@pytest.mark.parametrize(
    "status, name",
    [
        pytest.param("needs_review", "требует проверки", id="needs_review"),
    ],
)
def test_unconfirm_is_only_for_verified_documents(
    client: TestClient, make_document, sql, status, name
):
    document = make_document()
    sql("UPDATE documents SET status = %s WHERE id = %s", (status, document["id"]))

    response = client.post(f"/documents/{document['id']}/unconfirm")

    assert response.status_code == 409
    assert response.json()["detail"] == f"Действие недоступно в статусе {name}"
    assert status_and_version(sql, document["id"]) == (status, 1)
    assert [
        e["action"] for e in client.get(f"/documents/{document['id']}/audit").json()
    ] == ["created"]


def test_of_two_simultaneous_unconfirms_exactly_one_succeeds(
    client: TestClient, make_document, sql
):
    document = make_document()
    verify(sql, client, document["id"])

    def unconfirm(_: int) -> int:
        return client.post(f"/documents/{document['id']}/unconfirm").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(unconfirm, [1, 2]))

    assert statuses == [200, 409]
    assert [
        e["action"] for e in client.get(f"/documents/{document['id']}/audit").json()
    ] == [
        "created",
        "unconfirmed",
    ]


def test_unconfirm_foreign_document(
    client: TestClient, make_document, sql, create_user_and_return_auth
):
    document = make_document()
    verify(sql, client, document["id"])
    stranger = create_user_and_return_auth(email="stranger@mail.com")

    response = client.post(f"/documents/{document['id']}/unconfirm", headers=stranger)

    assert response.status_code == 404
    assert status_and_version(sql, document["id"])[0] == "verified"
