"""Вход, регистрация и сессия в браузере (задачи 5.1, 5.2, PRD §6.17)."""

import re

from playwright.sync_api import BrowserContext, Page, expect

from e2e.conftest import REFRESH_KEY

DOCUMENTS_URL = re.compile(r".*/documents(\?.*)?$")

# Вызов API из страницы тем же модулем, которым пользуется интерфейс (одна и та же копия
# модуля: адрес импорта совпадает). Результат кладётся в window.__result.
START_API_CALL = """
(() => {
  window.__result = null;
  import('/ui/js/api.js')
    .then(m => m.api.get('/documents', { limit: 1 }))
    .then(() => { window.__result = 'ok'; }, e => { window.__result = 'error: ' + e.message; });
  return null;
})()
"""


def answer_401_once(page: Page) -> None:
    """Следующий запрос к /documents получает 401, как будто access-токен истёк."""
    state = {"answered": False}

    def handle(route):
        if state["answered"]:
            route.continue_()
        else:
            state["answered"] = True
            route.fulfill(status=401, json={"detail": "Not authenticated"})

    page.route(DOCUMENTS_URL, handle)


def open_registry(page: Page) -> None:
    page.goto("/ui/")
    page.get_by_role("heading", name="Реестр документов").wait_for()


def test_visitor_without_session_sees_login(page: Page):
    page.goto("/ui/")

    page.get_by_role("heading", name="Вход").wait_for()
    assert page.url.endswith("#/login")


def test_register_logs_in_and_opens_registry(page: Page):
    page.goto("/ui/")
    page.get_by_role("link", name="Зарегистрироваться").click()
    page.get_by_role("heading", name="Регистрация").wait_for()

    page.get_by_label("Email").fill("new@mail.com")
    page.get_by_label("Пароль").fill("password-new")
    page.get_by_role("button", name="Зарегистрироваться").click()

    page.get_by_role("heading", name="Реестр документов").wait_for()
    assert page.url.endswith("#/documents")
    page.get_by_text("new@mail.com").wait_for()


def test_register_shows_server_error_for_taken_email(page: Page, browser_user):
    page.goto("/ui/#/register")

    page.get_by_label("Email").fill(browser_user["email"])
    page.get_by_label("Пароль").fill("password-new")
    page.get_by_role("button", name="Зарегистрироваться").click()

    page.get_by_role("alert").get_by_text(
        "Пользователь с такой почтой уже существует"
    ).wait_for()
    assert page.url.endswith("#/register")


def test_login_with_wrong_password_shows_one_generic_error(page: Page, browser_user):
    page.goto("/ui/")

    page.get_by_label("Email").fill(browser_user["email"])
    page.get_by_label("Пароль").fill("wrong-password")
    page.get_by_role("button", name="Войти").click()

    page.get_by_role("alert").get_by_text("Неверный email или пароль").wait_for()
    assert page.url.endswith("#/login")


def test_too_many_login_attempts_say_when_to_try_again(page: Page, browser_user):
    page.goto("/ui/")
    page.get_by_label("Email").fill(browser_user["email"])
    page.get_by_label("Пароль").fill("wrong-password")
    button = page.get_by_role("button", name="Войти")
    for _ in range(5):
        with page.expect_response("**/auth/login"):
            button.click()
        expect(button).to_be_enabled()

    button.click()

    page.get_by_role("alert").get_by_text(
        re.compile("Слишком много запросов, повторите через")
    ).wait_for()


def test_login_opens_registry_and_stores_the_session(page: Page, browser_user):
    page.goto("/ui/")

    page.get_by_label("Email").fill(browser_user["email"])
    page.get_by_label("Пароль").fill(browser_user["password"])
    page.get_by_role("button", name="Войти").click()

    page.get_by_role("heading", name="Реестр документов").wait_for()
    assert page.evaluate(f"localStorage.getItem('{REFRESH_KEY}')")


def test_stored_session_opens_registry_directly(signed_in_page: Page, browser_user):
    open_registry(signed_in_page)

    signed_in_page.get_by_text(browser_user["email"]).wait_for()
    assert signed_in_page.url.endswith("#/documents")
    for name in ("Загрузка", "Реестр", "Расходы"):
        signed_in_page.get_by_role("link", name=name).wait_for()


def test_link_to_document_opens_it_after_login(page: Page, browser_user, make_document):
    # Ссылка из Telegram-бота: сессии нет, после входа открывается нужная карточка.
    document = make_document("receipt", {"receipt_number": "57"}, [])
    page.goto(f"/ui/#/documents/{document['id']}")
    page.get_by_role("heading", name="Вход").wait_for()

    page.get_by_label("Email").fill(browser_user["email"])
    page.get_by_label("Пароль").fill(browser_user["password"])
    page.get_by_role("button", name="Войти").click()

    page.get_by_role("heading", name="Чек № 57").wait_for()
    assert page.url.endswith(f"#/documents/{document['id']}")


