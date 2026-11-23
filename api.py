import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool

from cache import close_cache
from config import LOG_LEVEL
from deps import llm_client, pool, storage
from logging_setup import setup_logging
from middleware import BodyLimitMiddleware, RequestContextMiddleware
from routers import (
    auth,
    categories,
    documents,
    exports,
    files,
    system,
    uploads,
    vat_rates,
)
from storage import StorageUnavailableError

setup_logging(service="api", level=LOG_LEVEL)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool.open()
    try:
        await run_in_threadpool(storage.ensure_bucket)
    except StorageUnavailableError:
        # Без хранилища API работает: правка, подтверждение и Excel его не используют, а
        # загрузка отвечает 503 (PRD §7.5). Бакет создастся при первой записи.
        logger.warning("хранилище недоступно при запуске")
    yield
    await llm_client.aclose()
    await close_cache()
    pool.close()


app = FastAPI(lifespan=lifespan)

# Порядок важен: добавленный позже оказывается снаружи, поэтому отказ по размеру тела
# тоже получает идентификатор запроса и запись в журнале.
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(RequestContextMiddleware)

app.include_router(system.router)
app.include_router(auth.router)
app.include_router(categories.router)
app.include_router(documents.router)
app.include_router(uploads.router)
app.include_router(exports.router)
app.include_router(files.router)
app.include_router(vat_rates.router)
