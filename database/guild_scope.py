"""複数サーバー（ギルド）対応のためのスキーマ移行とレガシーデータ引き継ぎ。

方針:
- 設定・ポイント・記録テーブルに guild_id 列を持ち、主キーをギルド込みにする。
  曲データ（songs）は全ギルド共通なので対象外。
- guild_id = 0 の行は「単一ギルド時代のレガシーデータ」。
  アップグレード後、最初にギルド単位のアクセス（setup系コマンド、ポイント確認、
  ゲーム開始時の保存など）があったギルドが、レガシー行を全部引き継ぐ。
  理由: レガシーデータが属していたギルドはDBからは特定できないため、
  「最初に使ったギルド＝元のギルド」とみなすのが実運用に一番近い。
  引き継ぎは一度だけ行い、survivor_config のマーカー行で二重引き継ぎを防ぐ。
  注意: アップグレード直後に元のギルドより先に別ギルドが使うと、
  レガシーデータはそちらへ引き継がれてしまう。
"""
import logging
import sqlite3

logger = logging.getLogger(__name__)

LEGACY_GUILD_ID = 0
_CLAIM_MARKER_KEY = "__legacy_claimed_by__"

# テーブル名 -> (新スキーマのCREATE文, 旧テーブルから引き継ぐ列)
_REBUILD_TABLES = {
    "survivor_config": (
        """
        CREATE TABLE survivor_config_new (
            guild_id INTEGER NOT NULL DEFAULT 0,
            key TEXT NOT NULL,
            value TEXT,
            PRIMARY KEY (guild_id, key)
        )
        """,
        ["key", "value"],
    ),
    "player_ratings": (
        """
        CREATE TABLE player_ratings_new (
            guild_id INTEGER NOT NULL DEFAULT 0,
            user_id INTEGER NOT NULL,
            user_name TEXT,
            rating REAL NOT NULL DEFAULT 0.0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (guild_id, user_id)
        )
        """,
        ["user_id", "user_name", "rating", "updated_at"],
    ),
    "survivor_records": (
        """
        CREATE TABLE survivor_records_new (
            guild_id INTEGER NOT NULL DEFAULT 0,
            user_id INTEGER,
            user_name TEXT,
            mode_key TEXT,
            best_life INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (guild_id, user_id, mode_key)
        )
        """,
        ["user_id", "user_name", "mode_key", "best_life", "updated_at"],
    ),
    "endurance_records": (
        """
        CREATE TABLE endurance_records_new (
            guild_id INTEGER NOT NULL DEFAULT 0,
            user_id INTEGER,
            user_name TEXT,
            mode_key TEXT,
            max_level INTEGER,
            max_stage INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (guild_id, user_id, mode_key)
        )
        """,
        ["user_id", "user_name", "mode_key", "max_level", "max_stage", "updated_at"],
    ),
}

# 主キーはそのままで guild_id 列だけ足すテーブル（キーがSnowflakeで全体一意）
_ADD_COLUMN_TABLES = ["survivor_sessions", "game_sessions"]

_ALL_GUILD_TABLES = list(_REBUILD_TABLES) + _ADD_COLUMN_TABLES


def guild_id_of(channel, fallback: int = 0) -> int:
    """チャンネル/スレッドからギルドIDを取り出す。取れなければ fallback。"""
    guild = getattr(channel, "guild", None)
    if guild is not None and getattr(guild, "id", None):
        return int(guild.id)
    guild_id = getattr(channel, "guild_id", None)
    return int(guild_id) if guild_id else int(fallback or 0)


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [row[1] for row in rows]


def ensure_guild_schema(conn: sqlite3.Connection) -> None:
    """既存テーブルに guild_id が無ければ移行する。何度呼んでもよい。"""
    for table, (create_sql, columns) in _REBUILD_TABLES.items():
        existing = _table_columns(conn, table)
        if not existing or "guild_id" in existing:
            continue
        cols = ", ".join(columns)
        conn.execute(create_sql)
        conn.execute(
            f"INSERT INTO {table}_new (guild_id, {cols}) "
            f"SELECT {LEGACY_GUILD_ID}, {cols} FROM {table}"
        )
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        logger.info("%s テーブルをギルド対応スキーマへ移行しました", table)

    for table in _ADD_COLUMN_TABLES:
        existing = _table_columns(conn, table)
        if existing and "guild_id" not in existing:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN guild_id INTEGER NOT NULL DEFAULT {LEGACY_GUILD_ID}"
            )
            logger.info("%s テーブルに guild_id 列を追加しました", table)

    if _table_columns(conn, "game_sessions"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_game_sessions_guild "
            "ON game_sessions(guild_id)"
        )
    conn.commit()


def claim_legacy_data(conn: sqlite3.Connection, guild_id: int) -> bool:
    """レガシー行（guild_id=0）を最初にアクセスしたギルドへ引き継ぐ。

    引き継いだら True。マーカーがある・レガシー行が無い場合は何もしない。
    """
    if not guild_id:
        return False
    ensure_guild_schema(conn)
    if not _table_columns(conn, "survivor_config"):
        return False
    marker = conn.execute(
        "SELECT value FROM survivor_config WHERE guild_id = ? AND key = ?",
        (LEGACY_GUILD_ID, _CLAIM_MARKER_KEY),
    ).fetchone()
    if marker is not None:
        return False

    has_legacy = False
    for table in _ALL_GUILD_TABLES:
        if not _table_columns(conn, table):
            continue
        row = conn.execute(
            f"SELECT 1 FROM {table} WHERE guild_id = ? LIMIT 1", (LEGACY_GUILD_ID,)
        ).fetchone()
        if row is not None:
            has_legacy = True
            break
    if not has_legacy:
        return False

    for table in _ALL_GUILD_TABLES:
        if _table_columns(conn, table):
            conn.execute(
                f"UPDATE {table} SET guild_id = ? WHERE guild_id = ?",
                (int(guild_id), LEGACY_GUILD_ID),
            )
    conn.execute(
        "INSERT OR REPLACE INTO survivor_config (guild_id, key, value) VALUES (?, ?, ?)",
        (LEGACY_GUILD_ID, _CLAIM_MARKER_KEY, str(guild_id)),
    )
    conn.commit()
    logger.info("レガシーデータをギルド %s へ引き継ぎました", guild_id)
    return True
