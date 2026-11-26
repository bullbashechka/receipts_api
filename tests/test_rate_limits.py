"""Ограничение частоты запросов (PRD §7.10)."""

import ipaddress
import logging
import re
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from make_files import jpeg
from test_bot import Clock, link

import bot
import limits
from api import app
from deps import storage
from storage import StorageUnavailableError

WAIT = r"(\d+ (секунд[уы]?|минут[уы]?))"


def login(
    client: TestClient,
    email: str = "example@mail.com",
    password: str = "password-example",
):
    return client.post("/auth/login", json={"email": email, "password": password})


def assert_refused(response, text: str, window: int) -> None:
    assert response.status_code == 429, response.text
    assert re.fullmatch(f"{text}, повторите через {WAIT}", response.json()["detail"])
    assert 1 <= int(response.headers["Retry-After"]) <= window


# ---------- Вход ----------


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Вход: подбор пароля",
    "Не больше 5 неудач в минуту на почту и адрес и 20 попыток на адрес",
    prd="7.10",
)
def test_the_sixth_failed_login_in_a_minute_is_refused(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()

    for _ in range(5):
        assert login(client, password="wrong-password").status_code == 401

    assert_refused(
        login(client, password="wrong-password"), "Слишком много запросов", 60
    )


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Вход: подбор пароля",
    "Не больше 5 неудач в минуту на почту и адрес и 20 попыток на адрес",
    prd="7.10",
)
def test_a_blocked_login_refuses_even_the_right_password(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()
    for _ in range(5):
        login(client, password="wrong-password")

    assert login(client).status_code == 429


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Вход: подбор пароля",
    "Не больше 5 неудач в минуту на почту и адрес и 20 попыток на адрес",
    prd="7.10",
)
def test_successful_logins_do_not_spend_the_pair_limit(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()
    for _ in range(4):
        login(client, password="wrong-password")

    for _ in range(8):
        assert login(client).status_code == 200

    assert login(client, password="wrong-password").status_code == 401
    assert login(client).status_code == 429


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Вход: подбор пароля",
    "Не больше 5 неудач в минуту на почту и адрес и 20 попыток на адрес",
    prd="7.10",
)
def test_a_block_for_one_address_and_email_leaves_the_others_alone(
    client: TestClient, create_user_and_return_login
):
    create_user_and_return_login()
    create_user_and_return_login(email="second@mail.com")
    for _ in range(5):
        login(client, password="wrong-password")

    assert login(client, email="second@mail.com").status_code == 200
    elsewhere = TestClient(app, client=("203.0.113.7", 40000))
    assert login(elsewhere).status_code == 200


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Вход: подбор пароля",
    "Не больше 5 неудач в минуту на почту и адрес и 20 попыток на адрес",
    prd="7.10",
)
def test_one_address_gets_twenty_login_attempts_a_minute(client: TestClient):
    for number in range(20):
        assert login(client, email=f"guess{number}@mail.com").status_code == 401

    assert_refused(
        login(client, email="guess20@mail.com"), "Слишком много запросов", 60
    )


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Redis недоступен: лимиты не применяются",
    "Вход работает, событие пишется в лог",
    prd="7.10",
)
def test_without_redis_logins_are_not_limited_and_it_is_logged(
    client: TestClient, redis_down, caplog
):
    with caplog.at_level(logging.WARNING, logger="limits"):
        codes = {login(client, password="wrong-password").status_code for _ in range(8)}

    assert codes == {401}
    assert "лимит не проверен: Redis недоступен" in caplog.messages


# ---------- Адрес клиента ----------


def guess(client: TestClient, number: int, forwarded: str):
    return client.post(
        "/auth/login",
        json={"email": f"guess{number}@mail.com", "password": "password-example"},
        headers={"X-Forwarded-For": forwarded},
    )


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Адрес клиента",
    "X-Forwarded-For учитывается только от доверенного прокси",
    prd="7.10",
)
def test_a_forwarded_address_from_a_stranger_is_ignored(client: TestClient):
    for number in range(20):
        assert guess(client, number, f"203.0.113.{number}").status_code == 401

    assert guess(client, 20, "203.0.113.200").status_code == 429


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Адрес клиента",
    "X-Forwarded-For учитывается только от доверенного прокси",
    prd="7.10",
)
def test_a_trusted_proxy_passes_the_real_address(client: TestClient, monkeypatch):
    monkeypatch.setattr(
        limits, "TRUSTED_PROXIES", (ipaddress.ip_network("10.0.0.0/8"),)
    )
    proxy = TestClient(app, client=("10.0.0.2", 40000))

    # Разные клиенты за прокси считаются порознь.
    for number in range(21):
        assert guess(proxy, number, f"203.0.113.{number}").status_code == 401

    for number in range(20):
        guess(proxy, 100 + number, "198.51.100.1")
    # Учитывается крайний справа посторонний адрес: приписанный клиентом слева не помогает.
    assert guess(proxy, 200, "1.2.3.4, 198.51.100.1, 10.0.0.3").status_code == 429