def test_expired_access_token_is_refreshed_silently(signed_in_page: Page):
    open_registry(signed_in_page)
    refreshes: list[str] = []
    signed_in_page.on(
        "request",
        lambda request: (
            refreshes.append(request.url)
            if request.url.endswith("/auth/refresh")
            else None
        ),
    )
    answer_401_once(signed_in_page)

    signed_in_page.evaluate(START_API_CALL)
    signed_in_page.wait_for_function("() => window.__result !== null")

    assert signed_in_page.evaluate("window.__result") == "ok"
    assert len(refreshes) == 1
    assert signed_in_page.get_by_role("dialog").count() == 0


def test_revoked_session_asks_to_sign_in_over_the_current_screen(
    signed_in_page: Page, browser_user, sql
):
    open_registry(signed_in_page)
    sql("DELETE FROM refresh_tokens")
    answer_401_once(signed_in_page)

    signed_in_page.evaluate(START_API_CALL)
    dialog = signed_in_page.get_by_role("dialog")
    dialog.get_by_role("heading", name="Войдите снова").wait_for()
    # Экран под окном остался: работа не потеряна.
    assert signed_in_page.get_by_role("heading", name="Реестр документов").count() == 1

    dialog.get_by_label("Пароль").fill(browser_user["password"])
    dialog.get_by_role("button", name="Войти").click()
    signed_in_page.wait_for_function("() => window.__result !== null")

    assert signed_in_page.evaluate("window.__result") == "ok"
    assert signed_in_page.get_by_role("dialog").count() == 0
    assert signed_in_page.url.endswith("#/documents")


def test_logout_in_one_tab_logs_out_the_other(signed_in_context: BrowserContext):
    first, second = signed_in_context.new_page(), signed_in_context.new_page()
    open_registry(first)
    open_registry(second)

    first.get_by_role("button", name="Выйти").click()

    first.get_by_role("heading", name="Вход").wait_for()
    second.get_by_role("heading", name="Вход").wait_for()
    assert not first.evaluate(f"localStorage.getItem('{REFRESH_KEY}')")


def test_two_tabs_refreshing_at_the_same_time_both_stay_signed_in(
    signed_in_context: BrowserContext,
):
    tabs = [signed_in_context.new_page(), signed_in_context.new_page()]
    for tab in tabs:
        open_registry(tab)
        answer_401_once(tab)

    for tab in tabs:
        tab.evaluate(START_API_CALL)
    for tab in tabs:
        tab.wait_for_function("() => window.__result !== null")

    # Refresh-токен одноразовый: без согласования вкладок вторая потеряла бы вход.
    assert [tab.evaluate("window.__result") for tab in tabs] == ["ok", "ok"]
    assert all(tab.get_by_role("dialog").count() == 0 for tab in tabs)


def test_slash_focuses_search(signed_in_page: Page):
    open_registry(signed_in_page)

    signed_in_page.keyboard.press("/")

    assert (
        signed_in_page.evaluate("document.activeElement.getAttribute('type')")
        == "search"
    )


def test_format_helpers(page: Page):
    page.goto("/ui/")
    page.get_by_role("heading", name="Вход").wait_for()

    result = page.evaluate(
        """import('/ui/js/format.js').then(f => ({
          money: f.formatMoney('10989.80'),
          big: f.formatMoney('1234567.5'),
          zero: f.formatMoney('0'),
          missing: f.formatMoney(null),
          quantity: f.formatQuantity('0.452'),
          whole: f.formatQuantity('2.000'),
          parsed: ['1 234,56', '1234.56', '1,234.56', '1.234,56', '12,5', 'abc', ''].map(f.parseMoney),
          date: f.formatDate('2026-11-14'),
          almaty: f.formatDateTime('2026-11-14T13:32:00Z', 'Asia/Almaty'),
          withOffset: f.formatDateTime('2026-11-14T18:32:00+05:00', 'Asia/Almaty'),
          input: f.toDateTimeInput('2026-11-14T13:32:00Z', 'Asia/Almaty'),
          midnight: f.zonedMidnight('2026-11-01', 'Asia/Almaty'),
        }))"""
    )

    assert result["money"] == "10 989,80"
    assert result["big"] == "1 234 567,50"
    assert result["zero"] == "0,00"
    assert result["missing"] == ""
    assert result["quantity"] == "0,452"
    assert result["whole"] == "2"
    assert result["parsed"] == [
        "1234.56",
        "1234.56",
        "1234.56",
        "1234.56",
        "12.5",
        None,
        None,
    ]
    assert result["date"] == "14.11.2026"
    # Браузер в Нью-Йорке, время показывается по Алматы.
    assert result["almaty"] == "14.11.2026 18:32"
    assert result["withOffset"] == "14.11.2026 18:32"
    assert result["input"] == "2026-11-14T18:32"
    assert result["midnight"] == "2026-11-01T00:00:00+05:00"
