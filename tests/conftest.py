import logging
import os
from secrets import token_urlsafe

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from _pytest.logging import LogCaptureHandler

from app.config import Settings
from app.database import get_engine
from app.main import app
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
def application_logs():
    logger = logging.getLogger("app.observability")
    handler = LogCaptureHandler()
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
