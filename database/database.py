import csv
import re
import aiosqlite
from pathlib import Path

DB_PATH = Path("data/community.db")
CSV_PATH = Path("songs.csv")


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
    def __init__(self, db_path=DB_PATH, csv_path=CSV_PATH):
        self.db_path = Path(db_path)
        self.csv_path = Path(csv_path)

    async def initialize(self):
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
                    user_id INTEGER PRIMARY KEY,
                    user_name TEXT,
                    rating REAL NOT NULL DEFAULT 0.0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.commit()

        await self.import_songs_from_csv()
        print("データベースの初期化が完了しました！")

    async def import_songs_from_csv(self):
        if not self.csv_path.exists():
            # CSVが無くても既存の曲データは消さない
            print("songs.csv が見つからないため、曲データの取り込みをスキップしました。")
            return

        async with aiosqlite.connect(self.db_path) as db:
            songs = []

            with open(self.csv_path, mode="r", encoding="utf-8") as f:
                reader = csv.reader(f)

                for row in reader:
                    if len(row) < 7:
                        continue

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

            # CSVの更新（レベル変更・新曲追加）が再起動で反映されるようupsertする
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