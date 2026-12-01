from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.main import app


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def engine(monkeypatch):
    mock_engine = MagicMock()
    monkeypatch.setattr("app.health.get_engine", lambda: mock_engine)
    return mock_engine


def test_root(client, engine):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {"name": "MessageOps", "version": "0.1.0"}
    engine.connect.assert_not_called()


def test_liveness(client, engine):
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive"}
    engine.connect.assert_not_called()


def test_readiness(client, engine):
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    connection = engine.connect.return_value.__enter__.return_value
    assert str(connection.execute.call_args.args[0]) == "SELECT 1"


@pytest.mark.parametrize("failure_stage", ["connect", "execute"])
def test_readiness_when_database_is_unavailable(client, engine, failure_stage):
    error = OperationalError(None, None, Exception("database unavailable"))
    if failure_stage == "connect":
        engine.connect.side_effect = error
    else:
        engine.connect.return_value.__enter__.return_value.execute.side_effect = error

    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}


def test_frontend_shell_and_modules(monkeypatch):
    monkeypatch.setenv("WS_MAX_SUBSCRIPTIONS", "3")
    with TestClient(app) as client:
        response = client.get("/app")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "<title>MessageOps</title>" in response.text
        assert '<meta name="messageops-ws-max-subscriptions" content="3">' in response.text

        for filename in ("style.css", "workspace.mjs", "live.mjs", "recovery.mjs"):
            asset = client.get(f"/assets/messageops/{filename}")
            assert asset.status_code == 200
            assert "text/html" not in asset.headers["content-type"]
