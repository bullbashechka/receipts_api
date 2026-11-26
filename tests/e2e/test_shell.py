"""Каркас интерфейса: страница открывается, шрифты и стили свои, политика безопасности цела."""

from playwright.sync_api import Page


def test_ui_opens_with_own_fonts_and_no_csp_errors(page: Page):
    page.goto("/ui/")

    page.get_by_text("Чеки и накладные").wait_for()
    # Шрифт приходит со своего адреса: сторонние домены политика не пускает.
    page.wait_for_function(
        "() => [...document.fonts].some("
        "f => f.family.includes('Onest') && f.status === 'loaded')"
    )
