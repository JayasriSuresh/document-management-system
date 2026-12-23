# Safe Test Execution Guide

The DMS test suite is **fail-closed** against accidental execution on the development or production database (`settings.DATABASE_URL`).

## Required Environment Variable

You must explicitly provide `TEST_DATABASE_URL` pointing to a dedicated, isolated test database before running `pytest`:

```bash
export TEST_DATABASE_URL="postgresql+psycopg2://postgres:postgres@localhost:5432/dms_test"
cd backend
./venv/bin/pytest
```

For unit/API-guard tests that do not require PostgreSQL-specific DDL:

```bash
export TEST_DATABASE_URL="sqlite:///./test_unit.db"
cd backend
./venv/bin/pytest tests/test_phase1_security_remediation.py
```

## Safety Rules Enforced by `tests/conftest.py`

1. `TEST_DATABASE_URL` must be non-empty.
2. `TEST_DATABASE_URL` must not resolve to the same database as `settings.DATABASE_URL`.
3. Non-SQLite `TEST_DATABASE_URL` database names must include `test` (e.g., `dms_test`).
4. `app.dependency_overrides[get_db]` and `app.database.SessionLocal` are bound strictly to `TEST_DATABASE_URL`.