# ---------- Регистрация ----------


@pytest.mark.no_auth
@pytest.mark.scenario(
    "Регистрация",
    "Не больше 10 в час на адрес",
    prd="7.10",
)
def test_one_address_gets_ten_registrations_an_hour(client: TestClient):
    for number in range(10):
        response = client.post(
            "/auth/register",
            json={"email": f"new{number}@mail.com", "password": "password-example"},
        )
        assert response.status_code == 201

    response = client.post(
        "/auth/register",
        json={"email": "one-more@mail.com", "password": "password-example"},
    )

    assert response.status_code == 429
    assert (
        response.json()["detail"] == "Слишком много запросов, повторите через 60 минут"
    )
    assert 3500 < int(response.headers["Retry-After"]) <= 3600


# ---------- Приём файлов ----------


def upload(client: TestClient, *contents: bytes):
    return client.post(
        "/documents/upload",
        files=[
            ("files", (f"{number}.jpg", content, "image/jpeg"))
            for number, content in enumerate(contents)
        ],
    )


def outcomes(response) -> list[str]:
    return [item["result"] for item in response.json()]


@pytest.fixture
def small_upload_limit(monkeypatch) -> None:
    monkeypatch.setattr(limits, "UPLOADS", replace(limits.UPLOADS, max=2))


@pytest.mark.scenario(
    "100 файлов в час на веб и бота вместе",
    "101-й файл отклоняется: 60 пришли через веб, 41 через бот",
    prd="7.10",
)
def test_the_hourly_upload_limit_is_shared_by_the_web_and_the_bot(
    client: TestClient, fake_telegram, sql
):
    runner = bot.Bot(clock=Clock(), sleep=lambda seconds: None)
    link(client, fake_telegram, runner)

    for batch in range(3):
        response = upload(client, *[jpeg(64 + batch * 20 + n, 48) for n in range(20)])
        assert set(outcomes(response)) == {"created"}
    for number in range(41):
        fake_telegram.photo(jpeg(300 + number, 48))
    runner.poll_once()

    assert sql("SELECT count(*) FROM documents") == [(100,)]
    assert "Превышен лимит загрузок" in fake_telegram.texts()[-1]

    response = upload(client, jpeg(500, 48))
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 3600
    (item,) = response.json()
    assert (item["result"], item["error"]) == ("rejected", "Превышен лимит загрузок")
    assert item["retry_after"] == int(response.headers["Retry-After"])


@pytest.mark.scenario(
    "Лимит загрузок расходуют только принятые файлы",
    "Дубликаты, отклонённые и не записанные в хранилище не считаются",
    prd="7.10",
)
def test_a_batch_over_the_limit_takes_what_fits(client: TestClient, small_upload_limit):
    response = upload(client, jpeg(70), jpeg(71), jpeg(72))

    assert response.status_code == 202
    assert outcomes(response) == ["created", "created", "rejected"]
    assert response.json()[0]["retry_after"] is None
    assert response.json()[2]["retry_after"] > 0


@pytest.mark.scenario(
    "Лимит загрузок расходуют только принятые файлы",
    "Дубликаты, отклонённые и не записанные в хранилище не считаются",
    prd="7.10",
)
def test_duplicates_and_refused_files_do_not_spend_the_upload_limit(
    client: TestClient, small_upload_limit
):
    first = jpeg(70)
    assert outcomes(upload(client, first)) == ["created"]
    for _ in range(3):
        assert outcomes(upload(client, first)) == ["duplicate"]
        assert outcomes(upload(client, b"not a picture")) == ["rejected"]

    assert outcomes(upload(client, jpeg(71))) == ["created"]
    assert upload(client, jpeg(72)).status_code == 429
    # Уже принятый файл по-прежнему узнаётся и при исчерпанном лимите.
    assert outcomes(upload(client, first)) == ["duplicate"]


