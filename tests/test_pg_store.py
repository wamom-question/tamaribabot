"""pg_store の単体テスト（実PostgreSQLは使わずモックで検証）。"""
import sqlite3

import pytest

from database import pg_store


def test_database_url_required(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        pg_store.get_database_url()
    assert pg_store.database_url_configured() is False


def test_database_url_configured(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@postgres:5432/db")
    assert pg_store.get_database_url().startswith("postgresql://")
    assert pg_store.database_url_configured() is True


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        if "FROM pg_migrations" in sql:
            self._rows = [(1,)] if self.conn.migrated else []
        elif "SELECT rating" in sql:
            self._rows = [(12.5,)]
        elif "SELECT value" in sql:
            self._rows = [("123",)]
        else:
            self._rows = []

    def executemany(self, sql, seq):
        self.conn.executed.append((sql, list(seq)))

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, migrated=False):
        self.executed = []
        self.migrated = migrated
        self.committed = False

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.committed = True

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def fake_conn(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@postgres:5432/db")
    monkeypatch.setattr(pg_store, "connect", lambda: conn)
    return conn


def test_pg_config_roundtrip_sql(fake_conn):
    pg_store.pg_set_config_values(111, {"k": "v"})
    assert pg_store.pg_get_config_value(111, "k") == "123"
    sqls = " ".join(sql for sql, _ in fake_conn.executed)
    assert "INSERT INTO survivor_config" in sqls
    assert "ON CONFLICT (guild_id, key)" in sqls


def test_pg_points(fake_conn):
    assert pg_store.pg_ensure_user_points_registered(1, 2, "name") == 12.5
    assert pg_store.pg_set_player_points(1, 2, "name", -5) == 0.0
    assert pg_store.pg_set_player_points(1, 2, "name", 10.126) == 10.13


def test_migrate_from_sqlite(tmp_path, fake_conn):
    db = tmp_path / "community.db"
    src = sqlite3.connect(db)
    src.execute("CREATE TABLE survivor_config (guild_id INTEGER, key TEXT, value TEXT, PRIMARY KEY (guild_id, key))")
    src.execute("INSERT INTO survivor_config VALUES (111, 'k', 'v')")
    src.execute("CREATE TABLE player_ratings (guild_id INTEGER, user_id INTEGER, user_name TEXT, rating REAL, PRIMARY KEY (guild_id, user_id))")
    src.execute("INSERT INTO player_ratings VALUES (111, 222, 'name', 42.0)")
    src.commit()
    src.close()

    result = pg_store.migrate_from_sqlite(db)
    assert result == {"config": 1, "ratings": 1, "skipped": False}


def test_migrate_skips_when_done(tmp_path, monkeypatch):
    conn = _FakeConn(migrated=True)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@postgres:5432/db")
    monkeypatch.setattr(pg_store, "connect", lambda: conn)
    result = pg_store.migrate_from_sqlite(tmp_path / "missing.db")
    assert result["skipped"] is True
