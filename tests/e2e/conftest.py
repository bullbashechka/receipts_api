"""Браузерные тесты веб-интерфейса (Playwright, задача 5.7).

Сервер настоящий: uvicorn в потоке этого же процесса. База, Redis и хранилище те же, что у
остальных тестов, а luna6 и OpenAI подменены автоиспользуемыми фикстурами корневого conftest.

По умолчанию тесты идут в Chromium. Другие браузеры: E2E_BROWSERS=chromium,firefox pytest.
Браузер не установлен: тест пропускается (playwright install chromium firefox).
"""

import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import uvicorn
from playwright.sync_api import BrowserContext, Page, sync_playwright
from playwright.sync_api import Error as PlaywrightError

BROWSERS = [
    name.strip()
    for name in os.environ.get("E2E_BROWSERS", "chromium").split(",")
    if name.strip()
]

# Ключ, под которым интерфейс хранит refresh-токен (static/js/api.js).
REFRESH_KEY = "receipts.refresh_token"

# Часовой пояс браузера нарочно не совпадает с APP_TIMEZONE: время на экране должно
# показываться по Алматы, а не по часам компьютера.
BROWSER_TIMEZONE = "America/New_York"


class RequestGate:
    """Удерживает запросы страницы к адресу, пока тест не вызовет release(). Так в тесте видно
    состояние «передаётся»: файл уже ушёл, ответа ещё нет. Каждый удержанный запрос
    завершается явно, поэтому после теста ничего не остаётся висеть."""

    def __init__(self, page: Page, url) -> None:
        self.page = page
        self.url = url
        self.held: list = []
        self.released = False
        page.route(url, self._handle)

    def _handle(self, route) -> None:
        if self.released:
            route.continue_()
        else:
            self.held.append(route)

    def wait_for(self, count: int) -> None:
        """Ждёт, пока страница пришлёт указанное число запросов."""
        while len(self.held) < count:
            self.page.wait_for_timeout(50)

    def release(self) -> None:
        self.released = True
        for route in self.held:
            route.continue_()
        self.held.clear()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "/tests/e2e/" in str(item.path).replace(os.sep, "/"):
            item.add_marker(pytest.mark.e2e)


@pytest.fixture(scope="session")
def live_server(client) -> Iterator[str]:
    """Адрес запущенного приложения. Пул базы открывает фикстура client (lifespan здесь выключен)."""
    from api import app

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            lifespan="off",
            log_config=None,
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("сервер для браузерных тестов не запустился")
        time.sleep(0.05)

    yield f"http://127.0.0.1:{port}"

    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="session", params=BROWSERS)
def browser(request) -> Iterator[Any]:
    with sync_playwright() as playwright:
        try:
            launched = getattr(playwright, request.param).launch()
        except PlaywrightError:
            pytest.skip(
                f"{request.param} не установлен: playwright install {request.param}"
            )
        yield launched
        launched.close()


@pytest.fixture
def problems() -> Iterator[list[str]]:
    """Ошибки страницы за время теста: исключения скриптов и нарушения политики безопасности.
    Тест, на котором они были, падает при завершении."""
    found: list[str] = []
    yield found
    assert not found, found


@pytest.fixture
def new_context(
    browser, live_server: str, problems: list[str]
) -> Iterator[Callable[..., BrowserContext]]:
    """Фабрика контекстов (отдельные профили браузера). С refresh_token контекст уже вошёл:
    токен лежит в localStorage, как после входа. Страницы одного контекста делят localStorage,
    поэтому две вкладки пользователя это две страницы одного контекста."""
    contexts: list[BrowserContext] = []

    def make(refresh_token: str | None = None) -> BrowserContext:
        state = None
        if refresh_token is not None:
            state = {
                "cookies": [],
                "origins": [
                    {
                        "origin": live_server,
                        "localStorage": [{"name": REFRESH_KEY, "value": refresh_token}],
                    }
                ],
            }
        context = browser.new_context(
            base_url=live_server,
            locale="ru-RU",
            timezone_id=BROWSER_TIMEZONE,
            viewport={"width": 1440, "height": 900},
            accept_downloads=True,
            storage_state=state,
        )
        context.set_default_timeout(10_000)
        context.on("weberror", lambda error: problems.append(f"скрипт: {error.error}"))
        context.on(
            "console",
            lambda message: (
                problems.append(f"консоль: {message.text}")
                if message.type == "error"
                and (
                    "Content Security Policy" in message.text
                    or "Refused to" in message.text
                )
                else None
            ),
        )
        contexts.append(context)
        return context

    yield make

    for context in contexts:
        context.close()


@pytest.fixture
def page(new_context) -> Page:
    """Страница без входа."""
    return new_context().new_page()


@pytest.fixture
def browser_user(client) -> dict[str, str]:
    """Пользователь браузера: тот же, что у клиента тестов (example@mail.com). Документы,
    созданные фикстурами make_document, insert_document и upload_document, сразу видны ему
    в интерфейсе. Возвращает почту, пароль и пару токенов после входа."""
    email, password = "example@mail.com", "password-example"
    response = client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200
    return {"email": email, "password": password, **response.json()}


@pytest.fixture
def signed_in_context(new_context, browser_user) -> BrowserContext:
    """Контекст, в котором пользователь уже вошёл (refresh-токен в localStorage)."""
    return new_context(browser_user["refresh_token"])


@pytest.fixture
def signed_in_page(signed_in_context) -> Page:
    return signed_in_context.new_page()


@pytest.fixture
def receipt(make_document) -> dict:
    """Чек, у которого сумма строк (5 754,80) не сходится с итогом (10 989,80)."""
    return make_document(
        "receipt",
        {
            "receipt_number": "0412",
            "seller_name": "ТОО «Әлем Маркет»",
            "seller_bin": "180940012345",
            "issued_at": "2026-11-14T18:32:00",
            "total": "10989.80",
            "vat_total": "1511.70",
            "payment_method": "card",
        },
        [
            {"name": "Молоко", "quantity": "2", "price": "640", "amount": "1280"},
            {"name": "Сыр", "quantity": "0.452", "price": "9900", "amount": "4474.8"},
        ],
    )
