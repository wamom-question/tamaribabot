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
    calc_team_survivor_rating_gain,
    add_player_points,
    update_points_ranking_board,
)
from database.config_store import get_config_value, set_config_value
from database.guild_scope import guild_id_of
from database.ocr_client import ocr_enabled
from database.ocr_ui import start_ocr_input
from database.game_sessions import (
    delete_state,
    fetch_panel_message,
    int_key_dict,
    load_states,
    resolve_channel,
    save_state,
)

logger = logging.getLogger(__name__)
TEAM_SURVIVOR_MODE = "survivor_team"

DB_PATH = "data/community.db"

team_survivor_games = {}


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


def set_survivor_result_channel_id(guild_id: int, channel_id: int):
    set_config_value(guild_id, "survivor_result_channel_id", str(channel_id))


def get_survivor_result_channel_id(guild_id: int) -> int | None:
    value = get_config_value(guild_id, "survivor_result_channel_id")
    return int(value) if value else None


class TeamSurvivorConfigModal(discord.ui.Modal, title="みんなでタマリバー - 環境設定"):
    start_level = discord.ui.TextInput(label="スタート難易度 (25〜30)", placeholder="例: 27", min_length=1, max_length=2, required=True)
    diff_mode = discord.ui.TextInput(label="選択難易度 (MASTER or MASTER&APPEND)", default="MASTER", min_length=6, max_length=15, required=True)
    threshold_2 = discord.ui.TextInput(label="曲数を2曲に増やす基準難易度", placeholder="例: 29", min_length=1, max_length=2, required=True)
    threshold_3 = discord.ui.TextInput(label="曲数を3曲に増やす基準難易度", placeholder="例: 32", min_length=1, max_length=2, required=True)

    def __init__(self, game_session):
        super().__init__()
        self.game_session = game_session

    async def on_submit(self, interaction: discord.Interaction):
        try:
            s_lvl = parse_base_level(self.start_level.value)
            t2 = parse_base_level(self.threshold_2.value)
            t3 = parse_base_level(self.threshold_3.value)
            d_mode = self.diff_mode.value.strip().upper()
            if not (25 <= s_lvl <= 30):
                raise ValueError("スタート難易度は25〜30の間で指定してください。")
            if "APPEND" in d_mode:
                allowed_diffs, d_name = ["MASTER", "APPEND"], "MASTER ＆ APPEND"
            else:
                allowed_diffs, d_name = ["MASTER"], "MASTER のみ"
        except Exception as e:
            await interaction.response.send_message(f"⚠️ 入力値に誤りがあります: {e}", ephemeral=True)
            return

        self.game_session.temp_config = {
            "start_level": s_lvl,
            "allowed_difficulties": allowed_diffs,
            "diff_name": d_name,
            "threshold_2": t2,
            "threshold_3": t3,
        }
        persist_team_survivor(self.game_session)
        await interaction.response.send_message("🎮 プレイするモードを選択してください：", view=ModeSelectView(self.game_session), ephemeral=True)


class ModeSelectView(discord.ui.View):
    def __init__(self, game_session):
        super().__init__(timeout=180)
        self.game_session = game_session

    @discord.ui.button(label="👤 個人モード", style=discord.ButtonStyle.primary)
    async def solo_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.game_session.config = {**self.game_session.temp_config, "mode_type": "solo"}
        persist_team_survivor(self.game_session)
        await interaction.response.edit_message(content="⚙️ 個人モードでゲームを開始します...", view=None)
        await self.game_session.start_game()

    @discord.ui.button(label="🤝 協力モード (ライフ共有)", style=discord.ButtonStyle.success)
    async def coop_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.game_session.config = {**self.game_session.temp_config, "mode_type": "coop"}
        persist_team_survivor(self.game_session)
        await interaction.response.edit_message(content="⚙️ 協力モード（ライフ共有）でゲームを開始します...", view=None)
        await self.game_session.start_game()


