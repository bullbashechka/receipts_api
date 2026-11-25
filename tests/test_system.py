from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout

import deps
from config import CONFIDENCE_THRESHOLD
from documents import (
    HEADER_LABELS,
    HEADER_MODELS,
    LINE_LABELS,
    LINE_MODELS,
    REQUIRED_HEADER,
    REQUIRED_LINE,
)
from intake import MAX_FILE_BYTES


def test_ping(client: TestClient):
    response = client.get("/ping")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_the_api_answers_503_while_the_database_is_unavailable(
    client: TestClient, monkeypatch
):
    def unavailable(*args, **kwargs):
        raise PoolTimeout("couldn't get a connection")

    monkeypatch.setattr(deps.pool, "connection", unavailable)

    response = client.get("/documents")

    assert response.status_code == 503
    assert response.json() == {"detail": "Сервис временно недоступен, повторите позже"}
    assert int(response.headers["Retry-After"]) > 0


def test_meta_describes_settings_and_document_fields(client: TestClient):
    # Без токена: интерфейс читает описание полей ещё до входа.
    response = client.get("/meta")

    assert response.status_code == 200
    meta = response.json()
    assert meta["timezone"] == "Asia/Almaty"
    assert meta["confidence_threshold"] == CONFIDENCE_THRESHOLD
    assert meta["max_file_bytes"] == MAX_FILE_BYTES
    assert meta["statuses"]["needs_review"] == "требует проверки"
    assert meta["sources"]["telegram"] == "Telegram"
    assert set(meta["document_types"]) == {"receipt", "z2"}

    for doc_type, description in meta["document_types"].items():
        header, line = description["header"], description["line"]
        # Те же поля, подписи и обязательность, что у схем документа и проверок.
        assert {f["code"] for f in header} == set(HEADER_MODELS[doc_type].model_fields)
        assert {f["code"] for f in line} == set(LINE_MODELS[doc_type].model_fields)
        assert {f["code"] for f in header if f["required"]} == REQUIRED_HEADER[doc_type]
        assert {f["code"] for f in line if f["required"]} == REQUIRED_LINE[doc_type]
        assert {f["code"]: f["label"] for f in header} == HEADER_LABELS[doc_type]
        assert {f["code"]: f["label"] for f in line} == LINE_LABELS[doc_type]

    receipt = meta["document_types"]["receipt"]
    payment = next(f for f in receipt["header"] if f["code"] == "payment_method")
    assert payment["kind"] == "enum"
    assert {"value": "card", "label": "Банковская карта"} in payment["options"]

    z2 = meta["document_types"]["z2"]
    assert {f["group"] for f in z2["header"]} >= {
        "Участники",
        "Подписи",
        "Доверенность",
    }
    assert next(c for c in z2["line"] if c["code"] == "vat_rate")["kind"] == "vat_rate"


def test_meta_names_every_check_that_documents_can_get(
    client: TestClient, make_document
):
    # У пройденной проверки нет текста: название для списка проверок берётся из /meta.
    names = client.get("/meta").json()["checks"]
    codes = set()
    for doc_type in ("receipt", "z2"):
        document = make_document(doc_type, {}, [])
        codes |= {check["code"] for check in document["checks"]}

    assert codes <= set(names)
    assert names["LINES_TOTAL"] == "Сумма строк совпадает с итогом"
