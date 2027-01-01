import discord
from discord import app_commands
from discord.ext import commands
import logging
import random
import re
import os
import sqlite3
import asyncio
from cogs.competition.rating import (
    calc_survivor_rating_gain,
    add_player_points,
    update_points_ranking_board,
)
from database.guild_scope import claim_legacy_data, ensure_guild_schema, guild_id_of
from database.ocr_client import ocr_enabled
from database.ocr_ui import start_ocr_input
from database.game_sessions import (
    delete_state,
    fetch_panel_message,
    load_states,
    resolve_channel,
    save_state,
)

logger = logging.getLogger(__name__)
SURVIVOR_MODE = "survivor"

DB_PATH = "data/community.db"
AUTO_CLEANUP_SECONDS = 600

survivor_close_tasks: dict[int, asyncio.Task] = {}


def parse_base_level(lvl) -> int:
    m = re.match(r"^(\d+)", str(lvl).strip().replace("＋", "+"))
    return int(m.group(1)) if m else int(lvl)


def parse_optional_non_negative_int(raw_val: str | None) -> int:
    s = (raw_val or "").strip().replace("０", "0").replace("１", "1").replace("２", "2") \
        .replace("３", "3").replace("４", "4").replace("５", "5").replace("６", "6") \
        .replace("７", "7").replace("８", "8").replace("９", "9")
    if s == "":
        return 0
    val = int(s)
    if val < 0:
        raise ValueError("Negative not allowed")
    return val


def cancel_thread_auto_close(thread_id: int):
    task = survivor_close_tasks.pop(thread_id, None)
    if task and not task.done():
        task.cancel()


def schedule_thread_auto_close(thread: discord.Thread, delay: int = AUTO_CLEANUP_SECONDS):
    cancel_thread_auto_close(thread.id)

    async def _close_worker():
        try:
            await asyncio.sleep(delay)
            if not thread.archived:
                await thread.send("⏱️ 終了から10分間操作がなかったため、スレッドをクローズします。")
                await thread.edit(archived=True, locked=True)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"スレッドの自動クローズに失敗しました (thread_id={thread.id}): {e}")
        finally:
            survivor_close_tasks.pop(thread.id, None)

    survivor_close_tasks[thread.id] = asyncio.create_task(_close_worker())


MODE_CONFIGS = {
    "beginner": {
        "name": "初心者モード",
        "level_range": "Lv25～29",
        "initial_life": 20,
        "max_life": 20,
        "offset": 0,
        "allowed_difficulties": ["MASTER"],
        "is_endurance": False
    },
    "intermediate": {
        "name": "中級者モード",
        "level_range": "Lv27～31",
        "initial_life": 20,
        "max_life": 20,
        "offset": 2,
        "allowed_difficulties": ["MASTER"],
        "is_endurance": False
    },
    "advanced": {
        "name": "上級者モード",
        "level_range": "Lv29～33",
        "initial_life": 20,
        "max_life": 20,
        "offset": 4,
        "allowed_difficulties": ["MASTER"],
        "is_endurance": False
    },
    "super": {
        "name": "超タマリバモード",
        "level_range": "Lv31～35",
        "initial_life": 30,
        "max_life": 30,
        "offset": 6,
        "allowed_difficulties": ["MASTER", "APPEND"],
        "is_endurance": False
    },
    "expert_only": {
        "name": "Expert限定モード",
        "level_range": "Lv28～32",
        "initial_life": 15,
        "max_life": 15,
        "offset": 3,
        "allowed_difficulties": ["EXPERT"],
        "is_endurance": False
    },
    "append_beginner": {
        "name": "Append限定初心者モード",
        "level_range": "Lv25～29",
        "initial_life": 20,
        "max_life": 20,
        "offset": 0,
        "allowed_difficulties": ["APPEND"],
        "is_endurance": False
    },
    "append_intermediate": {
        "name": "Append限定中級者モード",
        "level_range": "Lv27～31",
        "initial_life": 20,
        "max_life": 20,
        "offset": 2,
        "allowed_difficulties": ["APPEND"],
        "is_endurance": False
    },
    "append_advanced": {
        "name": "Append限定上級者モード",
        "level_range": "Lv29～33",
        "initial_life": 25,
        "max_life": 25,
        "offset": 4,
        "allowed_difficulties": ["APPEND"],
        "is_endurance": False
    },
    "append_super": {
        "name": "Append限定超タマリバモード",
        "level_range": "Lv31～35",
        "initial_life": 30,
        "max_life": 30,
        "offset": 6,
        "allowed_difficulties": ["APPEND"],
        "is_endurance": False
    },
    "endurance": {
        "name": "耐久モード",
        "initial_life": 30,
        "max_life": 30,
        "is_endurance": True
    }
}

BASE_SONG_LEVELS = {
    1: [25, 26],
    2: [26, 27],
    3: [26, 27],
    4: [27, 28],
    5: [27, 28],
    6: [28, 29],
    7: [29]
}


