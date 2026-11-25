"""Фоновый обработчик очереди (задача 3.6, PRD §7.1, §7.3): функции worker против настоящих
Postgres, Redis и хранилища. Распознавание заменено заглушкой: документ получает страницы и
статус «требует проверки»."""

import threading
import time
from typing import Any

import pytest
from conftest import redis_client
from fastapi.testclient import TestClient
from make_files import jpeg, pdf, truncated

import jobs
import worker
from deps import job_queue, storage
from jobs import Job
from storage import page_key


def upload(client: TestClient, name: str, content: bytes) -> int:
    response = client.post(
        "/documents/upload",
        files=[("files", (name, content, "application/octet-stream"))],
    )
    assert response.json()[0]["result"] == "created", response.json()
    return response.json()[0]["document_id"]


def drain(consumer: str = "test-worker") -> int:
    """Обрабатывает всё, что сейчас лежит в очереди, как это делал бы worker."""
    handled = 0
    while jobs_batch := job_queue.read(consumer, count=10):
        for job in jobs_batch:
            worker.handle_job(job)
            handled += 1
    return handled


def document_row(sql, document_id: int) -> dict:
    ((status, type_, version, last_error, attempts, page_count, lease, processed),) = (
        sql(
            "SELECT status, type, version, last_error, attempts, page_count, "
            "processing_lease, processed_at FROM documents WHERE id = %s",
            (document_id,),
        )
    )
    return {
        "status": status,
        "type": type_,
        "version": version,
        "last_error": last_error,
        "attempts": attempts,
        "page_count": page_count,
        "lease": lease,
        "processed_at": processed,
    }


def pending_count() -> int:
    return redis_client.xpending(jobs.STREAM, jobs.GROUP)["pending"]


def audit_actions(sql, document_id: int) -> list[str]:
    return [
        row[0]
        for row in sql(
            "SELECT action FROM document_audit WHERE document_id = %s ORDER BY id",
            (document_id,),
        )
    ]


# --- обработка заглушкой ---


def test_uploaded_picture_becomes_a_document_to_review(client: TestClient, sql):
    document_id = upload(client, "check.jpg", jpeg(300, 200))
    before = document_row(sql, document_id)

    assert drain() == 1

    after = document_row(sql, document_id)
    assert after["status"] == "needs_review"
    assert after["type"] == "unknown"
    assert after["last_error"] is None
    assert after["lease"] is None
    assert after["processed_at"] is not None
    assert after["version"] > before["version"]
    assert audit_actions(sql, document_id) == ["created", "recognized"]
    assert pending_count() == 0


def test_processed_document_has_its_page_in_storage_and_in_the_api(
    client: TestClient,
):
    document_id = upload(client, "check.jpg", jpeg(300, 200))
    drain()

    document = client.get(f"/documents/{document_id}").json()
    assert [page["page_number"] for page in document["pages"]] == [1]

    image = client.get(f"/documents/{document_id}/pages/1/image")
    assert image.status_code == 200
    assert image.content.startswith(b"\x89PNG")


def test_pdf_pages_are_rendered_one_by_one(client: TestClient, sql):
    document_id = upload(client, "invoice.pdf", pdf(pages=3))

    drain()

    assert document_row(sql, document_id)["page_count"] == 3
    user_id = client.get("/me").json()["id"]
    keys = {item.key for item in storage.iter_objects()}
    for number in (1, 2, 3):
        assert page_key(user_id, document_id, number, original=True) in keys
    assert [
        page["page_number"]
        for page in client.get(f"/documents/{document_id}").json()["pages"]
    ] == [1, 2, 3]


def test_recognized_entry_is_written_by_the_system(client: TestClient, sql):
    document_id = upload(client, "check.jpg", jpeg())
    drain()

    ((actor,),) = sql(
        "SELECT actor FROM document_audit WHERE document_id = %s AND action = 'recognized'",
        (document_id,),
    )
    assert actor == "system"


def test_type_chosen_by_the_user_survives_processing(
    client: TestClient, sql, insert_document
):
    document_id = insert_document(
        type="receipt", file_format="jpg", file_name="a.jpg", page_count=1
    )
    sql("UPDATE documents SET type_source = 'user' WHERE id = %s", (document_id,))
    user_id = client.get("/me").json()["id"]
    storage.put(f"{user_id}/{document_id}/original.jpg", jpeg())
    job_queue.enqueue(document_id)

    drain()

    row = document_row(sql, document_id)
    assert (row["status"], row["type"]) == ("needs_review", "receipt")


# --- повреждённые файлы ---


