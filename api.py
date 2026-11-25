import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from config import LOG_LEVEL
from deps import pool, storage
from limits import RateLimited
from logging_setup import setup_logging
from middleware import (
    BodyLimitMiddleware,
    RequestContextMiddleware,
    SecurityHeadersMiddleware,
)
from routers import (
    auth,
    categories,
    documents,
    exports,
    files,
    meta,
    system,
    uploads,
    vat_rates,
)
from routers.telegram import router as telegram_router
from storage import StorageUnavailableError
from ui import mount_ui
from ui import router as ui_router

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
    pool.close()


app = FastAPI(lifespan=lifespan)


@app.exception_handler(RateLimited)
def rate_limited(request: Request, error: RateLimited) -> JSONResponse:
    return JSONResponse(
        {"detail": error.detail},
        status_code=429,
        headers={"Retry-After": str(error.retry_after)},
    )


# Порядок важен: добавленный позже оказывается снаружи, поэтому отказ по размеру тела
# тоже получает идентификатор запроса и запись в журнале.
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(RequestContextMiddleware)
# Самый внешний: заголовки получают и ответы об ошибках, и отказ по размеру тела.
app.add_middleware(SecurityHeadersMiddleware)

app.include_router(ui_router)
app.include_router(system.router)
app.include_router(meta.router)
app.include_router(auth.router)
app.include_router(categories.router)
app.include_router(documents.router)
app.include_router(uploads.router)
app.include_router(exports.router)
app.include_router(files.router)
app.include_router(vat_rates.router)
app.include_router(telegram_router)

# Раздача каталога static/ подключается последней: маршруты API имеют приоритет.
mount_ui(app)
