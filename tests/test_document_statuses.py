"""Статусы документа и переходы между ними (задача 1.5, PRD §6.10)."""

import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from config import DATABASE_URL
from db import transition_status
from documents import (
    TRANSITIONS,
    DocumentNotFoundError,
    Status,
    StatusConflictError,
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
FORBIDDEN = {(a, b) for a in Status for b in Status} - ALLOWED


def pair_id(pair: tuple[Status, Status]) -> str:
    return f"{pair[0].value}-to-{pair[1].value}"


def current_user_id(client: TestClient) -> int:
    return client.get("/me").json()["id"]


def run_transition(user_id, document_id, to_status, from_statuses) -> None:
    with psycopg.connect(DATABASE_URL) as conn:
        transition_status(
            conn=conn,
            document_id=document_id,
            user_id=user_id,
            to_status=to_status,
            from_statuses=from_statuses,
        )


def status_and_version(sql, document_id: int) -> tuple[str, int]:
    ((status, version),) = sql(
        "SELECT status, version FROM documents WHERE id = %s", (document_id,)
    )
    return status, version


def test_status_names_are_in_russian():
    from documents import STATUS_NAMES

    assert {status.value: STATUS_NAMES[status] for status in Status} == {
        "uploaded": "загружен",
        "processing": "распознаётся",
        "needs_review": "требует проверки",
        "verified": "проверен",
        "failed": "ошибка обработки",
    }


def test_transition_table_matches_the_prd():
    assert set(TRANSITIONS) == ALLOWED


@pytest.mark.parametrize(
    "source, target",
    [pytest.param(*pair, id=pair_id(pair)) for pair in sorted(ALLOWED)],
)
def test_every_transition_of_the_prd_is_performed(
    client: TestClient, make_document, sql, source, target
):
    document = make_document()
    sql(
        "UPDATE documents SET status = %s WHERE id = %s", (source.value, document["id"])
    )

    run_transition(current_user_id(client), document["id"], target, [source])

    # Любое изменение документа, в том числе смена статуса, поднимает версию.
    assert status_and_version(sql, document["id"]) == (target.value, 2)


@pytest.mark.parametrize(
    "source, target",
    [pytest.param(*pair, id=pair_id(pair)) for pair in sorted(FORBIDDEN)],
)
def test_a_transition_outside_the_table_cannot_even_be_requested(
    client: TestClient, make_document, sql, source, target
):
    document = make_document()
    sql(
        "UPDATE documents SET status = %s WHERE id = %s", (source.value, document["id"])
    )

    with pytest.raises(ValueError):
        run_transition(current_user_id(client), document["id"], target, [source])

    assert status_and_version(sql, document["id"]) == (source.value, 1)


def test_action_from_a_wrong_status_is_a_conflict_that_names_the_status(
    client: TestClient, make_document, sql
):
    document = make_document()
    sql("UPDATE documents SET status = 'failed' WHERE id = %s", (document["id"],))

    with pytest.raises(StatusConflictError) as error:
        run_transition(
            current_user_id(client),
            document["id"],
            Status.NEEDS_REVIEW,
            [Status.VERIFIED],
        )

    assert error.value.status == Status.FAILED
    assert str(error.value) == "Действие недоступно в статусе ошибка обработки"
    assert status_and_version(sql, document["id"]) == ("failed", 1)


def test_action_may_be_allowed_from_several_statuses(
    client: TestClient, make_document, sql
):
    """«Распознать заново» доступно и из «требует проверки», и из «ошибка обработки»."""
    user_id = current_user_id(client)
    failed = make_document()
    review = make_document()
    sql("UPDATE documents SET status = 'failed' WHERE id = %s", (failed["id"],))

    for document in (failed, review):
        run_transition(
            user_id,
            document["id"],
            Status.UPLOADED,
            [Status.NEEDS_REVIEW, Status.FAILED],
        )

    assert status_and_version(sql, failed["id"]) == ("uploaded", 2)
    assert status_and_version(sql, review["id"]) == ("uploaded", 2)


def test_unknown_and_foreign_documents_are_not_found(
    client: TestClient, make_document, create_user_and_return_auth
):
    document = make_document()
    create_user_and_return_auth(email="stranger@mail.com")
    stranger_id = client.get(
        "/me", headers=create_user_and_return_auth(email="other@mail.com")
    ).json()["id"]

    with pytest.raises(DocumentNotFoundError):
        run_transition(
            current_user_id(client), 999, Status.VERIFIED, [Status.NEEDS_REVIEW]
        )
    with pytest.raises(DocumentNotFoundError):
        run_transition(
            stranger_id, document["id"], Status.VERIFIED, [Status.NEEDS_REVIEW]
        )


def test_verified_records_who_and_when_and_leaving_it_clears_them(
    client: TestClient, make_document, sql
):
    document = make_document()
    user_id = current_user_id(client)

    run_transition(user_id, document["id"], Status.VERIFIED, [Status.NEEDS_REVIEW])

    assert sql(
        "SELECT confirmed_at IS NOT NULL, confirmed_by FROM documents WHERE id = %s",
        (document["id"],),
    ) == [(True, user_id)]

    run_transition(user_id, document["id"], Status.NEEDS_REVIEW, [Status.VERIFIED])

    assert sql(
        "SELECT confirmed_at IS NOT NULL, confirmed_by FROM documents WHERE id = %s",
        (document["id"],),
    ) == [(False, None)]


def test_of_two_competing_actions_exactly_one_succeeds(
    client: TestClient, make_document, sql
):
    """«Подтвердить» и «Распознать заново» одновременно: документ получает один исход."""
    document = make_document()
    user_id = current_user_id(client)
    start = threading.Barrier(2)

    def act(target: Status) -> str:
        with psycopg.connect(DATABASE_URL) as conn:
            start.wait()
            try:
                transition_status(
                    conn=conn,
                    document_id=document["id"],
                    user_id=user_id,
                    to_status=target,
                    from_statuses=[Status.NEEDS_REVIEW],
                )
            except StatusConflictError:
                return "conflict"
            return "done"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(act, [Status.VERIFIED, Status.UPLOADED]))

    assert sorted(results) == ["conflict", "done"]
    status, version = status_and_version(sql, document["id"])
    assert status in ("verified", "uploaded")
    assert version == 2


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
        pytest.param("uploaded", "загружен", id="uploaded"),
        pytest.param("processing", "распознаётся", id="processing"),
        pytest.param("needs_review", "требует проверки", id="needs_review"),
        pytest.param("failed", "ошибка обработки", id="failed"),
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


def test_repeated_unconfirm_is_a_conflict(client: TestClient, make_document, sql):
    document = make_document()
    verify(sql, client, document["id"])
    client.post(f"/documents/{document['id']}/unconfirm")

    response = client.post(f"/documents/{document['id']}/unconfirm")

    assert response.status_code == 409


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


def test_unconfirm_unknown_document(client: TestClient):
    assert client.post("/documents/999/unconfirm").status_code == 404


@pytest.mark.no_auth
def test_unconfirm_requires_authorization(client: TestClient):
    assert client.post("/documents/1/unconfirm").status_code == 401
