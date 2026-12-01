import asyncio
from threading import Event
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
from app.observability import (
    message_delivery, message_duplicates, message_replay, messages_committed,
    ws_active, ws_subscriptions,
)
from app.security import JWT_ALGORITHM, create_access_token
from app import websockets
from app.websockets import Connection, ConnectionManager, TRY_AGAIN_LATER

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
    user_id, token = identity
    conversation = create_conversation(integration_client, token)
    token = signed_token(auth_settings, user_id, 2)
    with integration_client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        subscribe(socket, conversation)
        assert_caught_up(socket, conversation, "0")
        assert_close(socket, 1008)
    assert registry(integration_client) == {}
    assert not app.state.websocket_manager.watchers


def test_database_unavailable(integration_client, isolated_database, identity, application_logs):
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
    assert "database_operation_failed" in application_logs.stream.getvalue()
    assert token not in application_logs.stream.getvalue()
    assert "private connection details" not in application_logs.stream.getvalue()


def test_lookup_deadline(monkeypatch, auth_settings):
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
    conversation = create_conversation(client, token)
    with client.websocket_connect("/api/ws") as authenticated:
        auth_frame(authenticated, token)
        assert authenticated.receive_json() == {"type": "auth_ok"}
        subscribe(authenticated, conversation)
        assert_caught_up(authenticated, conversation, "0")
        with client.websocket_connect("/api/ws") as pending:
            # Invoke the same shutdown hook used by lifespan while sockets are open.
            client.portal.call(app.state.websocket_manager.shutdown)
            assert_close(authenticated, 1001)
            assert_close(pending, 1001)
            assert registry(client) == {}
            assert not app.state.websocket_manager.handlers
            assert not app.state.websocket_manager.watchers
            assert ws_active._value.get() == 0
            assert ws_subscriptions._value.get() == 0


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
        manager = ConnectionManager(settings)
        slow_task = asyncio.create_task(slow.run(manager, uuid4()))
        fast_task = asyncio.create_task(fast.run(manager, uuid4()))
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


def create_conversation(client, token):
    credentials = {"username": f"peer_{uuid4().hex[:16]}", "password": uuid4().hex}
    peer = client.post("/api/auth/register", json=credentials)
    assert peer.status_code == 201
    result = client.post(
        "/api/conversations", headers={"Authorization": f"Bearer {token}"},
        json={"user_id": peer.json()["id"]},
    )
    assert result.status_code == 201
    return result.json()["id"]


def post_message(client, token, conversation, payload=None):
    if payload is None:
        payload = {"client_message_id": str(uuid4()), "content": "test message"}
    return client.post(
        f"/api/conversations/{conversation}/messages",
        headers={"Authorization": f"Bearer {token}"}, json=payload,
    )


def subscribe(socket, conversation, after="0"):
    socket.send_json({"type": "subscribe", "conversation_id": conversation, "after": after})


def assert_caught_up(socket, conversation, position):
    assert socket.receive_json() == {
        "type": "caught_up", "conversation_id": conversation, "position": position,
    }


def assert_message(socket, result, position):
    assert socket.receive_json() == {
        "type": "message", "position": position, "message": result.json(),
    }


@pytest.mark.parametrize("after", [0, None, "-1", "00", "1.0", "١", "9223372036854775808", "1"])
def test_invalid_or_future_checkpoint(integration_client, identity, after):
    _, token = identity
    conversation = create_conversation(integration_client, token)
    with integration_client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        subscribe(socket, conversation, after)
        assert_close(socket, 1008)


def test_unauthorized_subscription(integration_client, identity):
    _, token = identity
    credentials = {"username": f"other_{uuid4().hex[:16]}", "password": uuid4().hex}
    assert integration_client.post("/api/auth/register", json=credentials).status_code == 201
    other = integration_client.post("/api/auth/login", json=credentials).json()["access_token"]
    conversation = create_conversation(integration_client, other)
    with integration_client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        subscribe(socket, conversation)
        assert_close(socket, 1008)


