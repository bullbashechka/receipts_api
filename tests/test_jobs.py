"""Очередь распознавания на Redis Streams (задача 3.2, PRD §7.1) против настоящего Redis."""

import pytest
import redis
from conftest import redis_client

import jobs
from deps import job_queue
from jobs import JobQueue
from logging_setup import reset_log_context, start_log_context


def test_enqueued_job_is_read_by_a_consumer():
    assert job_queue.enqueue(42) is True

    (job,) = job_queue.read("worker-1", count=10)

    assert job.document_id == 42
    assert job.attempt == 1
    assert job.message_id


def test_job_carries_the_request_id_of_the_request_that_queued_it():
    token = start_log_context(request_id="req-77")
    try:
        job_queue.enqueue(1)
    finally:
        reset_log_context(token)

    (job,) = job_queue.read("worker-1", count=10)
    assert job.request_id == "req-77"


def test_each_job_goes_to_one_consumer_of_the_group():
    for document_id in (1, 2, 3):
        job_queue.enqueue(document_id)

    first = job_queue.read("worker-1", count=2)
    second = job_queue.read("worker-2", count=10)

    ids = [job.document_id for job in [*first, *second]]
    assert sorted(ids) == [1, 2, 3]
    assert len(set(ids)) == 3


def test_acknowledged_job_is_not_claimed_again():
    job_queue.enqueue(5)
    (job,) = job_queue.read("worker-1", count=10)

    job_queue.ack(job.message_id)

    assert job_queue.autoclaim("worker-2", min_idle_ms=0, count=10) == []
    assert redis_client.xpending(jobs.STREAM, jobs.GROUP)["pending"] == 0


def test_unacknowledged_job_is_taken_over_by_another_consumer():
    job_queue.enqueue(5)
    (job,) = job_queue.read("worker-1", count=10)

    (claimed,) = job_queue.autoclaim("worker-2", min_idle_ms=0, count=10)

    assert claimed.message_id == job.message_id
    assert claimed.document_id == 5


def test_a_job_that_was_read_recently_is_not_taken_over():
    job_queue.enqueue(5)
    job_queue.read("worker-1", count=10)

    assert job_queue.autoclaim("worker-2", min_idle_ms=300_000, count=10) == []


def test_delayed_job_moves_to_the_stream_only_when_due():
    job_queue.schedule(9, attempt=2, delay_seconds=10, now=1000.0)

    assert job_queue.move_due(now=1005.0) == 0
    assert job_queue.read("worker-1", count=10) == []

    assert job_queue.move_due(now=1010.0) == 1
    (job,) = job_queue.read("worker-1", count=10)
    assert (job.document_id, job.attempt) == (9, 2)

    assert job_queue.move_due(now=1020.0) == 0


def test_flushed_redis_does_not_break_the_queue():
    job_queue.enqueue(1)
    redis_client.flushdb()

    # Группа пропала вместе с потоком: чтение её пересоздаёт и работает дальше.
    assert job_queue.read("worker-1", count=10) == []
    assert job_queue.autoclaim("worker-1", min_idle_ms=0, count=10) == []
    job_queue.enqueue(2)
    (job,) = job_queue.read("worker-1", count=10)
    assert job.document_id == 2


def test_job_queued_before_the_group_exists_is_not_lost():
    redis_client.flushdb()
    job_queue.enqueue(3)  # потока и группы ещё нет

    (job,) = job_queue.read("worker-1", count=10)

    assert job.document_id == 3


class BrokenRedis:
    """Redis, который не отвечает на любые команды."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("down")

        return fail


def test_enqueue_and_schedule_do_not_raise_when_redis_is_down():
    broken = JobQueue(BrokenRedis())

    assert broken.enqueue(1) is False
    assert broken.schedule(1, attempt=2, delay_seconds=10) is False


def test_reading_from_a_broken_redis_raises_for_the_worker_to_handle():
    broken = JobQueue(BrokenRedis())

    with pytest.raises(redis.ConnectionError):
        broken.read("worker-1", count=1)