@pytest.mark.scenario(
    "Лимит загрузок расходуют только принятые файлы",
    "Дубликаты, отклонённые и не записанные в хранилище не считаются",
    prd="7.10",
)
def test_a_file_the_storage_did_not_take_does_not_spend_the_upload_limit(
    client: TestClient, small_upload_limit, monkeypatch
):
    with monkeypatch.context() as broken:

        def fail(*args, **kwargs):
            raise StorageUnavailableError("down")

        broken.setattr(storage, "put", fail)
        for _ in range(3):
            assert upload(client, jpeg(70)).status_code == 503

    assert outcomes(upload(client, jpeg(70), jpeg(71))) == ["created", "created"]


# ---------- Не больше 200 документов в обработке ----------

IN_PROGRESS_TEXT = (
    "Слишком много документов в обработке. Дождитесь, пока распознаются уже "
    "отправленные"
)


@pytest.fixture
def waiting(client: TestClient, sql):
    """Кладёт в базу документы пользователя, ждущие распознавания."""

    def _insert(count: int, status: str = "uploaded", user_id: int | None = None):
        owner = user_id or client.get("/me").json()["id"]
        sql(
            "INSERT INTO documents (user_id, type, status, source) "
            "SELECT %s, 'unknown', %s, 'web' FROM generate_series(1, %s)",
            (owner, status, count),
        )

    return _insert


@pytest.mark.scenario(
    "Не больше 200 документов в обработке",
    "Загрузка и повторное распознавание отказывают, предел действует без Redis",
    prd="7.10",
)
def test_two_hundred_documents_in_progress_stop_the_upload(client: TestClient, waiting):
    waiting(198)
    waiting(1, status="processing")

    assert outcomes(upload(client, jpeg(70))) == ["created"]
    response = upload(client, jpeg(71))

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    (item,) = response.json()
    assert (item["error"], item["retry_after"]) == (IN_PROGRESS_TEXT, 60)


@pytest.mark.scenario(
    "Не больше 200 документов в обработке",
    "Загрузка и повторное распознавание отказывают, предел действует без Redis",
    prd="7.10",
)
def test_documents_of_other_users_and_finished_ones_take_no_room(
    client: TestClient, waiting, create_user_and_return_auth
):
    other = create_user_and_return_auth(email="other@mail.com")
    waiting(200, user_id=client.get("/me", headers=other).json()["id"])
    waiting(200, status="needs_review")

    assert outcomes(upload(client, jpeg(70))) == ["created"]


@pytest.mark.scenario(
    "Не больше 200 документов в обработке",
    "Загрузка и повторное распознавание отказывают, предел действует без Redis",
    prd="7.10",
)
def test_a_full_queue_refuses_reprocessing_and_a_rereading_type_change(
    client: TestClient, waiting, insert_document, sql, redis_down
):
    """Предел считается по базе и действует и без Redis."""
    waiting(200)
    document_id = insert_document(
        status="needs_review", type="receipt", file_format="jpg"
    )
    sql(
        "INSERT INTO document_pages (document_id, page_number, original_key, ocr_text) "
        "VALUES (%s, 1, 'page', 'текст чека')",
        (document_id,),
    )

    for action, body in (("reprocess", {}), ("type", {"type": "z2"})):
        response = client.post(
            f"/documents/{document_id}/{action}", json={"version": 1, **body}
        )
        assert response.status_code == 429, action
        assert response.json()["detail"] == IN_PROGRESS_TEXT
        assert response.headers["Retry-After"] == "60"

    assert sql(
        "SELECT status, type, version FROM documents WHERE id = %s", (document_id,)
    ) == [("needs_review", "receipt", 1)]


@pytest.mark.scenario(
    "Не больше 200 документов в обработке",
    "Загрузка и повторное распознавание отказывают, предел действует без Redis",
    prd="7.10",
)
def test_a_type_change_that_needs_no_recognition_works_with_a_full_queue(
    client: TestClient, waiting, insert_document
):
    waiting(200)
    document_id = insert_document(status="needs_review", type="receipt")

    response = client.post(
        f"/documents/{document_id}/type", json={"version": 1, "type": "z2"}
    )

    assert response.status_code == 200


# ---------- Повторное распознавание ----------


@pytest.fixture
def recognized(insert_document):
    """Документ с файлом «на проверке»: его можно распознать заново."""
    return lambda: insert_document(
        status="needs_review", type="receipt", file_format="jpg"
    )


@pytest.fixture
def degraded(recognized, sql):
    def _insert() -> int:
        document_id = recognized()
        sql(
            "UPDATE documents SET ocr_engine = 'tesseract' WHERE id = %s",
            (document_id,),
        )
        return document_id

    return _insert


