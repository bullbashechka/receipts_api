"""Периодические задачи worker (задача 3.7, PRD §6.3, §7.1): возврат зависших документов,
очистка просроченных токенов и осиротевших объектов."""

from datetime import UTC, datetime, timedelta

import psycopg
from conftest import redis_client
from fastapi.testclient import TestClient
from make_files import jpeg, png

import jobs
import maintenance
import worker
from config import DATABASE_URL
from deps import job_queue, storage


def upload(client: TestClient, number: int) -> int:
    response = client.post(
        "/documents/upload",
        files=[("files", (f"{number}.jpg", jpeg(64 + number, 48), "image/jpeg"))],
    )
    return response.json()[0]["document_id"]


def drain() -> None:
    while batch := job_queue.read("test-worker", count=10):
        for job in batch:
            worker.handle_job(job)


def status_of(sql, document_id: int) -> str:
    ((status,),) = sql("SELECT status FROM documents WHERE id = %s", (document_id,))
    return status


def queued() -> int:
    return redis_client.xlen(jobs.STREAM)


# --- возврат зависших документов ---


def test_documents_survive_a_flushed_redis(client: TestClient, sql):
    ids = [upload(client, number) for number in range(10)]
    redis_client.flushdb()  # Redis потерял очередь
    sql("UPDATE documents SET queued_at = now() - interval '3 minutes'")

    requeued = maintenance.requeue_stale()

    assert requeued == 10
    drain()
    assert [status_of(sql, document_id) for document_id in ids] == ["needs_review"] * 10


def test_a_fresh_uploaded_document_is_left_alone(client: TestClient):
    upload(client, 1)
    before = queued()

    assert maintenance.requeue_stale() == 0

    assert queued() == before


def test_a_document_waiting_for_a_delayed_retry_is_left_alone(client: TestClient, sql):
    document_id = upload(client, 1)
    sql(
        "UPDATE documents SET queued_at = now() + interval '3 minutes' WHERE id = %s",
        (document_id,),
    )
    before = queued()

    assert maintenance.requeue_stale() == 0

    assert queued() == before


def test_requeued_document_is_not_requeued_again_at_once(client: TestClient, sql):
    upload(client, 1)
    sql("UPDATE documents SET queued_at = now() - interval '3 minutes'")

    assert maintenance.requeue_stale() == 1
    assert maintenance.requeue_stale() == 0


def test_a_document_stuck_in_processing_goes_back_to_the_queue(client: TestClient, sql):
    document_id = upload(client, 1)
    sql(
        "UPDATE documents SET status = 'processing', processing_lease = gen_random_uuid(), "
        "heartbeat_at = now() - interval '11 minutes' WHERE id = %s",
        (document_id,),
    )
    redis_client.flushdb()

    assert maintenance.requeue_stale() == 1

    assert status_of(sql, document_id) == "uploaded"
    ((lease,),) = sql(
        "SELECT processing_lease FROM documents WHERE id = %s", (document_id,)
    )
    assert lease is None
    drain()
    assert status_of(sql, document_id) == "needs_review"


def test_a_document_in_processing_with_a_fresh_heartbeat_is_left_alone(
    client: TestClient, sql
):
    document_id = upload(client, 1)
    sql(
        "UPDATE documents SET status = 'processing', processing_lease = gen_random_uuid(), "
        "heartbeat_at = now() - interval '2 minutes' WHERE id = %s",
        (document_id,),
    )

    assert maintenance.requeue_stale() == 0

    assert status_of(sql, document_id) == "processing"


def test_two_workers_do_not_run_the_task_at_the_same_time(client: TestClient, sql):
    upload(client, 1)
    sql("UPDATE documents SET queued_at = now() - interval '3 minutes'")

    with psycopg.connect(DATABASE_URL, autocommit=True) as other:
        # Другой экземпляр worker сейчас выполняет эту же задачу.
        other.execute("SELECT pg_advisory_lock(%s)", (maintenance.LOCK_REQUEUE,))

        assert maintenance.requeue_stale() == 0

        other.execute("SELECT pg_advisory_unlock(%s)", (maintenance.LOCK_REQUEUE,))

    assert maintenance.requeue_stale() == 1


# --- ежедневная очистка ---


def test_expired_refresh_tokens_are_deleted(client: TestClient, sql):
    user_id = client.get("/me").json()["id"]
    sql(
        "INSERT INTO refresh_tokens (user_id, token_hash, expires_at) VALUES "
        "(%s, 'expired', now() - interval '1 day'), (%s, 'alive', now() + interval '1 day')",
        (user_id, user_id),
    )

    maintenance.delete_expired_tokens()

    # Токен самого входа тестового пользователя живой и остаётся.
    left = sql(
        "SELECT token_hash FROM refresh_tokens WHERE token_hash IN ('expired', 'alive')"
    )
    assert left == [("alive",)]


def test_orphan_objects_older_than_a_day_are_deleted(client: TestClient):
    upload(client, 1)  # документ с файлом: его объекты остаются
    storage.put("7/9999/original.jpg", b"x")  # документа 9999 нет
    storage.put("7/9999/pages/1-original.png", png())
    later = datetime.now(UTC) + timedelta(hours=25)

    deleted = maintenance.delete_orphan_objects(now=later)

    assert deleted == 2
    remaining = [item.key for item in storage.iter_objects()]
    assert len(remaining) == 1
    assert remaining[0].endswith("/original.jpg") and "9999" not in remaining[0]


def test_a_fresh_orphan_may_belong_to_an_upload_in_progress(client: TestClient):
    storage.put("7/9999/original.jpg", b"x")

    assert maintenance.delete_orphan_objects() == 0

    assert [item.key for item in storage.iter_objects()] == ["7/9999/original.jpg"]


def test_objects_that_do_not_look_like_ours_are_not_touched(client: TestClient):
    storage.put("notes/readme.txt", b"x")
    later = datetime.now(UTC) + timedelta(hours=25)

    assert maintenance.delete_orphan_objects(now=later) == 0

    assert [item.key for item in storage.iter_objects()] == ["notes/readme.txt"]


def test_expired_link_codes_are_deleted(client: TestClient, sql):
    user_id = client.get("/me").json()["id"]
    ((other,),) = sql(
        "INSERT INTO users (email, password_hash) VALUES ('o@mail.com', 'x') "
        "RETURNING id"
    )
    sql(
        "INSERT INTO telegram_link_codes (code_hash, user_id, expires_at) VALUES "
        "('expired', %s, now() - interval '1 second'), "
        "('alive', %s, now() + interval '10 minutes')",
        (user_id, other),
    )

    assert maintenance.delete_expired_link_codes() == 1
    assert sql("SELECT code_hash FROM telegram_link_codes") == [("alive",)]


def test_telegram_updates_older_than_a_week_are_deleted(sql):
    sql(
        "INSERT INTO telegram_updates (update_id, chat_id, processed_at) VALUES "
        "(1, 1, now() - interval '8 days'), (2, 1, now() - interval '6 days')"
    )

    assert maintenance.delete_old_telegram_updates() == 1
    assert sql("SELECT update_id FROM telegram_updates") == [(2,)]
