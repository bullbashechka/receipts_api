from fastapi import APIRouter

from db import fetch_vat_rates
from deps import pool
from models import VatRateOut

router = APIRouter()


@router.get("/vat-rates")
def list_vat_rates() -> list[VatRateOut]:
    with pool.connection() as conn:
        return fetch_vat_rates(conn=conn)
