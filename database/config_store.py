"""survivor_config テーブル（key/value形式の設定）への共通アクセス。

各cogに重複していた「設定テーブル初期化＋sqlite3接続＋INSERT OR REPLACE /
SELECT」の定型処理をここに集約する。テーブル名・キー名・保存形式は従来通り。
"""
import sqlite3
from pathlib import Path

from database.database import DB_PATH


def connect(db_path=DB_PATH) -> sqlite3.Connection:
    """DBファイルの親ディレクトリを用意して接続する。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def ensure_config_table(db_path=DB_PATH) -> None:
    conn = connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS survivor_config (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.commit()
    finally:
        conn.close()


def get_config_value(key: str, db_path=DB_PATH) -> str | None:
    ensure_config_table(db_path)
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT value FROM survivor_config WHERE key = ?", (key,)
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def set_config_values(values: dict[str, str], db_path=DB_PATH) -> None:
    ensure_config_table(db_path)
    conn = connect(db_path)
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO survivor_config (key, value) VALUES (?, ?)",
            list(values.items()),
        )
        conn.commit()
    finally:
        conn.close()


def set_config_value(key: str, value: str, db_path=DB_PATH) -> None:
    set_config_values({key: value}, db_path)
