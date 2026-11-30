"""Тесты слоя доступа к базе (backend.database).

Сеть не нужна: пустой DSN проверяется без подключения, «битый» DSN — это
заведомо недоступный localhost:1 (psycopg падает на подключении), а передача
SQL и параметров проверяется на заглушке psycopg.connect.

Главные свойства контракта: DATABASE_URL читается в момент вызова (поэтому
monkeypatch на backend.config работает), соединение закрывается всегда,
health_check никогда не выпускает исключение наружу.
"""

from __future__ import annotations

import psycopg
import pytest
from psycopg.rows import dict_row

from backend import config
from backend import database as db

BROKEN_DSN = "postgresql://nobody:nobody@127.0.0.1:1/none"


def test_empty_dsn_raises_runtime_error(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "")

    with pytest.raises(RuntimeError, match="DATABASE_URL не задан в \\.env"):
        with db.connection():
            pass  # pragma: no cover — сюда не доходит


def test_blank_dsn_raises_runtime_error(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "   ")

    with pytest.raises(RuntimeError):
        with db.connection():
            pass  # pragma: no cover


def test_broken_dsn_raises_operational_error(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", BROKEN_DSN)

    with pytest.raises(psycopg.OperationalError):
        with db.connection():
            pass  # pragma: no cover


def test_health_check_false_on_broken_dsn(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", BROKEN_DSN)

    assert db.health_check() is False


def test_health_check_false_without_dsn(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "")

    assert db.health_check() is False


class _FakeCursor:
    def __init__(self, log: list, rows: list[dict]) -> None:
        self._log = log
        self._rows = rows

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def execute(self, sql: str, params: tuple = ()) -> None:
        self._log.append((sql, params))

    def fetchone(self) -> dict | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict]:
        return list(self._rows)


class _FakeConnection:
    def __init__(self, log: list, rows: list[dict]) -> None:
        self._log = log
        self._rows = rows
        self.closed = False
        self.committed = False
        self.rolled_back = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._log, self._rows)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def _install_fake_psycopg(monkeypatch, rows: list[dict]):
    """Подменить psycopg.connect и вернуть журнал вызовов."""
    log: list = []
    connections: list[_FakeConnection] = []

    def fake_connect(url, **kwargs):
        log.append((url, kwargs))
        conn = _FakeConnection(log, rows)
        connections.append(conn)
        return conn

    monkeypatch.setattr(db.psycopg, "connect", fake_connect)
    return log, connections


def test_fetchone_passes_sql_and_params_and_returns_dict(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/db")
    log, connections = _install_fake_psycopg(monkeypatch, [{"id": 7, "name": "ваза"}])

    row = db.fetchone("SELECT id, name FROM products WHERE id = %s", (7,))

    assert row == {"id": 7, "name": "ваза"}
    assert log[0] == ("postgresql://u:p@127.0.0.1:5432/db",
                      {"row_factory": dict_row, "connect_timeout": 3})
    assert log[1] == ("SELECT id, name FROM products WHERE id = %s", (7,))
    assert connections[0].closed is True


def test_fetchall_returns_list_of_dicts(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/db")
    rows = [{"id": 1}, {"id": 2}]
    log, connections = _install_fake_psycopg(monkeypatch, rows)

    result = db.fetchall("SELECT id FROM products WHERE price < %s", (100,))

    assert result == rows
    assert log[1] == ("SELECT id FROM products WHERE price < %s", (100,))
    assert connections[0].closed is True


def test_connection_commits_and_closes_on_success(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/db")
    _, connections = _install_fake_psycopg(monkeypatch, [])

    with db.connection() as conn:
        assert conn.closed is False

    assert connections[0].committed is True
    assert connections[0].closed is True


def test_connection_rolls_back_and_closes_on_error(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/db")
    _, connections = _install_fake_psycopg(monkeypatch, [])

    with pytest.raises(ValueError):
        with db.connection():
            raise ValueError("обработчик упал")

    assert connections[0].rolled_back is True
    assert connections[0].closed is True


def test_health_check_true_when_select_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/db")
    log, connections = _install_fake_psycopg(monkeypatch, [{"?column?": 1}])

    assert db.health_check() is True
    assert log[1] == ("SELECT 1", ())
    assert connections[0].closed is True
