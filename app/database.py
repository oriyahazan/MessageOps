from collections.abc import Iterator
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from app.config import Settings


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(
        Settings().database_url, pool_pre_ping=True, pool_timeout=3, hide_parameters=True
    )


def get_session() -> Iterator[Session]:
    with Session(get_engine(), expire_on_commit=False) as session:
        yield session


DatabaseSession = Annotated[Session, Depends(get_session)]
