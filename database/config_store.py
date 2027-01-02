"""survivor_config テーブル（ギルド単位のkey/value形式の設定）への共通アクセス。

各cogに重複していた「設定テーブル初期化＋sqlite3接続＋INSERT OR REPLACE /
SELECT」の定型処理をここに集約する。設定はギルドごとに分離され、
guild_id は必須引数（渡し忘れを型で防ぐ）。
"""
import sqlite3
from pathlib import Path

from database.database import DB_PATH
from database.guild_scope import claim_legacy_data, ensure_guild_schema
from database.pg_store import database_url_configured, pg_get_config_value, pg_set_config_values


def connect(db_path=DB_PATH) -> sqlite3.Connection:
    """DBファイルの親ディレクトリを用意して接続する。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def ensure_config_table(db_path=DB_PATH) -> None:
    conn = connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS survivor_config (
                guild_id INTEGER NOT NULL DEFAULT 0,
                key TEXT NOT NULL,
                value TEXT,
                PRIMARY KEY (guild_id, key)
            )
        """)
        conn.commit()
        ensure_guild_schema(conn)
    finally:
        conn.close()


def get_config_value(guild_id: int, key: str, db_path=DB_PATH) -> str | None:
    if database_url_configured():
        return pg_get_config_value(guild_id, key)
    ensure_config_table(db_path)
    conn = connect(db_path)
    try:
        claim_legacy_data(conn, guild_id)
        row = conn.execute(
            "SELECT value FROM survivor_config WHERE guild_id = ? AND key = ?",
            (int(guild_id), key),
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def set_config_values(guild_id: int, values: dict[str, str], db_path=DB_PATH) -> None:
    if database_url_configured():
        pg_set_config_values(guild_id, values)
        return
    ensure_config_table(db_path)
    conn = connect(db_path)
    try:
        claim_legacy_data(conn, guild_id)
        conn.executemany(
            "INSERT OR REPLACE INTO survivor_config (guild_id, key, value) VALUES (?, ?, ?)",
            [(int(guild_id), key, value) for key, value in values.items()],
        )
        conn.commit()
    finally:
        conn.close()


def set_config_value(guild_id: int, key: str, value: str, db_path=DB_PATH) -> None:
    set_config_values(guild_id, {key: value}, db_path)
