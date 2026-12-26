from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import OperationalError

from scanner import db


def failure(message, code=None):
    cause = Exception(message)
    cause.sqlstate = code
    return OperationalError(None, None, cause)


@pytest.fixture
def cold_start(monkeypatch):
    pg = MagicMock()
    pg.dialect.name = "postgresql"
    clock = [0]
    monkeypatch.setattr(db, "time", SimpleNamespace(
        monotonic=lambda: sum(clock), sleep=clock.append))
    return pg, clock


def test_long_recovery_probes_before_schema_setup(cold_start, monkeypatch, capsys):
    pg, clock = cold_start
    pg.connect.side_effect = [
        failure("connection refused"),
        *[failure("database system is starting up") for _ in range(23)],
        failure("not yet accepting connections"),
        failure("sensitive data", "57P03"),
        MagicMock(),
    ]
    monkeypatch.setattr(db, "engine", pg)
    schema = MagicMock(side_effect=RuntimeError("stop before writing"))
    monkeypatch.setattr(db.metadata, "create_all", schema)
    with pytest.raises(RuntimeError, match="stop before writing"):
        db.init_db()
    assert pg.connect.call_count == 27
    assert schema.call_count == 5  # existing, independent schema retry budget
    assert sum(clock) == 130 + 20
    assert capsys.readouterr().out == "Waiting for PostgreSQL to accept connections.\n"


def test_startup_timeout_surfaces_latest_error(cold_start):
    pg, clock = cold_start
    pg.connect.side_effect = failure("connection refused")
    with pytest.raises(OperationalError, match="connection refused"):
        db._wait_for_postgres(pg, timeout=12)
    assert clock == [0, 5, 5, 2]


@pytest.mark.parametrize("code", ["28P01", "3D000", None])
def test_configuration_error_is_not_retried(cold_start, code):
    pg, clock = cold_start
    pg.connect.side_effect = failure("bad login", code)
    with pytest.raises(OperationalError, match="bad login"):
        db._wait_for_postgres(pg)
    assert pg.connect.call_count == 1 and clock == [0]


def test_sqlite_does_not_probe(cold_start):
    sqlite, _ = cold_start
    sqlite.dialect.name = "sqlite"
    db._wait_for_postgres(sqlite)
    sqlite.connect.assert_not_called()
