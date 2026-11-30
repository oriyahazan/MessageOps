from functools import lru_cache

from sqlalchemy import Engine, create_engine

from app.config import Settings


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(Settings().database_url, pool_pre_ping=True, pool_timeout=3)
