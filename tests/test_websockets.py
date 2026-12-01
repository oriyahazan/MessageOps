import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt
import psycopg
import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.config import WebSocketSettings
from app.main import app
from app.security import JWT_ALGORITHM, create_access_token
from app.websockets import Connection, TRY_AGAIN_LATER

ORIGIN = {"Origin": "http://127.0.0.1:8000"}


def auth_frame(socket, token):
    socket.send_json({"type": "auth", "token": token})


def assert_close(socket, code):
    with pytest.raises(WebSocketDisconnect) as error:
        socket.receive_json()
    assert error.value.code == code


def registry(client):
    async def snapshot():
        manager = app.state.websocket_manager
        return {user_id: len(sockets) for user_id, sockets in manager.connections.items()}

    return client.portal.call(snapshot)


def signed_token(settings, user_id, expires_in):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": str(user_id), "iat": now, "exp": now + timedelta(seconds=expires_in)},
        settings.jwt_secret_key.get_secret_value(),
        algorithm=JWT_ALGORITHM,
    )


@pytest.fixture
def identity(integration_client):
    credentials = {"username": f"ws_{uuid4().hex[:16]}", "password": uuid4().hex}
    registration = integration_client.post("/api/auth/register", json=credentials)
    assert registration.status_code == 201
    login = integration_client.post("/api/auth/login", json=credentials)
    assert login.status_code == 200
    return UUID(registration.json()["id"]), login.json()["access_token"]


def test_authentication_multiple_connections_and_cleanup(integration_client, identity):
    user_id, token = identity
    client = integration_client
    with client.websocket_connect("/api/ws", headers=ORIGIN) as first:
        assert registry(client) == {}
        auth_frame(first, token)
        assert first.receive_json() == {"type": "auth_ok"}
        with client.websocket_connect("/api/ws", headers=ORIGIN) as second:
            auth_frame(second, token)
            assert second.receive_json() == {"type": "auth_ok"}
            assert registry(client) == {user_id: 2}
        assert registry(client) == {user_id: 1}
        first.send_json({"type": "unsupported"})
        assert_close(first, 1008)
    assert registry(client) == {}


@pytest.mark.parametrize("kind", ["missing", "malformed", "expired", "unknown"])
def test_token_rejection(integration_client, auth_settings, kind):
    with integration_client.websocket_connect("/api/ws", headers=ORIGIN) as socket:
        if kind == "missing":
            socket.send_json({"type": "auth"})
        elif kind == "malformed":
            auth_frame(socket, "malformed")
        elif kind == "expired":
            auth_frame(socket, signed_token(auth_settings, uuid4(), -1))
        else:
            auth_frame(socket, create_access_token(uuid4(), auth_settings))
        assert_close(socket, 1008)
    assert registry(integration_client) == {}


@pytest.mark.parametrize("frame", ["[", "é" * 3000, b"binary"])
def test_invalid_authentication_frame(frame):
    with TestClient(app) as client, client.websocket_connect("/api/ws") as socket:
        if isinstance(frame, bytes):
            socket.send_bytes(frame)
        else:
            socket.send_text(frame)
        assert_close(socket, 1008)


def test_origin_and_query_rejection(monkeypatch):
    monkeypatch.setenv("WS_ALLOWED_ORIGINS", '["https://client.example"]')
    monkeypatch.setenv("WS_AUTH_TIMEOUT_SECONDS", "0.05")
    with TestClient(app) as client:
        with client.websocket_connect("/api/ws", headers=ORIGIN) as socket:
            assert_close(socket, 1008)
        with client.websocket_connect("/api/ws?unsupported=value") as socket:
            assert_close(socket, 1008)
        with client.websocket_connect(
            "/api/ws", headers={"Origin": "https://client.example"}
        ) as socket:
            # A configured origin reaches authentication and holds the handler slot.
            async def active():
                return len(app.state.websocket_manager.handlers)

            assert client.portal.call(active) == 1
            assert_close(socket, 1008)