class TeamConfirmResultView(discord.ui.View):
    def __init__(self, game_session, target_user_id: int, round_num: int, good: int, bad: int, miss: int, is_ap: bool = False):
        super().__init__(timeout=180)
        self.game_session = game_session
        self.target_user_id = target_user_id
        self.round_num = round_num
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
        await apply_team_result(
            interaction,
            self.game_session,
            self.target_user_id,
            self.round_num,
            self.good,
            self.bad,
            self.miss,
            self.is_ap,
        )

    @discord.ui.button(label="❌ キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="キャンセルしました。再度「リザルトを入力する」から入力してください。", view=None)


class TeamOtherDetailModal(discord.ui.Modal, title="その他（Good以下）詳細入力"):
    good_input = discord.ui.TextInput(label="Good (任意・空欄は0)", required=False, max_length=6)
    bad_input = discord.ui.TextInput(label="Bad (任意・空欄は0)", required=False, max_length=6)
    miss_input = discord.ui.TextInput(label="Miss (任意・空欄は0)", required=False, max_length=6)

    def __init__(self, game_session, target_user_id: int, round_num: int):
        super().__init__()
        self.game_session = game_session
        self.target_user_id = target_user_id
        self.round_num = round_num

    async def on_submit(self, interaction: discord.Interaction):
        try:
            gd = parse_optional_non_negative_int(self.good_input.value)
            b = parse_optional_non_negative_int(self.bad_input.value)
            m = parse_optional_non_negative_int(self.miss_input.value)
        except ValueError:
            await interaction.response.send_message("⚠️ 0以上の整数を入力してください。", ephemeral=True)
            return
        view = TeamConfirmResultView(self.game_session, self.target_user_id, self.round_num, gd, b, m, False)
        await interaction.response.send_message(
            f"Good: **{gd}** / Bad: **{b}** / Miss: **{m}**\nこのリザルトで間違いないですか？",
            view=view,
            ephemeral=True,
        )


class TeamClearTypeView(discord.ui.View):
    def __init__(self, game_session, target_user_id: int, round_num: int):
        super().__init__(timeout=180)
        self.game_session = game_session
        self.target_user_id = target_user_id
        self.round_num = round_num
        if ocr_enabled():
            ocr_btn = discord.ui.Button(label="📷 画像から入力", style=discord.ButtonStyle.primary, row=1)
            ocr_btn.callback = self.ocr_btn
            self.add_item(ocr_btn)

    async def ocr_btn(self, interaction: discord.Interaction):
        async def on_confirm(inter: discord.Interaction, counts):
            await apply_team_result(
                inter, self.game_session, self.target_user_id, self.round_num,
                counts.good, counts.bad, counts.miss,
                counts.clear_type == "AP",
            )

        async def on_manual(inter: discord.Interaction):
            await inter.response.send_message(
                "クリア種別を選択してください：",
                view=TeamClearTypeView(self.game_session, self.target_user_id, self.round_num),
                ephemeral=True,
            )

        await start_ocr_input(interaction, on_confirm, on_manual)

    @discord.ui.button(label="AP", style=discord.ButtonStyle.success)
    async def ap_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = TeamConfirmResultView(self.game_session, self.target_user_id, self.round_num, 0, 0, 0, True)
        await interaction.response.send_message("APで間違いないですか？", view=view, ephemeral=True)

    @discord.ui.button(label="FC", style=discord.ButtonStyle.primary)
    async def fc_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = TeamConfirmResultView(self.game_session, self.target_user_id, self.round_num, 0, 0, 0, False)
        await interaction.response.send_message("FCで間違いないですか？", view=view, ephemeral=True)

    @discord.ui.button(label="その他", style=discord.ButtonStyle.secondary)
    async def other_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TeamOtherDetailModal(self.game_session, self.target_user_id, self.round_num))


async def apply_team_result(
    interaction: discord.Interaction,
    game_session,
    target_user_id: int,
    round_num: int,
    good: int,
    bad: int,
    miss: int,
    is_ap: bool = False,
):
    round_inputs = game_session.round_inputs_history.setdefault(round_num, {})
    round_inputs[target_user_id] = {"is_ap": is_ap, "good": good, "bad": bad, "miss": miss}

    if round_num == game_session.total_rounds_played:
        game_session.input_results[target_user_id] = round_inputs[target_user_id]
        game_session.input_status[target_user_id] = "入力済み"

    persist_team_survivor(game_session)
    await interaction.response.send_message(
        f"✅ **<@{target_user_id}> のリザルトを確定しました！** (Gd:{good} / B:{bad} / M:{miss})",
        ephemeral=True,
    )
    await game_session.update_panel_message()
    await game_session.check_all_inputs_finished()


class ProxySelectView(discord.ui.View):
    def __init__(self, game_session):
        super().__init__(timeout=180)
        self.game_session = game_session
        options = []
        for uid, data in game_session.participants.items():
            if data.get("retired"):
                continue
            if game_session.config.get("mode_type") == "coop" or (data["life"] > 0 and game_session.input_status.get(uid) == "未入力"):
                if game_session.input_status.get(uid) == "未入力":
                    options.append(discord.SelectOption(label=data["name"][:100], value=str(uid)))
        if options:
            self.select = discord.ui.Select(placeholder="メンバーを選択してください", options=options)
            self.select.callback = self.select_callback
            self.add_item(self.select)

    async def select_callback(self, interaction: discord.Interaction):
        target_uid = int(self.select.values[0])
        await interaction.response.send_message(
            f"<@{target_uid}> のクリア種別を選択してください：",
            view=TeamClearTypeView(self.game_session, target_uid, self.game_session.total_rounds_played),
            ephemeral=True,
        )


