import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from psycopg.errors import AdminShutdown
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import Conversation, Message, User
from app.security import create_access_token

CONVERSATIONS = "/api/conversations"


@pytest.fixture
def people(isolated_database, auth_settings):
    # These tests exercise real JWT verification. Registration and hashing are
    # covered by the auth suite, so seed users directly here.
    with Session(isolated_database) as session, session.begin():
        users = [
            User(id=uuid4(), username=f"test_{uuid4().hex[:16]}", password_hash="unused")
            for _ in range(3)
        ]
        session.add_all(users)
        return [
            (str(user.id), {"Authorization": f"Bearer {create_access_token(user.id, auth_settings)}"})
            for user in users
        ]


def create_conversation(client, creator, recipient):
    return client.post(CONVERSATIONS, headers=creator[1], json={"user_id": recipient[0]})


@pytest.fixture
def message_path(integration_client, people):
    response = create_conversation(integration_client, people[0], people[1])
    assert response.status_code == 201
    return f"{CONVERSATIONS}/{response.json()['id']}/messages"


def test_create_reuse_and_list_conversations(integration_client, people):
    alice, bob, carol = people
    created = create_conversation(integration_client, alice, bob)
    assert created.status_code == 201
    conversation = created.json()
    assert UUID(conversation["id"]).version == 4
    assert [conversation["user_one_id"], conversation["user_two_id"]] == sorted((alice[0], bob[0]))
    assert datetime.fromisoformat(conversation["created_at"]).utcoffset() is not None
    repeated = create_conversation(integration_client, bob, alice)
    assert repeated.status_code == 200
    assert repeated.json() == conversation

    other = create_conversation(integration_client, bob, carol)
    assert other.status_code == 201
    for person, expected in ((alice, [conversation]), (carol, [other.json()])):
        listed = integration_client.get(CONVERSATIONS, headers=person[1])
        assert listed.status_code == 200
        assert listed.json() == expected


def test_reject_self_and_missing_user(integration_client, people):
    alice = people[0]
    assert create_conversation(integration_client, alice, alice).status_code == 422
    assert create_conversation(integration_client, alice, (str(uuid4()), {})).status_code == 404


def race_inserts(engine, table, requests):
    barrier = Barrier(2, timeout=10)

    def before_insert(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith(f"INSERT INTO {table} "):
            barrier.wait()

    event.listen(engine, "before_cursor_execute", before_insert)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(request) for request in requests]
            return [future.result() for future in futures]
    finally:
        event.remove(engine, "before_cursor_execute", before_insert)


def test_concurrent_conversation_creation(integration_client, isolated_database, people):
    alice, bob, _ = people
    responses = race_inserts(isolated_database, "conversations", [
        lambda: create_conversation(integration_client, alice, bob),
        lambda: create_conversation(integration_client, bob, alice),
    ])
    assert sorted(response.status_code for response in responses) == [200, 201]
    assert responses[0].json() == responses[1].json()
    user_one, user_two = sorted((UUID(alice[0]), UUID(bob[0])))
    with isolated_database.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(Conversation).where(
            Conversation.user_one_id == user_one, Conversation.user_two_id == user_two,
        )) == 1


def test_message_submission_and_idempotency(integration_client, message_path, people):
    alice, bob, _ = people
    request = {"client_message_id": str(uuid4()), "content": " Hello Bob! "}
    created = integration_client.post(message_path, headers=alice[1], json=request)
    assert created.status_code == 201
    message = created.json()
    assert message["sender_id"] == alice[0]
    assert message["content"] == request["content"]
    assert message["client_message_id"] == request["client_message_id"]
    assert message["conversation_id"] == message_path.split("/")[-2]

    repeated = integration_client.post(message_path, headers=alice[1], json=request)
    assert repeated.status_code == 200
    assert repeated.json() == message
    conflict = integration_client.post(
        message_path, headers=alice[1], json=request | {"content": "Hello Bob!"}
    )
    assert conflict.status_code == 409
    listed = integration_client.get(message_path, headers=bob[1])
    assert listed.status_code == 200
    assert listed.json() == {"items": [message], "next_cursor": None}
    assert integration_client.post(message_path, headers=bob[1], json=request).status_code == 201


@pytest.mark.parametrize("different_content", [False, True])
def test_concurrent_message_submission(
    integration_client, isolated_database, message_path, people, different_content,
):
    headers = people[0][1]
    request = {"client_message_id": str(uuid4()), "content": "First"}
    other = request | {"content": "Second"} if different_content else request
    responses = race_inserts(isolated_database, "messages", [
        lambda: integration_client.post(message_path, headers=headers, json=request),
        lambda: integration_client.post(message_path, headers=headers, json=other),
    ])
    assert sorted(response.status_code for response in responses) == (
        [201, 409] if different_content else [200, 201]
    )
    winner = next(response.json() for response in responses if response.status_code == 201)
    if not different_content:
        assert responses[0].json() == responses[1].json()
    assert integration_client.get(message_path, headers=headers).json()["items"] == [winner]


