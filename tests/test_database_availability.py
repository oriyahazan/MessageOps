from uuid import uuid4

import psycopg
from sqlalchemy import event

from app.observability import database_failures


def test_database_outage_and_recovery(integration_client, isolated_database, application_logs):
    client = integration_client
    credentials = {"username": f"test_{uuid4().hex[:16]}", "password": uuid4().hex}
    other_credentials = {**credentials, "username": f"test_{uuid4().hex[:16]}"}
    login = "/api/auth/login"
    conversations = "/api/conversations"

    assert client.post("/api/auth/register", json=credentials).status_code == 201
    other = client.post("/api/auth/register", json=other_credentials)
    assert other.status_code == 201
    session = client.post(login, json=credentials)
    assert session.status_code == 200
    token = session.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    recipient = {"user_id": other.json()["id"]}
    conversation = client.post(conversations, headers=headers, json=recipient)
    assert conversation.status_code == 201
    message_path = f"{conversations}/{conversation.json()['id']}/messages"
    message = {"client_message_id": str(uuid4()), "content": "Private test message"}

    def refuse_connection(dialect, connection_record, args, kwargs):
        raise psycopg.OperationalError("connection refused: private connection information")

    # Drop idle connections so each request hits the simulated connection refusal.
    # Keep the engine, TestClient, and the application alive across recovery.
    isolated_database.dispose()
    event.listen(isolated_database, "do_connect", refuse_connection)
    baseline = database_failures.labels("unavailable")._value.get()
    try:
        assert client.get("/health/live").json() == {"status": "alive"}
        ready = client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {"status": "not_ready"}
        assert client.get("/api/users").status_code == 401

        for method, path, request_headers, body in (
            ("POST", login, {}, credentials),
            ("GET", "/api/users", headers, None),
            ("GET", conversations, headers, None),
            ("POST", conversations, headers, recipient),
            ("GET", message_path, headers, None),
            ("POST", message_path, headers, message),
        ):
            response = client.request(method, path, headers=request_headers, json=body)
            assert response.status_code == 503
            assert response.json() == {"detail": "Database unavailable"}
        assert client.get("/metrics").status_code == 200
    finally:
        event.remove(isolated_database, "do_connect", refuse_connection)

    assert database_failures.labels("unavailable")._value.get() == baseline + 7
    failures = [record for record in application_logs.records
                if record.message == "database_operation_failed"]
    assert len(failures) == 6
    assert all(record.reason == "unavailable" and record.request_id for record in failures)
    assert "message_persistence_failed" in application_logs.stream.getvalue()
    for private_value in (
        token, credentials["password"], message["content"], "private connection information"
    ):
        assert private_value not in application_logs.stream.getvalue()

    assert client.get("/health/ready").json() == {"status": "ready"}
    assert "database_readiness_recovered" in application_logs.stream.getvalue()
    assert client.post(login, json=credentials).status_code == 200
    assert client.get("/api/users", headers=headers).status_code == 200
    assert client.post(conversations, headers=headers, json=recipient).status_code == 200
    created = client.post(message_path, headers=headers, json=message)
    assert created.status_code == 201
    replay = client.post(message_path, headers=headers, json=message)
    assert replay.status_code == 200
    assert replay.json() == created.json()
    conflict = {**message, "content": "Different content"}
    assert client.post(message_path, headers=headers, json=conflict).status_code == 409
