"""Экран «Загрузка» (задача 5.3, PRD §6.1): очередь файлов, прогресс, итоги, дубликаты."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from make_files import jpeg, pdf
from playwright.sync_api import FilePayload, Page, expect

from e2e.conftest import RequestGate

UPLOAD_URL = re.compile(r".*/documents/upload$")
WAITING = re.compile(r"Превышен лимит загрузок\. Продолжу в \d\d:\d\d")


def open_upload(page: Page) -> None:
    page.goto("/ui/#/upload")
    page.get_by_role("heading", name="Загрузка документов").wait_for()


def choose(page: Page, *files: tuple[str, str, bytes]) -> None:
    payloads: list[FilePayload] = [
        {"name": name, "mimeType": mime, "buffer": data} for name, mime, data in files
    ]
    page.set_input_files("input[type=file]", payloads)


def row(page: Page, name: str):
    return page.get_by_role("listitem").filter(has_text=name)


def test_upload_page_shows_dropzone_and_data_transfer_notice(signed_in_page: Page):
    open_upload(signed_in_page)

    signed_in_page.get_by_text("Перетащите фото или PDF сюда").wait_for()
    signed_in_page.get_by_text(
        "Изображения и текст передаются сервисам распознавания luna6 и OpenAI"
    ).wait_for()
    signed_in_page.get_by_role("link", name="Ввести чек вручную").wait_for()
    signed_in_page.get_by_role("link", name="Ввести накладную З-2").wait_for()


def test_accepted_file_shows_result_and_link_to_the_document(signed_in_page: Page, sql):
    open_upload(signed_in_page)

    choose(signed_in_page, ("IMG_1.jpg", "image/jpeg", jpeg()))

    accepted = row(signed_in_page, "IMG_1.jpg")
    accepted.get_by_text("Принят").wait_for()
    document_id, status = sql("SELECT id, status FROM documents")[0]
    assert status == "uploaded"
    assert accepted.get_by_role("link", name="Открыть").get_attribute("href") == (
        f"#/documents/{document_id}"
    )


def test_same_file_again_is_reported_as_duplicate_of_the_same_document(
    signed_in_page: Page, sql
):
    open_upload(signed_in_page)
    data = jpeg(color=(10, 20, 30))
    choose(signed_in_page, ("first.jpg", "image/jpeg", data))
    row(signed_in_page, "first.jpg").get_by_text("Принят").wait_for()

    choose(signed_in_page, ("second.jpg", "image/jpeg", data))

    duplicate = row(signed_in_page, "second.jpg")
    duplicate.get_by_text("Уже загружен ранее").wait_for()
    (document_id,) = sql("SELECT id FROM documents")[0]
    assert duplicate.get_by_role("link", name=f"№ {document_id}").get_attribute(
        "href"
    ) == (f"#/documents/{document_id}")
    assert sql("SELECT count(*) FROM documents")[0][0] == 1


def test_duplicate_of_a_failed_document_suggests_reprocessing(
    signed_in_page: Page, sql
):
    open_upload(signed_in_page)
    data = jpeg(color=(40, 50, 60))
    choose(signed_in_page, ("broken.jpg", "image/jpeg", data))
    row(signed_in_page, "broken.jpg").get_by_text("Принят").wait_for()
    sql("UPDATE documents SET status = 'failed'")

    choose(signed_in_page, ("again.jpg", "image/jpeg", data))

    again = row(signed_in_page, "again.jpg")
    again.get_by_text("Уже загружен ранее").wait_for()
    again.get_by_text("Распознать заново").wait_for()


def test_file_over_the_limit_is_rejected_without_sending(signed_in_page: Page, sql):
    open_upload(signed_in_page)
    uploads: list[str] = []
    signed_in_page.on(
        "request",
        lambda request: (
            uploads.append(request.url) if UPLOAD_URL.match(request.url) else None
        ),
    )

    choose(signed_in_page, ("huge.jpg", "image/jpeg", b"x" * (10 * 1024 * 1024 + 1)))

    row(signed_in_page, "huge.jpg").get_by_text("Файл больше 10 МБ").wait_for()
    assert uploads == []
    assert sql("SELECT count(*) FROM documents")[0][0] == 0


def test_server_rejection_is_shown_with_its_reason(signed_in_page: Page):
    open_upload(signed_in_page)

    # Расширение .png, а внутри текст: формат определяется по содержимому.
    choose(signed_in_page, ("notes.png", "image/png", b"just some text"))

    row(signed_in_page, "notes.png").get_by_text(
        "Неподдерживаемый формат файла"
    ).wait_for()


def test_pdf_is_accepted(signed_in_page: Page):
    open_upload(signed_in_page)

    choose(signed_in_page, ("invoice.pdf", "application/pdf", pdf(pages=2)))

    row(signed_in_page, "invoice.pdf").get_by_text("Принят").wait_for()


def test_files_are_sent_one_per_request_three_at_a_time(signed_in_page: Page, sql):
    open_upload(signed_in_page)
    gate = RequestGate(signed_in_page, UPLOAD_URL)

    choose(
        signed_in_page,
        *[(f"f{i}.jpg", "image/jpeg", jpeg(color=(i * 20, 5, 5))) for i in range(5)],
    )

    gate.wait_for(3)
    signed_in_page.wait_for_timeout(300)
    assert len(gate.held) == 3  # остальные ждут в очереди

    gate.release()
    expect(signed_in_page.get_by_text("Принят", exact=True)).to_have_count(5)
    assert sql("SELECT count(*) FROM documents")[0][0] == 5


def test_upload_continues_while_the_user_looks_at_another_screen(signed_in_page: Page):
    open_upload(signed_in_page)
    gate = RequestGate(signed_in_page, UPLOAD_URL)
    choose(signed_in_page, ("slow.jpg", "image/jpeg", jpeg()))
    gate.wait_for(1)

    signed_in_page.get_by_role("link", name="Реестр").click()
    signed_in_page.get_by_role("heading", name="Реестр документов").wait_for()
    gate.release()
    signed_in_page.get_by_role("link", name="Загрузка").click()

    row(signed_in_page, "slow.jpg").get_by_text("Принят").wait_for()


def test_storage_failure_can_be_retried(signed_in_page: Page, sql):
    open_upload(signed_in_page)
    body = [
        {
            "filename": "retry.jpg",
            "result": "rejected",
            "document_id": None,
            "document_status": None,
            "error": "Хранилище временно недоступно",
        }
    ]
    signed_in_page.route(
        UPLOAD_URL,
        lambda route: route.fulfill(
            status=503, headers={"Retry-After": "30"}, json=body
        ),
    )

    choose(signed_in_page, ("retry.jpg", "image/jpeg", jpeg()))

    failed = row(signed_in_page, "retry.jpg")
    failed.get_by_text("Хранилище временно недоступно").wait_for()
    signed_in_page.unroute(UPLOAD_URL)
    failed.get_by_role("button", name="Повторить").click()

    failed.get_by_text("Принят").wait_for()
    assert sql("SELECT count(*) FROM documents")[0][0] == 1


def test_leaving_the_tab_during_transfer_asks_for_confirmation(signed_in_page: Page):
    open_upload(signed_in_page)
    gate = RequestGate(signed_in_page, UPLOAD_URL)
    choose(signed_in_page, ("busy.jpg", "image/jpeg", jpeg()))
    gate.wait_for(1)

    # Браузер показывает своё окно подтверждения, если обработчик отменил закрытие.
    prevented = signed_in_page.evaluate(
        """() => {
          const event = new Event('beforeunload', { cancelable: true });
          window.dispatchEvent(event);
          return event.defaultPrevented;
        }"""
    )

    assert prevented is True
    gate.release()
    row(signed_in_page, "busy.jpg").get_by_text("Принят").wait_for()
    assert (
        signed_in_page.evaluate(
            """() => {
              const event = new Event('beforeunload', { cancelable: true });
              window.dispatchEvent(event);
              return event.defaultPrevented;
            }"""
        )
        is False
    )


def refuse_first_upload(page: Page, retry_after: int) -> list[str]:
    """Первый файл получает отказ по лимиту, остальные запросы идут на сервер.
    Возвращает список отправленных запросов."""
    sent: list[str] = []

    def handle(route) -> None:
        sent.append(route.request.url)
        if len(sent) > 1:
            route.continue_()
            return
        route.fulfill(
            status=429,
            headers={"Retry-After": str(retry_after)},
            json=[
                {
                    "filename": "limited.jpg",
                    "result": "rejected",
                    "document_id": None,
                    "document_status": None,
                    "error": "Превышен лимит загрузок",
                    "retry_after": retry_after,
                }
            ],
        )

    page.route(UPLOAD_URL, handle)
    return sent


def closing_asks(page: Page) -> bool:
    return page.evaluate(
        """() => {
          const event = new Event('beforeunload', { cancelable: true });
          window.dispatchEvent(event);
          return event.defaultPrevented;
        }"""
    )


def test_files_over_the_limit_wait_and_then_go_by_themselves(signed_in_page: Page, sql):
    open_upload(signed_in_page)
    sent = refuse_first_upload(signed_in_page, 3)

    choose(signed_in_page, ("a.jpg", "image/jpeg", jpeg(color=(1, 2, 3))))
    expect(row(signed_in_page, "a.jpg")).to_contain_text(WAITING)
    # Добавленный во время ожидания файл тоже ждёт и не отправляется.
    choose(signed_in_page, ("b.jpg", "image/jpeg", jpeg(color=(4, 5, 6))))
    expect(row(signed_in_page, "b.jpg")).to_contain_text(WAITING)
    signed_in_page.wait_for_timeout(500)
    assert len(sent) == 1

    row(signed_in_page, "a.jpg").get_by_text("Принят").wait_for()
    row(signed_in_page, "b.jpg").get_by_text("Принят").wait_for()
    assert sql("SELECT count(*) FROM documents")[0][0] == 2


def test_a_waiting_file_keeps_the_tab_open_until_it_is_removed(
    signed_in_page: Page, sql
):
    open_upload(signed_in_page)
    refuse_first_upload(signed_in_page, 3600)

    choose(signed_in_page, ("a.jpg", "image/jpeg", jpeg()))

    note = row(signed_in_page, "a.jpg").get_by_text(WAITING)
    # Время показано по часам системы, а не браузера (в тестах Нью-Йорк).
    shown = re.search(r"(\d\d):(\d\d)", note.inner_text())
    assert shown is not None
    due = datetime.now(ZoneInfo("Asia/Almaty")) + timedelta(hours=1)
    minutes = int(shown[1]) * 60 + int(shown[2])
    assert (minutes - due.hour * 60 - due.minute + 1) % (24 * 60) <= 2
    assert closing_asks(signed_in_page) is True

    row(signed_in_page, "a.jpg").get_by_role("button", name="Убрать").click()

    expect(row(signed_in_page, "a.jpg")).to_have_count(0)
    assert closing_asks(signed_in_page) is False
    assert sql("SELECT count(*) FROM documents")[0][0] == 0


def test_logging_out_forgets_the_waiting_files(signed_in_page: Page, browser_user):
    open_upload(signed_in_page)
    refuse_first_upload(signed_in_page, 3600)
    choose(signed_in_page, ("mine.jpg", "image/jpeg", jpeg()))
    expect(row(signed_in_page, "mine.jpg")).to_contain_text(WAITING)

    signed_in_page.get_by_role("button", name="Выйти").click()
    signed_in_page.get_by_label("Email").fill(browser_user["email"])
    signed_in_page.get_by_label("Пароль").fill(browser_user["password"])
    signed_in_page.get_by_role("button", name="Войти").click()
    signed_in_page.get_by_role("link", name="Загрузка").click()
    signed_in_page.get_by_role("heading", name="Загрузка документов").wait_for()

    expect(row(signed_in_page, "mine.jpg")).to_have_count(0)
