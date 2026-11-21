import io
import json
import logging
import re
import sys
import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest
import redis.exceptions
from fastapi.testclient import TestClient

import deps
from api import app
from logging_setup import (
    HANDLER_NAME,
    JsonFormatter,
    bind_log_context,
    mask_secrets,
    reset_log_context,
    setup_logging,
    start_log_context,
)
from models import ItemIn, ReceiptIn
from routers import receipts as receipts_router

ACCESS_MESSAGE = "HTTP-запрос"
LONG_ENOUGH_TEXT = "Магнум молоко 450 итог 650"


class LogCapture:
    """Перехватывает всё, что приложение пишет в логи, в том же JSON-формате."""

    def __init__(self) -> None:
        self.stream = io.StringIO()

    @property
    def text(self) -> str:
        return self.stream.getvalue()

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.text.splitlines() if line.strip()]

    def access_records(self) -> list[dict]:
        return [r for r in self.records() if r["message"] == ACCESS_MESSAGE]

    def clear(self) -> None:
        self.stream.seek(0)
        self.stream.truncate(0)


@pytest.fixture
def logs() -> Iterator[LogCapture]:
    capture = LogCapture()
    handler = logging.StreamHandler(capture.stream)
    handler.setFormatter(JsonFormatter(service="api"))
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    yield capture
    root.removeHandler(handler)
    root.setLevel(previous_level)


BOOM_DETAILS = "секретные подробности сбоя 42"


@pytest.fixture(params=["sync", "async"])
def boom_path(request) -> Iterator[str]:
    """Временный маршрут, который падает с необработанным исключением."""

    def boom_sync():
        raise RuntimeError(BOOM_DETAILS)

    async def boom_async():
        raise RuntimeError(BOOM_DETAILS)

    path = f"/__boom_{request.param}__"
    app.add_api_route(
        path, boom_sync if request.param == "sync" else boom_async, methods=["GET"]
    )
    route = app.router.routes[-1]
    yield path
    app.router.routes.remove(route)


# ---------- X-Request-ID ----------


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "request_id",
    [
        pytest.param("my-request-123", id="ordinary"),
        pytest.param("A" * 64, id="max_length"),
        pytest.param("0", id="min_length"),
    ],
)
def test_valid_request_id_is_kept(client: TestClient, logs: LogCapture, request_id):
    response = client.get("/ping", headers={"X-Request-ID": request_id})

    assert response.headers["X-Request-ID"] == request_id
    (record,) = logs.access_records()
    assert record["request_id"] == request_id


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "request_id",
    [
        pytest.param("A" * 65, id="too_long"),
        pytest.param("has space", id="space"),
        pytest.param("under_score", id="underscore"),
        pytest.param('quote"brace}', id="json_breaking_chars"),
        pytest.param("", id="empty"),
    ],
)
def test_invalid_request_id_is_replaced_with_uuid(
    client: TestClient, logs: LogCapture, request_id
):
    response = client.get("/ping", headers={"X-Request-ID": request_id})

    issued = response.headers["X-Request-ID"]
    assert issued != request_id
    assert str(uuid.UUID(issued)) == issued
    (record,) = logs.access_records()
    assert record["request_id"] == issued


@pytest.mark.no_auth
def test_request_id_is_generated_and_unique_without_header(
    client: TestClient, logs: LogCapture
):
    first = client.get("/ping").headers["X-Request-ID"]
    second = client.get("/ping").headers["X-Request-ID"]

    assert first != second
    assert str(uuid.UUID(first)) == first


@pytest.mark.no_auth
@pytest.mark.parametrize(
    "method, path, body, expected_status",
    [
        pytest.param("GET", "/ping", None, 200, id="200"),
        pytest.param("GET", "/me", None, 401, id="401"),
        pytest.param("GET", "/no/such/path", None, 404, id="404_unknown_path"),
        pytest.param(
            "POST", "/auth/register", {"email": "not-an-email"}, 422, id="422"
        ),
    ],
)
def test_request_id_header_on_every_response(
    client: TestClient, method, path, body, expected_status
):
    response = client.request(method, path, json=body)

    assert response.status_code == expected_status
    assert str(uuid.UUID(response.headers["X-Request-ID"]))


