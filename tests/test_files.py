"""Доступ к исходным файлам и страницам, удаление объектов (задача 3.5, PRD §6.3)."""

import pytest
from fastapi.testclient import TestClient
from make_files import jpeg, pdf, png

from deps import storage
from storage import StorageUnavailableError, original_key, page_key


def upload_one(client: TestClient, name: str, content: bytes) -> int:
    response = client.post(
        "/documents/upload",
        files=[("files", (name, content, "application/octet-stream"))],
    )
    assert response.json()[0]["result"] == "created"
    return response.json()[0]["document_id"]


def user_id_of(client: TestClient) -> int:
    return client.get("/me").json()["id"]


def stored_keys() -> list[str]:
    return sorted(item.key for item in storage.iter_objects())


def add_page(
    sql,
    client: TestClient,
    document_id: int,
    number: int = 1,
    original: bytes | None = None,
    processed: bytes | None = None,
) -> None:
    """Страница документа в базе и в хранилище, как её оставляет worker."""
    user_id = user_id_of(client)
    original_object = processed_object = None

    if original is not None:
        original_object = page_key(user_id, document_id, number, original=True)
        storage.put(original_object, original, "image/png")
    if processed is not None:
        processed_object = page_key(user_id, document_id, number)
        storage.put(processed_object, processed, "image/png")

    sql(
        "INSERT INTO document_pages (document_id, page_number, original_key, processed_key) "
        "VALUES (%s, %s, %s, %s)",
        (document_id, number, original_object, processed_object),
    )


# --- исходный файл ---


def test_original_file_comes_back_with_its_own_name(client: TestClient):
    content = jpeg()
    document_id = upload_one(client, "чек за ноябрь.jpg", content)

    response = client.get(f"/documents/{document_id}/file")

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == "image/jpeg"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "filename*=UTF-8''" in disposition
    assert "%D1%87%D0%B5%D0%BA" in disposition  # «чек» в UTF-8
    assert response.headers["x-content-type-options"] == "nosniff"


def test_original_pdf_has_the_pdf_content_type(client: TestClient):
    document_id = upload_one(client, "invoice.pdf", pdf(pages=2))

    response = client.get(f"/documents/{document_id}/file")

    assert response.headers["content-type"] == "application/pdf"


def test_a_file_without_a_name_gets_one_from_its_source_and_id(
    client: TestClient, insert_document
):
    document_id = insert_document(source="telegram", file_format="jpg")
    storage.put(original_key(user_id_of(client), document_id, "jpg"), jpeg())

    response = client.get(f"/documents/{document_id}/file")

    assert response.status_code == 200
    assert (
        f'filename="telegram_{document_id}.jpg"'
        in response.headers["content-disposition"]
    )


def test_manual_document_has_no_file(client: TestClient, make_document):
    document = make_document()

    assert client.get(f"/documents/{document['id']}/file").status_code == 404


def test_foreign_file_is_not_found(client: TestClient, create_user_and_return_auth):
    document_id = upload_one(client, "a.jpg", jpeg())
    stranger = create_user_and_return_auth(email="other@mail.com")

    response = client.get(f"/documents/{document_id}/file", headers=stranger)

    assert response.status_code == 404


def test_file_download_while_storage_is_down_answers_503(
    client: TestClient, insert_document, storage_down
):
    document_id = insert_document(file_format="jpg", file_name="a.jpg")

    response = client.get(f"/documents/{document_id}/file")

    assert response.status_code == 503


# --- страницы ---


def test_page_image_original_variant(client: TestClient, sql, insert_document):
    document_id = insert_document(file_format="pdf", page_count=1)
    add_page(sql, client, document_id, original=png())

    response = client.get(f"/documents/{document_id}/pages/1/image?variant=original")

    assert response.status_code == 200
    assert response.content == png()
    assert response.headers["content-type"] == "image/png"


def test_page_image_defaults_to_the_original_variant(
    client: TestClient, sql, insert_document
):
    document_id = insert_document()
    add_page(sql, client, document_id, original=png())

    assert client.get(f"/documents/{document_id}/pages/1/image").status_code == 200


def test_processed_page_is_not_found_until_it_exists(
    client: TestClient, sql, insert_document
):
    document_id = insert_document()
    add_page(sql, client, document_id, original=png())

    response = client.get(f"/documents/{document_id}/pages/1/image?variant=processed")

    assert response.status_code == 404


def test_processed_page_image(client: TestClient, sql, insert_document):
    document_id = insert_document()
    processed = png(color=(1, 2, 3))
    add_page(sql, client, document_id, original=png(), processed=processed)

    response = client.get(f"/documents/{document_id}/pages/1/image?variant=processed")

    assert response.content == processed


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/pages/2/image", id="no_such_page"),
        pytest.param("/pages/0/image", id="page_zero"),
    ],
)
def test_missing_page_is_not_found(client: TestClient, sql, insert_document, path):
    document_id = insert_document()
    add_page(sql, client, document_id, original=png())

    assert client.get(f"/documents/{document_id}{path}").status_code == 404


def test_unknown_variant_is_rejected(client: TestClient, sql, insert_document):
    document_id = insert_document()
    add_page(sql, client, document_id, original=png())

    response = client.get(f"/documents/{document_id}/pages/1/image?variant=big")

    assert response.status_code == 422


def test_foreign_page_is_not_found(
    client: TestClient, sql, insert_document, create_user_and_return_auth
):
    document_id = insert_document()
    add_page(sql, client, document_id, original=png())
    stranger = create_user_and_return_auth(email="other@mail.com")

    response = client.get(f"/documents/{document_id}/pages/1/image", headers=stranger)

    assert response.status_code == 404


def test_document_lists_its_pages(client: TestClient, sql, insert_document):
    document_id = insert_document()
    add_page(sql, client, document_id, 1, original=png())
    add_page(sql, client, document_id, 2, original=png())

    pages = client.get(f"/documents/{document_id}").json()["pages"]

    assert [page["page_number"] for page in pages] == [1, 2]


# --- удаление объектов ---


def test_deleting_a_document_deletes_its_objects(
    client: TestClient, sql, insert_document
):
    kept = upload_one(client, "kept.jpg", jpeg(color=(1, 1, 1)))
    gone = upload_one(client, "gone.jpg", jpeg(color=(2, 2, 2)))
    add_page(sql, client, gone, original=png(), processed=png())

    assert client.delete(f"/documents/{gone}").status_code == 204

    user_id = user_id_of(client)
    assert stored_keys() == [original_key(user_id, kept, "jpg")]


def test_deleting_a_document_still_works_when_storage_is_down(
    client: TestClient, monkeypatch, sql
):
    document_id = upload_one(client, "a.jpg", jpeg())

    def fail(prefix):
        raise StorageUnavailableError("down")

    monkeypatch.setattr(storage, "delete_prefix", fail)

    assert client.delete(f"/documents/{document_id}").status_code == 204
    assert sql("SELECT 1 FROM documents WHERE id = %s", (document_id,)) == []
    # Объект остался без документа: его уберёт ежедневная чистка.
    assert len(stored_keys()) == 1