def test_live_replay_reconnect_and_idempotency(integration_client, identity, monkeypatch):
    monkeypatch.setattr(app.state.websocket_manager.settings, "ws_replay_batch_size", 1)
    client = integration_client
    _, token = identity
    conversation = create_conversation(client, token)
    committed = messages_committed._value.get()
    duplicates = message_duplicates._value.get()
    delivered = message_delivery.labels("websocket")._value.get()
    replayed = message_replay._value.get()
    payload = {"client_message_id": str(uuid4()), "content": "first"}
    with client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        subscribe(socket, conversation)
        assert_caught_up(socket, conversation, "0")
        subscribe(socket, conversation)
        first = post_message(client, token, conversation, payload)
        assert first.status_code == 201
        assert_message(socket, first, "1")
        retry = post_message(client, token, conversation, payload)
        assert retry.status_code == 200
        assert retry.json() == first.json()
        second = post_message(client, token, conversation)
        assert_message(socket, second, "2")
    third = post_message(client, token, conversation)
    with client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        subscribe(socket, conversation, "1")
        assert_message(socket, second, "2")
        assert_message(socket, third, "3")
        assert_caught_up(socket, conversation, "3")
    assert not app.state.websocket_manager.watchers
    assert messages_committed._value.get() == committed + 3
    assert message_duplicates._value.get() == duplicates + 1
    assert message_delivery.labels("websocket")._value.get() == delivered + 4
    assert message_replay._value.get() == replayed + 2


def test_concurrent_commit_during_replay_and_missed_wake(integration_client, identity, monkeypatch):
    client = integration_client
    _, token = identity
    conversation = create_conversation(client, token)
    first = post_message(client, token, conversation)
    manager = app.state.websocket_manager
    monkeypatch.setattr(manager, "notify_committed", lambda _: None)
    monkeypatch.setattr(manager.settings, "ws_poll_interval_seconds", 0.05)
    captured, release = Event(), Event()
    original = websockets.read_batch

    def pause_first_read(*args):
        batch = original(*args)
        if not captured.is_set():
            captured.set()
            assert release.wait(5)
        return batch

    monkeypatch.setattr(websockets, "read_batch", pause_first_read)
    with client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        subscribe(socket, conversation)
        try:
            assert captured.wait(5)
            second = post_message(client, token, conversation)
            assert second.status_code == 201
        finally:
            release.set()
        assert_message(socket, first, "1")
        assert_caught_up(socket, conversation, "1")
        assert_message(socket, second, "2")
        third = post_message(client, token, conversation)
        assert_message(socket, third, "3")


def test_rollback_and_multiple_subscriptions(integration_client, identity, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import Session

    client = integration_client
    _, token = identity
    first = create_conversation(client, token)
    second = create_conversation(client, token)
    manager = app.state.websocket_manager
    notifications = []
    original = manager.notify_committed

    def notify(conversation):
        notifications.append(str(conversation))
        original(conversation)

    monkeypatch.setattr(manager, "notify_committed", notify)

    def fail_commit(session):
        session.flush()
        raise SQLAlchemyError("forced rollback")

    with client.websocket_connect("/api/ws") as one, client.websocket_connect("/api/ws") as two:
        for socket in (one, two):
            auth_frame(socket, token)
            assert socket.receive_json() == {"type": "auth_ok"}
            subscribe(socket, first)
            assert_caught_up(socket, first, "0")
        subscribe(one, second)
        assert_caught_up(one, second, "0")
        assert ws_active._value.get() == 2
        assert ws_subscriptions._value.get() == 3
        baseline = messages_committed._value.get()
        event.listen(Session, "before_commit", fail_commit)
        try:
            assert post_message(client, token, first).status_code == 500
        finally:
            event.remove(Session, "before_commit", fail_commit)
        assert not notifications
        assert messages_committed._value.get() == baseline
        committed = post_message(client, token, first)
        assert_message(one, committed, "1")
        assert_message(two, committed, "1")
        assert_message(one, post_message(client, token, second), "1")
        assert notifications == [first, second]
    assert not manager.watchers
    assert ws_active._value.get() == 0
    assert ws_subscriptions._value.get() == 0


def test_delivery_database_unavailable(integration_client, identity, isolated_database, monkeypatch):
    client = integration_client
    _, token = identity
    conversation = create_conversation(client, token)
    manager = app.state.websocket_manager
    monkeypatch.setattr(manager.settings, "ws_poll_interval_seconds", 0.05)

    def refuse_connection(dialect, record, args, kwargs):
        raise psycopg.OperationalError("connection unavailable")

    with client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert socket.receive_json() == {"type": "auth_ok"}
        subscribe(socket, conversation)
        assert_caught_up(socket, conversation, "0")
        event.listen(isolated_database, "do_connect", refuse_connection)
        try:
            isolated_database.dispose()
            assert_close(socket, 1013)
        finally:
            event.remove(isolated_database, "do_connect", refuse_connection)
    assert not manager.watchers
    assert ws_active._value.get() == 0
    assert ws_subscriptions._value.get() == 0
