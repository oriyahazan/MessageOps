import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from app.auth import router as auth_router
from app.conversations import router as conversations_router
from app.database import is_database_unavailable, record_database_failure
from app.delivery import router as delivery_router
from app.health import router as health_router
from app.messages import router as messages_router
from app.observability import (
    RequestObservability, configure_logging, delivery_failures, log_event, metrics_response,
    route_template,
)
from app.users import router as users_router
from app.websockets import lifespan, router as websocket_router

configure_logging()

app = FastAPI(title="MessageOps", version="0.1.0", lifespan=lifespan)
app.add_middleware(RequestObservability)
app.add_api_route("/metrics", metrics_response, methods=["GET"], include_in_schema=False)
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(conversations_router)
app.include_router(messages_router)
app.include_router(delivery_router)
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
    route = route_template(request.scope)
    record_database_failure(error)
    if route == "/api/conversations/{conversation_id}/messages" and request.method == "POST":
        log_event("message_persistence_failed", logging.WARNING, route=route)
    if route == "/api/conversations/{conversation_id}/delivery":
        delivery_failures.labels("http").inc()
    if is_database_unavailable(error):
        return JSONResponse(status_code=503, content={"detail": "Database unavailable"})

    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/")
def root() -> dict[str, str]:
    return {"name": app.title, "version": app.version}


frontend = Path(__file__).with_name("frontend")
app.mount("/assets/messageops", StaticFiles(directory=frontend), name="frontend")


@app.get("/app", include_in_schema=False)
def workspace(request: Request) -> HTMLResponse:
    limit = request.app.state.websocket_manager.settings.ws_max_subscriptions
    return HTMLResponse(
        (frontend / "index.html").read_text(encoding="utf-8").replace(
            "__WS_MAX_SUBSCRIPTIONS__", str(limit)
        ),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'"
            ),
        },
    )
