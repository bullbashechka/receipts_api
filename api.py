from contextlib import asynccontextmanager

from fastapi import FastAPI

from cache import close_cache
from config import LOG_LEVEL
from deps import llm_client, pool
from logging_setup import setup_logging
from middleware import RequestContextMiddleware
from routers import auth, categories, documents, receipts, system, vat_rates

setup_logging(service="api", level=LOG_LEVEL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool.open()
    yield
    await llm_client.aclose()
    await close_cache()
    pool.close()


app = FastAPI(lifespan=lifespan)

app.add_middleware(RequestContextMiddleware)

app.include_router(system.router)
app.include_router(auth.router)
app.include_router(categories.router)
app.include_router(receipts.router)
app.include_router(documents.router)
app.include_router(vat_rates.router)