def test_truncated_picture_ends_in_processing_error_with_a_reason(
    client: TestClient, sql
):
    document_id = upload(client, "cut.jpg", truncated(jpeg(800, 600), 0.5))

    drain()

    row = document_row(sql, document_id)
    assert row["status"] == "failed"
    assert row["last_error"] == "Файл повреждён"
    assert row["lease"] is None
    assert audit_actions(sql, document_id) == ["created", "processing_failed"]
    body = client.get(f"/documents/{document_id}").json()
    assert body["failure_reason"] == "Файл повреждён"
    assert body["pages"] == []
    assert pending_count() == 0


# --- один раз, даже если задание доставлено дважды ---


@pytest.mark.scenario(
    "Задание очереди доставлено дважды",
    "Документ обрабатывается один раз",
    prd="7.6",
)
def test_the_same_job_delivered_twice_is_processed_once(client: TestClient, sql):
    document_id = upload(client, "check.jpg", jpeg())
    job_queue.enqueue(document_id)  # второй экземпляр того же задания

    assert drain() == 2

    assert audit_actions(sql, document_id).count("recognized") == 1
    assert pending_count() == 0


def test_a_job_for_a_deleted_document_is_acknowledged_and_does_nothing(
    client: TestClient, sql
):
    document_id = upload(client, "check.jpg", jpeg())
    client.delete(f"/documents/{document_id}")

    assert drain() == 1

    assert sql("SELECT count(*) FROM documents")[0][0] == 0
    assert list(storage.iter_objects()) == []
    assert pending_count() == 0


def test_document_deleted_while_it_is_processed_leaves_nothing_behind(
    client: TestClient, sql, monkeypatch
):
    document_id = upload(client, "check.jpg", jpeg())
    real_render = worker.pipeline.render_pages

    def delete_in_the_middle(content, file_format):
        pages = real_render(content, file_format)
        assert client.delete(f"/documents/{document_id}").status_code == 204
        return pages

    monkeypatch.setattr(worker.pipeline, "render_pages", delete_in_the_middle)

    drain()

    assert sql("SELECT count(*) FROM documents")[0][0] == 0
    assert sql("SELECT count(*) FROM document_pages")[0][0] == 0
    assert list(storage.iter_objects()) == []
    assert pending_count() == 0


def test_a_late_result_of_a_taken_over_document_is_ignored(client: TestClient, sql):
    document_id = upload(client, "check.jpg", jpeg())
    (job,) = job_queue.read("slow-worker", count=1)

    from db import claim_document, finish_processing

    with worker.pool.connection() as conn:
        claimed = claim_document(conn, job.document_id)
    assert claimed is not None
    # Документ вернули в очередь (задача возврата), а потом его взял другой обработчик.
    sql(
        "UPDATE documents SET status = 'uploaded', processing_lease = NULL WHERE id = %s",
        (document_id,),
    )
    with worker.pool.connection() as conn:
        second = claim_document(conn, document_id)
    assert second is not None and second.lease != claimed.lease

    with worker.pool.connection() as conn:
        late = finish_processing(
            conn, document_id, claimed.lease, failure=None, pages=[(1, "k")]
        )

    assert late is False
    assert document_row(sql, document_id)["status"] == "processing"
    assert sql("SELECT count(*) FROM document_pages")[0][0] == 0


# --- повторы при сбое внутренних сервисов ---


def delayed_jobs() -> list[tuple[dict, float]]:
    import json

    entries: list[Any] = redis_client.zrange(  # type: ignore[assignment]
        jobs.DELAYED, 0, -1, withscores=True
    )
    return [(json.loads(member), score) for member, score in entries]


def test_storage_failure_returns_the_document_to_the_queue_with_a_delay(
    client: TestClient, sql, storage_down, monkeypatch
):
    monkeypatch.setattr(worker, "jitter", lambda: 1.0)
    # Загрузка проходит до отказа хранилища: документ заводим напрямую.
    document_id = insert_stored(client, sql)
    started = time.time()

    drain()

    row = document_row(sql, document_id)
    assert row["status"] == "uploaded"
    assert row["attempts"] == 1
    assert row["lease"] is None
    ((payload, due),) = delayed_jobs()
    assert payload["document_id"] == str(document_id)
    assert payload["attempt"] == "2"
    assert 9 <= due - started <= 12
    assert pending_count() == 0
    assert audit_actions(sql, document_id) == []


def insert_stored(client: TestClient, sql) -> int:
    """Документ «загружен» с файлом в хранилище, и задание о нём в очереди."""
    from deps import pool

    user_id = client.get("/me").json()["id"]
    with pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO documents (user_id, type, status, source, file_name, file_format, "
            "page_count, queued_at) VALUES (%s, 'unknown', 'uploaded', 'web', 'a.jpg', 'jpg', "
            "1, now()) RETURNING id",
            (user_id,),
        ).fetchone()
    assert row is not None
    document_id = row[0]
    # Мимо storage.put: тест «хранилище недоступно» подменяет его раньше, чем заводит документ.
    storage.client.put_object(
        Bucket=storage.bucket, Key=f"{user_id}/{document_id}/original.jpg", Body=jpeg()
    )
    job_queue.enqueue(document_id)
    return document_id


