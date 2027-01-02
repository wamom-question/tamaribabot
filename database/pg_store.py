"""PostgreSQL ストア。

ポイント（player_ratings）・設定（survivor_config）・ランキング集計を
PostgreSQL に置く。DATABASE_URL が必須で、未設定の場合は起動時に
分かりやすくエラーにする。

曲データ・進行中セッション・サバイバー記録などは従来通り SQLite に残る。
SQLite 側に既存データがある場合は初回だけ PostgreSQL へ移行する。
"""
import os
import sqlite3
from pathlib import Path


def get_database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError(
            "DATABASE_URL が設定されていません。"
            "このカスタム版は PostgreSQL 前提です。"
            "docker compose で起動するか、.env に DATABASE_URL を設定してください。"
        )
    return url


def database_url_configured() -> bool:
    return bool(os.getenv("DATABASE_URL", "").strip())


def connect():
    """psycopg 接続を返す。未インストール時は分かりやすくエラーにする。"""
    try:
        import psycopg
    except ImportError as e:
        raise RuntimeError(
            "psycopg がインストールされていません。requirements.txt を確認してください。"
        ) from e
    return psycopg.connect(get_database_url())


_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS survivor_config (
        guild_id BIGINT NOT NULL DEFAULT 0,
        key TEXT NOT NULL,
        value TEXT,
        PRIMARY KEY (guild_id, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS player_ratings (
        guild_id BIGINT NOT NULL DEFAULT 0,
        user_id BIGINT NOT NULL,
        user_name TEXT,
        rating DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (guild_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pg_migrations (
        name TEXT PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
]


def ensure_pg_schema(conn=None) -> None:
    own = conn is None
    conn = conn or connect()
    try:
        with conn.cursor() as cur:
            for stmt in _SCHEMA:
                cur.execute(stmt)
        conn.commit()
    finally:
        if own:
            conn.close()


# --- 設定（survivor_config） ---

def pg_get_config_value(guild_id: int, key: str) -> str | None:
    ensure_pg_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT value FROM survivor_config WHERE guild_id = %s AND key = %s",
                (int(guild_id), key),
            )
            row = cur.fetchone()
    return row[0] if row else None


def pg_set_config_values(guild_id: int, values: dict[str, str]) -> None:
    ensure_pg_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO survivor_config (guild_id, key, value)
                VALUES (%s, %s, %s)
                ON CONFLICT (guild_id, key) DO UPDATE SET value = EXCLUDED.value
                """,
                [(int(guild_id), key, value) for key, value in values.items()],
            )
        conn.commit()


# --- ポイント（player_ratings） ---

def pg_ensure_user_points_registered(guild_id: int, user_id: int, user_name: str) -> float:
    ensure_pg_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO player_ratings (guild_id, user_id, user_name, rating)
                VALUES (%s, %s, %s, 0.0)
                ON CONFLICT (guild_id, user_id) DO NOTHING
                """,
                (int(guild_id), int(user_id), user_name),
            )
            cur.execute(
                "SELECT rating FROM player_ratings WHERE guild_id = %s AND user_id = %s",
                (int(guild_id), int(user_id)),
            )
            row = cur.fetchone()
        conn.commit()
    return float(row[0]) if row else 0.0


def pg_get_player_points(guild_id: int, user_id: int) -> float:
    ensure_pg_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT rating FROM player_ratings WHERE guild_id = %s AND user_id = %s",
                (int(guild_id), int(user_id)),
            )
            row = cur.fetchone()
    return float(row[0]) if row else 0.0


def pg_set_player_points(guild_id: int, user_id: int, user_name: str, points: float) -> float:
    ensure_pg_schema()
    val = round(max(0.0, float(points)), 2)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO player_ratings (guild_id, user_id, user_name, rating, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (guild_id, user_id) DO UPDATE SET
                    user_name = EXCLUDED.user_name,
                    rating = EXCLUDED.rating,
                    updated_at = now()
                """,
                (int(guild_id), int(user_id), user_name, val),
            )
        conn.commit()
    return val


def pg_ranking_rows(guild_id: int, limit: int = 10) -> list[tuple]:
    ensure_pg_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT user_id, user_name, rating
                FROM player_ratings
                WHERE guild_id = %s AND rating > 0
                ORDER BY rating DESC, updated_at ASC
                LIMIT %s
                """,
                (int(guild_id), int(limit)),
            )
            return cur.fetchall()


# --- SQLite からの初回移行 ---

def migrate_from_sqlite(db_path) -> dict:
    """SQLite の survivor_config / player_ratings を初回だけ PostgreSQL へ移す。

    既に移行済み（pg_migrations に記録あり）の場合は何もしない。
    SQLite ファイルやテーブルが無い場合も何もしない。
    """
    result = {"config": 0, "ratings": 0, "skipped": False}
    ensure_pg_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_migrations WHERE name = 'sqlite_initial'")
            if cur.fetchone():
                result["skipped"] = True
                return result

    path = Path(db_path)
    if not path.exists():
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO pg_migrations (name) VALUES ('sqlite_initial') ON CONFLICT DO NOTHING")
            conn.commit()
        return result

    src = sqlite3.connect(path)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        config_rows = []
        rating_rows = []
        if "survivor_config" in tables:
            cols = {r[1] for r in src.execute("PRAGMA table_info(survivor_config)")}
            if "guild_id" in cols:
                config_rows = src.execute(
                    "SELECT guild_id, key, value FROM survivor_config"
                ).fetchall()
            else:
                config_rows = [
                    (0, k, v) for k, v in src.execute("SELECT key, value FROM survivor_config")
                ]
        if "player_ratings" in tables:
            cols = {r[1] for r in src.execute("PRAGMA table_info(player_ratings)")}
            if "guild_id" in cols:
                rating_rows = src.execute(
                    "SELECT guild_id, user_id, user_name, rating FROM player_ratings"
                ).fetchall()
            else:
                rating_rows = [
                    (0, uid, name, rating)
                    for uid, name, rating in src.execute(
                        "SELECT user_id, user_name, rating FROM player_ratings"
                    )
                ]
    finally:
        src.close()

    with connect() as conn:
        with conn.cursor() as cur:
            if config_rows:
                cur.executemany(
                    """
                    INSERT INTO survivor_config (guild_id, key, value)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (guild_id, key) DO NOTHING
                    """,
                    [(int(g), k, v) for g, k, v in config_rows],
                )
                result["config"] = len(config_rows)
            if rating_rows:
                cur.executemany(
                    """
                    INSERT INTO player_ratings (guild_id, user_id, user_name, rating)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (guild_id, user_id) DO NOTHING
                    """,
                    [(int(g), int(uid), name, float(rating)) for g, uid, name, rating in rating_rows],
                )
                result["ratings"] = len(rating_rows)
            cur.execute("INSERT INTO pg_migrations (name) VALUES ('sqlite_initial') ON CONFLICT DO NOTHING")
        conn.commit()
    return result