def act(client: TestClient, document_id: int, action: str, **body):
    return client.post(
        f"/documents/{document_id}/{action}", json={"version": 1, **body}
    )


def reprocess_degraded(client: TestClient):
    return client.post("/documents/reprocess-degraded")


def small_reprocess_limit(monkeypatch, size: int) -> None:
    monkeypatch.setattr(limits, "REPROCESS", replace(limits.REPROCESS, max=size))


@pytest.mark.scenario(
    "Повторное распознавание",
    "Не больше 30 действий в час, массовое действие считается за одно",
    prd="7.10",
)
def test_the_thirty_first_reprocessing_in_an_hour_is_refused(
    client: TestClient, recognized, sql
):
    for _ in range(30):
        assert act(client, recognized(), "reprocess").status_code == 200
    last = recognized()

    response = act(client, last, "reprocess")

    assert_refused(response, "Слишком много запросов", 3600)
    assert sql("SELECT status, version FROM documents WHERE id = %s", (last,)) == [
        ("needs_review", 1)
    ]


@pytest.mark.scenario(
    "Повторное распознавание",
    "Не больше 30 действий в час, массовое действие считается за одно",
    prd="7.10",
)
def test_only_a_type_change_that_rereads_the_text_spends_the_reprocessing_limit(
    client: TestClient, recognized, sql, monkeypatch
):
    small_reprocess_limit(monkeypatch, 1)
    with_text = recognized()
    sql(
        "INSERT INTO document_pages (document_id, page_number, original_key, ocr_text) "
        "VALUES (%s, 1, 'page', 'текст чека')",
        (with_text,),
    )
    assert act(client, recognized(), "reprocess").status_code == 200

    assert act(client, recognized(), "type", type="z2").status_code == 200
    assert act(client, with_text, "type", type="z2").status_code == 429
    assert sql("SELECT type FROM documents WHERE id = %s", (with_text,)) == [
        ("receipt",)
    ]


@pytest.mark.scenario(
    "Повторное распознавание",
    "Не больше 30 действий в час, массовое действие считается за одно",
    prd="7.10",
)
def test_reprocessing_all_degraded_documents_spends_one_action(
    client: TestClient, degraded, recognized, monkeypatch
):
    small_reprocess_limit(monkeypatch, 2)
    ids = [degraded() for _ in range(3)]

    response = reprocess_degraded(client)

    assert response.json() == {"count": 3, "total": 3, "document_ids": ids}
    # Отправлять больше нечего: действие не расходуется.
    assert reprocess_degraded(client).json()["count"] == 0
    assert act(client, recognized(), "reprocess").status_code == 200
    assert act(client, recognized(), "reprocess").status_code == 429


@pytest.mark.scenario(
    "Повторное распознавание",
    "Не больше 30 действий в час, массовое действие считается за одно",
    prd="7.10",
)
def test_reprocessing_all_degraded_documents_sends_the_oldest_that_fit(
    client: TestClient, degraded, waiting
):
    ids = [degraded() for _ in range(3)]
    waiting(198)

    response = reprocess_degraded(client)

    assert response.json() == {"count": 2, "total": 3, "document_ids": ids[:2]}
    refused = reprocess_degraded(client)
    assert refused.status_code == 429
    assert refused.json()["detail"] == IN_PROGRESS_TEXT


@pytest.mark.scenario(
    "Повторное распознавание",
    "Не больше 30 действий в час, массовое действие считается за одно",
    prd="7.10",
)
def test_reprocessing_all_degraded_documents_respects_the_limit(
    client: TestClient, degraded, recognized, sql, monkeypatch
):
    small_reprocess_limit(monkeypatch, 1)
    assert act(client, recognized(), "reprocess").status_code == 200
    document_id = degraded()

    assert reprocess_degraded(client).status_code == 429
    assert sql("SELECT status FROM documents WHERE id = %s", (document_id,)) == [
        ("needs_review",)
    ]


# ---------- Тексты ----------


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "1 секунду"),
        (21, "21 секунду"),
        (2, "2 секунды"),
        (11, "11 секунд"),
        (60, "1 минуту"),
        (61, "2 минуты"),
        (660, "11 минут"),
        (3600, "60 минут"),
    ],
    ids=str,
)
def test_wait_text_is_seconds_under_a_minute_and_minutes_after(seconds, text):
    assert limits.wait_text(seconds) == text