def test_pagination_with_tied_timestamps(
    integration_client, isolated_database, message_path, people,
):
    conversation_id = UUID(message_path.split("/")[-2])
    headers = people[0][1]
    with Session(isolated_database) as session, session.begin():
        messages = [
            Message(
                id=uuid4(), conversation_id=conversation_id, sender_id=UUID(people[0][0]),
                client_message_id=uuid4(), content="Same timestamp",
                created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
            for _ in range(3)
        ]
        session.add_all(messages)
        expected = sorted((str(message.id) for message in messages), reverse=True)

    first = integration_client.get(message_path, headers=headers, params={"limit": 2})
    assert first.status_code == 200
    assert [item["id"] for item in first.json()["items"]] == expected[:2]
    assert first.json()["next_cursor"] == expected[1]

    # Inserting a newer message between page requests does not shift the cursor.
    assert integration_client.post(
        message_path, headers=headers, json={"client_message_id": str(uuid4()), "content": "New"}
    ).status_code == 201
    second = integration_client.get(
        message_path, headers=headers, params={"limit": 2, "before": first.json()["next_cursor"]}
    )
    assert second.status_code == 200
    assert [item["id"] for item in second.json()["items"]] == expected[2:]
    assert second.json()["next_cursor"] is None

    for params in ({"limit": 101}, {"limit": 0}, {"before": str(uuid4())}, {"before": "invalid"}):
        assert integration_client.get(message_path, headers=headers, params=params).status_code == 422


@pytest.mark.parametrize("invalid", [
    {"content": ""}, {"content": "  \n"}, {"content": "x" * 4001}, {"content": "nul\0"},
    {"content": "\ud800"}, {"client_message_id": "invalid"}, {"client_message_id": None},
    {"sender_id": str(uuid4())},
])
def test_invalid_message(integration_client, message_path, people, invalid):
    request = {"client_message_id": str(uuid4()), "content": "Valid"}
    response = integration_client.post(
        message_path,
        headers=people[0][1] | {"Content-Type": "application/json"},
        content=json.dumps(request | invalid),
    )
    assert response.status_code == 422
    assert all("input" not in error for error in response.json()["detail"])


def test_access_controls(integration_client, message_path, people):
    alice, _, carol = people
    request = {"client_message_id": str(uuid4()), "content": "Private"}
    assert integration_client.get(CONVERSATIONS, headers=carol[1]).json() == []
    missing = f"{CONVERSATIONS}/{uuid4()}/messages"
    for endpoint in (message_path, missing):
        for method in ("GET", "POST"):
            kwargs = {"json": request} if method == "POST" else {}
            response = integration_client.request(method, endpoint, headers=carol[1], **kwargs)
            assert response.status_code == 404
            assert response.json() == {"detail": "Conversation not found"}

    for headers in ({}, {"Authorization": "Bearer invalid"}):
        for method, endpoint, payload in (
            ("GET", CONVERSATIONS, None),
            ("POST", CONVERSATIONS, {"user_id": alice[0]}),
            ("GET", message_path, None),
            ("POST", message_path, request),
        ):
            kwargs = {"json": payload} if payload else {}
            assert integration_client.request(method, endpoint, headers=headers, **kwargs).status_code == 401


@pytest.mark.parametrize(
    ("unavailable", "status_code", "detail"),
    [(True, 503, "Database unavailable"), (False, 500, "Internal server error")],
)
def test_message_commit_failure_rolls_back(
    integration_client, message_path, people, unavailable, status_code, detail,
):
    headers = people[0][1]
    request = {"client_message_id": str(uuid4()), "content": "Retry me"}

    def fail_commit(session):
        # The INSERT has already executed in the current transaction.
        if unavailable:
            raise OperationalError(None, None, AdminShutdown("private database error"))
        # PostgreSQL aborts the transaction on a non-availability error.
        session.execute(text("SELECT 1 / 0"))

    event.listen(Session, "before_commit", fail_commit)
    try:
        failure = integration_client.post(message_path, headers=headers, json=request)
    finally:
        event.remove(Session, "before_commit", fail_commit)

    assert failure.status_code == status_code
    assert failure.json() == {"detail": detail}
    assert integration_client.get(message_path, headers=headers).json()["items"] == []
    assert integration_client.post(message_path, headers=headers, json=request).status_code == 201