def team_survivor_to_state(session: "TeamSurvivorGameSession") -> dict:
    return {
        "host_id": session.host_id,
        "guild_id": session.guild_id,
        "host_name": session.host_name,
        "thread_id": session.thread.id if session.thread is not None else None,
        "participants": session.participants,
        "config": session.config,
        "temp_config": session.temp_config,
        "current_level": session.current_level,
        "current_song_index_in_level": session.current_song_index_in_level,
        "current_songs_for_this_level": session.current_songs_for_this_level,
        "total_rounds_played": session.total_rounds_played,
        "input_results": session.input_results,
        "input_status": session.input_status,
        "round_inputs_history": session.round_inputs_history,
        "played_song_logs": session.played_song_logs,
        "used_songs": list(session.used_songs),
        "shared_life": session.shared_life,
        "max_shared_life": session.max_shared_life,
        "finished": session.finished,
        "setup_message_id": session.setup_message.id if session.setup_message else None,
        "panel_message_id": session.panel_message.id if session.panel_message else None,
    }


def team_survivor_from_state(state: dict, bot, thread, host=None) -> "TeamSurvivorGameSession":
    session = TeamSurvivorGameSession(bot, host, thread)
    session.host_id = state.get("host_id")
    session.guild_id = state.get("guild_id") or guild_id_of(thread)
    session.host_name = state.get("host_name") or session.host_name
    session.participants = int_key_dict(state.get("participants"))
    session.config = state.get("config") or {}
    session.temp_config = state.get("temp_config") or {}
    session.current_level = state.get("current_level", 25)
    session.current_song_index_in_level = state.get("current_song_index_in_level", 1)
    session.current_songs_for_this_level = state.get("current_songs_for_this_level") or []
    session.total_rounds_played = state.get("total_rounds_played", 0)
    session.input_results = int_key_dict(state.get("input_results"))
    session.input_status = int_key_dict(state.get("input_status"))
    session.round_inputs_history = {
        int(r): int_key_dict(inputs)
        for r, inputs in (state.get("round_inputs_history") or {}).items()
    }
    session.played_song_logs = state.get("played_song_logs") or []
    session.used_songs = list(state.get("used_songs") or [])
    session.shared_life = state.get("shared_life", 0)
    session.max_shared_life = state.get("max_shared_life", 0)
    session.finished = bool(state.get("finished"))
    return session


def persist_team_survivor(session: "TeamSurvivorGameSession") -> None:
    if session.thread is None:
        return
    save_state(TEAM_SURVIVOR_MODE, session.thread.id, team_survivor_to_state(session), guild_id=session.guild_id)


def delete_team_survivor_state(session: "TeamSurvivorGameSession") -> None:
    if session.thread is None:
        return
    delete_state(TEAM_SURVIVOR_MODE, session.thread.id)


