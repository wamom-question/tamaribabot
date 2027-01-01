import asyncio
import csv
import logging
import os
import re
import aiosqlite
from pathlib import Path

logger = logging.getLogger(__name__)

DB_PATH = Path("data/community.db")
CSV_PATH = Path("songs.csv")
JSON_PATH = Path("songs.json")


def parse_level_value(level_raw) -> tuple[int, str]:
    """
    '29' -> (29, '29')
    '29+' / '29＋' -> (29, '29+')
    """
    s = str(level_raw).strip().replace("＋", "+")
    m = re.match(r"^(\d+)(\+)?$", s)
    if not m:
        raise ValueError(f"Invalid level value: {level_raw}")
    base_lvl = int(m.group(1))
    label = f"{base_lvl}+" if m.group(2) else str(base_lvl)
    return base_lvl, label


class Database:
    def __init__(self, db_path=DB_PATH, csv_path=CSV_PATH, json_path=JSON_PATH):
        self.db_path = Path(db_path)
        self.csv_path = Path(csv_path)
        self.json_path = Path(json_path)

    async def maybe_auto_update_songs(self):
        """SONGS_AUTO_UPDATE=1 のときだけ、起動時にマスターデータから
        songs.json を生成し直す。既定は無効（既存挙動維持）。
        失敗しても既存の曲データ/DBで起動を続行する。
        """
        if os.getenv("SONGS_AUTO_UPDATE") != "1":
            return
        from database.song_update import format_diff, update_songs_json

        try:
            count, diff, warnings = await asyncio.to_thread(
                update_songs_json,
                self.json_path,
                fallback_csv_path=self.csv_path,
            )
        except Exception:
            logger.exception(
                "曲データの自動更新に失敗しました。既存の曲データで続行します"
            )
            return
        logger.info("曲データを自動更新しました: %d曲\n%s", count, format_diff(diff))
        for warning in warnings:
            logger.warning("曲データ自動更新: %s", warning)

    async def initialize(self):
        await self.maybe_auto_update_songs()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA foreign_keys = ON")

            cursor = await db.execute("PRAGMA table_info(songs)")
            cols = {row[1]: (row[2] or "").upper() for row in await cursor.fetchall()}

            # 旧スキーマ（levelがINT型で「29+」のような表記を持てない）の場合だけ作り直す。
            # 現行スキーマではDROPしない（起動のたびに曲データが消えるため）。
            if cols and "INT" in cols.get("level", ""):
                await db.execute("DROP TABLE IF EXISTS songs")

            await db.execute("""
                CREATE TABLE IF NOT EXISTS songs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    difficulty TEXT NOT NULL,
                    level TEXT NOT NULL,
                    base_level INTEGER NOT NULL,
                    max_combo INTEGER,
                    UNIQUE(title, difficulty)
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_songs_base_level ON songs(base_level)")

            await db.execute("""
                CREATE TABLE IF NOT EXISTS player_ratings (
                    guild_id INTEGER NOT NULL DEFAULT 0,
                    user_id INTEGER NOT NULL,
                    user_name TEXT,
                    rating REAL NOT NULL DEFAULT 0.0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id)
                )
            """)
            await db.commit()

        # 複数ギルド対応: 既存テーブルの guild_id 移行（同期接続で一度だけ）
        import sqlite3 as _sqlite3

        from database.guild_scope import ensure_guild_schema

        _conn = _sqlite3.connect(self.db_path)
        try:
            ensure_guild_schema(_conn)
        finally:
            _conn.close()

        await self.import_songs()
        print("データベースの初期化が完了しました！")

    def _load_song_rows(self):
        """曲データを行リストで読む。songs.json が主形式で、
        無い場合だけ従来の songs.csv にフォールバックする。
        どちらも無ければ None（既存の曲データは消さない）。
        """
        if self.json_path.exists():
            from database.song_update import catalog_to_rows, read_songs_json

            return catalog_to_rows(read_songs_json(self.json_path))
        if self.csv_path.exists():
            with open(self.csv_path, mode="r", encoding="utf-8") as f:
                return [row for row in csv.reader(f) if len(row) >= 7]
        return None

    async def import_songs(self):
        rows = self._load_song_rows()
        if rows is None:
            print("曲データが見つからないため、取り込みをスキップしました。")
            return

        async with aiosqlite.connect(self.db_path) as db:
            songs = []

            for row in rows:
                title = row[0].strip()
                if not title:
                    continue

                difficulties = [
                    ("EXPERT", row[1], row[4]),
                    ("MASTER", row[2], row[5]),
                    ("APPEND", row[3], row[6]),
                ]

                for diff_name, level_str, combo_str in difficulties:
                    s_lvl = (level_str or "").strip()
                    if not s_lvl or s_lvl == "-":
                        continue

                    try:
                        base_lvl, level_label = parse_level_value(s_lvl)
                    except ValueError:
                        continue

                    max_combo = int(combo_str.strip()) if (combo_str or "").strip().isdigit() else 0

                    songs.append((
                        title,
                        diff_name,
                        level_label,
                        base_lvl,
                        max_combo,
                    ))

            # 曲データの更新（レベル変更・新曲追加）が再起動で反映されるようupsertする
            await db.executemany("""
                INSERT INTO songs
                (title, difficulty, level, base_level, max_combo)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(title, difficulty) DO UPDATE SET
                    level = excluded.level,
                    base_level = excluded.base_level,
                    max_combo = excluded.max_combo
            """, songs)

            await db.commit()
            print(f"曲データを {len(songs)} 件取り込みました！")


async def get_total_songs_count(db_path=DB_PATH) -> int:
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute("SELECT COUNT(DISTINCT title) FROM songs")
        row = await cursor.fetchone()
        count = row[0] if row else 0
        if count > 0:
            return int(count)
        cursor = await db.execute("SELECT COUNT(*) FROM songs")
        row2 = await cursor.fetchone()
        return int(row2[0]) if row2 else 1


async def search_songs(
    query: str,
    min_level: int = 1,
    max_level: int = 37,
    db_path=DB_PATH
):
    min_base, _ = parse_level_value(min_level)
    max_base, _ = parse_level_value(max_level)

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute("""
            SELECT title, difficulty, level, max_combo
            FROM songs
            WHERE title LIKE ? AND base_level BETWEEN ? AND ?
            ORDER BY base_level ASC, level ASC, title ASC
            LIMIT 25
        """, (f"%{query}%", min_base, max_base))

        return await cursor.fetchall()