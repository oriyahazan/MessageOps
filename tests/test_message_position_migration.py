from datetime import datetime, timezone
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, select


def test_upgrade_0003_backfills_message_positions(isolated_database, monkeypatch):
    # A fresh schema inside the guarded test database lets revision 0003 and
    # head coexist. The rest of the suite keeps using the public schema.
    schema = f"test_migration_{uuid4().hex}"
    with isolated_database.begin() as connection:
        connection.exec_driver_sql(f"CREATE SCHEMA {schema}")

    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    config = Config("alembic.ini")
    command.upgrade(config, "0003")
    with isolated_database.begin() as connection:
        connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
        metadata = MetaData()
        users = Table("users", metadata, autoload_with=connection)
        conversations = Table("conversations", metadata, autoload_with=connection)
        messages = Table("messages", metadata, autoload_with=connection)
        alice, bob, carol = sorted(uuid4() for _ in range(3))
        connection.execute(users.insert(), [
            {"id": user, "username": name, "password_hash": "unused"}
            for user, name in [(alice, "alice"), (bob, "bob"), (carol, "carol")]
        ])
        first, other, empty = (uuid4() for _ in range(3))
        connection.execute(conversations.insert(), [
            {"id": conv, "user_one_id": member_one, "user_two_id": member_two}
            for conv, member_one, member_two in [
                (first, alice, bob), (other, alice, carol), (empty, bob, carol),
            ]
        ])
        tied_first, tied_second, independent, older = sorted(uuid4() for _ in range(4))
        # Insert out of history order and include equal timestamps.
        original = [
            {
                "id": message_id, "conversation_id": conv, "sender_id": alice,
                "client_message_id": uuid4(), "content": "Existing message",
                "created_at": datetime(2026, 1, day, tzinfo=timezone.utc),
            }
            for message_id, conv, day in [
                (tied_second, first, 2), (older, first, 1),
                (independent, other, 2), (tied_first, first, 2),
            ]
        ]
        connection.execute(messages.insert(), original)

    command.upgrade(config, "0004")
    with isolated_database.begin() as connection:
        connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
        metadata = MetaData()
        conversations = Table("conversations", metadata, autoload_with=connection)
        messages = Table("messages", metadata, autoload_with=connection)
        rows = [dict(row) for row in connection.execute(select(messages)).mappings()]
        assert {row["id"]: row.pop("position") for row in rows} == {
            older: 1, tied_first: 2, tied_second: 3, independent: 1,
        }
        assert sorted(rows, key=lambda row: row["id"]) == sorted(original, key=lambda row: row["id"])
        assert dict(connection.execute(select(
            conversations.c.id, conversations.c.last_message_position,
        )).tuples().all()) == {first: 3, other: 1, empty: 0}
        assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0004"