@pytest.mark.parametrize(
    "attempt, expected_delay",
    [
        pytest.param(1, 10, id="first"),
        pytest.param(2, 20, id="second"),
        pytest.param(5, 160, id="fifth"),
    ],
)
def test_retry_delays_follow_the_prd_table(
    client: TestClient, sql, storage_down, monkeypatch, attempt, expected_delay
):
    monkeypatch.setattr(worker, "jitter", lambda: 1.0)
    document_id = insert_stored(client, sql)
    sql("UPDATE documents SET attempts = %s WHERE id = %s", (attempt - 1, document_id))
    started = time.time()

    drain()

    ((payload, due),) = delayed_jobs()
    assert payload["attempt"] == str(attempt + 1)
    assert expected_delay - 1 <= due - started <= expected_delay + 2


def test_retry_delay_has_a_random_spread_of_twenty_percent():
    values = {worker.jitter() for _ in range(50)}

    assert all(0.8 <= value <= 1.2 for value in values)
    assert len(values) > 1


def test_after_six_attempts_the_document_is_a_processing_error(
    client: TestClient, sql, storage_down
):
    document_id = insert_stored(client, sql)
    sql("UPDATE documents SET attempts = 5 WHERE id = %s", (document_id,))

    drain()

    row = document_row(sql, document_id)
    assert row["status"] == "failed"
    assert row["attempts"] == 6
    assert "Распознать заново" in row["last_error"]
    assert delayed_jobs() == []
    assert audit_actions(sql, document_id) == ["processing_failed"]
    assert pending_count() == 0


def test_a_document_that_keeps_killing_the_worker_is_given_up_on(
    client: TestClient, sql
):
    document_id = insert_stored(client, sql)
    # Шесть захватов уже было, и ни один не дошёл до результата (процесс падал).
    sql("UPDATE documents SET attempts = 6 WHERE id = %s", (document_id,))

    drain()

    row = document_row(sql, document_id)
    assert row["status"] == "failed"
    assert [i for i in storage.iter_objects() if "pages" in i.key] == []


# --- отметка активности ---


def test_heartbeat_touches_only_the_documents_in_work(client: TestClient, sql):
    mine = insert_stored(client, sql)
    other = insert_stored(client, sql)
    with worker.pool.connection() as conn:
        from db import claim_document

        claimed = claim_document(conn, mine)
        assert claimed is not None
    sql("UPDATE documents SET heartbeat_at = now() - interval '1 hour'")

    worker.send_heartbeat([claimed.lease])

    ((fresh,),) = sql(
        "SELECT heartbeat_at > now() - interval '1 minute' FROM documents WHERE id = %s",
        (mine,),
    )
    ((old,),) = sql(
        "SELECT heartbeat_at > now() - interval '1 minute' FROM documents WHERE id = %s",
        (other,),
    )
    assert (fresh, old) == (True, False)


# --- цикл worker ---


def test_worker_loop_processes_jobs_and_stops_on_request(client: TestClient, sql):
    document_id = upload(client, "check.jpg", jpeg())
    loop = worker.Worker(consumer="loop-worker", concurrency=2, poll_interval=0.05)

    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline:
        if document_row(sql, document_id)["status"] == "needs_review":
            break
        time.sleep(0.1)
    loop.stop()
    thread.join(timeout=20)

    assert document_row(sql, document_id)["status"] == "needs_review"
    assert not thread.is_alive()


def test_a_stopping_worker_finishes_the_documents_in_work(client: TestClient, sql):
    started = threading.Event()
    release = threading.Event()
    done: list[int] = []

    def slow_handler(job: Job) -> None:
        started.set()
        release.wait(timeout=10)
        done.append(job.document_id)
        job_queue.ack(job.message_id)

    job_queue.enqueue(1)
    job_queue.enqueue(2)
    loop = worker.Worker(
        consumer="stopping-worker",
        concurrency=1,
        poll_interval=0.05,
        handler=slow_handler,
    )
    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    assert started.wait(timeout=10)

    loop.stop()  # SIGTERM: новых заданий не брать
    time.sleep(0.3)
    release.set()
    thread.join(timeout=20)

    assert not thread.is_alive()
    assert done == [1]  # взятое доработано, второе осталось в очереди
    assert pending_count() == 0
    (rest,) = job_queue.read("other", count=10)
    assert rest.document_id == 2
