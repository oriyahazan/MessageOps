import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.auth import router as auth_router
from app.conversations import router as conversations_router
from app.database import is_database_unavailable
from app.health import router as health_router
from app.messages import router as messages_router
from app.users import router as users_router
from app.websockets import lifespan, router as websocket_router

logger = logging.getLogger(__name__)

app = FastAPI(title="MessageOps", version="0.1.0", lifespan=lifespan)
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(conversations_router)
app.include_router(messages_router)
app.include_router(websocket_router)


@app.exception_handler(RequestValidationError)
async def request_validation_failed(
    request: Request, error: RequestValidationError
) -> JSONResponse:
    # Validation errors can contain submitted passwords or malformed request bodies.
    details = [
        {key: item[key] for key in ("loc", "msg", "type")}
        for item in error.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": details})


@app.exception_handler(SQLAlchemyError)
async def database_error(request: Request, error: SQLAlchemyError) -> JSONResponse:
    route = getattr(request.scope.get("route"), "path", "<unknown>")
    if is_database_unavailable(error):
        logger.warning("Database unavailable for %s %s", request.method, route)
        return JSONResponse(status_code=503, content={"detail": "Database unavailable"})

    logger.error("Database operation failed for %s %s", request.method, route)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/")
def root() -> dict[str, str]:
    return {"name": app.title, "version": app.version}
