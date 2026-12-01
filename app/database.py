import logging
from collections.abc import Iterator
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from psycopg import OperationalError as PsycopgOperationalError
from psycopg.errors import QueryCanceled
from pydantic import ValidationError
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError, TimeoutError
from sqlalchemy.orm import Session

from app.config import Settings
from app.observability import database_failures, log_event


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(
        Settings().database_url, pool_pre_ping=True, pool_timeout=3, hide_parameters=True
    )


def is_database_unavailable(error: SQLAlchemyError) -> bool:
    if isinstance(error, TimeoutError):
        # QueuePool timed out waiting for a connection.
        return True
    if not isinstance(error, DBAPIError):
        return False
    if error.connection_invalidated:
        return True

    sqlstate = getattr(error.orig, "sqlstate", None)
    if sqlstate is not None:
        return sqlstate.startswith("08") or sqlstate in {
            "53300",  # too_many_connections
            "57P01",  # admin_shutdown
            "57P02",  # crash_shutdown
            "57P03",  # cannot_connect_now
        }

    # libpq can fail before a server supplies a SQLSTATE (e.g. connection refused).
    return error.statement is None and isinstance(error.orig, PsycopgOperationalError)


def record_database_failure(
    error: SQLAlchemyError | ValidationError | None, *, log: bool = True,
) -> None:
    if isinstance(error, ValidationError):
        category = "configuration"
    elif error is None or isinstance(error, TimeoutError) or (
        isinstance(error, DBAPIError) and isinstance(error.orig, QueryCanceled)
    ):
        category = "timeout"
    else:
        category = "unavailable" if is_database_unavailable(error) else "operation"
    database_failures.labels(category).inc()
    if log:
        log_event("database_operation_failed", logging.WARNING, reason=category)


def get_session() -> Iterator[Session]:
    # Closing the session rolls back any open transaction and releases its connection.
    with Session(get_engine(), expire_on_commit=False) as session:
        yield session


DatabaseSession = Annotated[Session, Depends(get_session)]
