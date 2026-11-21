import psycopg
from fastapi import APIRouter, Depends, HTTPException

from db import fetch_categories, save_category
from deps import get_current_user_id, pool
from models import CategoryIn, CategoryOut

router = APIRouter()


@router.post(
    "/categories",
    status_code=201,
    responses={409: {"description": "категория уже существует"}},
    dependencies=[Depends(get_current_user_id)],
)
def create_category(category: CategoryIn) -> CategoryOut:
    with pool.connection() as conn:
        try:
            return save_category(conn=conn, name=category.name)
        except psycopg.errors.UniqueViolation:
            raise HTTPException(
                status_code=409, detail="категория уже существует"
            ) from None


@router.get("/categories")
def list_categories() -> list[CategoryOut]:
    with pool.connection() as conn:
        result = fetch_categories(conn=conn)

    return result
