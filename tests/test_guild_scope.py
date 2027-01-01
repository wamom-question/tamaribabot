"""複数ギルド対応: 設定・ポイント・記録がギルド間で混ざらないことと、
旧スキーマDBからのマイグレーションでデータが消えないことのテスト。
"""
import sqlite3

import pytest

from database.config_store import get_config_value, set_config_value
from database.game_sessions import load_states, save_state
from database.guild_scope import claim_legacy_data, ensure_guild_schema

GUILD_A = 111111
GUILD_B = 222222


@pytest.fixture()
def db(tmp_path):
    return tmp_path / "community.db"


def test_config_isolated_per_guild(db):
    set_config_value(GUILD_A, "match_result_channel_id", "100", db_path=db)
    set_config_value(GUILD_B, "match_result_channel_id", "200", db_path=db)
    assert get_config_value(GUILD_A, "match_result_channel_id", db_path=db) == "100"
    assert get_config_value(GUILD_B, "match_result_channel_id", db_path=db) == "200"
    assert get_config_value(GUILD_A, "spiral_result_channel_id", db_path=db) is None


def test_points_isolated_per_guild(db):
    from cogs.competition.rating import add_player_points, get_player_points

    add_player_points(GUILD_A, 42, "user", 10.0, db_path=db)
    add_player_points(GUILD_B, 42, "user", 3.0, db_path=db)
    add_player_points(GUILD_A, 42, "user", 5.0, db_path=db)
    assert get_player_points(GUILD_A, 42, db_path=db) == 15.0
    assert get_player_points(GUILD_B, 42, db_path=db) == 3.0


def test_points_ranking_isolated_per_guild(db):
    from cogs.competition.rating import add_player_points, build_points_ranking_embed

    add_player_points(GUILD_A, 1, "a-user", 50.0, db_path=db)
    add_player_points(GUILD_B, 2, "b-user", 99.0, db_path=db)
    embed_a = build_points_ranking_embed(GUILD_A, db_path=db)
    text_a = "\n".join(f.value for f in embed_a.fields)
    assert "<@1>" in text_a
    assert "<@2>" not in text_a


def test_survivor_records_isolated_per_guild(db, monkeypatch):
    from cogs.competition import survivor

    monkeypatch.setattr(survivor, "DB_PATH", str(db))
    survivor.save_clear_record(GUILD_A, 7, "user", "beginner", 12)
    survivor.save_clear_record(GUILD_B, 7, "user", "beginner", 5)
    survivor.save_endurance_record(GUILD_A, 7, "user", "endurance_mas_beginner", 30, 20)

    embed_a = survivor.build_ranking_embed(GUILD_A)
    text_a = "\n".join(f.value for f in embed_a.fields)
    assert "❤️ **12**" in text_a
    assert "❤️ **5**" not in text_a

    embed_b = survivor.build_ranking_embed(GUILD_B)
    text_b = "\n".join(f.value for f in embed_b.fields)
    assert "❤️ **5**" in text_b
    assert "20曲目到達" not in text_b


def test_game_sessions_filtered_by_guild(db):
    save_state("match", 1, {"x": "a"}, guild_id=GUILD_A, db_path=db)
    save_state("match", 2, {"x": "b"}, guild_id=GUILD_B, db_path=db)
    assert load_states("match", guild_id=GUILD_A, db_path=db) == [("1", {"x": "a"})]
    assert load_states("match", guild_id=GUILD_B, db_path=db) == [("2", {"x": "b"})]
    assert len(load_states("match", db_path=db)) == 2


def _create_legacy_db(db):
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE survivor_config (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO survivor_config VALUES ('match_result_channel_id', '999');
        INSERT INTO survivor_config VALUES ('ranking_channel_id', '888');
        CREATE TABLE player_ratings (
            user_id INTEGER PRIMARY KEY, user_name TEXT,
            rating REAL NOT NULL DEFAULT 0.0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO player_ratings (user_id, user_name, rating) VALUES (42, 'old', 77.0);
        CREATE TABLE survivor_records (
            user_id INTEGER, user_name TEXT, mode_key TEXT, best_life INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, mode_key)
        );
        INSERT INTO survivor_records (user_id, user_name, mode_key, best_life)
            VALUES (42, 'old', 'beginner', 15);
        CREATE TABLE endurance_records (
            user_id INTEGER, user_name TEXT, mode_key TEXT,
            max_level INTEGER, max_stage INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, mode_key)
        );
        INSERT INTO endurance_records (user_id, user_name, mode_key, max_level, max_stage)
            VALUES (42, 'old', 'endurance_mas_beginner', 31, 25);
        CREATE TABLE survivor_sessions (
            thread_id INTEGER PRIMARY KEY, user_id INTEGER, mode_key TEXT,
            current_stage INTEGER, life INTEGER, used_songs TEXT
        );
        INSERT INTO survivor_sessions VALUES (555, 42, 'beginner', 3, 10, '曲A');
        CREATE TABLE game_sessions (
            mode TEXT NOT NULL, session_key TEXT NOT NULL, state_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (mode, session_key)
        );
        INSERT INTO game_sessions (mode, session_key, state_json)
            VALUES ('spiral', '777', '{"host_id": 42}');
        """
    )
    conn.commit()
    conn.close()


def test_migration_preserves_legacy_data(db):
    _create_legacy_db(db)
    conn = sqlite3.connect(db)
    ensure_guild_schema(conn)
    # 冪等: もう一度呼んでも壊れない
    ensure_guild_schema(conn)
    for table, expected in [
        ("survivor_config", 2),
        ("player_ratings", 1),
        ("survivor_records", 1),
        ("endurance_records", 1),
        ("survivor_sessions", 1),
        ("game_sessions", 1),
    ]:
        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        assert count == expected, table
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        assert "guild_id" in cols, table
    conn.close()


def test_legacy_data_claimed_by_first_guild(db):
    from cogs.competition.rating import get_player_points

    _create_legacy_db(db)
    # 最初にアクセスしたギルドAがレガシーデータを引き継ぐ
    assert get_config_value(GUILD_A, "match_result_channel_id", db_path=db) == "999"
    assert get_player_points(GUILD_A, 42, db_path=db) == 77.0
    # ギルドBには見えない（新規扱い）
    assert get_config_value(GUILD_B, "match_result_channel_id", db_path=db) is None
    assert get_player_points(GUILD_B, 42, db_path=db) == 0.0
    # 引き継ぎは一度だけ
    conn = sqlite3.connect(db)
    assert claim_legacy_data(conn, GUILD_B) is False
    conn.close()