class TeamSurvivorGameSession:
    def __init__(self, bot: commands.Bot, host, thread: discord.Thread):
        self.bot = bot
        self.host = host
        self.host_id = host.id if host is not None else None
        self.host_name = host.display_name if host is not None else "不明"
        self.thread = thread
        self.guild_id = guild_id_of(thread)
        self.setup_message = None
        self.finished = False
        self.participants = {}
        self.config = {}
        self.temp_config = {}
        self.current_level = 25
        self.current_song_index_in_level = 1
        self.current_songs_for_this_level = []
        self.total_rounds_played = 0
        self.input_results = {}
        self.input_status = {}
        self.round_inputs_history = {}
        self.round_meta_history = {}
        self.round_snapshots = {}
        self.finalized_rounds = set()
        self.played_song_logs: list[dict] = []
        self.panel_message = None
        self.used_songs = []
        self.is_processing_round = False
        self.shared_life = 0
        self.max_shared_life = 0
        self.close_task = None

    def get_active_user_ids(self) -> list:
        if self.config.get("mode_type") == "coop":
            return [uid for uid, d in self.participants.items() if not d.get("retired")]
        return [uid for uid, data in self.participants.items() if not data.get("retired") and data["life"] > 0]

    async def start_game(self):
        self.current_level = self.config["start_level"]
        self.current_song_index_in_level = 1
        self.total_rounds_played = 0
        self.is_processing_round = False
        self.played_song_logs = []
        self.round_inputs_history.clear()
        self.round_meta_history.clear()
        self.round_snapshots.clear()
        self.finalized_rounds.clear()

        if self.config.get("mode_type") == "coop":
            self.max_shared_life = len(self.participants) * 30
            self.shared_life = self.max_shared_life
            for uid in self.participants:
                self.participants[uid]["life"] = self.shared_life
                self.participants[uid]["retired"] = False
        else:
            for uid in self.participants:
                self.participants[uid]["life"] = 30
                self.participants[uid]["eliminated_at"] = None
                self.participants[uid]["eliminated_round"] = 0
                self.participants[uid]["eliminated_level"] = self.config["start_level"]
                self.participants[uid]["retired"] = False

        await self.prepare_next_songs_and_play()

    def get_songs_count_for_level(self, level: int) -> int:
        base_lvl = parse_base_level(level)
        if base_lvl >= self.config["threshold_3"]:
            return 3
        if base_lvl >= self.config["threshold_2"]:
            return 2
        return 1

    def pick_songs(self, level: int, count: int) -> list:
        base_lvl = parse_base_level(level)
        songs_list = []
        if os.path.exists(DB_PATH):
            try:
                conn = sqlite3.connect(DB_PATH)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                diffs = self.config["allowed_difficulties"]
                placeholders = ",".join(["?"] * len(diffs))
                cursor.execute(
                    f"SELECT title, level, difficulty FROM songs WHERE base_level = ? AND difficulty IN ({placeholders})",
                    [base_lvl] + diffs,
                )
                for row in cursor.fetchall():
                    songs_list.append({"title": row["title"], "level": str(row["level"]), "difficulty": row["difficulty"]})
                conn.close()
            except Exception as e:
                print(f"DB Read error: {e}")

        available = [s for s in songs_list if s["title"] not in self.used_songs] or songs_list
        if not available:
            return [
                {"title": f"課題曲(Lv.{level})", "level": str(level), "difficulty": self.config["allowed_difficulties"][0]}
                for _ in range(count)
            ]

        chosen = []
        pool = list(available)
        for _ in range(count):
            if not pool:
                pool = list(available)
            s = random.choice(pool)
            pool.remove(s)
            chosen.append(s)
            self.used_songs.append(s["title"])
        return chosen

    def build_panel_embed(self) -> discord.Embed:
        total_songs_needed = self.get_songs_count_for_level(self.current_level)
        current_song = self.current_songs_for_this_level[self.current_song_index_in_level - 1]
        mode_name = "🤝 協力モード (ライフ共有)" if self.config.get("mode_type") == "coop" else "👤 個人モード"

        embed = discord.Embed(
            title=f"🎵 みんなでタマリバー [{mode_name}] - Lv.{self.current_level} ({self.current_song_index_in_level}/{total_songs_needed}曲目)",
            color=discord.Color.blue()
        )
        embed.add_field(
            name="選出楽曲",
            value=f"**{current_song['title']}** (`{current_song['difficulty']}` Lv.{current_song['level']})",
            inline=False,
        )
        if self.config.get("mode_type") == "coop":
            embed.add_field(name="共有ライフ", value=f"❤️ **{self.shared_life} / {self.max_shared_life}**", inline=False)

        status_lines = []
        for uid, data in self.participants.items():
            if data.get("retired"):
                status_lines.append(f"<@{uid}>: 🏳️ **リタイア済み**")
            elif self.config.get("mode_type") == "solo":
                if data["life"] <= 0:
                    status_lines.append(f"<@{uid}>: 💀 **脱落済み** ({data['eliminated_at']})")
                else:
                    st = self.input_status.get(uid, "未入力")
                    emoji = "✅" if st == "入力済み" else "⏳"
                    status_lines.append(f"<@{uid}> (❤️ {data['life']}): {emoji} **{st}**")
            else:
                st = self.input_status.get(uid, "未入力")
                emoji = "✅" if st == "入力済み" else "⏳"
                status_lines.append(f"<@{uid}>: {emoji} **{st}**")

        embed.add_field(name="📊 入力状況リアルタイムパネル", value="\n".join(status_lines), inline=False)
        return embed

    async def prepare_next_songs_and_play(self):
        total_songs_needed = self.get_songs_count_for_level(self.current_level)
        if self.current_song_index_in_level > total_songs_needed:
            self.current_level += 1
            self.current_song_index_in_level = 1
            total_songs_needed = self.get_songs_count_for_level(self.current_level)

        if self.current_song_index_in_level == 1:
            self.current_songs_for_this_level = self.pick_songs(self.current_level, total_songs_needed)

        self.total_rounds_played += 1
        active_ids = self.get_active_user_ids()
        self.input_results = {}
        self.input_status = {uid: "未入力" for uid in active_ids}
        self.is_processing_round = False

        self.panel_message = await self.thread.send(embed=self.build_panel_embed(), view=TeamGameActionView(self))
        persist_team_survivor(self)

    async def update_panel_message(self):
        if self.panel_message:
            try:
                await self.panel_message.edit(embed=self.build_panel_embed())
            except Exception as e:
                print(f"Panel update error: {e}")

    async def check_all_inputs_finished(self):
        if self.is_processing_round:
            return
        active_ids = self.get_active_user_ids()
        if not active_ids:
            await self.end_coop_game(False, f"{self.current_level}の{self.current_song_index_in_level}曲目")
            return
        if all(self.input_status.get(uid) == "入力済み" for uid in active_ids):
            self.is_processing_round = True
            try:
                await self.process_round_results()
            except Exception as e:
                print(f"process_round_results error: {e}")
                self.is_processing_round = False

    async def process_round_results(self):
        round_num = self.total_rounds_played
        total_songs_needed = self.get_songs_count_for_level(self.current_level)
        current_song = self.current_songs_for_this_level[self.current_song_index_in_level - 1]
        base_lvl = parse_base_level(self.current_level)

        if base_lvl >= self.config["threshold_3"]:
            fc_heal, ap_heal = 10, 15
        elif base_lvl >= self.config["threshold_2"]:
            fc_heal, ap_heal = 5, 10
        else:
            fc_heal, ap_heal = 3, 5

        result_lines = []
        eliminated_this_round = []
        round_miss_total = 0
        record_label = f"{self.current_level}の{self.current_song_index_in_level}曲目"
        is_coop = self.config.get("mode_type") == "coop"

        if is_coop:
            total_heal = 0
            total_damage = 0
            for uid in self.get_active_user_ids():
                res = self.input_results.get(uid, {"is_ap": False, "good": 0, "bad": 0, "miss": 0})
                is_ap = bool(res.get("is_ap", False))
                good, bad, miss = res["good"], res["bad"], res["miss"]
                damage = good + bad + miss
                total_damage += damage
                round_miss_total += damage
                if good == 0 and bad == 0 and miss == 0:
                    heal_v = ap_heal if is_ap else fc_heal
                    total_heal += heal_v
                    result_lines.append(f"<@{uid}>: {'AP' if is_ap else 'FC'}達成 (+{heal_v})")
                else:
                    result_lines.append(f"<@{uid}>: 減少(-{damage})")

            self.shared_life = max(0, min(self.max_shared_life, self.shared_life + total_heal - total_damage))
            self.finalized_rounds.add(round_num)
            self.played_song_logs.append({
                "title": current_song["title"],
                "difficulty": current_song["difficulty"],
                "level": current_song["level"],
                "miss_count": round_miss_total,
            })

            res_embed = discord.Embed(
                title=f"📋 リザルト結果 [協力モード] - Lv.{self.current_level} ({self.current_song_index_in_level}/{total_songs_needed}曲目)",
                description=(
                    f"曲名: **{current_song['title']}**\n総回復: +{total_heal} / 総減少: -{total_damage}\n\n"
                    + "\n".join(result_lines)
                    + f"\n\n共有LIFE: ❤️ **{self.shared_life} / {self.max_shared_life}**"
                ),
                color=discord.Color.green() if self.shared_life > 0 else discord.Color.red()
            )
            await self.thread.send(embed=res_embed)

            if self.shared_life <= 0:
                await self.end_coop_game(False, record_label)
                return
        else:
            for uid, data in self.participants.items():
                if data.get("retired") or data["life"] <= 0:
                    continue
                res = self.input_results.get(uid, {"is_ap": False, "good": 0, "bad": 0, "miss": 0})
                is_ap = bool(res.get("is_ap", False))
                good, bad, miss = res["good"], res["bad"], res["miss"]
                damage = good + bad + miss
                round_miss_total += damage
                heal = (ap_heal if is_ap else fc_heal) if (good == 0 and bad == 0 and miss == 0) else 0

                new_life = max(0, min(30, data["life"] + heal - damage))
                data["life"] = new_life

                if new_life <= 0:
                    data["eliminated_at"] = record_label
                    data["eliminated_round"] = self.total_rounds_played
                    data["eliminated_level"] = base_lvl
                    eliminated_this_round.append(uid)
                    result_lines.append(f"<@{uid}>: 回復(+{heal}) 減少(-{damage}) → LIFE: **0** 💀 **脱落！** ({record_label})")
                else:
                    result_lines.append(f"<@{uid}>: 回復(+{heal}) 減少(-{damage}) → LIFE: **{new_life}** / 30")

            self.finalized_rounds.add(round_num)
            self.played_song_logs.append({
                "title": current_song["title"],
                "difficulty": current_song["difficulty"],
                "level": current_song["level"],
                "miss_count": round_miss_total,
            })

            res_embed = discord.Embed(
                title=f"📋 リザルト結果 [個人モード] - Lv.{self.current_level} ({self.current_song_index_in_level}/{total_songs_needed}曲目)",
                description=f"曲名: **{current_song['title']}**\n\n" + "\n".join(result_lines),
                color=discord.Color.green()
            )
            await self.thread.send(embed=res_embed)

            remaining_active = self.get_active_user_ids()
            if not remaining_active:
                await self.end_solo_game(eliminated_this_round)
                return

            if eliminated_this_round:
                elim_mentions = ", ".join(f"<@{uid}>" for uid in eliminated_this_round)
                alive_mentions = ", ".join(f"<@{uid}>" for uid in remaining_active)
                await self.thread.send(f"💀 {elim_mentions} が脱落しました！\n🔥 生存者（{alive_mentions}）でサバイバルを続行します！")

        self.current_song_index_in_level += 1
        if self.current_song_index_in_level > total_songs_needed:
            self.current_level += 1
            self.current_song_index_in_level = 1

        await asyncio.sleep(2)
        await self.prepare_next_songs_and_play()

    async def end_solo_game(self, winner_ids: list):
        self.finished = True
        persist_team_survivor(self)
        winner_mentions = ", ".join(f"<@{uid}>" for uid in winner_ids) if winner_ids else "なし"
        ranking_lines = self.build_ranking_lines(winner_ids)

        for uid, d in self.participants.items():
            elim_lvl = d.get("eliminated_level") or self.current_level
            gain = calc_team_survivor_rating_gain("solo", elim_lvl)
            add_player_points(self.guild_id, uid, d["name"], gain)
        await update_points_ranking_board(self.bot, self.guild_id)

        embed = discord.Embed(
            title="🏆 みんなでタマリバー 決着！ 🏆",
            description=(
                f"最後まで生き残った **{winner_mentions}** の勝利です！おめでとうございます！🎉\n\n"
                f"⏳ *決着から10分経過後、このスレッドは自動的にクローズされます。*"
            ),
            color=discord.Color.gold()
        )
        embed.add_field(name="📊 最終順位（生き残った順）", value="\n".join(ranking_lines), inline=False)
        await self.thread.send(embed=embed)
        await self.send_public_result("個人モード", winner_mentions, ranking_lines)
        team_survivor_games.pop(self.thread.id, None)
        delete_team_survivor_state(self)
        self.schedule_close()

    async def end_coop_game(self, cleared: bool, record_label: str):
        self.finished = True
        persist_team_survivor(self)
        gain = calc_team_survivor_rating_gain("coop", self.current_level)
        for uid, d in self.participants.items():
            add_player_points(self.guild_id, uid, d["name"], gain)
        await update_points_ranking_board(self.bot, self.guild_id)

        embed = discord.Embed(
            title="💀 協力モード ゲーム終了",
            description=f"到達記録: **{record_label}**\n\n⏳ *決着から10分経過後、このスレッドは自動的にクローズされます。*",
            color=discord.Color.red()
        )
        await self.thread.send(embed=embed)
        await self.send_public_result("協力モード (共有)", "全メンバー", [f"到達地点: {record_label}"])
        team_survivor_games.pop(self.thread.id, None)
        delete_team_survivor_state(self)
        self.schedule_close()

    def build_ranking_lines(self, winner_ids: list) -> list:
        sorted_participants = sorted(self.participants.items(), key=lambda x: x[1]["eliminated_round"], reverse=True)
        lines = []
        current_rank = 1
        prev_round = None
        for idx, (uid, data) in enumerate(sorted_participants):
            if prev_round is not None and data["eliminated_round"] < prev_round:
                current_rank = idx + 1
            prev_round = data["eliminated_round"]
            badge = "👑 **1位 (勝利)**" if uid in winner_ids else f"**{current_rank}位**"
            record_str = "🏳️ リタイア" if data.get("retired") else (data["eliminated_at"] or "記録なし")
            lines.append(f"{badge} <@{uid}> ― **{record_str}**")
        return lines

    def schedule_close(self):
        if self.close_task and not self.close_task.done():
            return

        async def close_later():
            try:
                await asyncio.sleep(600)
                await self.thread.send("⏱️ 決着から10分が経過したため、スレッドをクローズします。")
                await self.thread.edit(archived=True, locked=True)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"みんなでタマリバー スレッドクローズ失敗: {e}")

        self.close_task = asyncio.create_task(close_later())

    async def send_public_result(self, mode_desc: str, winner_text: str, ranking_lines: list):
        result_channel_id = get_survivor_result_channel_id(self.guild_id)
        if not result_channel_id:
            return
        try:
            target_channel = self.bot.get_channel(result_channel_id) or await self.bot.fetch_channel(result_channel_id)
        except Exception:
            return

        songs_text = "\n".join(
            f"{i + 1}. 【{s['difficulty']} {s['level']}】{s['title']} — 失点: **{s['miss_count']}**"
            for i, s in enumerate(self.played_song_logs)
        ) or "なし"

        embed = discord.Embed(title=f"🏆 みんなでタマリバー 結果 [{mode_desc}]", color=discord.Color.gold())
        embed.add_field(name="👑 勝者 / 参加メンバー", value=winner_text, inline=False)
        embed.add_field(name="📊 記録・順位", value="\n".join(ranking_lines), inline=False)
        embed.add_field(name="🎵 プレイ楽曲と失点数", value=songs_text, inline=False)
        embed.set_footer(text=f"ホスト: {self.host_name} / 参加人数: {len(self.participants)}人")
        await target_channel.send(embed=embed)


