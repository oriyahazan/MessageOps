import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from anyio.from_thread import start_blocking_portal
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis import Redis

from app import redis_notifications
from app.main import app
from app.redis_notifications import CHANNEL, RedisNotifications
from app.websockets import lifespan
from test_websockets import auth_frame, create_conversation, post_message, subscribe


def wait_until(predicate):
    deadline = monotonic() + 8
    while not predicate():
        assert monotonic() < deadline, "Timed out waiting for Redis subscriber state"
        sleep(0.02)


def receive(socket, timeout=4):
    async def read():
        async with asyncio.timeout(timeout):
            return await socket._send_rx.receive()

    frame = socket.portal.call(read)
    assert frame["type"] == "websocket.send", frame
    return json.loads(frame["text"])


@contextmanager
def subscribed(client, token, conversation):
    with client.websocket_connect("/api/ws") as socket:
        auth_frame(socket, token)
        assert receive(socket) == {"type": "auth_ok"}
        subscribe(socket, conversation)
        assert receive(socket) == {
            "type": "caught_up", "conversation_id": conversation, "position": "0",
        }
        yield socket


@contextmanager
def backend():
    replica = FastAPI(lifespan=lifespan)
    replica.include_router(app.router)
    replica.exception_handlers.update(app.exception_handlers)
    with TestClient(replica) as client:
        yield client


def is_available(client):
    async def state():
        return client.app.state.redis_notifications.available

    return client.portal.call(state)


@pytest.fixture
def redis_url():
    url = os.getenv("MESSAGEOPS_TEST_REDIS_URL")
    if url is None:
        pytest.skip("Set MESSAGEOPS_TEST_REDIS_URL to a dedicated local Redis instance")
    with Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1) as client:
        assert client.ping()
    return url


@pytest.fixture
def two_replicas(isolated_database, auth_settings, monkeypatch):
    @contextmanager
    def start(url, poll=60):
        monkeypatch.setenv("REDIS_ENABLED", "true" if url else "false")
        monkeypatch.setenv("REDIS_URL", url or "redis://127.0.0.1:1")
        monkeypatch.setenv("WS_POLL_INTERVAL_SECONDS", str(poll))
        with backend() as first, backend() as second:
            if url:
                wait_until(lambda: is_available(first) and is_available(second))
            credentials = {"username": f"redis_{uuid4().hex[:16]}", "password": uuid4().hex}
            assert first.post("/api/auth/register", json=credentials).status_code == 201
            login = first.post("/api/auth/login", json=credentials)
            assert login.status_code == 200
            token = login.json()["access_token"]
            yield first, second, token, create_conversation(first, token)

    return start


def assert_delivery(socket, result, position):
    assert receive(socket) == {
        "type": "message", "position": str(position), "message": result.json(),
    }


def test_local_and_cross_replica_delivery(two_replicas, redis_url, monkeypatch):
    monkeypatch.setattr(redis_notifications, "IDLE_TIMEOUT", 0.1)
    with two_replicas(redis_url) as (first, second, token, conversation):
        before = first.get("/metrics").text
        with subscribed(first, token, conversation) as local:
            with subscribed(second, token, conversation) as remote:
                for position in (1, 2):
                    result = post_message(first, token, conversation)
                    assert result.status_code == 201
                    assert_delivery(local, result, position)
                    assert_delivery(remote, result, position)
                for socket in (local, remote):
                    with pytest.raises(TimeoutError):
                        receive(socket, timeout=0.15)
                metrics = second.get("/metrics").text
                assert "messageops_redis_available 1.0" in metrics
                assert metric(metrics, "events_received_total") >= metric(before, "events_received_total") + 4
                assert metric(metrics, "reconnections_total") == metric(before, "reconnections_total")


