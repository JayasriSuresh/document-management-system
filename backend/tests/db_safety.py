"""Fail-closed test database validation helpers.

Prevents the test suite from ever connecting to or mutating the configured
application database (``settings.DATABASE_URL``).
"""

from typing import Optional
from sqlalchemy.engine import make_url


def validate_test_database_url(
    test_database_url: Optional[str],
    app_database_url: Optional[str],
) -> str:
    """Validate that ``TEST_DATABASE_URL`` is explicitly set and isolated.

    Raises:
        RuntimeError: If ``TEST_DATABASE_URL`` is missing, invalid, matches the
            configured application database, or does not target an isolated
            test database.
    """
    if not test_database_url or not test_database_url.strip():
        raise RuntimeError(
            "TEST_DATABASE_URL must be explicitly set to an isolated test database "
            "(refusing to run tests against the configured application database)."
        )

    raw_test_url = test_database_url.strip()
    try:
        parsed_test = make_url(raw_test_url)
    except Exception as exc:
        raise RuntimeError(f"Invalid TEST_DATABASE_URL: {exc}") from exc

    if app_database_url and app_database_url.strip():
        try:
            parsed_app = make_url(app_database_url.strip())
        except Exception:
            parsed_app = None

        if parsed_app is not None:
            same_sqlite = (
                parsed_test.get_backend_name() == "sqlite"
                and parsed_app.get_backend_name() == "sqlite"
                and parsed_test.database == parsed_app.database
            )
            same_network_db = (
                parsed_test.get_backend_name() == parsed_app.get_backend_name()
                and (parsed_test.host or "localhost") == (parsed_app.host or "localhost")
                and parsed_test.port == parsed_app.port
                and parsed_test.database == parsed_app.database
            )
            if same_sqlite or same_network_db or raw_test_url == app_database_url.strip():
                raise RuntimeError(
                    "Refusing to run tests: TEST_DATABASE_URL points to the same "
                    "database as settings.DATABASE_URL."
                )

    backend = parsed_test.get_backend_name()
    db_name = (parsed_test.database or "").lower()
    if backend != "sqlite" and "test" not in db_name:
        raise RuntimeError(
            f"Refusing to run tests against non-test database '{parsed_test.database}'. "
            "TEST_DATABASE_URL database name must contain 'test'."
        )

    return raw_test_url