class TeamGameActionView(discord.ui.View):
    def __init__(self, game_session):
        super().__init__(timeout=None)
        self.game_session = game_session

    @discord.ui.button(label="📝 リザルトを入力する", style=discord.ButtonStyle.primary, emoji="✍️", custom_id="team_survivor_input_btn")
    async def input_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid not in self.game_session.participants:
            await interaction.response.send_message("⚠️ このゲームの参加者ではありません。", ephemeral=True)
            return
        if self.game_session.participants[uid].get("retired"):
            await interaction.response.send_message("⚠️ あなたはすでにリタイアしています。", ephemeral=True)
            return
        if self.game_session.config.get("mode_type") == "solo" and self.game_session.participants[uid]["life"] <= 0:
            await interaction.response.send_message("⚠️ あなたはすでに脱落しているため、リザルト入力は不要です。", ephemeral=True)
            return
        await interaction.response.send_message(
            "クリア種別を選択してください：",
            view=TeamClearTypeView(self.game_session, uid, self.game_session.total_rounds_played),
            ephemeral=True,
        )

    @discord.ui.button(label="🔄 代わりに別の人のリザルトを入力する", style=discord.ButtonStyle.secondary, emoji="👥", custom_id="team_survivor_proxy_btn")
    async def proxy_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = ProxySelectView(self.game_session)
        if not view.children:
            await interaction.response.send_message("⚠️ 現在、未入力のメンバーはいません。", ephemeral=True)
            return
        await interaction.response.send_message("代わりに入力するメンバーを選択してください：", view=view, ephemeral=True)

    @discord.ui.button(label="🏳️ リタイア", style=discord.ButtonStyle.danger, custom_id="team_survivor_retire_btn")
    async def retire_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid not in self.game_session.participants:
            await interaction.response.send_message("⚠️ このゲームの参加者ではありません。", ephemeral=True)
            return
        p_data = self.game_session.participants[uid]
        if p_data.get("retired"):
            await interaction.response.send_message("⚠️ すでにリタイア済みです。", ephemeral=True)
            return

        p_data["retired"] = True
        p_data["eliminated_at"] = "🏳️ リタイア"
        p_data["eliminated_round"] = self.game_session.total_rounds_played
        p_data["eliminated_level"] = parse_base_level(self.game_session.current_level)
        self.game_session.input_status.pop(uid, None)

        persist_team_survivor(self.game_session)
        await interaction.response.send_message("🏳️ リタイアを記録しました。", ephemeral=True)
        await self.game_session.thread.send(f"🏳️ <@{uid}> さんがリタイアしました。")
        await self.game_session.update_panel_message()
        await self.game_session.check_all_inputs_finished()


