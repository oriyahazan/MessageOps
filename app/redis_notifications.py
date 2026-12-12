import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from random import uniform
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.config import RedisSettings
from app.observability import (
    log_event, redis_available, redis_enabled, redis_events_received,
    redis_publish_failures, redis_reconnections,
)

CHANNEL = "messageops:message-committed:v1"
COMMAND_TIMEOUT = 1
IDLE_TIMEOUT = 5
MAX_BACKOFF = 5


class RedisNotifications:
    def __init__(
        self, client: Redis, wake: Callable[[UUID], None], reconcile: Callable[[], None]
    ):
        self.client = client
        self.wake = wake
        self.reconcile = reconcile
        self.instance_id = uuid4()
        self.available = False
        self.connected_before = False

    async def publish(self, conversation_id: UUID, message_id: UUID) -> None:
        payload = json.dumps({
            "conversation_id": str(conversation_id),
            "message_id": str(message_id),
            "instance_id": str(self.instance_id),
        })
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT):
                await self.client.publish(CHANNEL, payload)
        except (RedisError, OSError, TimeoutError):
            redis_publish_failures.inc()
            log_event("redis_publish_failed", logging.WARNING)

    def receive(self, frame: dict) -> None:
        if frame["type"] == "subscribe":
            if self.connected_before:
                redis_reconnections.inc()
                log_event("redis_subscriber_reconnected")
            else:
                log_event("redis_subscriber_connected")
            self.connected_before = self.available = True
            redis_available.set(1)
            self.reconcile()
        elif frame["type"] == "message":
            raw = frame["data"]
            if len(raw) > 256:
                return
            try:
                event = json.loads(raw)
                conversation_id = UUID(event["conversation_id"])
                UUID(event["message_id"])
                source = UUID(event["instance_id"])
            except (KeyError, ValueError, TypeError, AttributeError):
                return
            redis_events_received.inc()
            if source != self.instance_id:
                self.wake(conversation_id)

    async def subscribe(self) -> None:
        backoff = 0.25
        while True:
            try:
                async with self.client.pubsub() as subscription:
                    async with asyncio.timeout(COMMAND_TIMEOUT):
                        await subscription.subscribe(CHANNEL)
                        frame = await subscription.get_message(timeout=None)
                        if frame is None or frame["type"] != "subscribe":
                            raise TimeoutError
                    self.receive(frame)
                    while True:
                        async with asyncio.timeout(IDLE_TIMEOUT + COMMAND_TIMEOUT):
                            frame = await subscription.get_message(timeout=IDLE_TIMEOUT)
                        if frame is not None:
                            self.receive(frame)
                            # Buffered reads can finish synchronously under sustained traffic.
                            await asyncio.sleep(0)
                            continue
                        # A read timeout alone can't distinguish a quiet channel from
                        # a half-open connection. Require a reply on this socket.
                        async with asyncio.timeout(COMMAND_TIMEOUT):
                            await subscription.ping()
                            while True:
                                frame = await subscription.get_message(timeout=None)
                                if frame is not None:
                                    if frame["type"] == "pong":
                                        break
                                    self.receive(frame)
                                await asyncio.sleep(0)
            except (RedisError, OSError, TimeoutError):
                if self.available:
                    backoff = 0.25
                    self.available = False
                    redis_available.set(0)
                if backoff == 0.25:
                    log_event("redis_subscriber_unavailable", logging.WARNING)
                await asyncio.sleep(uniform(backoff / 2, backoff))
                backoff = min(backoff * 2, MAX_BACKOFF)


@asynccontextmanager
async def redis_notifications(
    settings: RedisSettings, wake: Callable[[UUID], None], reconcile: Callable[[], None]
) -> AsyncIterator[RedisNotifications | None]:
    redis_enabled.set(int(settings.redis_enabled))
    if not settings.redis_enabled:
        yield None
        return

    redis_available.set(0)
    try:
        client = Redis.from_url(
            settings.redis_url.get_secret_value(),
            socket_connect_timeout=COMMAND_TIMEOUT,
            socket_timeout=COMMAND_TIMEOUT,
            max_connections=17,
            retry=Retry(NoBackoff(), 0),
        )
    except (ValueError, TypeError):
        log_event("redis_configuration_invalid", logging.WARNING)
        yield None
        return

    async with client:
        notifications = RedisNotifications(client, wake, reconcile)
        subscriber = asyncio.create_task(notifications.subscribe())
        try:
            yield notifications
        finally:
            subscriber.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await subscriber
            finally:
                redis_available.set(0)
                log_event("redis_subscriber_stopped")
