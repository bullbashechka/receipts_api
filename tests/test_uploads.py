"""Приём файлов и веб-загрузка (задачи 3.3 и 3.4, PRD §6.1, §7.6)."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from conftest import redis_client
from fastapi.testclient import TestClient
from make_files import (
    encrypted_pdf,
    heic,
    huge_png_header,
    jpeg,
    pdf,
    png,
    truncated,
)

import jobs
import middleware
from deps import storage
from intake import clean_file_name

MAX_BYTES = 10 * 1024 * 1024


def upload(client: TestClient, *files: tuple[str, bytes], **kwargs):
    return client.post(
        "/documents/upload",
        files=[
            ("files", (name, content, "application/octet-stream"))
            for name, content in files
        ],
        **kwargs,
    )


def stored_keys() -> list[str]:
    return sorted(item.key for item in storage.iter_objects())


def queued_document_ids() -> list[int]:
    entries: list[Any] = redis_client.xrange(jobs.STREAM)  # type: ignore[assignment]
    return [int(fields[b"document_id"]) for _, fields in entries]


def document_count(sql) -> int:
    return sql("SELECT count(*) FROM documents")[0][0]


# --- успешный приём ---


@pytest.mark.parametrize(
    "name, content, file_format, pages",
    [
        pytest.param("check.jpg", jpeg(), "jpg", 1, id="jpg"),
        pytest.param("check.png", png(), "png", 1, id="png"),
        pytest.param("check.heic", heic(), "heic", 1, id="heic"),
        pytest.param("invoice.pdf", pdf(pages=3), "pdf", 3, id="pdf"),
    ],
)
def test_upload_accepts_a_supported_file(
    client: TestClient, sql, name, content, file_format, pages
):
    response = upload(client, (name, content))

    assert response.status_code == 202
    (item,) = response.json()
    assert item["result"] == "created"
    assert item["filename"] == name
    assert item["error"] is None
    document_id = item["document_id"]

    document = client.get(f"/documents/{document_id}").json()
    assert document["status"] == "uploaded"
    assert document["source"] == "web"
    assert document["type"] == "unknown"
    assert document["file_name"] == name
    assert document["file_format"] == file_format
    assert document["page_count"] == pages
    user_id = client.get("/me").json()["id"]
    assert stored_keys() == [f"{user_id}/{document_id}/original.{file_format}"]
    assert storage.get(f"{user_id}/{document_id}/original.{file_format}") == content
    assert queued_document_ids() == [document_id]


def test_upload_is_journaled(client: TestClient):
    response = upload(client, ("check.jpg", jpeg()))
    document_id = response.json()[0]["document_id"]

    (entry,) = client.get(f"/documents/{document_id}/audit").json()

    assert entry["action"] == "created"
    assert entry["details"] == {"source": "web", "file_name": "check.jpg"}


def test_upload_answers_in_the_order_of_the_files(client: TestClient):
    response = upload(
        client,
        ("first.jpg", jpeg(color=(1, 1, 1))),
        ("empty.jpg", b""),
        ("third.png", png()),
    )

    assert response.status_code == 202
    assert [(item["filename"], item["result"]) for item in response.json()] == [
        ("first.jpg", "created"),
        ("empty.jpg", "rejected"),
        ("third.png", "created"),
    ]


def test_file_format_comes_from_the_content_not_from_the_name(client: TestClient, sql):
    response = upload(client, ("photo.jpg", pdf()))

    (item,) = response.json()
    assert item["result"] == "created"
    ((file_format,),) = sql(
        "SELECT file_format FROM documents WHERE id = %s", (item["document_id"],)
    )
    assert file_format == "pdf"


def test_truncated_image_is_accepted_and_left_to_the_worker(client: TestClient):
    response = upload(client, ("cut.jpg", truncated(jpeg(400, 300))))

    assert response.json()[0]["result"] == "created"


def test_file_name_is_reduced_to_a_plain_name(client: TestClient, sql):
    response = upload(client, ("C:\\fakepath\\..\\dir/receipt.jpg", jpeg()))

    ((name,),) = sql(
        "SELECT file_name FROM documents WHERE id = %s",
        (response.json()[0]["document_id"],),
    )
    assert name == "receipt.jpg"


@pytest.mark.parametrize(
    "raw, expected",
    [
        pytest.param("dir/sub\\name\x00.jpg", "name.jpg", id="path_and_nul"),
        pytest.param(" чек за ноябрь.png ", "чек за ноябрь.png", id="spaces_around"),
        pytest.param("..", None, id="dots"),
        pytest.param("", None, id="empty"),
        pytest.param("a" * 300 + ".jpg", ("a" * 300 + ".jpg")[:255], id="long"),
    ],
)
def test_clean_file_name(raw, expected):
    assert clean_file_name(raw) == expected


# --- отклонённые файлы ---


@pytest.mark.parametrize(
    "content, error",
    [
        pytest.param(b"", "Файл пустой", id="empty"),
        pytest.param(
            b"just some text, not a picture", "Неподдерживаемый формат файла", id="text"
        ),
        pytest.param(
            b"GIF89a" + b"\x00" * 100, "Неподдерживаемый формат файла", id="gif"
        ),
        pytest.param(jpeg() + b"\x00" * MAX_BYTES, "Файл больше 10 МБ", id="too_big"),
        pytest.param(
            pdf(pages=11), "PDF содержит больше 10 страниц", id="pdf_11_pages"
        ),
        pytest.param(encrypted_pdf(), "PDF защищён паролем", id="pdf_encrypted"),
        pytest.param(
            huge_png_header(8000, 7000),
            "Изображение больше 50 мегапикселей",
            id="50_mp",
        ),
        pytest.param(
            b"\xff\xd8\xff" + b"garbage" * 20, "Файл повреждён", id="broken_jpeg"
        ),
        pytest.param(b"%PDF-1.4 not really a pdf", "Файл повреждён", id="broken_pdf"),
    ],
)
def test_upload_rejects_a_bad_file_and_stores_nothing(
    client: TestClient, sql, content, error
):
    response = upload(client, ("bad.png", content))

    assert response.status_code == 202
    (item,) = response.json()
    assert item["result"] == "rejected"
    assert item["error"] == error
    assert item["document_id"] is None
    assert document_count(sql) == 0
    assert stored_keys() == []
    assert queued_document_ids() == []


def test_ten_pages_and_ten_megabytes_are_the_inclusive_limits(client: TestClient):
    body = jpeg()
    exactly_at_limit = body + b"\x00" * (MAX_BYTES - len(body))

    response = upload(client, ("ten.pdf", pdf(pages=10)), ("big.jpg", exactly_at_limit))

    assert [item["result"] for item in response.json()] == ["created", "created"]


def test_a_rejected_file_does_not_stop_the_others(client: TestClient):
    response = upload(client, ("a.jpg", b""), ("b.jpg", jpeg()))

    assert [item["result"] for item in response.json()] == ["rejected", "created"]


# --- повторная загрузка ---


@pytest.mark.scenario(
    "Один файл загружен дважды",
    "Второй раз возвращается тот же документ",
    prd="7.6",
)
def test_the_same_file_twice_gives_the_same_document(client: TestClient, sql):
    content = jpeg()
    first = upload(client, ("a.jpg", content)).json()[0]

    second = upload(client, ("renamed.jpg", content)).json()[0]

    assert second["result"] == "duplicate"
    assert second["document_id"] == first["document_id"]
    assert second["document_status"] == "uploaded"
    assert second["error"] is None
    assert document_count(sql) == 1
    assert len(stored_keys()) == 1
    assert queued_document_ids() == [first["document_id"]]


def test_the_same_file_twice_in_one_request(client: TestClient, sql):
    content = jpeg()

    response = upload(client, ("a.jpg", content), ("b.jpg", content))

    first, second = response.json()
    assert (first["result"], second["result"]) == ("created", "duplicate")
    assert second["document_id"] == first["document_id"]
    assert document_count(sql) == 1


def test_duplicate_of_a_failed_document_reports_its_status(client: TestClient, sql):
    content = jpeg()
    document_id = upload(client, ("a.jpg", content)).json()[0]["document_id"]
    sql("UPDATE documents SET status = 'failed' WHERE id = %s", (document_id,))

    second = upload(client, ("a.jpg", content)).json()[0]

    assert second["result"] == "duplicate"
    assert second["document_status"] == "failed"


def test_two_users_may_upload_the_same_file(
    client: TestClient, create_user_and_return_auth
):
    content = jpeg()
    mine = upload(client, ("a.jpg", content)).json()[0]
    stranger = create_user_and_return_auth(email="other@mail.com")

    theirs = upload(client, ("a.jpg", content), headers=stranger).json()[0]

    assert theirs["result"] == "created"
    assert theirs["document_id"] != mine["document_id"]
    # Чужой документ не виден: ссылки на него в ответе нет.
    assert client.get(f"/documents/{theirs['document_id']}").status_code == 404


def test_deleting_a_document_allows_uploading_the_file_again(client: TestClient):
    content = jpeg()
    first = upload(client, ("a.jpg", content)).json()[0]
    assert client.delete(f"/documents/{first['document_id']}").status_code == 204

    second = upload(client, ("a.jpg", content)).json()[0]

    assert second["result"] == "created"
    assert second["document_id"] != first["document_id"]


@pytest.mark.scenario(
    "Две одновременные загрузки одного файла",
    "Создаётся один документ",
    prd="7.6",
)
def test_simultaneous_uploads_of_one_file_create_one_document(client: TestClient, sql):
    content = jpeg()

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(
            pool.map(lambda _: upload(client, ("a.jpg", content)).json()[0], range(4))
        )

    results = sorted(item["result"] for item in responses)
    assert results == ["created", "duplicate", "duplicate", "duplicate"]
    assert len({item["document_id"] for item in responses}) == 1
    assert document_count(sql) == 1
    # Проигравшие гонку не оставляют своих файлов.
    assert len(stored_keys()) == 1


# --- пределы запроса ---


def test_upload_without_files_is_rejected(client: TestClient):
    response = client.post("/documents/upload")

    assert response.status_code == 422


def test_upload_of_more_than_twenty_files_is_rejected_whole(client: TestClient, sql):
    files = [(f"{n}.jpg", jpeg(color=(n, n, n))) for n in range(21)]

    response = upload(client, *files)

    assert response.status_code == 422
    assert document_count(sql) == 0
    assert stored_keys() == []


def test_twenty_files_are_accepted(client: TestClient):
    files = [(f"{n}.jpg", jpeg(color=(n, n, n))) for n in range(20)]

    response = upload(client, *files)

    assert response.status_code == 202
    assert [item["result"] for item in response.json()] == ["created"] * 20


def test_a_request_body_over_the_limit_is_cut_off_with_413(
    client: TestClient, sql, monkeypatch
):
    monkeypatch.setitem(middleware.BODY_LIMITS, "/documents/upload", 200)

    response = upload(client, ("a.jpg", jpeg(400, 300, color=(9, 9, 9))))

    assert response.status_code == 413
    assert document_count(sql) == 0
    assert stored_keys() == []


# --- отказы хранилища и Redis ---


def test_storage_down_answers_503_and_creates_nothing(
    client: TestClient, sql, storage_down
):
    response = upload(client, ("a.jpg", jpeg()))

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    (item,) = response.json()
    assert item["result"] == "rejected"
    assert item["error"] == "Хранилище временно недоступно"
    assert document_count(sql) == 0


def test_storage_down_is_tried_once_for_the_whole_batch(
    client: TestClient, storage_down
):
    upload(
        client,
        ("a.jpg", jpeg(color=(1, 1, 1))),
        ("b.jpg", jpeg(color=(2, 2, 2))),
        ("c.jpg", jpeg(color=(3, 3, 3))),
    )

    assert len(storage_down) == 1


def test_redis_down_does_not_stop_the_upload(client: TestClient, sql, redis_down):
    response = upload(client, ("a.jpg", jpeg()))

    assert response.status_code == 202
    (item,) = response.json()
    assert item["result"] == "created"
    ((status,),) = sql(
        "SELECT status FROM documents WHERE id = %s", (item["document_id"],)
    )
    assert status == "uploaded"
