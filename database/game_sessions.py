"""進行中ゲーム状態の永続化層。

対抗戦・螺旋・みんなでタマリバー・募集・サバイバー個人の進行中状態を
JSONでSQLiteに保存し、Bot再起動後に復元できるようにする。

設計方針:
- テーブルは全モード共通の game_sessions (mode, session_key, state_json, updated_at)
- 状態が変わる遷移点で各cogが明示的に save_state() を呼ぶ。
  自動保存（定期スナップショット）にしない理由は、集計・ポイント付与のような
  「二度実行すると困る遷移」の前後で保存タイミングを制御したいため。
  例: 最終結果のポイント付与前に finished 状態を保存しておけば、
  付与直後に落ちても復元時に再付与しない。
- DiscordオブジェクトはIDだけを state に入れ、復元時に解決する。
  解決できない（スレッド削除済み等）セッションはログを出して破棄する。
- パネルメッセージは channel_id / message_id を state に保持し、
  復元時に bot.add_view(view, message_id=...) で再登録する。
  そのためパネル系Viewのボタンには固定custom_idが必要
  （未指定だとdiscord.pyがランダム生成し、再起動後に一致しない）。
"""
import json
import logging
import sqlite3

from database.config_store import connect
from database.guild_scope import claim_legacy_data, ensure_guild_schema
from database.database import DB_PATH

logger = logging.getLogger(__name__)


def ensure_game_sessions_table(db_path=DB_PATH) -> None:
    conn = connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS game_sessions (
                mode TEXT NOT NULL,
                session_key TEXT NOT NULL,
                guild_id INTEGER NOT NULL DEFAULT 0,
                state_json TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (mode, session_key)
            )
        """)
        conn.commit()
        ensure_guild_schema(conn)
    finally:
        conn.close()


def save_state(mode: str, session_key, state: dict, *, guild_id: int, db_path=DB_PATH) -> None:
    """進行中状態を保存する。保存失敗でゲームを止めないよう例外は握る。"""
    try:
        ensure_game_sessions_table(db_path)
        conn = connect(db_path)
        try:
            claim_legacy_data(conn, guild_id)
            conn.execute(
                """
                INSERT INTO game_sessions (mode, session_key, guild_id, state_json, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(mode, session_key) DO UPDATE SET
                    guild_id = excluded.guild_id,
                    state_json = excluded.state_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (mode, str(session_key), int(guild_id), json.dumps(state, ensure_ascii=False)),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("ゲーム状態の保存に失敗しました (mode=%s, key=%s)", mode, session_key)


def load_states(mode: str, guild_id: int | None = None, db_path=DB_PATH) -> list[tuple[str, dict]]:
    """指定モードの保存済み状態を (session_key, state) のリストで返す。"""
    ensure_game_sessions_table(db_path)
    conn = connect(db_path)
    try:
        if guild_id is None:
            rows = conn.execute(
                "SELECT session_key, state_json FROM game_sessions WHERE mode = ? ORDER BY updated_at",
                (mode,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT session_key, state_json FROM game_sessions "
                "WHERE mode = ? AND guild_id = ? ORDER BY updated_at",
                (mode, int(guild_id)),
            ).fetchall()
    finally:
        conn.close()

    states = []
    for session_key, state_json in rows:
        try:
            states.append((session_key, json.loads(state_json)))
        except (TypeError, ValueError):
            logger.exception(
                "保存済みゲーム状態の読み取りに失敗しました (mode=%s, key=%s)",
                mode, session_key,
            )
    return states


def delete_state(mode: str, session_key, db_path=DB_PATH) -> None:
    try:
        ensure_game_sessions_table(db_path)
        conn = connect(db_path)
        try:
            conn.execute(
                "DELETE FROM game_sessions WHERE mode = ? AND session_key = ?",
                (mode, str(session_key)),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("ゲーム状態の削除に失敗しました (mode=%s, key=%s)", mode, session_key)


def int_key_dict(data: dict | None) -> dict:
    """JSON経由で文字列化した整数キーの辞書を戻す。"""
    if not data:
        return {}
    return {int(k): v for k, v in data.items()}


async def resolve_channel(bot, channel_id):
    """IDからチャンネル/スレッドを解決する。取れなければNone。"""
    if not channel_id:
        return None
    channel = bot.get_channel(int(channel_id))
    if channel is not None:
        return channel
    try:
        return await bot.fetch_channel(int(channel_id))
    except Exception:
        return None


async def fetch_panel_message(channel, message_id):
    """パネルメッセージを取得する。取れなければNone。"""
    if channel is None or not message_id:
        return None
    try:
        return await channel.fetch_message(int(message_id))
    except Exception:
        return None
