from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert

from app.conversations import MemberConversation
from app.database import DatabaseSession
from app.models import Message
from app.observability import message_duplicates, messages_committed
from app.security import CurrentUser

router = APIRouter(prefix="/api/conversations/{conversation_id}/messages", tags=["messages"])


class MessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_message_id: UUID
    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def validate_content(cls, content: str) -> str:
        if not content.strip() or "\0" in content:
            raise ValueError("Message must contain text and cannot contain NUL characters")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Message must contain valid Unicode characters") from None
        return content


class MessageView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    conversation_id: UUID
    sender_id: UUID
    client_message_id: UUID
    content: str
    created_at: datetime


class MessagePage(BaseModel):
    items: list[MessageView]
    next_cursor: UUID | None


@router.get("", response_model=MessagePage)
def list_messages(
    conversation: MemberConversation,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: UUID | None = None,
):
    query = select(Message).where(Message.conversation_id == conversation.id)
    if before is not None:
        cursor = session.scalar(query.where(Message.id == before))
        if cursor is None:
            raise HTTPException(422, "Invalid message cursor")
        query = query.where(
            tuple_(Message.created_at, Message.id) < (cursor.created_at, cursor.id)
        )

    rows = session.scalars(
        query.order_by(Message.created_at.desc(), Message.id.desc()).limit(limit + 1)
    ).all()
    return {"items": rows[:limit], "next_cursor": rows[limit - 1].id if len(rows) > limit else None}


@router.post(
    "", status_code=201, response_model=MessageView,
    responses={200: {"model": MessageView, "description": "Existing message"}},
)
def send_message(
    request: MessageCreate, conversation: MemberConversation, current_user: CurrentUser,
    session: DatabaseSession, response: Response, http_request: Request,
    background_tasks: BackgroundTasks,
):
    # The membership check loaded this row before locking it. Refresh the
    # identity-map entry so a waiting writer sees the latest committed counter.
    session.refresh(conversation, ["last_message_position"], with_for_update=True)
    position = conversation.last_message_position + 1
    key = {
        "conversation_id": conversation.id,
        "sender_id": current_user.id,
        "client_message_id": request.client_message_id,
    }
    statement = (
        insert(Message)
        .values(**key, content=request.content, position=position)
        .on_conflict_do_nothing(constraint="uq_messages_client_id")
        .returning(Message)
    )
    message = session.scalar(statement)
    created = message is not None
    if message is None:
        message = session.scalars(select(Message).filter_by(**key)).one()
        if message.content != request.content:
            raise HTTPException(409, "Client message ID was already used with different content")
        response.status_code = 200
    else:
        conversation.last_message_position = position

    session.commit()
    if created:
        messages_committed.inc()
        manager = getattr(http_request.app.state, "websocket_manager", None)
        if manager is not None:
            manager.notify_committed(conversation.id)
        notifications = getattr(http_request.app.state, "redis_notifications", None)
        if notifications is not None:
            background_tasks.add_task(notifications.publish, conversation.id, message.id)
    else:
        message_duplicates.inc()

    return message