# ---------- Запись о запросе ----------


def test_one_access_record_per_request_with_route_template(
    client: TestClient, logs: LogCapture
):
    me = client.get("/me").json()
    logs.clear()

    response = client.get("/receipts/987654")

    assert response.status_code == 404
    (record,) = logs.records()
    assert record["message"] == ACCESS_MESSAGE
    assert record["method"] == "GET"
    # Шаблон пути, а не настоящий адрес.
    assert record["path"] == "/receipts/{receipt_id}"
    assert "987654" not in logs.text
    assert record["status"] == 404
    assert record["level"] == "INFO"
    assert record["service"] == "api"
    assert isinstance(record["duration_ms"], float)
    assert record["user_id"] == me["id"]
    assert record["request_id"] == response.headers["X-Request-ID"]


def test_document_id_reaches_the_access_record(client: TestClient, logs: LogCapture):
    logs.clear()
    created = client.post("/documents", json={"type": "receipt"}).json()
    (create_record,) = logs.access_records()
    logs.clear()

    client.get(f"/documents/{created['id']}")

    (get_record,) = logs.access_records()
    assert create_record["document_id"] == created["id"]
    assert get_record["document_id"] == created["id"]
    assert get_record["path"] == "/documents/{document_id}"


@pytest.mark.no_auth
def test_user_id_is_absent_for_unauthenticated_request(
    client: TestClient, logs: LogCapture
):
    client.get("/me")

    (record,) = logs.access_records()
    assert record["status"] == 401
    assert "user_id" not in record


@pytest.mark.no_auth
def test_unknown_path_is_not_logged_verbatim(client: TestClient, logs: LogCapture):
    client.get("/confidential-looking/path/12345")

    (record,) = logs.access_records()
    assert record["path"] == "<unmatched>"
    assert "confidential" not in logs.text


@pytest.mark.no_auth
def test_timestamp_is_iso_8601_utc(client: TestClient, logs: LogCapture):
    client.get("/ping")

    (record,) = logs.access_records()
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", record["timestamp"])


# ---------- Необработанные исключения ----------


@pytest.mark.no_auth
def test_unhandled_exception_gives_500_with_request_id(
    client: TestClient, logs: LogCapture, boom_path
):
    response = client.get(boom_path, headers={"X-Request-ID": "boom-1"})

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "boom-1"
    assert response.json() == {"detail": "Внутренняя ошибка, код запроса boom-1"}
    # Подробности клиенту не отдаются.
    assert BOOM_DETAILS not in response.text
    assert "RuntimeError" not in response.text


@pytest.mark.no_auth
def test_unhandled_exception_details_go_to_log_only(
    client: TestClient, logs: LogCapture, boom_path
):
    client.get(boom_path, headers={"X-Request-ID": "boom-2"})

    errors = [r for r in logs.records() if r["level"] == "ERROR"]
    exception_record = next(r for r in errors if r["message"] != ACCESS_MESSAGE)
    assert exception_record["request_id"] == "boom-2"
    assert "RuntimeError" in exception_record["error"]
    assert BOOM_DETAILS in exception_record["error"]
    assert "Traceback" in exception_record["error"]

    # И обычная запись о запросе: 500 на уровне ERROR.
    (access,) = logs.access_records()
    assert access["status"] == 500
    assert access["level"] == "ERROR"
    assert access["request_id"] == "boom-2"


@pytest.mark.no_auth
def test_app_keeps_serving_after_unhandled_exception(client: TestClient, boom_path):
    assert client.get(boom_path).status_code == 500

    assert client.get("/ping").status_code == 200


# ---------- Контекст доходит до записей внутри роутов ----------