class TeamSurvivorJoinPanelView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="⚔️ みんなでタマリバーを始める", style=discord.ButtonStyle.success, custom_id="team_survivor_join_btn")
    async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if isinstance(channel, discord.Thread):
            await interaction.response.send_message("⚠️ スレッド内では実行できません。", ephemeral=True)
            return

        thread_name = f"みんなでタマリバー-{interaction.user.display_name}"
        try:
            thread = await channel.create_thread(name=thread_name, type=discord.ChannelType.private_thread, invitable=False)
        except Exception:
            thread = await channel.create_thread(name=thread_name, type=discord.ChannelType.public_thread)

        await thread.add_user(interaction.user)
        session = TeamSurvivorGameSession(self.bot, interaction.user, thread)
        team_survivor_games[thread.id] = session

        await interaction.response.send_message(f"✅ プライベートスレッドを作成しました！ 👉 {thread.mention}", ephemeral=True)
        session.setup_message = await thread.send(
            f"⚔️ **みんなでタマリバーへようこそ！**\n\nホスト: {interaction.user.mention}\n\n"
            "参加されるメンバー全員をこのスレッド内でメンションして呼び出してください！\n"
            "全員のメンションが終わったら、ホストの方が下にある**「参加者確定＆環境設定へ進む」**ボタンを押してください。",
            view=TeamSetupStartView(session, interaction.user.id),
        )
        persist_team_survivor(session)


class SurvivorTeamCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._restored = False

    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(TeamSurvivorJoinPanelView(self.bot))
        if self._restored:
            return
        self._restored = True
        await restore_team_survivors(self.bot)

    @app_commands.command(name="みんなでタマリバー設置", description="みんなでタマリバーの開始パネルを設置します")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup_team_survivor(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="⚔️ みんなでタマリバー（団体戦・協力戦）",
            description="下のボタンからプライベートスレッドを作成し、参加者をメンションして開始してください！",
            color=discord.Color.green(),
        )
        await interaction.response.send_message(embed=embed, view=TeamSurvivorJoinPanelView(self.bot))


class TeamSetupStartView(discord.ui.View):
    def __init__(self, session, host_id):
        super().__init__(timeout=None)
        self.session = session
        self.host_id = host_id

    @discord.ui.button(label="参加者確定＆環境設定へ進む", style=discord.ButtonStyle.success, emoji="🚀", custom_id="team_survivor_confirm_btn")
    async def confirm_participants(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.host_id:
            await interaction.response.send_message("⚠️ 主催者しか操作できません。", ephemeral=True)
            return

        participants_dict = {}
        async for msg in self.session.thread.history(limit=50):
            for user in msg.mentions:
                if not user.bot:
                    participants_dict[user.id] = {
                        "name": user.display_name,
                        "life": 30,
                        "eliminated_at": None,
                        "eliminated_round": 0,
                        "eliminated_level": 25,
                        "retired": False,
                    }

        if not participants_dict:
            await interaction.response.send_message("⚠️ 参加者が検出されませんでした。参加者をメンションしてください。", ephemeral=True)
            return

        self.session.participants = participants_dict
        persist_team_survivor(self.session)
        await interaction.response.send_modal(TeamSurvivorConfigModal(self.session))


async def restore_team_survivors(bot: commands.Bot):
    """保存済みみんなでタマリバーを復元し、現在フェーズのパネルを再登録する。"""
    for session_key, state in load_states(TEAM_SURVIVOR_MODE):
        try:
            if state.get("finished"):
                delete_state(TEAM_SURVIVOR_MODE, session_key)
                continue
            thread = await resolve_channel(bot, state.get("thread_id") or session_key)
            if thread is None:
                logger.warning("みんなでタマリバーの復元を破棄しました（スレッドが見つかりません）: thread_id=%s", session_key)
                delete_state(TEAM_SURVIVOR_MODE, session_key)
                continue
            host = None
            guild = getattr(thread, "guild", None)
            if guild is not None and state.get("host_id"):
                host = guild.get_member(state["host_id"])
            session = team_survivor_from_state(state, bot, thread, host)
            team_survivor_games[thread.id] = session
            note = "♻️ Bot再起動のためみんなでタマリバーを復元しました。古いパネルが反応しない場合はこちらを使ってください。"

            if not session.config or not session.current_songs_for_this_level:
                message = await fetch_panel_message(thread, state.get("setup_message_id"))
                if message is not None:
                    session.setup_message = message
                    bot.add_view(
                        TeamSetupStartView(session, session.host_id), message_id=message.id
                    )
                    await thread.send(note)
                else:
                    session.setup_message = await thread.send(
                        f"{note}\n⚔️ **みんなでタマリバーへようこそ！**\n\nホスト: <@{session.host_id}>\n\n"
                        "参加されるメンバー全員をこのスレッド内でメンションして呼び出してください！\n"
                        "全員のメンションが終わったら、ホストの方が下にある**「参加者確定＆環境設定へ進む」**ボタンを押してください。",
                        view=TeamSetupStartView(session, session.host_id),
                    )
            else:
                message = await fetch_panel_message(thread, state.get("panel_message_id"))
                if message is not None:
                    session.panel_message = message
                    bot.add_view(TeamGameActionView(session), message_id=message.id)
                    try:
                        await message.edit(embed=session.build_panel_embed())
                    except Exception:
                        pass
                    await thread.send(note)
                else:
                    await thread.send(note)
                    session.panel_message = await thread.send(
                        embed=session.build_panel_embed(), view=TeamGameActionView(session)
                    )
                persist_team_survivor(session)
                # 全員入力済みのまま落ちていた場合は集計から再開する
                await session.check_all_inputs_finished()
                continue
            persist_team_survivor(session)
            logger.info("みんなでタマリバーを復元しました: thread_id=%s", thread.id)
        except Exception:
            logger.exception("みんなでタマリバーの復元に失敗しました: thread_id=%s", session_key)


async def setup(bot):
    await bot.add_cog(SurvivorTeamCog(bot))