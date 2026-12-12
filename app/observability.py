import json
import logging
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from pydantic_settings import BaseSettings, SettingsConfigDict
from prometheus_client import (
    CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest,
)
from starlette.datastructures import MutableHeaders
from starlette.responses import Response

registry = CollectorRegistry()
http_requests = Counter(
    "messageops_http_requests", "Completed HTTP requests", ("method", "route", "status"),
    registry=registry,
)
http_duration = Histogram(
    "messageops_http_request_duration_seconds", "HTTP request duration in seconds",
    ("method", "route"), registry=registry,
)
ws_active = Gauge(
    "messageops_ws_active_connections", "Authenticated WebSocket connections", registry=registry,
)
ws_subscriptions = Gauge(
    "messageops_ws_active_subscriptions", "Validated WebSocket subscriptions", registry=registry,
)
ws_connections = Counter(
    "messageops_ws_connections", "Authenticated WebSocket connections opened", registry=registry,
)
ws_disconnections = Counter(
    "messageops_ws_disconnections", "Accepted WebSockets ended", ("reason",), registry=registry,
)
ws_auth_failures = Counter(
    "messageops_ws_auth_failures", "Failed WebSocket authentication attempts", registry=registry,
)
ws_subscription_failures = Counter(
    "messageops_ws_subscription_failures", "Rejected WebSocket subscriptions", registry=registry,
)
messages_committed = Counter(
    "messageops_messages_committed", "New messages committed to PostgreSQL", registry=registry,
)
message_duplicates = Counter(
    "messageops_message_duplicates", "Successful idempotent submissions", registry=registry,
)
message_delivery = Counter(
    "messageops_message_delivery", "Message items offered for delivery", ("transport",),
    registry=registry,
)
message_replay = Counter(
    "messageops_message_replay", "Initial replay frames sent over WebSocket", registry=registry,
)
delivery_failures = Counter(
    "messageops_delivery_failures", "Failed delivery operations", ("transport",),
    registry=registry,
)
database_failures = Counter(
    "messageops_database_failures", "Database failures at operation boundaries", ("category",),
    registry=registry,
)
redis_enabled = Gauge(
    "messageops_redis_enabled", "Whether Redis notification is configured", registry=registry,
)
redis_available = Gauge(
    "messageops_redis_available", "Whether the Redis subscription is active", registry=registry,
)
redis_publish_failures = Counter(
    "messageops_redis_publish_failures", "Failed Redis notification publishes", registry=registry,
)
redis_events_received = Counter(
    "messageops_redis_events_received", "Valid Redis notifications received", registry=registry,
)
redis_reconnections = Counter(
    "messageops_redis_reconnections", "Redis subscriptions restored after a disconnect",
    registry=registry,
)
for reason in (
    "peer", "policy", "expired", "slow_client", "subscription_limit", "capacity",
    "database", "shutdown", "internal",
):
    ws_disconnections.labels(reason)
for transport in ("http", "websocket"):
    message_delivery.labels(transport)
    delivery_failures.labels(transport)
for category in ("unavailable", "timeout", "operation", "configuration"):
    database_failures.labels(category)

logger = logging.getLogger("app.observability")
request_id = ContextVar("request_id", default=None)


class LoggingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    log_level: str = "INFO"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "severity": record.levelname,
            "service": "messageops",
            "event": getattr(
                record, "event",
                "database_driver_error" if record.name.startswith("sqlalchemy.") else "server_error",
            ),
        }
        for key in ("request_id", "method", "route", "status", "duration_ms", "reason", "close_code"):
            if hasattr(record, key):
                event[key] = getattr(record, key)
        return json.dumps(event)


def configure_logging() -> None:
    level = LoggingSettings().log_level.upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        level = "INFO"
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)
    handler.setFormatter(JsonFormatter())
    app_logger = logging.getLogger("app")
    app_logger.handlers[:] = [handler]
    app_logger.setLevel(level)
    app_logger.propagate = False
    server = logging.getLogger("uvicorn")
    server.handlers[:] = [handler]
    server.propagate = False
    server.setLevel(level)
    for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        child = logging.getLogger(name)
        child.handlers.clear()
        child.propagate = True
        child.setLevel(logging.NOTSET)
    database_logger = logging.getLogger("sqlalchemy")
    database_logger.handlers[:] = [handler]
    database_logger.propagate = False
    database_logger.setLevel(logging.WARNING)
    # The ASGI middleware supplies safe request logs. Protocol logs may contain raw URLs.
    handler.addFilter(lambda record: record.name.startswith("app.") or (
        (record.name == "uvicorn.error" or record.name.startswith("sqlalchemy."))
        and record.levelno >= logging.WARNING
    ))


def log_event(event: str, level: int = logging.INFO, **context) -> None:
    if correlation := request_id.get():
        context["request_id"] = correlation
    logger.log(level, event, extra={"event": event, **context})


def route_template(scope) -> str:
    return getattr(scope.get("route"), "path", "<unmatched>")


def metrics_response() -> Response:
    return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})


class RequestObservability:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        correlation = uuid4().hex
        token = request_id.set(correlation)
        start = perf_counter()
        method = scope["method"]
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}:
            method = "OTHER"
        status = None

        async def send_response(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = correlation
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        except Exception:
            log_event("unexpected_http_error", logging.ERROR, method=method, route=route_template(scope))
            if status is not None:
                raise
            if route_template(scope) == "/api/conversations/{conversation_id}/delivery":
                delivery_failures.labels("http").inc()
            await Response("Internal Server Error", status_code=500)(scope, receive, send_response)
        finally:
            try:
                route = route_template(scope)
                if scope["path"].startswith("/assets/messageops/") and route == "<unmatched>":
                    route = "/assets/messageops/{path}"
                if status is not None and route not in {"/metrics", "/health/live", "/health/ready"}:
                    duration = perf_counter() - start
                    http_requests.labels(method, route, str(status)).inc()
                    http_duration.labels(method, route).observe(duration)
                    if status == 401:
                        log_event("authentication_failed", logging.WARNING, method=method, route=route)
                    if route != "/api/conversations/{conversation_id}/delivery" or status >= 400:
                        log_event(
                            "http_request", method=method, route=route,
                            status=status, duration_ms=round(duration * 1000, 3),
                        )
            finally:
                request_id.reset(token)
