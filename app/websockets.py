import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import time
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from psycopg.errors import QueryCanceled
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import WebSocketSettings
from app.database import get_engine, is_database_unavailable
from app.delivery import read_batch
from app.security import decode_access_token, require_user

router = APIRouter()
logger = logging.getLogger(__name__)

POLICY_VIOLATION = 1008
TRY_AGAIN_LATER = 1013
GOING_AWAY = 1001
INTERNAL_ERROR = 1011


class PolicyViolation(Exception):
    pass


class DatabaseLookupTimeout(Exception):
    pass


class Connection:
    def __init__(self, websocket: WebSocket, expires_at: int, settings: WebSocketSettings):
        self.websocket = websocket
        self.expires_at = expires_at
        self.settings = settings
        self.subscriptions: dict[UUID, tuple[str, asyncio.Task[None]]] = {}
        self.send_timeout = settings.ws_send_timeout_seconds
        self.outbound: asyncio.Queue[dict] = asyncio.Queue(
            maxsize=settings.ws_outbound_queue_size
        )
        self.overloaded = asyncio.Event()

    def enqueue(self, message: dict) -> None:
        if self.overloaded.is_set():
            return
        try:
            self.outbound.put_nowait(message)
        except asyncio.QueueFull:
            self.overloaded.set()

    async def write(self) -> int:
        try:
            while True:
                message = await self.outbound.get()
                remaining = self.expires_at - time()
                if remaining <= 0:
                    return POLICY_VIOLATION
                async with asyncio.timeout(min(remaining, self.send_timeout)):
                    await self.websocket.send_json(message)
        except TimeoutError:
            return POLICY_VIOLATION if time() >= self.expires_at else TRY_AGAIN_LATER

    async def deliver(self, frame: dict) -> None:
        # Backpressure lets a healthy writer drain a replay batch through a small queue.
        try:
            async with asyncio.timeout(self.send_timeout):
                await self.outbound.put(frame)
        except TimeoutError:
            self.overloaded.set()

    async def read(
        self, manager: "ConnectionManager", user_id: UUID, failed: asyncio.Future
    ) -> None:
        while True:
            try:
                frame = await receive_frame(self.websocket, self.settings.ws_max_frame_bytes)
            except WebSocketDisconnect:
                return
            if frame.get("type") != "subscribe":
                raise PolicyViolation
            try:
                conversation_id = UUID(frame["conversation_id"])
            except (KeyError, ValueError, TypeError, AttributeError):
                raise PolicyViolation from None
            checkpoint = frame.get("after")
            if (
                not isinstance(checkpoint, str)
                or not re.fullmatch(r"0|[1-9][0-9]{0,18}", checkpoint)
                or int(checkpoint) > 2**63 - 1
            ):
                raise PolicyViolation
            existing = self.subscriptions.get(conversation_id)
            if existing is not None:
                if checkpoint != existing[0]:
                    raise PolicyViolation
                continue
            if len(self.subscriptions) >= self.settings.ws_max_subscriptions:
                self.overloaded.set()
                return
            wake = asyncio.Event()
            task = asyncio.create_task(
                self.drain(manager, user_id, conversation_id, int(checkpoint), wake, failed)
            )
            self.subscriptions[conversation_id] = (checkpoint, task)

    async def drain(
        self, manager: "ConnectionManager", user_id: UUID, conversation_id: UUID,
        after: int, wake: asyncio.Event, failed: asyncio.Future,
    ) -> None:
        manager.watchers.setdefault(conversation_id, set()).add(wake)
        replay_head = None
        caught_up = False
        try:
            while True:
                # A commit during a read or enqueue leaves the event set for the next read.
                wake.clear()
                head, rows = await run_in_threadpool(
                    read_batch, user_id, conversation_id, after,
                    None if caught_up else replay_head, self.settings.ws_replay_batch_size,
                )
                if head is None or after > head:
                    raise PolicyViolation
                if replay_head is None:
                    replay_head = head
                for position, message in rows:
                    if position != after + 1:
                        raise RuntimeError("Missing rows before committed conversation head")
                    await self.deliver({
                        "type": "message", "position": str(position), "message": message,
                    })
                    if self.overloaded.is_set():
                        return
                    after = position
                if not caught_up:
                    if after < replay_head:
                        if not rows:
                            raise RuntimeError("Missing rows before committed conversation head")
                        continue
                    await self.deliver({
                        "type": "caught_up", "conversation_id": str(conversation_id),
                        "position": str(replay_head),
                    })
                    caught_up = True
                    continue  # Read again even if the replay consumed the wake signal.
                if after < head:
                    if not rows:
                        raise RuntimeError("Missing rows before committed conversation head")
                    continue
                try:
                    async with asyncio.timeout(self.settings.ws_poll_interval_seconds):
                        await wake.wait()
                except TimeoutError:
                    pass
        except Exception as error:
            if not failed.done():
                failed.set_result(error)
        finally:
            watchers = manager.watchers[conversation_id]
            watchers.remove(wake)
            if not watchers:
                del manager.watchers[conversation_id]
            del self.subscriptions[conversation_id]

    async def run(
        self, manager: "ConnectionManager", user_id: UUID
    ) -> int | None:
        failed = asyncio.get_running_loop().create_future()
        reader = asyncio.create_task(self.read(manager, user_id, failed))
        writer = asyncio.create_task(self.write())
        overload = asyncio.create_task(self.overloaded.wait())
        tasks = (reader, writer, overload, failed)
        try:
            done, _ = await asyncio.wait(
                tasks,
                timeout=max(0, self.expires_at - time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done or time() >= self.expires_at:
                return POLICY_VIOLATION
            if failed in done:
                raise failed.result()
            if overload in done:
                return TRY_AGAIN_LATER
            if reader in done:
                reader.result()
                return None
            return writer.result()
        finally:
            subscriptions = tuple(task for _, task in self.subscriptions.values())
            for task in (*tasks, *subscriptions):
                task.cancel()
            await asyncio.gather(*tasks, *subscriptions, return_exceptions=True)


class ConnectionManager:
    # All methods run on the lifespan's event loop.
    def __init__(self, settings: WebSocketSettings):
        self.settings = settings
        self.loop = asyncio.get_running_loop()
        self.watchers: dict[UUID, set[asyncio.Event]] = {}
        self.connections: dict[UUID, set[Connection]] = {}
        self.handlers: dict[asyncio.Task[int | None], asyncio.Event] = {}
        self.stopping = False

    def notify_committed(self, conversation_id: UUID) -> None:
        # REST runs in a worker thread. Queue a hint on the owning loop.
        try:
            self.loop.call_soon_threadsafe(self.wake_conversation, conversation_id)
        except RuntimeError:
            # The worker loop can close while a REST write finishes.
            pass

    def wake_conversation(self, conversation_id: UUID) -> None:
        for wake in self.watchers.get(conversation_id, ()):
            wake.set()

    def register(self, user_id: UUID, connection: Connection) -> None:
        self.connections.setdefault(user_id, set()).add(connection)

    def unregister(self, user_id: UUID, connection: Connection) -> None:
        connections = self.connections[user_id]
        connections.remove(connection)
        if not connections:
            del self.connections[user_id]

    async def shutdown(self) -> None:
        handlers = tuple(self.handlers.items())
        if not self.stopping:
            self.stopping = True
            for handler, _ in handlers:
                handler.cancel()
        await asyncio.gather(*(finished.wait() for _, finished in handlers))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    manager = ConnectionManager(WebSocketSettings())
    app.state.websocket_manager = manager
    try:
        yield
    finally:
        await manager.shutdown()


async def receive_frame(websocket: WebSocket, max_bytes: int) -> dict:
    frame = await websocket.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame["code"])
    text = frame.get("text")
    if text is None or len(text) > max_bytes:
        raise PolicyViolation
    try:
        if len(text.encode("utf-8")) > max_bytes:
            raise PolicyViolation
        message = json.loads(text)
    except (ValueError, RecursionError):
        raise PolicyViolation from None
    if not isinstance(message, dict):
        raise PolicyViolation
    return message


async def receive_token(websocket: WebSocket, max_bytes: int) -> str:
    message = await receive_frame(websocket, max_bytes)
    if message.get("type") != "auth":
        raise PolicyViolation
    token = message.get("token")
    if not isinstance(token, str) or not token:
        raise PolicyViolation
    return token


def check_user_exists(user_id: UUID) -> None:
    with Session(get_engine()) as session:
        session.execute(text("SET LOCAL statement_timeout = '3s'"))
        try:
            require_user(session, user_id)
        except DBAPIError as error:
            if isinstance(error.orig, QueryCanceled):
                raise DatabaseLookupTimeout from None
            raise


async def authenticate(
    websocket: WebSocket, settings: WebSocketSettings
) -> tuple[UUID, int]:
    deadline = asyncio.get_running_loop().time() + settings.ws_auth_timeout_seconds
    async with asyncio.timeout_at(deadline):
        token = await receive_token(websocket, settings.ws_max_frame_bytes)
    user_id, expires_at = decode_access_token(token)
    try:
        async with asyncio.timeout_at(deadline):
            await asyncio.to_thread(check_user_exists, user_id)
    except TimeoutError:
        raise DatabaseLookupTimeout from None
    if time() >= expires_at:
        raise PolicyViolation
    return user_id, expires_at


async def close_socket(websocket: WebSocket, code: int, timeout: float) -> None:
    try:
        async with asyncio.timeout(timeout):
            await websocket.close(code=code)
    except (OSError, TimeoutError, WebSocketDisconnect):
        pass


async def serve_connection(
    websocket: WebSocket, manager: ConnectionManager
) -> int | None:
    user_id, expires_at = await authenticate(websocket, manager.settings)
    connection = Connection(websocket, expires_at, manager.settings)
    manager.register(user_id, connection)
    try:
        connection.enqueue({"type": "auth_ok"})
        return await connection.run(manager, user_id)
    finally:
        manager.unregister(user_id, connection)


@router.websocket("/api/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    manager: ConnectionManager = websocket.app.state.websocket_manager
    settings = manager.settings
    # Strip unsupported query strings before the server logs the upgrade.
    has_query = bool(websocket.scope["query_string"])
    websocket.scope["query_string"] = b""
    await websocket.accept()
    origins = websocket.headers.getlist("origin")
    allowed_origin = not origins or (
        len(origins) == 1 and origins[0] in settings.ws_allowed_origins
    )
    if has_query or not allowed_origin:
        await close_socket(websocket, POLICY_VIOLATION, settings.ws_send_timeout_seconds)
        return
    if manager.stopping or len(manager.handlers) >= settings.ws_max_connections:
        await close_socket(websocket, TRY_AGAIN_LATER, settings.ws_send_timeout_seconds)
        return

    # Own the protocol task so shutdown leaves the server's ASGI task free to close.
    handler = asyncio.create_task(serve_connection(websocket, manager))
    finished = asyncio.Event()
    manager.handlers[handler] = finished
    close_code = INTERNAL_ERROR
    try:
        close_code = await handler
    except (PolicyViolation, TimeoutError):
        close_code = POLICY_VIOLATION
    except DatabaseLookupTimeout:
        close_code = TRY_AGAIN_LATER
    except HTTPException as error:
        close_code = TRY_AGAIN_LATER if error.status_code == 503 else POLICY_VIOLATION
    except SQLAlchemyError as error:
        retryable = is_database_unavailable(error) or (
            isinstance(error, DBAPIError) and isinstance(error.orig, QueryCanceled)
        )
        close_code = TRY_AGAIN_LATER if retryable else INTERNAL_ERROR
        logger.log(
            logging.WARNING if close_code == TRY_AGAIN_LATER else logging.ERROR,
            "WebSocket database operation failed",
        )
    except (OSError, WebSocketDisconnect):
        close_code = None
    except asyncio.CancelledError:
        close_code = GOING_AWAY
        if not manager.stopping:
            raise
    finally:
        try:
            if close_code is not None:
                await close_socket(websocket, close_code, settings.ws_send_timeout_seconds)
        finally:
            del manager.handlers[handler]
            finished.set()