def test_authentication_deadline_and_capacity(monkeypatch):
    monkeypatch.setenv("WS_AUTH_TIMEOUT_SECONDS", "0.2")
    monkeypatch.setenv("WS_MAX_CONNECTIONS", "1")
    with TestClient(app) as client, client.websocket_connect("/api/ws") as idle:
        with client.websocket_connect("/api/ws") as overflow:
            assert_close(overflow, 1013)
        assert_close(idle, 1008)


def test_token_expiration_during_connection(integration_client, identity, auth_settings):
    user_id, _ = identity
    token = signed_token(auth_settings, user_id, 2)
    with integration_client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        assert_close(socket, 1008)
    assert registry(integration_client) == {}


def test_database_unavailable(integration_client, isolated_database, identity, caplog):
    _, token = identity

    def refuse_connection(dialect, record, args, kwargs):
        raise psycopg.OperationalError("private connection details")

    isolated_database.dispose()
    event.listen(isolated_database, "do_connect", refuse_connection)
    try:
        with integration_client.websocket_connect("/api/ws") as socket:
            auth_frame(socket, token)
            assert_close(socket, 1013)
    finally:
        event.remove(isolated_database, "do_connect", refuse_connection)
    assert registry(integration_client) == {}
    assert "WebSocket authentication database operation failed" in caplog.text
    assert token not in caplog.text
    assert "private connection details" not in caplog.text


def test_lookup_deadline(monkeypatch, auth_settings):
    from threading import Event

    from app import websockets

    release = Event()
    monkeypatch.setenv("WS_AUTH_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setattr(websockets, "check_user_exists", lambda _: release.wait(2))
    try:
        with TestClient(app) as client, client.websocket_connect("/api/ws") as socket:
            auth_frame(socket, create_access_token(uuid4(), auth_settings))
            assert_close(socket, 1013)
    finally:
        release.set()


def test_shutdown_closes_authenticated_and_pending_connections(integration_client, identity):
    _, token = identity
    client = integration_client
    with client.websocket_connect("/api/ws") as authenticated:
        auth_frame(authenticated, token)
        assert authenticated.receive_json() == {"type": "auth_ok"}
        with client.websocket_connect("/api/ws") as pending:
            # Invoke the same shutdown hook used by lifespan while sockets are open.
            client.portal.call(app.state.websocket_manager.shutdown)
            assert_close(authenticated, 1001)
            assert_close(pending, 1001)
            assert registry(client) == {}
            assert not app.state.websocket_manager.handlers


@pytest.mark.parametrize("overflow", [True, False])
def test_slow_writer_isolated_and_queue_bounded(overflow):
    class Socket:
        def __init__(self, slow):
            self.slow = slow
            self.started = asyncio.Event()
            self.received = []

        async def send_json(self, message):
            self.started.set()
            if self.slow:
                await asyncio.Future()
            self.received.append(message)

        async def receive(self):
            await asyncio.Future()

    async def exercise():
        settings = WebSocketSettings(ws_outbound_queue_size=1, ws_send_timeout_seconds=0.1)
        expires_at = int(datetime.now(timezone.utc).timestamp()) + 10
        slow_socket, fast_socket = Socket(True), Socket(False)
        slow = Connection(slow_socket, expires_at, settings)
        fast = Connection(fast_socket, expires_at, settings)
        slow_task = asyncio.create_task(slow.run())
        fast_task = asyncio.create_task(fast.run())
        try:
            slow.enqueue({"type": "first"})
            await asyncio.wait_for(slow_socket.started.wait(), 1)
            if overflow:
                slow.enqueue({"type": "queued"})
                slow.enqueue({"type": "overflow"})
                assert slow.outbound.qsize() == 1
            fast.enqueue({"type": "independent"})
            await asyncio.wait_for(fast_socket.started.wait(), 1)
            assert fast_socket.received == [{"type": "independent"}]
            assert await asyncio.wait_for(slow_task, 1) == TRY_AGAIN_LATER
            assert not fast_task.done()
        finally:
            fast_task.cancel()
            slow_task.cancel()
            await asyncio.gather(fast_task, slow_task, return_exceptions=True)

    asyncio.run(exercise())
