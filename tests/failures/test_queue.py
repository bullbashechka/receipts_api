"""Очередь распознавания при отказах (PRD §7.1)."""

import io

import make_scans as scans
import pytest
import redis
from make_files import jpeg

from config import REDIS_URL
from failures.stand import Stand, wait_until

pytestmark = pytest.mark.failures


def two_page_pdf() -> bytes:
    """Страницы разные, чтобы их запросы к luna6 различались."""
    first = scans.page(scans.RECEIPT_LINES, size=(1000, 1500))
    second = scans.page(["Страница вторая", "Спасибо за покупку"], size=(1000, 1500))
    buffer = io.BytesIO()
    first.save(buffer, "PDF", save_all=True, append_images=[second], resolution=100)
    return buffer.getvalue()


@pytest.mark.scenario(
    "Обработчик убит посреди распознавания",
    "Документ дорабатывает другой обработчик, прочитанная страница в luna6 повторно "
    "не отправляется",
    prd="7.1",
)
def test_a_killed_worker_leaves_no_page_to_read_twice(stand: Stand, sql):
    # Второй запрос к luna6 «зависает»: одна страница прочитана, вторая нет.
    stand.luna6.hang_at = 2
    stand.start_api()
    document_id = stand.upload(two_page_pdf(), name="two.pdf")
    first = stand.start_worker()
    read_pages = (
        "SELECT count(*) FROM document_pages "
        "WHERE document_id = %s AND ocr_text IS NOT NULL"
    )
    wait_until(
        lambda: (
            len(stand.luna6.requests) == 2 and sql(read_pages, (document_id,)) == [(1,)]
        ),
        "одна страница прочитана",
    )

    first.kill()
    unread = stand.luna6.requests[1].image
    stand.start_worker()
    stand.requeue_now(processing=True)

    stand.wait_status(document_id)
    assert [request.image for request in stand.luna6.requests[2:]] == [unread]
    assert sql(read_pages, (document_id,)) == [(2,)]


@pytest.mark.scenario(
    "Redis очищен (FLUSHALL) при 10 документах в очереди",
    "Все 10 документов распознаны: задача возврата ставит их в очередь заново",
    prd="7.1",
)
def test_ten_uploaded_documents_survive_a_flushed_redis(stand: Stand, sql):
    stand.start_api()
    for number in range(10):
        stand.upload(jpeg(64 + number, 48), name=f"{number}.jpg")

    redis.Redis.from_url(REDIS_URL).flushall()
    stand.start_worker()
    stand.requeue_now()

    wait_until(
        lambda: (
            sql("SELECT status, count(*) FROM documents GROUP BY status")
            == [("needs_review", 10)]
        ),
        "все 10 документов распознаны",
        timeout=90,
    )
