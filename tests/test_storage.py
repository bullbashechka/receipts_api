"""Клиент хранилища файлов (задача 3.1, PRD §6.3, §7.7): против настоящего S3-сервера
(MinIO в Docker, эмулятор на машине без Docker)."""

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

import storage as storage_module
from deps import storage
from storage import ObjectNotFoundError, Storage, StorageUnavailableError


def test_put_then_get_returns_the_same_bytes():
    storage.put("1/10/original.jpg", b"\xff\xd8 content", "image/jpeg")

    assert storage.get("1/10/original.jpg") == b"\xff\xd8 content"


def test_get_of_a_missing_object_says_so():
    with pytest.raises(ObjectNotFoundError):
        storage.get("1/10/original.jpg")


def test_object_keys_follow_the_prd_layout():
    assert storage_module.original_key(7, 42, "pdf") == "7/42/original.pdf"
    assert storage_module.page_key(7, 42, 3) == "7/42/pages/3.png"
    assert (
        storage_module.page_key(7, 42, 3, original=True) == "7/42/pages/3-original.png"
    )


def test_delete_prefix_removes_only_that_document():
    storage.put("1/1/original.jpg", b"a")
    storage.put("1/1/pages/1.png", b"b")
    # Тот же префикс без разделителя: документ 12 не должен пострадать от удаления 1.
    storage.put("1/12/original.jpg", b"c")

    storage.delete_prefix("1/1/")

    assert [item.key for item in storage.iter_objects()] == ["1/12/original.jpg"]


def test_delete_prefix_handles_more_than_one_batch(monkeypatch):
    monkeypatch.setattr(storage_module, "DELETE_BATCH", 3)
    for number in range(8):
        storage.put(f"2/5/pages/{number}.png", b"x")

    storage.delete_prefix("2/5/")

    assert list(storage.iter_objects()) == []


def test_iter_objects_reports_the_modification_time():
    storage.put("3/9/original.png", b"x")

    (item,) = list(storage.iter_objects())

    assert item.key == "3/9/original.png"
    assert item.last_modified.tzinfo is not None


def test_put_creates_a_missing_bucket(monkeypatch):
    fresh = Storage(
        endpoint_url=storage.endpoint_url,
        access_key="test-access",
        secret_key="test-secret",
        bucket="created-on-demand",
    )

    fresh.put("1/1/original.jpg", b"x")

    assert fresh.get("1/1/original.jpg") == b"x"


class FlakyClient:
    """Клиент, который первые failures вызовов обрывает соединением."""

    def __init__(self, failures: int, error: Exception):
        self.failures = failures
        self.error = error
        self.calls = 0

    def put_object(self, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return {}


def flaky_storage(failures: int, error: Exception) -> tuple[Storage, FlakyClient]:
    client = FlakyClient(failures, error)
    stub = Storage(
        endpoint_url="http://127.0.0.1:1",
        access_key="a",
        secret_key="b",
        bucket="any-bucket",
        client=client,
    )
    return stub, client


def test_transient_errors_are_retried_with_the_prd_delays(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(storage_module.time, "sleep", slept.append)
    stub, client = flaky_storage(2, EndpointConnectionError(endpoint_url="x"))

    stub.put("1/1/original.jpg", b"x")

    assert client.calls == 3
    assert slept == [0.5, 1.0]


def test_storage_is_unavailable_after_three_failed_attempts(monkeypatch):
    monkeypatch.setattr(storage_module.time, "sleep", lambda seconds: None)
    stub, client = flaky_storage(99, EndpointConnectionError(endpoint_url="x"))

    with pytest.raises(StorageUnavailableError):
        stub.put("1/1/original.jpg", b"x")

    assert client.calls == 3


def test_server_errors_count_as_unavailable(monkeypatch):
    monkeypatch.setattr(storage_module.time, "sleep", lambda seconds: None)
    error = ClientError(
        {
            "Error": {"Code": "InternalError", "Message": "boom"},
            "ResponseMetadata": {"HTTPStatusCode": 500},
        },
        "PutObject",
    )
    stub, client = flaky_storage(99, error)

    with pytest.raises(StorageUnavailableError):
        stub.put("1/1/original.jpg", b"x")

    assert client.calls == 3


def test_client_errors_are_not_retried(monkeypatch):
    monkeypatch.setattr(storage_module.time, "sleep", lambda seconds: None)
    error = ClientError(
        {
            "Error": {"Code": "AccessDenied", "Message": "no"},
            "ResponseMetadata": {"HTTPStatusCode": 403},
        },
        "PutObject",
    )
    stub, client = flaky_storage(99, error)

    with pytest.raises(ClientError):
        stub.put("1/1/original.jpg", b"x")

    assert client.calls == 1


def test_a_dead_address_is_reported_as_unavailable(monkeypatch):
    # Одна попытка: соединение с закрытым портом на Windows занимает секунды.
    monkeypatch.setattr(storage_module, "RETRY_DELAYS", ())
    dead = Storage(
        endpoint_url="http://127.0.0.1:1",
        access_key="a",
        secret_key="b",
        bucket="any-bucket",
    )

    with pytest.raises(StorageUnavailableError):
        dead.put("1/1/original.jpg", b"x")