def test_concurrent_retries_and_out_of_order_notifications(two_replicas, redis_url, monkeypatch):
    async def drop_publish(self, conversation_id, message_id):
        pass

    monkeypatch.setattr(RedisNotifications, "publish", drop_publish)
    with two_replicas(redis_url) as (first, second, token, conversation):
        with subscribed(second, token, conversation) as remote:
            # Commit the HTTP writes on the first backend so the second sees
            # only the deliberately reordered Redis hints.
            payloads = [
                {"client_message_id": str(uuid4()), "content": "test message"}
                for _ in range(4)
            ]
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(
                    lambda payload: post_message(first, token, conversation, payload),
                    payloads * 2,
                ))
            for one, retry in zip(results[:4], results[4:]):
                assert sorted([one.status_code, retry.status_code]) == [200, 201]
                assert one.json() == retry.json()

            response = first.get(
                f"/api/conversations/{conversation}/delivery",
                params={"after": "0"}, headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == 200
            expected = response.json()["items"]
            assert [item["position"] for item in expected] == ["1", "2", "3", "4"]
            source = str(uuid4())
            with Redis.from_url(redis_url, socket_timeout=1) as redis:
                for item in [*reversed(expected), expected[-1]]:
                    redis.publish(CHANNEL, json.dumps({
                        "conversation_id": conversation,
                        "message_id": item["message"]["id"],
                        "instance_id": source,
                    }))
            assert [receive(remote) for _ in expected] == expected
            with pytest.raises(TimeoutError):
                receive(remote, timeout=0.15)


@pytest.fixture
def redis_proxy(redis_url):
    # Break both directions of the actual Redis connection without requiring
    # privileged Redis commands or stopping a server shared with another test.
    upstream = urlsplit(redis_url)
    assert upstream.scheme == "redis"
    writers = set()
    online = True

    async def copy(reader, writer):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()

    async def forward(reader, writer):
        if not online:
            writer.close()
            return
        writers.add(writer)
        tasks = ()
        try:
            target_reader, target_writer = await asyncio.open_connection(
                upstream.hostname, upstream.port or 6379,
            )
            writers.add(target_writer)
            tasks = (
                asyncio.create_task(copy(reader, target_writer)),
                asyncio.create_task(copy(target_reader, writer)),
            )
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            writers.discard(writer)
            if tasks:
                target_writer.close()
                writers.discard(target_writer)

    async def toggle(value):
        nonlocal online
        online = value
        if not online:
            for writer in writers:
                writer.close()

    async def start():
        return await asyncio.start_server(forward, "127.0.0.1", 0)

    async def stop(server):
        server.close()
        await server.wait_closed()
        await toggle(False)

    with start_blocking_portal() as portal:
        server = portal.call(start)
        port = server.sockets[0].getsockname()[1]
        auth = upstream.netloc.rpartition("@")[0]
        netloc = f"{auth}@127.0.0.1:{port}" if auth else f"127.0.0.1:{port}"
        try:
            yield upstream._replace(netloc=netloc).geturl(), lambda value: portal.call(toggle, value)
        finally:
            portal.call(stop, server)


@pytest.mark.parametrize("poll", [0.2, 60])
def test_outage_and_missed_message_recovery(two_replicas, redis_proxy, poll):
    redis_url, set_online = redis_proxy
    with two_replicas(redis_url, poll=poll) as (first, second, token, conversation):
        with subscribed(first, token, conversation) as local:
            with subscribed(second, token, conversation) as remote:
                before = first.get("/metrics").text
                set_online(False)
                wait_until(lambda: not is_available(first) and not is_available(second))
                result = post_message(first, token, conversation)
                assert result.status_code == 201
                assert_delivery(local, result, 1)
                assert second.get("/health/live").status_code == 200
                assert second.get("/health/ready").status_code == 200
                metrics = first.get("/metrics").text
                assert "messageops_redis_available 0.0" in metrics
                assert metric(metrics, "publish_failures_total") > metric(before, "publish_failures_total")
                if poll < 1:
                    assert_delivery(remote, result, 1)
                else:
                    with pytest.raises(TimeoutError):
                        receive(remote, timeout=0.15)
                set_online(True)
                wait_until(lambda: is_available(first) and is_available(second))
                if poll == 60:
                    assert_delivery(remote, result, 1)
                recovered = post_message(first, token, conversation)
                assert recovered.status_code == 201
                assert_delivery(remote, recovered, 2)
                assert metric(first.get("/metrics").text, "reconnections_total") >= (
                    metric(before, "reconnections_total") + 2
                )


def metric(output, name):
    prefix = f"messageops_redis_{name} "
    return float(next(line.removeprefix(prefix) for line in output.splitlines() if line.startswith(prefix)))


def test_redis_disabled_preserves_local_delivery(two_replicas):
    with two_replicas(None) as (first, _, token, conversation):
        assert first.app.state.redis_notifications is None
        with subscribed(first, token, conversation) as local:
            result = post_message(first, token, conversation)
            assert result.status_code == 201
            assert_delivery(local, result, 1)
        assert "messageops_redis_enabled 0.0" in first.get("/metrics").text
