import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from uuid import UUID, uuid4

import jwt
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database import get_engine, get_session
from app.main import app
from app.models import User
from app.security import get_auth_settings


@pytest.fixture(scope="module")
def isolated_database():
    database = os.getenv("MESSAGEOPS_TEST_DATABASE")
    if database is None:
        pytest.skip("Set MESSAGEOPS_TEST_DATABASE to run PostgreSQL integration tests")
    if not database.startswith("messageops_test_") or database == Settings().postgres_db:
        pytest.fail("Use a separate test database named messageops_test_*")

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("POSTGRES_DB", database)
        get_engine.cache_clear()
        command.upgrade(Config("alembic.ini"), "head")
        engine = get_engine()
        try:
            yield engine
        finally:
            engine.dispose()
            get_engine.cache_clear()


@pytest.fixture
def auth_settings(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", token_urlsafe(32))
    monkeypatch.setenv("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "5")
    get_auth_settings.cache_clear()
    yield get_auth_settings()
    get_auth_settings.cache_clear()


@pytest.fixture
def integration_client(isolated_database, auth_settings):
    with TestClient(app) as client:
        yield client


@pytest.fixture
def isolated_client(monkeypatch, auth_settings):
    # Request validation and token rejection must complete without a database query.
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: None)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def credentials():
    return {"username": f"test_{uuid4().hex[:16]}", "password": token_urlsafe(24)}


def assert_public_user(user, username):
    assert set(user) == {"id", "username", "created_at"}
    assert UUID(user["id"]).version == 4
    assert user["username"] == username
    assert datetime.fromisoformat(user["created_at"]).utcoffset() is not None


def test_registration_and_password_storage(integration_client, isolated_database, credentials):
    response = integration_client.post("/api/auth/register", json=credentials)
    assert response.status_code == 201
    assert_public_user(response.json(), credentials["username"])
    with isolated_database.connect() as connection:
        stored_hash = connection.scalar(
            select(User.password_hash).where(User.username == credentials["username"])
        )
    assert stored_hash.startswith("$argon2id$")
    assert credentials["password"] not in stored_hash
    assert stored_hash not in response.text


def test_duplicate_registration(integration_client, credentials):
    assert integration_client.post("/api/auth/register", json=credentials).status_code == 201
    response = integration_client.post("/api/auth/register", json=credentials)
    assert response.status_code == 409
    assert response.json() == {"detail": "Registration could not be completed"}


def test_concurrent_registration(integration_client, credentials):
    def register():
        return integration_client.post("/api/auth/register", json=credentials).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = [executor.submit(register) for _ in range(2)]
        assert sorted(attempt.result() for attempt in attempts) == [201, 409]


@pytest.mark.parametrize(
    "invalid_fields",
    [{"username": "has spaces"}, {"password": "p!2"}, {"password": "x" * 129}],
)
def test_invalid_registration_input(isolated_client, credentials, invalid_fields):
    submitted = credentials | invalid_fields
    response = isolated_client.post("/api/auth/register", json=submitted)
    assert response.status_code == 422
    assert submitted["password"] not in response.text
    assert all("input" not in error for error in response.json()["detail"])


def test_malformed_registration_does_not_echo_password(isolated_client, credentials):
    response = isolated_client.post(
        "/api/auth/register",
        content=f'{{"password": "{credentials["password"]}",',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert credentials["password"] not in response.text


def test_login_issues_signed_token(integration_client, credentials, auth_settings):
    user = integration_client.post("/api/auth/register", json=credentials).json()
    response = integration_client.post("/api/auth/login", json=credentials)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    data = response.json()
    assert set(data) == {"access_token", "token_type"}
    assert data["token_type"] == "bearer"
    claims = jwt.decode(
        data["access_token"],
        auth_settings.jwt_secret_key.get_secret_value(),
        algorithms=["HS256"],
    )
    assert set(claims) == {"sub", "iat", "exp"}
    assert claims["sub"] == user["id"]
    assert claims["exp"] - claims["iat"] == 300


def test_login_rejects_wrong_password_and_unknown_username(integration_client, credentials):
    assert integration_client.post("/api/auth/register", json=credentials).status_code == 201
    for submitted in (
        credentials | {"password": "incorrect"},
        credentials | {"username": f"missing_{uuid4().hex[:16]}"},
    ):
        response = integration_client.post("/api/auth/login", json=submitted)
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid credentials"}
        assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("kind", ["missing", "malformed", "wrong_signature", "expired", "missing_exp"])
def test_user_discovery_rejects_invalid_tokens(isolated_client, auth_settings, kind):
    headers = {}
    if kind == "malformed":
        headers["Authorization"] = "Bearer invalid"
    elif kind != "missing":
        now = datetime.now(timezone.utc)
        claims = {"sub": str(uuid4()), "iat": now - timedelta(minutes=2)}
        if kind != "missing_exp":
            lifetime = -1 if kind == "expired" else 1
            claims["exp"] = now + timedelta(minutes=lifetime)
        secret = (
            token_urlsafe(32) if kind == "wrong_signature"
            else auth_settings.jwt_secret_key.get_secret_value()
        )
        headers["Authorization"] = f"Bearer {jwt.encode(claims, secret, algorithm='HS256')}"

    response = isolated_client.get("/api/users", headers=headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_authenticated_discovery(integration_client, credentials):
    prefix = credentials["username"]
    for suffix in ("_b", "_a", "Xa"):
        response = integration_client.post(
            "/api/auth/register", json=credentials | {"username": prefix + suffix}
        )
        assert response.status_code == 201
    login = integration_client.post(
        "/api/auth/login", json=credentials | {"username": prefix + "_b"}
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    for offset, suffix in enumerate(("_a", "_b")):
        response = integration_client.get(
            "/api/users", headers=headers,
            params={"username": prefix + "_", "limit": 1, "offset": offset},
        )
        assert response.status_code == 200
        user, = response.json()
        assert_public_user(user, prefix + suffix)

    response = integration_client.get(
        "/api/users", headers=headers,
        params={"username": prefix + "_", "offset": 2},
    )
    assert response.json() == []
    for params in ({"limit": 101}, {"limit": 0}, {"offset": -1}, {"offset": 10001}):
        assert integration_client.get("/api/users", headers=headers, params=params).status_code == 422


def test_signed_token_for_unknown_user_is_rejected(integration_client, auth_settings):
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {"sub": str(uuid4()), "iat": now, "exp": now + timedelta(minutes=1)},
        auth_settings.jwt_secret_key.get_secret_value(),
        algorithm="HS256",
    )
    response = integration_client.get(
        "/api/users", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}


def test_missing_signing_key_fails_closed(isolated_client, monkeypatch, credentials):
    monkeypatch.setenv("JWT_SECRET_KEY", "")
    get_auth_settings.cache_clear()

    response = isolated_client.post("/api/auth/login", json=credentials)
    assert response.status_code == 503
    assert response.json() == {"detail": "Authentication unavailable"}
    assert isolated_client.get("/health/live").json() == {"status": "alive"}
