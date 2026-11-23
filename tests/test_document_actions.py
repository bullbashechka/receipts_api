"""«Выбрать тип», «Распознать заново» и «Заполнить вручную» (задача 3.8, PRD §6.6, §6.10)."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import redis_client
from fastapi.testclient import TestClient

import jobs
from deps import storage

TYPE_NAMES = {"receipt": "Чек", "z2": "Накладная З-2"}


def version_of(client: TestClient, document_id: int) -> int:
    return client.get(f"/documents/{document_id}").json()["version"]


def choose_type(
    client: TestClient, document_id: int, doc_type: str = "receipt", version=None
):
    return client.post(
        f"/documents/{document_id}/type",
        json={
            "version": version
            if version is not None
            else version_of(client, document_id),
            "type": doc_type,
        },
    )


def reprocess(client: TestClient, document_id: int, version=None):
    return client.post(
        f"/documents/{document_id}/reprocess",
        json={
            "version": version
            if version is not None
            else version_of(client, document_id),
        },
    )


def fill_manually(client: TestClient, document_id: int, version=None):
    return client.post(
        f"/documents/{document_id}/manual",
        json={
            "version": version
            if version is not None
            else version_of(client, document_id),
        },
    )


def audit_actions(client: TestClient, document_id: int) -> list[str]:
    return [e["action"] for e in client.get(f"/documents/{document_id}/audit").json()]


def forget_text(sql, document_id: int) -> None:
    """У документа нет распознанного текста (как после заглушки этапа 3): смена типа тогда не
    извлекает поля, а оставляет их пустыми. Со словом «текст» случаи покрывает
    test_recognition_actions.py."""
    sql(
        "UPDATE document_pages SET ocr_text = NULL, ocr_engine = NULL "
        "WHERE document_id = %s",
        (document_id,),
    )


@pytest.fixture
def processed(upload_document, process_jobs, sql) -> int:
    """Загруженный и обработанный документ без распознанного текста: «требует проверки»,
    тип не выбран."""
    document_id = upload_document()
    process_jobs()
    forget_text(sql, document_id)
    return document_id


# --- выбор типа ---


def test_choosing_a_type_opens_the_document_for_filling(client: TestClient, processed):
    before = version_of(client, processed)

    response = choose_type(client, processed, "receipt")

    assert response.status_code == 200
    body = response.json()
    assert (body["type"], body["type_source"], body["status"]) == (
        "receipt",
        "user",
        "needs_review",
    )
    assert body["version"] == before + 1
    assert "total" in body["fields"] and "issued_at" in body["fields"]
    entries = client.get(f"/documents/{processed}/audit").json()
    changed = entries[-1]
    assert changed["action"] == "type_changed"
    assert changed["actor"] == "user"
    assert (changed["field_path"], changed["old_value"], changed["new_value"]) == (
        "type",
        "unknown",
        "receipt",
    )


def test_a_document_with_a_chosen_type_is_filled_in_and_confirmed(
    client: TestClient, processed
):
    choose_type(client, processed, "receipt")

    patched = client.patch(
        f"/documents/{processed}",
        json={
            "version": version_of(client, processed),
            "fields": {"issued_at": "2026-11-20T12:00:00+05:00", "total": "1500.00"},
            "lines": [{"name": "Хлеб", "amount": "1500.00"}],
        },
    )
    assert patched.status_code == 200

    confirmed = client.post(
        f"/documents/{processed}/confirm",
        json={"version": version_of(client, processed), "acknowledged_warnings": []},
    )

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "verified"


def test_a_failed_document_can_be_given_a_type_and_filled_in(
    client: TestClient, insert_document
):
    document_id = insert_document(
        status="failed", file_format="jpg", last_error="Файл повреждён"
    )

    response = choose_type(client, document_id, "z2")

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["type"]) == ("needs_review", "z2")
    assert body["failure_reason"] is None


def test_changing_the_type_replaces_what_was_filled_in(
    client: TestClient, make_document
):
    document = make_document(
        "receipt",
        fields={"seller_name": "ТОО Магнум", "total": "100.00"},
        lines=[{"name": "Хлеб", "amount": "100.00"}],
    )

    response = choose_type(client, document["id"], "z2")

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "z2"
    assert body["lines"] == []
    assert body["registry"]["total"] is None
    assert all(item["value"] is None for item in body["fields"].values())
    assert "org_name" in body["fields"] and "seller_name" not in body["fields"]


def test_choosing_the_same_type_again_changes_nothing(client: TestClient, processed):
    choose_type(client, processed, "receipt")
    version = version_of(client, processed)

    response = choose_type(client, processed, "receipt")

    assert response.status_code == 200
    assert response.json()["version"] == version
    assert audit_actions(client, processed).count("type_changed") == 1


@pytest.mark.parametrize("status", ["uploaded", "processing", "verified"])
def test_choosing_a_type_is_refused_in_other_statuses(
    client: TestClient, insert_document, status
):
    document_id = insert_document(status=status, file_format="jpg")

    response = choose_type(client, document_id, "receipt")

    assert response.status_code == 409
    assert response.json()["detail"].startswith("Действие недоступно в статусе")


def test_choosing_a_type_with_an_old_version_is_refused(client: TestClient, processed):
    old = version_of(client, processed)
    client.patch(f"/documents/{processed}", json={"version": old})  # без изменений
    choose_type(client, processed, "receipt")

    response = choose_type(client, processed, "z2", version=old)

    assert response.status_code == 409


def test_the_type_unknown_cannot_be_chosen(client: TestClient, processed):
    response = choose_type(client, processed, "unknown")

    assert response.status_code == 422


def test_a_foreign_document_cannot_get_a_type(
    client: TestClient, processed, create_user_and_return_auth
):
    stranger = create_user_and_return_auth(email="other@mail.com")

    response = client.post(
        f"/documents/{processed}/type",
        json={"version": 1, "type": "receipt"},
        headers=stranger,
    )

    assert response.status_code == 404


# --- «Распознать заново» ---


def test_reprocessing_clears_the_fields_and_queues_the_document_again(
    client: TestClient, sql, upload_document, process_jobs
):
    document_id = upload_document()
    process_jobs()
    forget_text(sql, document_id)
    choose_type(client, document_id, "receipt")
    client.patch(
        f"/documents/{document_id}",
        json={
            "version": version_of(client, document_id),
            "fields": {"total": "100.00"},
            "lines": [{"name": "Хлеб", "amount": "100.00"}],
        },
    )
    version = version_of(client, document_id)

    response = reprocess(client, document_id)

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["run_number"]) == ("uploaded", 2)
    assert body["version"] > version
    assert body["lines"] == [] and body["pages"] == []
    assert all(item["value"] is None for item in body["fields"].values())
    assert body["checks"] == []
    assert audit_actions(client, document_id)[-1] == "reprocessed"
    ((count,),) = sql(
        "SELECT count(*) FROM document_pages WHERE document_id = %s", (document_id,)
    )
    assert count == 0
    # Страницы прошлого прогона убраны из хранилища, остался только исходный файл.
    assert [item.key.rsplit("/", 1)[-1] for item in storage.iter_objects()] == [
        "original.jpg"
    ]
    assert redis_client.xlen(jobs.STREAM) >= 1


def test_a_reprocessed_document_is_recognized_again(
    client: TestClient, upload_document, process_jobs
):
    document_id = upload_document()
    process_jobs()
    reprocess(client, document_id)

    assert process_jobs() >= 1

    body = client.get(f"/documents/{document_id}").json()
    assert body["status"] == "needs_review"
    assert len(body["pages"]) == 1
    assert body["run_number"] == 2


def test_a_failed_document_is_reprocessed(client: TestClient, insert_document):
    document_id = insert_document(
        status="failed", file_format="jpg", last_error="Файл повреждён"
    )

    response = reprocess(client, document_id)

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["failure_reason"]) == ("uploaded", None)


def test_reprocessing_forgets_the_type_the_system_chose_but_keeps_the_users(
    client: TestClient, sql, insert_document
):
    by_system = insert_document(
        status="needs_review", type="receipt", file_format="jpg"
    )
    by_user = insert_document(status="needs_review", type="z2", file_format="jpg")
    sql("UPDATE documents SET type_source = 'user' WHERE id = %s", (by_user,))

    assert reprocess(client, by_system).json()["type"] == "unknown"
    assert reprocess(client, by_user).json()["type"] == "z2"


def test_a_manual_document_cannot_be_reprocessed(client: TestClient, make_document):
    document = make_document("receipt")

    response = reprocess(client, document["id"])

    assert response.status_code == 409
    assert response.json()["detail"] == "Нет исходного файла для распознавания"


@pytest.mark.parametrize("status", ["uploaded", "processing", "verified"])
def test_reprocessing_is_refused_in_other_statuses(
    client: TestClient, insert_document, status
):
    document_id = insert_document(status=status, file_format="jpg")

    response = reprocess(client, document_id)

    assert response.status_code == 409
    assert response.json()["detail"].startswith("Действие недоступно в статусе")


def test_reprocessing_with_an_old_version_is_refused(
    client: TestClient, insert_document
):
    document_id = insert_document(status="needs_review", file_format="jpg")

    response = reprocess(client, document_id, version=99)

    assert response.status_code == 409


def test_reprocessing_works_while_redis_is_down(
    client: TestClient, insert_document, redis_down
):
    document_id = insert_document(status="failed", file_format="jpg", last_error="x")

    response = reprocess(client, document_id)

    assert response.status_code == 200
    assert response.json()["status"] == "uploaded"


def test_a_foreign_document_cannot_be_reprocessed(
    client: TestClient, processed, create_user_and_return_auth
):
    stranger = create_user_and_return_auth(email="other@mail.com")

    response = client.post(
        f"/documents/{processed}/reprocess", json={"version": 1}, headers=stranger
    )

    assert response.status_code == 404


def test_of_two_competing_actions_exactly_one_wins(client: TestClient, processed):
    choose_type(client, processed, "receipt")
    client.patch(
        f"/documents/{processed}",
        json={
            "version": version_of(client, processed),
            "fields": {"issued_at": "2026-11-20T12:00:00+05:00", "total": "10.00"},
            "lines": [{"name": "Хлеб", "amount": "10.00"}],
        },
    )
    version = version_of(client, processed)

    def confirm():
        return client.post(
            f"/documents/{processed}/confirm",
            json={"version": version, "acknowledged_warnings": []},
        ).status_code

    def again():
        return reprocess(client, processed, version=version).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm), pool.submit(again)]
        codes = sorted(f.result() for f in futures)

    assert codes == [200, 409]


# --- «Заполнить вручную» ---


def test_a_failed_document_can_be_filled_in_manually(
    client: TestClient, insert_document
):
    document_id = insert_document(
        status="failed", file_format="jpg", last_error="Файл повреждён"
    )

    response = fill_manually(client, document_id)

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["failure_reason"], body["type"]) == (
        "needs_review",
        None,
        "unknown",
    )
    assert audit_actions(client, document_id) == ["filled_manually"]


@pytest.mark.parametrize(
    "status", ["uploaded", "processing", "needs_review", "verified"]
)
def test_filling_in_manually_is_only_for_processing_errors(
    client: TestClient, insert_document, status
):
    document_id = insert_document(status=status, file_format="jpg")

    response = fill_manually(client, document_id)

    assert response.status_code == 409
    assert response.json()["detail"].startswith("Действие недоступно в статусе")


def test_filling_in_manually_with_an_old_version_is_refused(
    client: TestClient, insert_document
):
    document_id = insert_document(status="failed", file_format="jpg", last_error="x")

    assert fill_manually(client, document_id, version=99).status_code == 409


def test_a_foreign_document_cannot_be_filled_in_manually(
    client: TestClient, insert_document, create_user_and_return_auth
):
    document_id = insert_document(status="failed", file_format="jpg", last_error="x")
    stranger = create_user_and_return_auth(email="other@mail.com")

    response = client.post(
        f"/documents/{document_id}/manual", json={"version": 1}, headers=stranger
    )

    assert response.status_code == 404
