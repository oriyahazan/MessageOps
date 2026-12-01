from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint,
    func, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("username", name="uq_users_username"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    username: Mapped[str] = mapped_column(String(32))
    password_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint("user_one_id < user_two_id", name="ck_conversations_ordered_users"),
        UniqueConstraint("user_one_id", "user_two_id", name="uq_conversations_users"),
        Index("ix_conversations_user_two_id", "user_two_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_one_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    user_two_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    last_message_position: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "sender_id", "client_message_id",
            name="uq_messages_client_id",
        ),
        CheckConstraint("char_length(content) >= 1", name="ck_messages_content_length"),
        CheckConstraint("position > 0", name="ck_messages_positive_position"),
        UniqueConstraint("conversation_id", "position", name="uq_messages_conversation_position"),
        Index("ix_messages_conversation_order", "conversation_id", "created_at", "id"),
        Index("ix_messages_sender_id", "sender_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id"))
    sender_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    client_message_id: Mapped[UUID]
    position: Mapped[int] = mapped_column(BigInteger)
    content: Mapped[str] = mapped_column(String(4000))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
