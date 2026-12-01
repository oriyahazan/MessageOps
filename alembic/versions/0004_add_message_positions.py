"""Add durable per-conversation message positions."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Pause message writes until the migration and application upgrade are complete.
    op.add_column(
        "conversations",
        sa.Column("last_message_position", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column("messages", sa.Column("position", sa.BigInteger()))
    op.execute("""
        WITH ranked AS (
            SELECT id, row_number() OVER (
                PARTITION BY conversation_id ORDER BY created_at, id
            ) AS position
            FROM messages
        )
        UPDATE messages
        SET position = ranked.position
        FROM ranked
        WHERE messages.id = ranked.id
    """)
    op.execute("""
        UPDATE conversations
        SET last_message_position = heads.position
        FROM (
            SELECT conversation_id, max(position) AS position
            FROM messages
            GROUP BY conversation_id
        ) AS heads
        WHERE conversations.id = heads.conversation_id
    """)
    op.alter_column("messages", "position", nullable=False)
    op.create_check_constraint("ck_messages_positive_position", "messages", "position > 0")
    op.create_unique_constraint(
        "uq_messages_conversation_position", "messages", ["conversation_id", "position"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_messages_conversation_position", "messages", type_="unique")
    op.drop_constraint("ck_messages_positive_position", "messages", type_="check")
    op.drop_column("messages", "position")
    op.drop_column("conversations", "last_message_position")
