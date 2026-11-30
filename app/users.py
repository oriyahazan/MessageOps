from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.database import DatabaseSession
from app.models import User
from app.security import CurrentUser

router = APIRouter(prefix="/api/users", tags=["users"])


class PublicUser(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    created_at: datetime


@router.get("", response_model=list[PublicUser])
def discover_users(
    session: DatabaseSession,
    current_user: CurrentUser,
    username: Annotated[
        str | None, Query(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_]+$")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> list[PublicUser]:
    query = select(User.id, User.username, User.created_at)
    if username is not None:
        query = query.where(User.username.startswith(username, autoescape=True))

    rows = session.execute(query.order_by(User.username).offset(offset).limit(limit))
    return [PublicUser.model_validate(row) for row in rows]