def init_survivor_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS survivor_records (
            guild_id INTEGER NOT NULL DEFAULT 0,
            user_id INTEGER,
            user_name TEXT,
            mode_key TEXT,
            best_life INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (guild_id, user_id, mode_key)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS endurance_records (
            guild_id INTEGER NOT NULL DEFAULT 0,
            user_id INTEGER,
            user_name TEXT,
            mode_key TEXT,
            max_level INTEGER,
            max_stage INTEGER,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (guild_id, user_id, mode_key)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS survivor_config (
            guild_id INTEGER NOT NULL DEFAULT 0,
            key TEXT NOT NULL,
            value TEXT,
            PRIMARY KEY (guild_id, key)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS survivor_sessions (
            thread_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL DEFAULT 0,
            user_id INTEGER,
            mode_key TEXT,
            current_stage INTEGER,
            life INTEGER,
            used_songs TEXT
        )
    """)
    conn.commit()
    ensure_guild_schema(conn)
    conn.close()


def set_survivor_result_channel_id(guild_id: int, channel_id: int):
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute(
        "INSERT OR REPLACE INTO survivor_config (guild_id, key, value) VALUES (?, 'survivor_result_channel_id', ?)",
        (int(guild_id), str(channel_id)),
    )
    conn.commit()
    conn.close()


def get_survivor_result_channel_id(guild_id: int) -> int | None:
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute(
        "SELECT value FROM survivor_config WHERE guild_id = ? AND key = 'survivor_result_channel_id'",
        (int(guild_id),),
    )
    row = cursor.fetchone()
    conn.close()
    return int(row[0]) if row and row[0] else None


def save_session(guild_id: int, thread_id: int, user_id: int, mode_key: str, current_stage: int, life: int, used_songs: list):
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    used_str = "|||".join(used_songs)
    claim_legacy_data(conn, guild_id)
    cursor.execute("""
        INSERT INTO survivor_sessions (thread_id, guild_id, user_id, mode_key, current_stage, life, used_songs)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(thread_id) DO UPDATE SET
            guild_id = excluded.guild_id,
            user_id = excluded.user_id,
            mode_key = excluded.mode_key,
            current_stage = excluded.current_stage,
            life = excluded.life,
            used_songs = excluded.used_songs
    """, (thread_id, int(guild_id), user_id, mode_key, current_stage, life, used_str))
    conn.commit()
    conn.close()


def delete_session(thread_id: int):
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM survivor_sessions WHERE thread_id = ?", (thread_id,))
    conn.commit()
    conn.close()


def save_clear_record(guild_id: int, user_id: int, user_name: str, mode_key: str, remaining_life: int):
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute(
        "SELECT best_life FROM survivor_records WHERE guild_id = ? AND user_id = ? AND mode_key = ?",
        (int(guild_id), user_id, mode_key)
    )
    row = cursor.fetchone()
    if row is None or remaining_life > row[0]:
        cursor.execute("""
            INSERT INTO survivor_records (guild_id, user_id, user_name, mode_key, best_life, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, user_id, mode_key) DO UPDATE SET
                user_name = excluded.user_name,
                best_life = excluded.best_life,
                updated_at = CURRENT_TIMESTAMP
        """, (int(guild_id), user_id, user_name, mode_key, remaining_life))
    conn.commit()
    conn.close()


def save_endurance_record(guild_id: int, user_id: int, user_name: str, mode_key: str, final_level: int, total_stage: int):
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute(
        "SELECT max_level, max_stage FROM endurance_records WHERE guild_id = ? AND user_id = ? AND mode_key = ?",
        (int(guild_id), user_id, mode_key)
    )
    row = cursor.fetchone()
    is_better = False
    if row is None:
        is_better = True
    else:
        saved_lvl, saved_stage = row
        if total_stage > saved_stage or (total_stage == saved_stage and final_level > saved_lvl):
            is_better = True

    if is_better:
        cursor.execute("""
            INSERT INTO endurance_records (guild_id, user_id, user_name, mode_key, max_level, max_stage, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, user_id, mode_key) DO UPDATE SET
                user_name = excluded.user_name,
                max_level = excluded.max_level,
                max_stage = excluded.max_stage,
                updated_at = CURRENT_TIMESTAMP
        """, (int(guild_id), user_id, user_name, mode_key, final_level, total_stage))
    conn.commit()
    conn.close()


def build_ranking_embed(guild_id: int) -> discord.Embed:
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)

    embed = discord.Embed(
        title="🏆 たまり場サバイバー 歴代TOP3ランキング 🏆",
        description="各モードのクリア時残りLIFE / 耐久モードの最高到達記録（TOP3）です。",
        color=discord.Color.gold()
    )
    medals = ["🥇", "🥈", "🥉"]

    for mode_key, config in MODE_CONFIGS.items():
        if mode_key == "endurance":
            continue
        cursor.execute("""
            SELECT user_id, user_name, best_life
            FROM survivor_records
            WHERE guild_id = ? AND mode_key = ?
            ORDER BY best_life DESC, updated_at ASC
            LIMIT 3
        """, (int(guild_id), mode_key))
        rows = cursor.fetchall()
        if not rows:
            rank_text = "まだクリア者がいません"
        else:
            rank_text = "\n".join(
                f"{medals[idx]} <@{uid}> ― ❤️ **{life}** / {config['max_life']}"
                for idx, (uid, uname, life) in enumerate(rows)
            )
        embed.add_field(name=f"【{config['name']}】", value=rank_text, inline=False)

    endurance_sub_keys = [
        ("endurance_mas_beginner", "耐久 [MAS限定 / 初級者]"),
        ("endurance_mas_intermediate", "耐久 [MAS限定 / 中級者]"),
        ("endurance_mas_advanced", "耐久 [MAS限定 / 上級者]"),
        ("endurance_apd_beginner", "耐久 [APD限定 / 初級者]"),
        ("endurance_apd_intermediate", "耐久 [APD限定 / 中級者]"),
        ("endurance_apd_advanced", "耐久 [APD限定 / 上級者]"),
        ("endurance_mix_beginner", "耐久 [混合 / 初級者]"),
        ("endurance_mix_intermediate", "耐久 [混合 / 中級者]"),
        ("endurance_mix_advanced", "耐久 [混合 / 上級者]"),
    ]
    for sub_key, sub_name in endurance_sub_keys:
        cursor.execute("""
            SELECT user_id, user_name, max_level, max_stage
            FROM endurance_records
            WHERE guild_id = ? AND mode_key = ?
            ORDER BY max_stage DESC, max_level DESC, updated_at ASC
            LIMIT 3
        """, (int(guild_id), sub_key))
        rows = cursor.fetchall()
        if rows:
            lines = [
                f"{medals[idx]} <@{uid}> ― **{stage_num}曲目到達** (Lv.{lvl})"
                for idx, (uid, uname, lvl, stage_num) in enumerate(rows)
            ]
            embed.add_field(name=f"【{sub_name}】", value="\n".join(lines), inline=False)

    conn.close()
    embed.set_footer(text="記録更新時に自動でリアルタイム更新されます")
    return embed


async def update_ranking_board(bot: commands.Bot, guild_id: int):
    init_survivor_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute(
        "SELECT value FROM survivor_config WHERE guild_id = ? AND key = 'ranking_channel_id'",
        (int(guild_id),),
    )
    ch_row = cursor.fetchone()
    cursor.execute(
        "SELECT value FROM survivor_config WHERE guild_id = ? AND key = 'ranking_message_id'",
        (int(guild_id),),
    )
    msg_row = cursor.fetchone()
    conn.close()

    if not ch_row or not msg_row:
        return

    try:
        channel = bot.get_channel(int(ch_row[0])) or await bot.fetch_channel(int(ch_row[0]))
        message = await channel.fetch_message(int(msg_row[0]))
        await message.edit(embed=build_ranking_embed(guild_id))
    except Exception as e:
        print(f"ランキングメッセージの更新に失敗しました: {e}")


class LevelSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.select(
        placeholder="プレイするモードを選択してください",
        custom_id="survivor_level_select",
        options=[
            discord.SelectOption(label="初心者モード (Lv.25～29 / LIFE 20)", value="beginner"),
            discord.SelectOption(label="中級者モード (Lv.27～31 / LIFE 20)", value="intermediate"),
            discord.SelectOption(label="上級者モード (Lv.29～33 / LIFE 20)", value="advanced"),
            discord.SelectOption(label="超タマリバモード (Lv.31～35 / LIFE 30)", value="super"),
            discord.SelectOption(label="Expert限定モード (Lv.28～32 / LIFE 15)", value="expert_only"),
            discord.SelectOption(label="Append限定初心者モード (Lv.25～29 / LIFE 20)", value="append_beginner"),
            discord.SelectOption(label="Append限定中級者モード (Lv.27～31 / LIFE 20)", value="append_intermediate"),
            discord.SelectOption(label="Append限定上級者モード (Lv.29～33 / LIFE 25)", value="append_advanced"),
            discord.SelectOption(label="Append限定超タマリバモード (Lv.31～35 / LIFE 30)", value="append_super"),
            discord.SelectOption(label="耐久モード (無限サバイバル / ルール選択式)", value="endurance"),
        ]
    )
    async def select_callback(self, interaction: discord.Interaction, select: discord.ui.Select):
        mode_key = select.values[0]
        config = MODE_CONFIGS[mode_key]
        channel = interaction.channel

        if not isinstance(channel, discord.Thread):
            thread_name = f"たまり場サバイバー-{interaction.user.display_name}"
            try:
                thread = await channel.create_thread(name=thread_name, type=discord.ChannelType.private_thread, invitable=False)
            except Exception:
                thread = await channel.create_thread(name=thread_name, type=discord.ChannelType.public_thread)
            await thread.add_user(interaction.user)
            cancel_thread_auto_close(thread.id)

            if mode_key == "endurance":
                await interaction.response.send_message(f"✅ プライベートスレッドを作成しました！ 👉 {thread.mention}", ephemeral=True)
                await thread.send(f"<@{interaction.user.id}> さん、耐久モードのルールを選択してください：", view=EnduranceRuleSelectView())
            else:
                game = SurvivorGame(interaction.client, interaction.user, thread, mode_key)
                await interaction.response.send_message(f"✅ モード「{config['name']}」を開始します！ 👉 {thread.mention}", ephemeral=True)
                await game.start_game(interaction)
        else:
            cancel_thread_auto_close(channel.id)
            if mode_key == "endurance":
                await interaction.response.edit_message(content="耐久モードのルールを選択してください：", view=EnduranceRuleSelectView())
            else:
                game = SurvivorGame(interaction.client, interaction.user, channel, mode_key)
                await interaction.response.edit_message(content=f"✅ モード「{config['name']}」を開始します！", view=None)
                await game.start_game(interaction)


class EnduranceRuleSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.select(
        placeholder="1. 難易度制限を選択してください",
        options=[
            discord.SelectOption(label="MASTER限定", value="mas"),
            discord.SelectOption(label="APPEND限定", value="apd"),
            discord.SelectOption(label="混合", value="mix"),
        ]
    )
    async def rule_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        if isinstance(interaction.channel, discord.Thread):
            cancel_thread_auto_close(interaction.channel.id)
        await interaction.response.send_message(
            "次はプレイヤースタイル（難易度モード）を選択してください：",
            view=EnduranceTierSelectView(select.values[0]),
            ephemeral=True,
        )


class EnduranceTierSelectView(discord.ui.View):
    def __init__(self, rule_type: str):
        super().__init__(timeout=300)
        self.rule_type = rule_type

    @discord.ui.select(
        placeholder="2. モード（初級・中級・上級）を選択してください",
        options=[
            discord.SelectOption(label="初級者モード", value="beginner"),
            discord.SelectOption(label="中級者モード", value="intermediate"),
            discord.SelectOption(label="上級者モード", value="advanced"),
        ]
    )
    async def tier_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        tier_type = select.values[0]
        mode_key = f"endurance_{self.rule_type}_{tier_type}"
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.response.send_message("⚠️ スレッド内でのみ選択できます。", ephemeral=True)
            return
        cancel_thread_auto_close(thread.id)
        game = SurvivorGame(interaction.client, interaction.user, thread, mode_key)
        await interaction.response.send_message(f"✅ 「{game.config['name']}」で耐久モードを開始します！", ephemeral=True)
        await game.start_game(interaction)


class RetryView(discord.ui.View):
    def __init__(self, mode_key: str = ""):
        super().__init__(timeout=None)
        self.mode_key = mode_key

    @discord.ui.button(label="同じスレッドでもう一度挑戦する", style=discord.ButtonStyle.green, custom_id="survivor_retry_button")
    async def retry_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.response.send_message("⚠️ スレッド内でのみ使用できます。", ephemeral=True)
            return
        cancel_thread_auto_close(thread.id)
        for item in self.children:
            item.disabled = True
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass
        await interaction.response.send_message("🎮 次にプレイしたい難易度モードを選択してください：", view=LevelSelectView(), ephemeral=True)


class JoinView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="たまり場サバイバーに参加する", style=discord.ButtonStyle.green, custom_id="join_survivor_button")
    async def join_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("🎮 プレイしたい難易度モードを選択してください：", view=LevelSelectView(), ephemeral=True)


class _RestoredUser:
    """復元時にMemberを解決できなかった場合の最小限のユーザー情報。"""

    def __init__(self, user_id: int, display_name: str):
        self.id = user_id
        self.display_name = display_name


def survivor_to_state(game: "SurvivorGame") -> dict:
    return {
        "user_id": game.user_id,
        "guild_id": game.guild_id,
        "user_name": game.user_name,
        "thread_id": game.thread.id if game.thread is not None else None,
        "mode_key": game.mode_key,
        "current_stage": game.current_stage,
        "life": game.life,
        "used_songs": list(game.used_songs),
        "played_song_logs": game.played_song_logs,
        "current_song": game.current_song,
        "current_song_level": game.current_song_level,
        "current_song_diff": game.current_song_diff,
        "stage_message_id": game.stage_message.id if game.stage_message else None,
    }


def survivor_from_state(state: dict, bot, thread, user=None) -> "SurvivorGame":
    if user is None:
        user = _RestoredUser(state["user_id"], state.get("user_name") or f"ID:{state['user_id']}")
    game = SurvivorGame(bot, user, thread, state["mode_key"])
    game.guild_id = state.get("guild_id") or guild_id_of(thread)
    game.current_stage = state.get("current_stage", 1)
    game.life = state.get("life", game.config["initial_life"])
    game.used_songs = list(state.get("used_songs") or [])
    game.played_song_logs = state.get("played_song_logs") or []
    game.current_song = state.get("current_song")
    game.current_song_level = state.get("current_song_level")
    game.current_song_diff = state.get("current_song_diff")
    game.stage_snapshots[game.current_stage] = {
        "life_before": game.life,
        "stage_before": game.current_stage,
        "used_songs_before": list(game.used_songs),
    }
    return game


def persist_survivor(game: "SurvivorGame") -> None:
    if game.thread is None or game.is_finished:
        return
    save_state(SURVIVOR_MODE, game.thread.id, survivor_to_state(game), guild_id=game.guild_id)


def delete_survivor_state(game: "SurvivorGame") -> None:
    if game.thread is None:
        return
    delete_state(SURVIVOR_MODE, game.thread.id)
    delete_session(game.thread.id)


class SurvivorGame:
    def __init__(self, bot: commands.Bot, user, thread: discord.Thread, mode_key: str):
        self.bot = bot
        self.user = user
        self.user_id = user.id if user is not None else None
        self.user_name = user.display_name if user is not None else "不明"
        self.thread = thread
        self.guild_id = guild_id_of(thread)
        self.mode_key = mode_key
        self.is_finished = False
        self.current_song = None
        self.current_song_level = None
        self.current_song_diff = None
        self.stage_message = None

        if mode_key.startswith("endurance_"):
            parts = mode_key.split("_")
            rule_type = parts[1]
            tier_type = parts[2]
            rule_labels = {"mas": "MAS限定", "apd": "APD限定", "mix": "混合"}
            tier_labels = {"beginner": "初級者", "intermediate": "中級者", "advanced": "上級者"}

            self.config = {
                "name": f"耐久モード [{rule_labels[rule_type]} / {tier_labels[tier_type]}]",
                "rule_label": rule_labels[rule_type],
                "tier_label": tier_labels[tier_type],
                "rule_type": rule_type,
                "tier_type": tier_type,
                "offset": 2 if tier_type == "intermediate" else (3 if tier_type == "advanced" else 0),
                "initial_life": 30,
                "max_life": 30,
                "is_endurance": True
            }
        else:
            self.config = MODE_CONFIGS[mode_key]

        self.current_stage = 1
        self.life = self.config["initial_life"]
        self.used_songs = []
        self.played_song_logs: list[dict] = []
        self.stage_snapshots = {}
        self.confirmed_stage_results = {}

    async def start_game(self, interaction: discord.Interaction = None):
        cancel_thread_auto_close(self.thread.id)
        self.is_finished = False
        self.current_stage = 1
        self.life = self.config["initial_life"]
        self.used_songs = []
        self.played_song_logs = []
        self.stage_snapshots.clear()
        self.confirmed_stage_results.clear()
        save_session(self.guild_id, self.thread.id, self.user.id, self.mode_key, self.current_stage, self.life, self.used_songs)
        await self.send_stage_message()

    def get_song_level_and_diff(self):
        if self.config["is_endurance"]:
            stage = self.current_stage
            offset = self.config["offset"]
            rule_type = self.config["rule_type"]

            if rule_type == "mas":
                low, high = (25, 26) if stage <= 2 else ((26, 28) if stage <= 5 else ((29, 30) if stage <= 10 else (29, 31)))
                return random.randint(low + offset, high + offset), "MASTER", stage
            if rule_type == "apd":
                low, high = (24, 25) if stage <= 3 else ((25, 28) if stage <= 7 else (28, 30))
                return random.randint(low + offset, high + offset), "APPEND", stage
            if stage <= 2:
                mas_low, mas_high, apd_low, apd_high = 25, 27, 24, 25
            elif stage <= 5:
                mas_low, mas_high, apd_low, apd_high = 27, 29, 25, 26
            elif stage <= 10:
                mas_low, mas_high, apd_low, apd_high = 29, 30, 26, 28
            else:
                mas_low, mas_high, apd_low, apd_high = 29, 31, 27, 30

            pool = [("MASTER", l) for l in range(mas_low + offset, mas_high + offset + 1)] + \
                   [("APPEND", l) for l in range(apd_low + offset, apd_high + offset + 1)]
            diff, lvl = random.choice(pool)
            return lvl, diff, stage

        base_lvls = BASE_SONG_LEVELS.get(self.current_stage, [25, 25])
        lvl = random.choice(base_lvls) + self.config["offset"]
        diff = random.choice(self.config["allowed_difficulties"])
        return lvl, diff, self.current_stage

    def fetch_random_song(self, level: int, diff: str):
        base_lvl = parse_base_level(level)
        songs = []
        if os.path.exists(DB_PATH):
            try:
                conn = sqlite3.connect(DB_PATH)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT title, level, difficulty FROM songs WHERE base_level = ? AND difficulty = ?", (base_lvl, diff))
                for r in cursor.fetchall():
                    songs.append({"title": r["title"], "level": str(r["level"]), "difficulty": r["difficulty"]})
                conn.close()
            except Exception as e:
                print(f"DB read error in survivor.py: {e}")

        available = [s for s in songs if s["title"] not in self.used_songs] or songs
        if not available:
            return {"title": f"課題曲(Lv.{level})", "level": str(level), "difficulty": diff}

        song = random.choice(available)
        self.used_songs.append(song["title"])
        return song

    async def send_stage_message(self):
        stage_num = self.current_stage
        self.stage_snapshots[stage_num] = {
            "life_before": self.life,
            "stage_before": self.current_stage,
            "used_songs_before": list(self.used_songs),
        }

        lvl, diff, _ = self.get_song_level_and_diff()
        song = self.fetch_random_song(lvl, diff)
        self.current_song = song
        self.current_song_level = lvl
        self.current_song_diff = diff
        self.stage_message = await self.thread.send(
            embed=self.build_stage_embed(song, stage_num),
            view=StageActionView(self, song, lvl, diff, stage_num),
        )
        persist_survivor(self)

    def build_stage_embed(self, song: dict, stage_num: int) -> discord.Embed:
        stage_title = f"耐久 {stage_num}曲目" if self.config["is_endurance"] else f"ステージ {stage_num}"
        return discord.Embed(
            title=f"🎮 たまり場サバイバー - {self.config['name']}",
            description=(
                f"**{stage_title}**\n\n"
                f"楽曲: **{song['title']}**\n"
                f"難易度: **{song['difficulty']} (Lv.{song['level']})**\n\n"
                f"現在のLIFE: ❤️ **{self.life} / {self.config['max_life']}**"
            ),
            color=discord.Color.blue()
        )


class SurvivorConfirmResultView(discord.ui.View):
    def __init__(
        self,
        game: SurvivorGame,
        song: dict,
        song_level,
        song_diff: str,
        total_stage_num: int,
        good: int,
        bad: int,
        miss: int,
        is_ap: bool = False,
    ):
        super().__init__(timeout=180)
        self.game = game
        self.song = song
        self.song_level = song_level
        self.song_diff = song_diff
        self.total_stage_num = total_stage_num
        self.good = good
        self.bad = bad
        self.miss = miss
        self.is_ap = is_ap

    @discord.ui.button(label="✅ はい、確定する", style=discord.ButtonStyle.success)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass
        await apply_survivor_result(
            interaction,
            self.game,
            self.song,
            self.song_level,
            self.song_diff,
            self.total_stage_num,
            self.good,
            self.bad,
            self.miss,
            self.is_ap,
        )

    @discord.ui.button(label="❌ キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="キャンセルしました。再度「リザルトを入力する」から入力してください。", view=None)


class SurvivorOtherModal(discord.ui.Modal, title="その他（Good以下）詳細入力"):
    good_input = discord.ui.TextInput(label="Good (任意・空欄は0)", required=False, max_length=6)
    bad_input = discord.ui.TextInput(label="Bad (任意・空欄は0)", required=False, max_length=6)
    miss_input = discord.ui.TextInput(label="Miss (任意・空欄は0)", required=False, max_length=6)

    def __init__(self, game: SurvivorGame, song: dict, song_level, song_diff: str, total_stage_num: int):
        super().__init__()
        self.game = game
        self.song = song
        self.song_level = song_level
        self.song_diff = song_diff
        self.total_stage_num = total_stage_num

    async def on_submit(self, interaction: discord.Interaction):
        try:
            gd = parse_optional_non_negative_int(self.good_input.value)
            b = parse_optional_non_negative_int(self.bad_input.value)
            m = parse_optional_non_negative_int(self.miss_input.value)
        except ValueError:
            await interaction.response.send_message("⚠️ 0以上の整数を入力してください。", ephemeral=True)
            return
        view = SurvivorConfirmResultView(
            self.game, self.song, self.song_level, self.song_diff, self.total_stage_num, gd, b, m, False
        )
        await interaction.response.send_message(
            f"Good: **{gd}** / Bad: **{b}** / Miss: **{m}**\nこのリザルトで間違いないですか？",
            view=view,
            ephemeral=True,
        )


class SurvivorCategorySelectView(discord.ui.View):
    def __init__(self, game: SurvivorGame, song: dict, song_level, song_diff: str, total_stage_num: int):
        super().__init__(timeout=180)
        self.game = game
        self.song = song
        self.song_level = song_level
        self.song_diff = song_diff
        self.total_stage_num = total_stage_num
        if ocr_enabled():
            ocr_btn = discord.ui.Button(label="📷 画像から入力", style=discord.ButtonStyle.primary, row=1)
            ocr_btn.callback = self.ocr_btn
            self.add_item(ocr_btn)

    async def ocr_btn(self, interaction: discord.Interaction):
        async def on_confirm(inter: discord.Interaction, counts):
            await apply_survivor_result(
                inter, self.game, self.song, self.song_level, self.song_diff,
                self.total_stage_num, counts.good, counts.bad, counts.miss,
                counts.clear_type == "AP",
            )

        async def on_manual(inter: discord.Interaction):
            await inter.response.send_message(
                "クリア種別を選択してください：",
                view=SurvivorCategorySelectView(
                    self.game, self.song, self.song_level, self.song_diff, self.total_stage_num
                ),
                ephemeral=True,
            )

        await start_ocr_input(interaction, on_confirm, on_manual)

    @discord.ui.button(label="AP", style=discord.ButtonStyle.success)
    async def ap_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = SurvivorConfirmResultView(
            self.game, self.song, self.song_level, self.song_diff, self.total_stage_num, 0, 0, 0, True
        )
        await interaction.response.send_message("APで間違いないですか？", view=view, ephemeral=True)

    @discord.ui.button(label="FC", style=discord.ButtonStyle.primary)
    async def fc_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = SurvivorConfirmResultView(
            self.game, self.song, self.song_level, self.song_diff, self.total_stage_num, 0, 0, 0, False
        )
        await interaction.response.send_message("FCで間違いないですか？", view=view, ephemeral=True)

    @discord.ui.button(label="その他", style=discord.ButtonStyle.secondary)
    async def other_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SurvivorOtherModal(self.game, self.song, self.song_level, self.song_diff, self.total_stage_num))


async def apply_survivor_result(
    interaction: discord.Interaction,
    game: SurvivorGame,
    song: dict,
    song_level,
    song_diff: str,
    total_stage_num: int,
    good: int,
    bad: int,
    miss: int,
    is_ap: bool = False,
):
    snap = game.stage_snapshots.get(total_stage_num)
    base_life = snap["life_before"] if snap else game.life
    damage = good + bad + miss
    heal = 0

    if good == 0 and bad == 0 and miss == 0:
        heal = 5 if is_ap else 3

    new_life = max(0, min(game.config["max_life"], base_life + heal - damage))
    game.life = new_life

    game.played_song_logs.append({
        "title": song["title"],
        "difficulty": song_diff,
        "level": song["level"],
        "miss_count": damage,
    })

    await interaction.response.send_message(
        f"✅ **リザルト確定！** 回復: +{heal} / 失点(減少): -{damage} → 現在LIFE: ❤️ **{game.life} / {game.config['max_life']}**",
        ephemeral=True,
    )

    if game.is_finished:
        return

    if game.life <= 0:
        game.is_finished = True
        delete_survivor_state(game)
        endured_songs = max(0, total_stage_num - 1) if game.config["is_endurance"] else 0

        if game.config["is_endurance"]:
            save_endurance_record(game.guild_id, game.user.id, game.user.display_name, game.mode_key, parse_base_level(song_level), total_stage_num)
            await update_ranking_board(game.bot, game.guild_id)
            await game.thread.send(
                f"💀 **ゲームオーバー！**\n<@{game.user.id}> さんは **{total_stage_num}曲目** ({song_diff} Lv.{song_level}) でLIFEが0になりました……。",
                view=RetryView(game.mode_key),
            )
        else:
            await game.thread.send(
                f"💀 **ゲームオーバー！**\n<@{game.user.id}> さんは **ステージ {total_stage_num}** ({song_diff} Lv.{song_level}) でLIFEが0になりました……。",
                view=RetryView(game.mode_key),
            )

        await send_survivor_result(game, False, song_level, song_diff, total_stage_num, endured_songs)
        schedule_thread_auto_close(game.thread)
        return

    if not game.config["is_endurance"] and game.current_stage >= 7:
        game.is_finished = True
        delete_survivor_state(game)
        save_clear_record(game.guild_id, game.user.id, game.user.display_name, game.mode_key, game.life)
        await update_ranking_board(game.bot, game.guild_id)
        await game.thread.send(
            f"🏆 **全ステージクリアおめでとうございます！**\n<@{game.user.id}> さんは全7ステージを生存しました！ 残りLIFE: ❤️ **{game.life}**",
            view=RetryView(game.mode_key),
        )
        await send_survivor_result(game, True, song_level, song_diff, total_stage_num, 0)
        schedule_thread_auto_close(game.thread)
        return

    game.current_stage += 1
    save_session(game.guild_id, game.thread.id, game.user.id, game.mode_key, game.current_stage, game.life, game.used_songs)
    await game.send_stage_message()


async def send_survivor_result(game: SurvivorGame, cleared: bool, final_level, final_diff: str, total_stage: int, endured_songs: int):
    gain = calc_survivor_rating_gain(
        game.mode_key,
        life=game.life,
        max_life=game.config["max_life"],
        endured_songs=endured_songs,
    )
    new_pts, _ = add_player_points(game.guild_id, game.user.id, game.user.display_name, gain)
    await update_points_ranking_board(game.bot, game.guild_id)

    songs_list_text = "\n".join(
        f"{idx + 1}. 【{s['difficulty']} {s['level']}】{s['title']} — 失点: **{s['miss_count']}**"
        for idx, s in enumerate(game.played_song_logs)
    ) or "なし"

    result_channel_id = get_survivor_result_channel_id(game.guild_id)
    if not result_channel_id:
        return
    try:
        channel = game.bot.get_channel(result_channel_id) or await game.bot.fetch_channel(result_channel_id)
    except Exception:
        return

    if game.config["is_endurance"]:
        embed = discord.Embed(title="📊 たまり場サバイバー 耐久リザルト", color=discord.Color.red())
        embed.add_field(name="プレイヤー名", value=f"<@{game.user.id}> ({game.user.display_name})", inline=False)
        embed.add_field(name="ルール区分", value=game.config["rule_label"], inline=True)
        embed.add_field(name="難易度モード", value=game.config["tier_label"], inline=True)
        embed.add_field(name="LIFE0になった難易度", value=f"{final_diff} Lv.{final_level}", inline=False)
        embed.add_field(name="🎵 プレイ楽曲と失点数", value=songs_list_text, inline=False)
        embed.add_field(name="✨ たまり場ポイント", value=f"**+{gain:.2f} pts**（現在: **{new_pts:.2f} pts**）", inline=False)
        await channel.send(embed=embed)
    else:
        status_text = f"🏆 **クリア達成！** (残りLIFE: ❤️ {game.life})" if cleared else f"💀 **ゲームオーバー** (ステージ {total_stage}で敗退)"
        embed = discord.Embed(
            title=f"📊 たまり場サバイバー結果 - {game.config['name']}",
            description=f"プレイヤー: <@{game.user.id}>\n結果: {status_text}\n挑戦モード: {game.config['name']}",
            color=discord.Color.gold() if cleared else discord.Color.red(),
        )
        embed.add_field(name="🎵 プレイ楽曲と失点数", value=songs_list_text, inline=False)
        embed.add_field(name="✨ たまり場ポイント", value=f"**+{gain:.2f} pts**（現在: **{new_pts:.2f} pts**）", inline=False)
        await channel.send(embed=embed)


class StageActionView(discord.ui.View):
    def __init__(self, game: SurvivorGame, song: dict, song_level, song_diff: str, total_stage_num: int):
        super().__init__(timeout=None)
        self.game = game
        self.song = song
        self.song_level = song_level
        self.song_diff = song_diff
        self.total_stage_num = total_stage_num

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="📝 リザルトを入力する", style=discord.ButtonStyle.primary, emoji="✍️", custom_id="survivor_stage_input_btn")
    async def input_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.game.user.id:
            await interaction.response.send_message("⚠️ 挑戦中のプレイヤー本人のみ操作できます。", ephemeral=True)
            return
        await interaction.response.send_message(
            "クリア種別を選択してください：",
            view=SurvivorCategorySelectView(self.game, self.song, self.song_level, self.song_diff, self.total_stage_num),
            ephemeral=True,
        )

    @discord.ui.button(label="🔄 リトライ", style=discord.ButtonStyle.secondary, custom_id="survivor_stage_retry_btn")
    async def retry_same_mode_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.game.user.id:
            await interaction.response.send_message("⚠️ 挑戦中のプレイヤー本人のみ操作できます。", ephemeral=True)
            return
        if self.game.is_finished:
            await interaction.response.send_message("⚠️ この挑戦はすでに終了しています。", ephemeral=True)
            return
        self.game.is_finished = True
        self._disable_all()
        await interaction.response.edit_message(view=self)
        delete_survivor_state(self.game)
        cancel_thread_auto_close(self.game.thread.id)
        new_game = SurvivorGame(self.game.bot, interaction.user, self.game.thread, self.game.mode_key)
        await new_game.start_game(interaction)

    @discord.ui.button(label="🏳️ リタイア", style=discord.ButtonStyle.danger, custom_id="survivor_stage_retire_btn")
    async def retire_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.game.user.id:
            await interaction.response.send_message("⚠️ 挑戦中のプレイヤー本人のみ操作できます。", ephemeral=True)
            return
        if self.game.is_finished:
            await interaction.response.send_message("⚠️ この挑戦はすでに終了しています。", ephemeral=True)
            return
        self.game.is_finished = True
        self._disable_all()
        await interaction.response.edit_message(view=self)
        delete_survivor_state(self.game)
        await self.game.thread.send(
            f"🏳️ **リタイアしました。**\n<@{self.game.user.id}> さんは **{self.game.config['name']}** を途中で終了しました。",
            view=RetryView(self.game.mode_key),
        )
        schedule_thread_auto_close(self.game.thread)


class SurvivorCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._restored = False

    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(JoinView())
        self.bot.add_view(LevelSelectView())
        self.bot.add_view(RetryView())
        if self._restored:
            return
        self._restored = True
        await restore_survivors(self.bot)

    @app_commands.command(name="サバイバー結果チャンネル設定", description="サバイバー / みんなでタマリバーの結果送信チャンネルを登録します")
    @app_commands.describe(チャンネル="結果を送信するチャンネル（省略時はこのチャンネル）")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def set_survivor_result_channel(self, interaction: discord.Interaction, チャンネル: discord.TextChannel | discord.Thread | None = None):
        target = チャンネル or interaction.channel
        set_survivor_result_channel_id(interaction.guild_id, target.id)
        await interaction.response.send_message(
            f"✅ サバイバーの結果送信チャンネルを {target.mention} に登録しました。",
            ephemeral=True,
        )

    @app_commands.command(name="サバイバーパネル設置", description="たまり場サバイバーの参加パネルを設置します")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup_survivor(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🎮 たまり場サバイバーへようこそ！",
            description="下のボタンを押すと、挑戦する難易度モードを選択してサバイバルゲームを開始できます！",
            color=discord.Color.blue()
        )
        await interaction.response.send_message(embed=embed, view=JoinView())

    @app_commands.command(name="サバイバーランキング設置", description="たまり場サバイバー歴代TOP3ランキングボードを設置します")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup_survivor_ranking(self, interaction: discord.Interaction):
        init_survivor_db()
        embed = build_ranking_embed(interaction.guild_id)
        await interaction.response.send_message(embed=embed)
        msg = await interaction.original_response()
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        claim_legacy_data(conn, interaction.guild_id)
        cursor.execute("INSERT OR REPLACE INTO survivor_config (guild_id, key, value) VALUES (?, 'ranking_channel_id', ?)", (int(interaction.guild_id), str(interaction.channel_id)))
        cursor.execute("INSERT OR REPLACE INTO survivor_config (guild_id, key, value) VALUES (?, 'ranking_message_id', ?)", (int(interaction.guild_id), str(msg.id)))
        conn.commit()
        conn.close()


async def restore_survivors(bot: commands.Bot):
    """保存済みサバイバー個人セッションを復元し、ステージパネルを再登録する。"""
    for session_key, state in load_states(SURVIVOR_MODE):
        try:
            thread = await resolve_channel(bot, state.get("thread_id") or session_key)
            if thread is None:
                logger.warning("サバイバーの復元を破棄しました（スレッドが見つかりません）: thread_id=%s", session_key)
                delete_state(SURVIVOR_MODE, session_key)
                continue
            if not state.get("current_song"):
                logger.warning("サバイバーの復元を破棄しました（課題曲がありません）: thread_id=%s", session_key)
                delete_state(SURVIVOR_MODE, session_key)
                continue
            user = None
            guild = getattr(thread, "guild", None)
            if guild is not None and state.get("user_id"):
                user = guild.get_member(state["user_id"])
            game = survivor_from_state(state, bot, thread, user)
            cancel_thread_auto_close(thread.id)
            note = "♻️ Bot再起動のためたまり場サバイバーを復元しました。古いパネルが反応しない場合はこちらを使ってください。"
            view = StageActionView(
                game,
                game.current_song,
                game.current_song_level,
                game.current_song_diff,
                game.current_stage,
            )
            message = await fetch_panel_message(thread, state.get("stage_message_id"))
            if message is not None:
                game.stage_message = message
                bot.add_view(view, message_id=message.id)
                try:
                    await message.edit(embed=game.build_stage_embed(game.current_song, game.current_stage))
                except Exception:
                    pass
                await thread.send(note)
            else:
                await thread.send(note)
                game.stage_message = await thread.send(
                    embed=game.build_stage_embed(game.current_song, game.current_stage),
                    view=view,
                )
            persist_survivor(game)
            logger.info("サバイバーを復元しました: thread_id=%s", thread.id)
        except Exception:
            logger.exception("サバイバーの復元に失敗しました: thread_id=%s", session_key)


async def setup(bot):
    await bot.add_cog(SurvivorCog(bot))