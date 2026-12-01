from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

from app.database import DatabaseSession
from app.models import Conversation, User
from app.security import CurrentUser

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID


class ConversationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_one_id: UUID
    user_two_id: UUID
    created_at: datetime


class ConversationSyncView(ConversationView):
    position: str


def membership(user_id: UUID):
    return or_(Conversation.user_one_id == user_id, Conversation.user_two_id == user_id)


def require_conversation(
    conversation_id: UUID, session: DatabaseSession, current_user: CurrentUser,
) -> Conversation:
    conversation = session.scalar(
        select(Conversation).where(
            Conversation.id == conversation_id, membership(current_user.id)
        )
    )
    if conversation is None:
        raise HTTPException(404, "Conversation not found")
    return conversation


MemberConversation = Annotated[Conversation, Depends(require_conversation)]


@router.get("", response_model=list[ConversationView])
def list_conversations(session: DatabaseSession, current_user: CurrentUser):
    return session.scalars(
        select(Conversation).where(membership(current_user.id)).order_by(
            Conversation.created_at.desc(), Conversation.id.desc()
        )
    ).all()


@router.get("/sync", response_model=list[ConversationSyncView])
def list_conversation_heads(session: DatabaseSession, current_user: CurrentUser):
    return [
        ConversationSyncView(
            **ConversationView.model_validate(row).model_dump(),
            position=str(row.last_message_position),
        )
        for row in list_conversations(session, current_user)
    ]


@router.post(
    "", status_code=201, response_model=ConversationView,
    responses={200: {"model": ConversationView, "description": "Existing conversation"}},
)
def create_conversation(
    request: ConversationCreate, session: DatabaseSession, current_user: CurrentUser,
    response: Response,
):
    if request.user_id == current_user.id:
        raise HTTPException(422, "A conversation requires two distinct users")

    user_one_id, user_two_id = sorted((current_user.id, request.user_id))
    if session.get(User, request.user_id) is None:
        raise HTTPException(404, "User not found")

    statement = (
        insert(Conversation)
        .values(user_one_id=user_one_id, user_two_id=user_two_id)
        .on_conflict_do_nothing(constraint="uq_conversations_users")
        .returning(Conversation)
    )
    conversation = session.scalar(statement)
    if conversation is None:
        # A new statement sees the winning row after PostgreSQL resolves the conflict.
        conversation = session.scalars(
            select(Conversation).where(
                Conversation.user_one_id == user_one_id,
                Conversation.user_two_id == user_two_id,
            )
        ).one()
        response.status_code = 200

    session.commit()

    return conversation
