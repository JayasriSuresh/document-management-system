"""
Pytest fixtures for DMS test suite.

Safety invariant (fail-closed):
  - Tests MUST specify an isolated ``TEST_DATABASE_URL`` environment variable.
  - Execution is refused if ``TEST_DATABASE_URL`` is unset, matches
    ``settings.DATABASE_URL``, or targets a non-test database.
  - No fixture ever connects to or mutates the normal development/production
    database.
"""

import os
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from tests.db_safety import validate_test_database_url


_TEST_DB_URL: str = ""
_test_engine = None
_TestingSessionLocal = None


def _ensure_test_db_initialized() -> None:
    global _TEST_DB_URL, _test_engine, _TestingSessionLocal
    if _test_engine is not None:
        return

    validated_url = validate_test_database_url(
        os.getenv("TEST_DATABASE_URL"),
        settings.DATABASE_URL,
    )
    _TEST_DB_URL = validated_url

    connect_args = {"check_same_thread": False} if validated_url.startswith("sqlite") else {}
    _test_engine = create_engine(validated_url, connect_args=connect_args)
    _TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_test_engine)

    import app.database as app_db
    app_db.engine = _test_engine
    app_db.SessionLocal = _TestingSessionLocal


def pytest_configure(config):
    """Fail closed before test collection/execution if TEST_DATABASE_URL is unsafe."""
    try:
        _ensure_test_db_initialized()
    except RuntimeError as exc:
        raise pytest.UsageError(str(exc)) from exc


@pytest.fixture(scope="session")
def test_engine():
    _ensure_test_db_initialized()
    return _test_engine


@pytest.fixture(scope="session")
def client(test_engine):
    """Shared TestClient instance wired strictly to the isolated test database."""
    from app.database import get_db
    from app.main import app

    def override_get_db():
        session = _TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        if _TEST_DB_URL.startswith("sqlite"):
            yield TestClient(app)
        else:
            with TestClient(app) as c:
                yield c
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture(scope="function")
def db(test_engine):
    """Provides an isolated database session for each test function."""
    session = _TestingSessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture(scope="function")
def auth_headers(client):
    """Factory fixture returning auth headers for any email."""
    def _get_headers(email: str, password: str = "Pasword@123"):
        resp = client.post("/api/auth/login", json={"email": email, "password": password})
        if resp.status_code != 200:
            raise ValueError(f"Failed to login {email}: {resp.text}")
        token = resp.json()["access_token"]
        return {"Authorization": f"Bearer {token}"}
    return _get_headers