@pytest.mark.no_auth
def test_request_id_reaches_logs_written_inside_async_route(
    client: TestClient, logs: LogCapture, monkeypatch
):
    async def cache_is_down(text, categories):
        raise redis.exceptions.ConnectionError("down")

    async def fake_parse(text: str, categories: dict[str, int]) -> ReceiptIn:
        return ReceiptIn(
            shop="Магнум",
            total=Decimal(650),
            items=[ItemIn(name="молоко", price=Decimal(650))],
        )

    monkeypatch.setattr(receipts_router, "get_cached_parse", cache_is_down)
    monkeypatch.setattr(deps.llm_client, "parse_receipt_text", fake_parse)
    auth = client.post(
        "/auth/register", json={"email": "a@mail.com", "password": "password-1"}
    )
    assert auth.status_code == 201
    token = client.post(
        "/auth/login", json={"email": "a@mail.com", "password": "password-1"}
    ).json()["access_token"]
    logs.clear()

    response = client.post(
        "/receipts/parse",
        json={"text": LONG_ENOUGH_TEXT},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    warning = next(r for r in logs.records() if r["level"] == "WARNING")
    assert warning["external_service"] == "redis"
    assert warning["error"] == "ConnectionError"
    assert warning["request_id"] == response.headers["X-Request-ID"]
    assert "user_id" in warning


# ---------- Секреты не попадают в логи ----------


@pytest.mark.no_auth
def test_credentials_never_reach_logs(client: TestClient, logs: LogCapture):
    password = "Distinctive-Password-4521"
    wrong_password = "Wrong-Distinctive-Password-9981"
    too_short_password = "sh0rt-1"

    client.post(
        "/auth/register", json={"email": "u@mail.com", "password": too_short_password}
    )
    client.post("/auth/register", json={"email": "u@mail.com", "password": password})
    client.post("/auth/login", json={"email": "u@mail.com", "password": wrong_password})
    login = client.post(
        "/auth/login", json={"email": "u@mail.com", "password": password}
    ).json()
    bearer = {"Authorization": f"Bearer {login['access_token']}"}
    client.get("/me", headers=bearer)
    refreshed = client.post(
        "/auth/refresh", json={"refresh_token": login["refresh_token"]}
    ).json()
    client.get("/me", headers={"Authorization": f"Bearer {refreshed['access_token']}"})
    client.post("/auth/logout", json={"refresh_token": refreshed["refresh_token"]})

    secrets = [
        password,
        wrong_password,
        too_short_password,
        login["access_token"],
        login["refresh_token"],
        refreshed["access_token"],
        refreshed["refresh_token"],
        deps.hasher.hash(password).split("$")[-1],
    ]
    assert logs.records(), "лог не должен быть пустым"
    for secret in secrets:
        assert secret not in logs.text
    assert "u@mail.com" not in logs.text


# ---------- JsonFormatter ----------


def format_record(**attributes) -> dict:
    record = logging.makeLogRecord(
        {"levelno": logging.INFO, "levelname": "INFO", "msg": "сообщение", **attributes}
    )
    return json.loads(JsonFormatter(service="worker").format(record))


def test_formatter_basic_fields_and_context():
    token = start_log_context(request_id="req-1", user_id=3)
    try:
        output = format_record(msg="Привет, %s", args=("мир",), levelname="WARNING")
    finally:
        reset_log_context(token)

    assert output["message"] == "Привет, мир"
    assert output["level"] == "WARNING"
    assert output["service"] == "worker"
    assert output["request_id"] == "req-1"
    assert output["user_id"] == 3


def test_formatter_without_context_has_no_request_id():
    assert "request_id" not in format_record()


def test_bind_log_context_adds_fields_and_is_noop_without_context():
    bind_log_context(document_id=1)  # вне контекста: ничего не происходит, ошибки нет
    token = start_log_context(request_id="req-1")
    try:
        bind_log_context(document_id=7)
        output = format_record()
    finally:
        reset_log_context(token)

    assert output["document_id"] == 7


def test_formatter_extra_fields_and_explicit_values_override_context():
    token = start_log_context(user_id=3)
    try:
        output = format_record(
            user_id=9,
            document_id=7,
            job_id="j-1",
            stage="ocr",
            external_service="luna6",
            duration_ms=12.5,
            telegram_update_id=5,
            notification_id=6,
        )
    finally:
        reset_log_context(token)

    assert output["user_id"] == 9
    assert output["document_id"] == 7
    assert output["job_id"] == "j-1"
    assert output["stage"] == "ocr"
    assert output["external_service"] == "luna6"
    assert output["duration_ms"] == 12.5
    assert output["telegram_update_id"] == 5
    assert output["notification_id"] == 6


def test_formatter_drops_fields_outside_the_contract():
    output = format_record(password="hunter2", secret_note="тайна", stage="ocr")

    assert output["stage"] == "ocr"
    assert "hunter2" not in json.dumps(output)
    assert "тайна" not in json.dumps(output)


def test_formatter_serializes_unusual_values():
    output = format_record(duration_ms=Decimal("1.5"))

    assert output["duration_ms"] == "1.5"


def test_formatter_puts_exception_traceback_into_error_and_masks_it():
    try:
        raise ValueError("не удалось войти, password=hunter2")
    except ValueError:
        record = logging.makeLogRecord(
            {
                "levelno": logging.ERROR,
                "levelname": "ERROR",
                "msg": "сбой",
                "exc_info": sys.exc_info(),
            }
        )
    output = json.loads(JsonFormatter(service="api").format(record))

    assert "Traceback" in output["error"]
    assert "ValueError" in output["error"]
    assert "hunter2" not in output["error"]


@pytest.mark.parametrize(
    "text, secret",
    [
        pytest.param("password=hunter2", "hunter2", id="password_equals"),
        pytest.param('{"password": "hunter2"}', "hunter2", id="password_json"),
        pytest.param("Password: hunter2 ok", "hunter2", id="password_colon_case"),
        pytest.param("refresh_token=abc123xyz", "abc123xyz", id="refresh_token"),
        pytest.param("access_token: abc123xyz", "abc123xyz", id="access_token"),
        pytest.param(
            "JWT_SECRET=supersecretvalue", "supersecretvalue", id="jwt_secret"
        ),
        pytest.param("api_key=sk-12345", "sk-12345", id="api_key"),
        pytest.param("OPENAI_API_KEY: sk-12345", "sk-12345", id="openai_api_key"),
        pytest.param("Authorization: Bearer abc.def-ghi", "abc.def-ghi", id="bearer"),
        pytest.param(
            "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
            "eyJhbGciOiJIUzI1NiJ9",
            id="jwt",
        ),
        pytest.param(
            "GET https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/getMe",
            "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
            id="telegram_token_in_url",
        ),
        pytest.param(
            "токен 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
            "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
            id="telegram_token_bare",
        ),
        pytest.param(
            "postgresql://app:s3cretpass@db:5432/x", "s3cretpass", id="db_url"
        ),
        pytest.param("redis://:s3cretpass@cache:6379/0", "s3cretpass", id="redis_url"),
    ],
)
def test_mask_secrets_hides_the_secret(text, secret):
    masked = mask_secrets(text)

    assert secret not in masked
    assert "***" in masked


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("Документ принят, 3 страницы", id="plain_text"),
        pytest.param(
            "duration_ms=12 status=200 path=/receipts/{receipt_id}", id="metrics"
        ),
        pytest.param("postgresql://db:5432/receipts", id="url_without_password"),
        pytest.param("Токен истёк", id="word_without_value"),
    ],
)
def test_mask_secrets_leaves_ordinary_text_alone(text):
    assert mask_secrets(text) == text


# ---------- setup_logging ----------


def test_setup_logging_is_idempotent_and_quiets_noisy_loggers():
    root = logging.getLogger()
    previous_level = root.level
    try:
        setup_logging(service="api", level="debug")
        setup_logging(service="api", level="warning")

        json_handlers = [h for h in root.handlers if h.get_name() == HANDLER_NAME]
        assert len(json_handlers) == 1
        assert root.level == logging.WARNING
        # Адреса запросов (в них токен Telegram) и SQL с параметрами не пишутся.
        for name in ("httpx", "httpx2", "httpcore", "sqlalchemy.engine"):
            assert logging.getLogger(name).level == logging.WARNING
        assert logging.getLogger("uvicorn.access").disabled
        assert logging.getLogger("uvicorn").propagate
    finally:
        setup_logging(service="api", level=logging.getLevelName(previous_level))


def test_setup_logging_falls_back_to_info_on_unknown_level():
    root = logging.getLogger()
    previous_level = root.level
    try:
        setup_logging(service="api", level="loud")

        assert root.level == logging.INFO
    finally:
        setup_logging(service="api", level=logging.getLevelName(previous_level))
