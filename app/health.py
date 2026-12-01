import logging
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.database import get_engine, record_database_failure
from app.observability import log_event

router = APIRouter(prefix="/health", tags=["health"])


_probe_lock = Lock()
_last_probe_ready = None


def database_is_ready() -> bool:
    global _last_probe_ready
    ready = True
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
    except (SQLAlchemyError, ValidationError) as error:
        record_database_failure(error, log=False)
        ready = False
    with _probe_lock:
        if ready != _last_probe_ready:
            if not ready:
                log_event("database_readiness_failed", logging.WARNING)
            elif _last_probe_ready is False:
                log_event("database_readiness_recovered")
            _last_probe_ready = ready
    return ready


@router.get("/live")
def live() -> dict[str, str]:
    return {"status": "alive"}


@router.get("/ready", responses={503: {"description": "Database unavailable"}})
def ready(
    response: Response, database_ready: Annotated[bool, Depends(database_is_ready)]
) -> dict[str, str]:
    if not database_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready"}
    return {"status": "ready"}
