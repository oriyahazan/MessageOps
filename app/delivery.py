from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.conversations import membership
from app.database import get_engine
from app.messages import MessageView
from app.models import Conversation, Message
from app.observability import message_delivery
from app.security import CurrentUser

router = APIRouter()


@router.get("/api/conversations/{conversation_id}/delivery")
def poll_delivery(
    conversation_id: UUID, current_user: CurrentUser,
    after: Annotated[str, Query(pattern=r"^(0|[1-9][0-9]{0,18})$")],
):
    position = int(after)
    if position > 2**63 - 1:
        raise HTTPException(422, "Invalid message position")
    head, rows = read_batch(current_user.id, conversation_id, position, None, 100)
    if head is None:
        raise HTTPException(404, "Conversation not found")
    if position > head:
        raise HTTPException(422, "Invalid message position")
    message_delivery.labels("http").inc(len(rows))
    return {
        "position": str(head),
        "items": [
            {"type": "message", "position": str(index), "message": message}
            for index, message in rows
        ],
    }


def read_batch(
    user_id: UUID, conversation_id: UUID, after: int, through: int | None, limit: int
) -> tuple[int | None, list[tuple[int, dict]]]:
    with Session(get_engine()) as session:
        # Membership, committed head, and rows must come from the same snapshot.
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        session.execute(text("SET LOCAL statement_timeout = '3s'"))
        head = session.scalar(
            select(Conversation.last_message_position).where(
                Conversation.id == conversation_id, membership(user_id)
            )
        )
        if head is None or after >= head:
            return head, []
        upper = head if through is None else min(head, through)
        rows = session.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.position > after,
                Message.position <= upper,
            )
            .order_by(Message.position)
            .limit(limit)
        )
        return head, [
            (row.position, MessageView.model_validate(row).model_dump(mode="json"))
            for row in rows
        ]
