import asyncio
import random
import re
import sqlite3
import discord
from discord import app_commands
from discord.ext import commands
from database.database import DB_PATH, search_songs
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
from cogs.competition.rating import calc_match_points_gains, add_player_points

AUTO_CLOSE_SECONDS = 600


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


def set_match_result_channel_id(guild_id: int, channel_id: int):
    set_config_value(guild_id, "match_result_channel_id", str(channel_id))


def get_match_result_channel_id(guild_id: int) -> int | None:
    value = get_config_value(guild_id, "match_result_channel_id")
    return int(value) if value else None


def collect_unique_match_songs(match: "MatchData") -> list[dict]:
    """両チームの選曲から重複曲（同名曲）を1曲としてまとめたリストを返す"""
    unique_songs: list[dict] = []
    seen_titles: set[str] = set()
    for song in match.team_a_songs + match.team_b_songs:
        title = song["title"]
        if title not in seen_titles:
            seen_titles.add(title)
            unique_songs.append(dict(song))
    return unique_songs


async def _safe_edit_message(message: discord.Message | None, **kwargs) -> bool:
    """メッセージ編集を安全に行い、失敗しても後続処理を止めない"""
    if message is None:
        return False
    try:
        await message.edit(**kwargs)
        return True
    except discord.NotFound:
        return False
    except Exception as e:
        print(f"対抗戦メッセージ更新エラー: {e}")
        return False


def cancel_match_thread_close(match: "MatchData"):
    if match.close_task and not match.close_task.done():
        match.close_task.cancel()
    match.close_task = None


def schedule_match_thread_close(
    match: "MatchData",
    thread: discord.Thread | None,
    delay: int = AUTO_CLOSE_SECONDS,
):
    if not isinstance(thread, discord.Thread):
        return
    cancel_match_thread_close(match)

    async def close_thread_after_delay(target_thread: discord.Thread):
        try:
            await asyncio.sleep(delay)
            if not target_thread.archived:
                await target_thread.send("⏱️ 対抗戦の終了から10分が経過したため、スレッドをクローズします。")
                await target_thread.edit(archived=True, locked=True)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"対抗戦スレッドのクローズに失敗しました: {e}")
        finally:
            if match.close_task is asyncio.current_task():
                match.close_task = None

    match.close_task = asyncio.create_task(close_thread_after_delay(thread))


class MatchData:
    def __init__(self, host_id, participants, thread: discord.Thread | None = None, guild_id: int = 0):
        self.match_id = None
        self.guild_id = guild_id or guild_id_of(thread)
        self.host_id = host_id
        self.participants = participants
        self.thread = thread
        self.control_message = None
        self.team_a = []
        self.team_b = []
        self.songs_per_team = 3
        self.ban_count = 1
        self.min_level = 1
        self.max_level = 37
        self.allowed_difficulties = ["EXPERT", "MASTER", "APPEND"]
        self.handicaps = {}

        self.team_a_songs = []
        self.team_b_songs = []
        self.song_select_message = None
        self.select_lock = asyncio.Lock()

        self.all_songs = []
        self.banned_songs = []
        self.team_a_bans = []
        self.team_b_bans = []
        self.ban_select_messages = {}
        self.ban_status_message = None

        self.selected_songs = []
        self.current_round = 1
        self.round_scores = {}
        self.advancing_rounds = set()
        self.sent_score_panels = set()

        self.temp_user_scores = {}
        self.score_panel_messages = {}
        self.score_confirm_messages = {}
        self.score_confirm_views = {}

        self.finalizing_rounds = set()
        self.final_score_a = 0
        self.final_score_b = 0
        self.started = False
        self.finished = False
        self.confirmed_users = {}
        self.close_task = None


# ==========================================
# 永続化（Bot再起動後の復元）
# ==========================================
MATCH_MODE = "match"


def _message_id(message) -> int | None:
    return message.id if message is not None else None


def match_to_state(match: MatchData) -> dict:
    return {
        "match_id": match.match_id,
        "guild_id": match.guild_id or guild_id_of(match.thread),
        "host_id": match.host_id,
        "participants": list(match.participants),
        "thread_id": match.thread.id if match.thread is not None else None,
        "team_a": list(match.team_a),
        "team_b": list(match.team_b),
        "songs_per_team": match.songs_per_team,
        "ban_count": match.ban_count,
        "min_level": match.min_level,
        "max_level": match.max_level,
        "allowed_difficulties": list(match.allowed_difficulties),
        "handicaps": dict(match.handicaps),
        "team_a_songs": match.team_a_songs,
        "team_b_songs": match.team_b_songs,
        "all_songs": match.all_songs,
        "banned_songs": list(match.banned_songs),
        "team_a_bans": list(match.team_a_bans),
        "team_b_bans": list(match.team_b_bans),
        "selected_songs": match.selected_songs,
        "current_round": match.current_round,
        "round_scores": match.round_scores,
        "temp_user_scores": match.temp_user_scores,
        "final_score_a": match.final_score_a,
        "final_score_b": match.final_score_b,
        "started": match.started,
        "finished": match.finished,
        "confirmed_users": {r: sorted(uids) for r, uids in match.confirmed_users.items()},
        "panel_ids": {
            "control": _message_id(match.control_message),
            "song_select": _message_id(match.song_select_message),
            "ban_status": _message_id(match.ban_status_message),
            "score_panel": {r: _message_id(m) for r, m in match.score_panel_messages.items()},
            "score_confirm": {r: _message_id(m) for r, m in match.score_confirm_messages.items()},
        },
    }


def match_from_state(state: dict) -> MatchData:
    match = MatchData(host_id=state["host_id"], participants=list(state["participants"]))
    match.match_id = state.get("match_id")
    match.guild_id = state.get("guild_id") or 0
    match.team_a = list(state.get("team_a") or [])
    match.team_b = list(state.get("team_b") or [])
    match.songs_per_team = state.get("songs_per_team", 3)
    match.ban_count = state.get("ban_count", 1)
    match.min_level = state.get("min_level", 1)
    match.max_level = state.get("max_level", 37)
    match.allowed_difficulties = list(state.get("allowed_difficulties") or ["EXPERT", "MASTER", "APPEND"])
    match.handicaps = int_key_dict(state.get("handicaps"))
    match.team_a_songs = state.get("team_a_songs") or []
    match.team_b_songs = state.get("team_b_songs") or []
    match.all_songs = state.get("all_songs") or []
    match.banned_songs = list(state.get("banned_songs") or [])
    match.team_a_bans = list(state.get("team_a_bans") or [])
    match.team_b_bans = list(state.get("team_b_bans") or [])
    match.selected_songs = state.get("selected_songs") or []
    match.current_round = state.get("current_round", 1)
    match.round_scores = {
        int(r): {
            "song": data["song"],
            "team_a_results": int_key_dict(data.get("team_a_results")),
            "team_b_results": int_key_dict(data.get("team_b_results")),
        }
        for r, data in (state.get("round_scores") or {}).items()
    }
    match.temp_user_scores = {
        int(r): int_key_dict(inputs)
        for r, inputs in (state.get("temp_user_scores") or {}).items()
    }
    match.final_score_a = state.get("final_score_a", 0)
    match.final_score_b = state.get("final_score_b", 0)
    match.started = bool(state.get("started"))
    match.finished = bool(state.get("finished"))
    match.confirmed_users = {
        int(r): set(uids) for r, uids in (state.get("confirmed_users") or {}).items()
    }
    match.sent_score_panels = {int(r) for r in (state.get("panel_ids") or {}).get("score_panel") or {}}
    return match


def persist_match(match: MatchData) -> None:
    if match.match_id is None:
        return
    save_state(MATCH_MODE, match.match_id, match_to_state(match), guild_id=match.guild_id or guild_id_of(match.thread))


def delete_match_state(match: MatchData) -> None:
    if match.match_id is None:
        return
    delete_state(MATCH_MODE, match.match_id)


class MatchCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.matches = {}
        self._restored = False

    @commands.Cog.listener()
    async def on_ready(self):
        if self._restored:
            return
        self._restored = True
        await restore_matches(self)

    @app_commands.command(name="対抗戦結果チャンネル設定", description="対抗戦の最終結果送信チャンネルを登録します")
    @app_commands.describe(チャンネル="結果を送信するチャンネル（省略時はこのチャンネル）")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def set_match_result_channel(self, interaction: discord.Interaction, チャンネル: discord.TextChannel | discord.Thread | None = None):
        target = チャンネル or interaction.channel
        set_match_result_channel_id(interaction.guild_id, target.id)
        await interaction.response.send_message(
            f"✅ 対抗戦の最終結果送信チャンネルを {target.mention} に登録しました。",
            ephemeral=True,
        )


# ==========================================
# 1. 選曲フェーズ（チーム単位・リアルタイム表示）
# ==========================================
def build_song_select_embed(match: MatchData) -> discord.Embed:
    team_a_mentions = ", ".join(f"<@{uid}>" for uid in match.team_a)
    team_b_mentions = ", ".join(f"<@{uid}>" for uid in match.team_b)

    handicap_lines = [
        f"・<@{uid}>: **+{pts} pt**"
        for uid, pts in match.handicaps.items()
        if pts > 0
    ]
    handicap_text = "\n".join(handicap_lines) if handicap_lines else "なし"

    count_a = len(match.team_a_songs)
    count_b = len(match.team_b_songs)
    target = match.songs_per_team

    unique_songs = collect_unique_match_songs(match)
    overlap_count = (count_a + count_b) - len(unique_songs)
    overlap_note = f"（両チーム被り {overlap_count}曲 を1曲として集計：合計 **{len(unique_songs)}曲**）" if overlap_count > 0 else f"（合計 **{len(unique_songs)}曲**）"

    status_a = "✅ 完了" if count_a >= target else "⏳ 選曲中"
    status_b = "✅ 完了" if count_b >= target else "⏳ 選曲中"

    embed = discord.Embed(
        title="⚔️ 対抗戦のルール＆チームが決定しました！",
        description="各チームのメンバーは下の **🎵 曲選択** ボタンから、チーム枠分の曲を登録してください！",
        color=discord.Color.green(),
    )
    embed.add_field(name=f"🔴 TEAM A ({len(match.team_a)}人)", value=team_a_mentions, inline=False)
    embed.add_field(name=f"🔵 TEAM B ({len(match.team_b)}人)", value=team_b_mentions, inline=False)
    embed.add_field(
        name="⚙️ 設定ルール",
        value=(
            f"🎵 チームごとの選曲数: **{target}曲**\n"
            f"🚫 チームごとのBAN数: **{match.ban_count}曲**\n"
            f"📊 レベル制限: **LV {match.min_level} 〜 {match.max_level}**\n"
            f"🎼 対象難易度: **{', '.join(match.allowed_difficulties)}**"
        ),
        inline=False,
    )
    embed.add_field(name="⚖️ ハンデ設定", value=handicap_text, inline=False)
    embed.add_field(
        name="📊 選曲状況（リアルタイム）",
        value=(
            f"🔴 TEAM A：**{count_a}/{target}曲選曲済み** ({status_a})\n"
            f"🔵 TEAM B：**{count_b}/{target}曲選曲済み** ({status_b})\n"
            f"🎶 候補曲数：{overlap_note}"
        ),
        inline=False,
    )
    return embed


class ChooseSongPhaseView(discord.ui.View):
    def __init__(self, match: MatchData):
        super().__init__(timeout=None)
        self.match = match

    @discord.ui.button(label="🎵 曲選択", style=discord.ButtonStyle.primary, emoji="📝", custom_id="match_choose_song_btn")
    async def choose_song_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid not in self.match.participants:
            await interaction.response.send_message("⚠️ 対抗戦の参加者ではありません。", ephemeral=True)
            return
        if not self.match.started:
            await interaction.response.send_message("⚠️ まだチーム・ルール設定が完了していません。", ephemeral=True)
            return
        if self.match.all_songs:
            await interaction.response.send_message("⚠️ すでに両チームの選曲は完了しています。", ephemeral=True)
            return

        is_team_a = uid in self.match.team_a
        team_songs = self.match.team_a_songs if is_team_a else self.match.team_b_songs
        team_name = "TEAM A" if is_team_a else "TEAM B"

        if len(team_songs) >= self.match.songs_per_team:
            await interaction.response.send_message(
                f"⚠️ {team_name} の選曲枠（{self.match.songs_per_team}曲）はすでに埋まっています。",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(SongSearchModal(self.match))


class SongSearchModal(discord.ui.Modal, title="曲検索"):
    search_query = discord.ui.TextInput(
        label="検索ワード (曲名の一部など)",
        placeholder="例: 初音ミク",
        required=True,
    )

    def __init__(self, match: MatchData):
        super().__init__()
        self.match = match

    async def on_submit(self, interaction: discord.Interaction):
        rows = await search_songs(self.search_query.value, self.match.min_level, self.match.max_level)
        options = []
        for title, diff, level, _ in rows:
            if diff not in self.match.allowed_difficulties:
                continue
            options.append(discord.SelectOption(label=f"【{diff} {level}】{title}"[:100], value=f"{title}|{diff}|{level}"))
            if len(options) >= 25:
                break

        if not options:
            await interaction.response.send_message("⚠️ 条件に一致する曲が見つかりませんでした。", ephemeral=True)
            return

        await interaction.response.send_message(
            "🎵 登録したい曲を選択してください：",
            view=SongSelectView(self.match, options, interaction),
            ephemeral=True,
        )


class SongSelectView(discord.ui.View):
    def __init__(self, match: MatchData, options, source_interaction: discord.Interaction):
        super().__init__(timeout=180)
        self.match = match
        self.source_interaction = source_interaction
        self.select = discord.ui.Select(placeholder="検索結果から曲を選択", options=options)
        self.select.callback = self.select_callback
        self.add_item(self.select)

    async def select_callback(self, interaction: discord.Interaction):
        uid = interaction.user.id
        if uid not in self.match.participants:
            await interaction.response.send_message("⚠️ 参加者ではありません。", ephemeral=True)
            return

        parts = self.select.values[0].split("|")
        song_name, target_diff, target_level = parts[0], parts[1], str(parts[2]).strip()
        should_open_ban = False

        async with self.match.select_lock:
            is_team_a = uid in self.match.team_a
            team_songs = self.match.team_a_songs if is_team_a else self.match.team_b_songs
            team_name = "🔴 TEAM A" if is_team_a else "🔵 TEAM B"

            if self.match.all_songs or len(team_songs) >= self.match.songs_per_team:
                await interaction.response.send_message(
                    f"⚠️ {team_name} の選曲枠（{self.match.songs_per_team}曲）はすでに埋まっています。",
                    ephemeral=True,
                )
                return

            if any(c["title"] == song_name for c in team_songs):
                await interaction.response.send_message("⚠️ 自チームですでに同じ曲が登録されています。", ephemeral=True)
                return

            team_songs.append({
                "title": song_name,
                "difficulty": target_diff,
                "level": target_level,
                "picked_by": uid,
            })

            await interaction.response.send_message(
                f"🎵 {team_name} の選曲として **【{target_diff} {target_level}】{song_name}** を登録しました！\n"
                f"（{team_name}：{len(team_songs)}/{self.match.songs_per_team}曲選曲済み）",
                ephemeral=True,
            )

            try:
                await self.source_interaction.delete_original_response()
            except discord.HTTPException:
                pass

            updated = await _safe_edit_message(
                self.match.song_select_message,
                embed=build_song_select_embed(self.match),
            )
            if not updated and interaction.channel:
                self.match.song_select_message = await interaction.channel.send(
                    embed=build_song_select_embed(self.match),
                    view=ChooseSongPhaseView(self.match),
                )

            if (
                len(self.match.team_a_songs) >= self.match.songs_per_team
                and len(self.match.team_b_songs) >= self.match.songs_per_team
                and not self.match.all_songs
            ):
                self.match.all_songs = collect_unique_match_songs(self.match)
                should_open_ban = True

            persist_match(self.match)

        if should_open_ban and interaction.channel:
            embed = build_ban_phase_embed(self.match)

            self.match.ban_status_message = await interaction.channel.send(
                embed=embed,
                view=BanSongPhaseView(self.match),
            )
            persist_match(self.match)


# ==========================================
# 2. BAN曲選択フェーズ
# ==========================================
def build_ban_selection_status(match: MatchData) -> str:
    status_a = "✅ 選択済み" if len(match.team_a_bans) >= match.ban_count else "⏳ 未選択"
    status_b = "✅ 選択済み" if len(match.team_b_bans) >= match.ban_count else "⏳ 未選択"
    return f"🔴 TEAM A：**{status_a}**\n🔵 TEAM B：**{status_b}**"


def build_ban_phase_embed(match: MatchData) -> discord.Embed:
    team_a_display = "\n".join(
        f"{i + 1}. 【{s['difficulty']} {s['level']}】{s['title']}"
        for i, s in enumerate(match.team_a_songs)
    )
    team_b_display = "\n".join(
        f"{i + 1}. 【{s['difficulty']} {s['level']}】{s['title']}"
        for i, s in enumerate(match.team_b_songs)
    )
    embed = discord.Embed(
        title="🎉 両チームの選曲が完了しました！",
        description=(
            f"チームごとの候補曲一覧です（重複曲は1曲としてカウント・候補 **{len(match.all_songs)}曲**）。\n"
            f"次は相手チームの曲をBANします！下の **🚫 BAN曲選択** ボタンを押してください！（各チーム **{match.ban_count}曲**）"
        ),
        color=discord.Color.gold(),
    )
    embed.add_field(name="🔴 TEAM A の選曲", value=team_a_display or "なし", inline=False)
    embed.add_field(name="🔵 TEAM B の選曲", value=team_b_display or "なし", inline=False)
    embed.add_field(name="🚫 BAN選択状況", value=build_ban_selection_status(match), inline=False)
    return embed

class BanSongPhaseView(discord.ui.View):
    def __init__(self, match: MatchData):
        super().__init__(timeout=None)
        self.match = match

    @discord.ui.button(label="🚫 BAN曲選択", style=discord.ButtonStyle.danger, emoji="❌", custom_id="match_ban_song_btn")
    async def ban_song_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid not in self.match.participants:
            await interaction.response.send_message("⚠️ 対抗戦の参加者ではありません。", ephemeral=True)
            return
        if not self.match.all_songs or self.match.selected_songs:
            await interaction.response.send_message("⚠️ BANフェーズ外です。", ephemeral=True)
            return

        is_team_a = uid in self.match.team_a
        current_bans = self.match.team_a_bans if is_team_a else self.match.team_b_bans
        remaining = self.match.ban_count - len(current_bans)
        if remaining <= 0:
            await interaction.response.send_message("⚠️ 自チームのBAN枠はすでに埋まっています。", ephemeral=True)
            return

        await interaction.response.send_message(
            f"🚫 BANする相手の曲を選択してください（残り **{remaining}曲**）：",
            view=BanSongSelectView(self.match, uid, remaining),
            ephemeral=True,
        )


class BanSongSelectView(discord.ui.View):
    def __init__(self, match: MatchData, user_id: int, remaining_ban_slots: int):
        super().__init__(timeout=180)
        self.match = match
        opponent_songs = match.team_b_songs if user_id in match.team_a else match.team_a_songs
        options = []
        for s in opponent_songs:
            val = f"{s['title']}|{s['difficulty']}|{s['level']}"
            if not any(o.value == val for o in options):
                prefix = "❌【BAN済み】 " if s["title"] in match.banned_songs else ""
                options.append(discord.SelectOption(label=f"{prefix}【{s['difficulty']} {s['level']}】{s['title']}"[:100], value=val))
            if len(options) >= 25:
                break

        if options:
            max_select = min(remaining_ban_slots, len(options))
            self.select = discord.ui.Select(
                placeholder=f"BANする相手の曲を選択（最大 {max_select}曲）",
                min_values=1,
                max_values=max_select,
                options=options,
            )
            self.select.callback = self.select_callback
            self.add_item(self.select)

    async def select_callback(self, interaction: discord.Interaction):
        match = self.match
        is_team_a = interaction.user.id in match.team_a
        team_bans = match.team_a_bans if is_team_a else match.team_b_bans
        team_name = "TEAM A" if is_team_a else "TEAM B"

        newly = []
        for val in self.select.values:
            if len(team_bans) >= match.ban_count:
                break
            name = val.split("|")[0]
            if name not in match.banned_songs:
                team_bans.append(name)
                match.banned_songs.append(name)
                newly.append(name)

        if not newly:
            await interaction.response.send_message(
                f"⚠️ すでにBANされているか、{team_name}のBAN枠（{match.ban_count}曲）が埋まっています。",
                ephemeral=True,
            )
            return

        persist_match(match)
        await interaction.response.send_message(
            f"🚫 相手チームの {', '.join(f'**{n}**' for n in newly)} をBANしました！",
            ephemeral=True,
        )

        if match.ban_status_message:
            try:
                emb = match.ban_status_message.embeds[0]
                emb.set_field_at(2, name="🚫 BAN選択状況", value=build_ban_selection_status(match), inline=False)
                await _safe_edit_message(match.ban_status_message, embed=emb)
            except Exception:
                pass

        if len(match.team_a_bans) == match.ban_count and len(match.team_b_bans) == match.ban_count and not match.selected_songs:
            unique_pool = collect_unique_match_songs(match)
            remaining_songs = [s for s in unique_pool if s["title"] not in match.banned_songs]
            random.shuffle(remaining_songs)
            selected = remaining_songs[:5]

            if len(selected) < 5:
                needed = 5 - len(selected)
                db_rows = await search_songs("", match.min_level, match.max_level)
                valid_db_songs = []
                for t, d, l, _ in db_rows:
                    if d in match.allowed_difficulties and t not in match.banned_songs:
                        if not any(s["title"] == t for s in selected):
                            valid_db_songs.append({"title": t, "difficulty": d, "level": l})
                random.shuffle(valid_db_songs)
                for _ in range(needed):
                    if valid_db_songs:
                        selected.append(valid_db_songs.pop(0))

            match.selected_songs = selected
            match.current_round = 1
            order_text = "\n".join(
                f"**第 {i + 1} 曲**: 🎵 【{s['difficulty']} {s['level']}】{s['title']}"
                for i, s in enumerate(selected)
            )
            await interaction.channel.send(
                f"✨ **すべてのBANが完了しました！**\n\n🎲 **プレイする曲と順番が決定しました！**\n\n{order_text}"
            )
            await send_score_input_panel(interaction.channel, match, 1)


# ==========================================
# 3. リザルト入力（「AP」「FC」「その他」）
# ==========================================
def build_score_input_panel_embed(match: MatchData, round_idx: int) -> discord.Embed:
    song_info = match.selected_songs[round_idx - 1]
    round_inputs = match.temp_user_scores.get(round_idx, {})
    a_lines = [f"<@{uid}>: {'✅ **入力済み**' if uid in round_inputs else '⏳ **未入力**'}" for uid in match.team_a]
    b_lines = [f"<@{uid}>: {'✅ **入力済み**' if uid in round_inputs else '⏳ **未入力**'}" for uid in match.team_b]

    embed = discord.Embed(
        title=f"📊 第 {round_idx} 曲目 リザルト入力",
        description=(
            f"課題曲: 🎵 **【{song_info['difficulty']} {song_info['level']}】{song_info['title']}**\n"
            "各自「📝 リザルトを入力する」からAP / FC / その他を選択して送信してください。"
        ),
        color=discord.Color.blue(),
    )
    embed.add_field(name="🔴 TEAM A 入力状況", value="\n".join(a_lines) or "なし", inline=True)
    embed.add_field(name="🔵 TEAM B 入力状況", value="\n".join(b_lines) or "なし", inline=True)
    return embed


async def send_score_input_panel(channel: discord.abc.Messageable, match: MatchData, round_idx: int):
    if round_idx in match.sent_score_panels:
        return
    match.sent_score_panels.add(round_idx)
    try:
        match.temp_user_scores.setdefault(round_idx, {})
        msg = await channel.send(
            embed=build_score_input_panel_embed(match, round_idx),
            view=IndividualScoreInputView(match, round_idx),
        )
        match.score_panel_messages[round_idx] = msg
        persist_match(match)
    except Exception:
        match.sent_score_panels.discard(round_idx)
        raise


class MatchOtherDetailModal(discord.ui.Modal, title="その他（Good以下）詳細入力"):
    great_input = discord.ui.TextInput(label="Great (任意・空欄は0)", required=False, max_length=6)
    good_input = discord.ui.TextInput(label="Good (任意・空欄は0)", required=False, max_length=6)
    bad_input = discord.ui.TextInput(label="Bad (任意・空欄は0)", required=False, max_length=6)
    miss_input = discord.ui.TextInput(label="Miss (任意・空欄は0)", required=False, max_length=6)

    def __init__(self, match: MatchData, round_idx: int, target_uid: int, target_name: str):
        super().__init__()
        self.match = match
        self.round_idx = round_idx
        self.target_uid = target_uid
        self.target_name = target_name

    async def on_submit(self, interaction: discord.Interaction):
        try:
            g = parse_optional_non_negative_int(self.great_input.value)
            gd = parse_optional_non_negative_int(self.good_input.value)
            b = parse_optional_non_negative_int(self.bad_input.value)
            m = parse_optional_non_negative_int(self.miss_input.value)
        except ValueError:
            await interaction.response.send_message("⚠️ 0以上の整数を入力してください。", ephemeral=True)
            return
        await save_match_user_result(interaction, self.match, self.round_idx, self.target_uid, self.target_name, g, gd, b, m)


class MatchFcGreatModal(discord.ui.Modal, title="FC リザルト入力"):
    great_input = discord.ui.TextInput(label="Great数 (任意・空欄は0)", required=False, max_length=6)

    def __init__(self, match: MatchData, round_idx: int, target_uid: int, target_name: str):
        super().__init__()
        self.match = match
        self.round_idx = round_idx
        self.target_uid = target_uid
        self.target_name = target_name

    async def on_submit(self, interaction: discord.Interaction):
        try:
            g = parse_optional_non_negative_int(self.great_input.value)
        except ValueError:
            await interaction.response.send_message("⚠️ 0以上の整数を入力してください。", ephemeral=True)
            return
        await save_match_user_result(interaction, self.match, self.round_idx, self.target_uid, self.target_name, g, 0, 0, 0)


class MatchClearTypeView(discord.ui.View):
    def __init__(self, match: MatchData, round_idx: int, target_uid: int, target_name: str):
        super().__init__(timeout=180)
        self.match = match
        self.round_idx = round_idx
        self.target_uid = target_uid
        self.target_name = target_name
        if ocr_enabled():
            ocr_btn = discord.ui.Button(label="📷 画像から入力", style=discord.ButtonStyle.primary, row=1)
            ocr_btn.callback = self.ocr_btn
            self.add_item(ocr_btn)

    async def ocr_btn(self, interaction: discord.Interaction):
        async def on_confirm(inter: discord.Interaction, counts):
            await save_match_user_result(
                inter, self.match, self.round_idx, self.target_uid, self.target_name,
                counts.great, counts.good, counts.bad, counts.miss,
            )

        async def on_manual(inter: discord.Interaction):
            await inter.response.send_message(
                "クリア種別を選択してください：",
                view=MatchClearTypeView(self.match, self.round_idx, self.target_uid, self.target_name),
                ephemeral=True,
            )

        await start_ocr_input(interaction, on_confirm, on_manual)

    @discord.ui.button(label="AP", style=discord.ButtonStyle.success)
    async def ap_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await save_match_user_result(interaction, self.match, self.round_idx, self.target_uid, self.target_name, 0, 0, 0, 0)

    @discord.ui.button(label="FC", style=discord.ButtonStyle.primary)
    async def fc_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MatchFcGreatModal(self.match, self.round_idx, self.target_uid, self.target_name))

    @discord.ui.button(label="その他", style=discord.ButtonStyle.secondary)
    async def other_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MatchOtherDetailModal(self.match, self.round_idx, self.target_uid, self.target_name))


async def save_match_user_result(
    interaction: discord.Interaction,
    match: MatchData,
    round_idx: int,
    target_uid: int,
    target_name: str,
    great: int,
    good: int,
    bad: int,
    miss: int,
):
    round_inputs = match.temp_user_scores.setdefault(round_idx, {})
    round_inputs[target_uid] = {"great": great, "good": good, "bad": bad, "miss": miss}
    persist_match(match)

    await interaction.response.send_message(
        f"✅ **<@{target_uid}> ({target_name}) のリザルトを記録しました！** (G:{great} / Gd:{good} / B:{bad} / M:{miss})",
        ephemeral=True,
    )

    panel_msg = match.score_panel_messages.get(round_idx)
    if panel_msg:
        await _safe_edit_message(panel_msg, embed=build_score_input_panel_embed(match, round_idx))

    if all(uid in round_inputs for uid in match.participants):
        guild = interaction.guild
        member_names = {}
        for uid in match.participants:
            m = guild.get_member(uid) if guild else None
            member_names[uid] = m.display_name if m else f"ID:{uid}"
        await create_score_result_if_ready(interaction, match, round_idx, match.selected_songs[round_idx - 1], member_names)


class ProxyScoreSelectView(discord.ui.View):
    def __init__(self, match: MatchData, round_idx: int, guild: discord.Guild):
        super().__init__(timeout=180)
        self.match = match
        self.round_idx = round_idx
        self.member_names = {}
        options = []
        for uid in match.participants:
            m = guild.get_member(uid) if guild else None
            name = m.display_name if m else f"ID:{uid}"
            self.member_names[uid] = name
            options.append(discord.SelectOption(label=name[:100], value=str(uid)))
        self.select = discord.ui.Select(placeholder="代わりに入力するメンバーを選択", options=options)
        self.select.callback = self.select_callback
        self.add_item(self.select)

    async def select_callback(self, interaction: discord.Interaction):
        uid = int(self.select.values[0])
        await interaction.response.send_message(
            f"<@{uid}> のクリア種別を選択してください：",
            view=MatchClearTypeView(self.match, self.round_idx, uid, self.member_names.get(uid, f"ID:{uid}")),
            ephemeral=True,
        )


class IndividualScoreInputView(discord.ui.View):
    def __init__(self, match: MatchData, round_idx: int):
        super().__init__(timeout=None)
        self.match = match
        self.round_idx = round_idx

    @discord.ui.button(label="📝 リザルトを入力する", style=discord.ButtonStyle.primary, emoji="✍️", custom_id="match_score_input_btn")
    async def self_input_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid not in self.match.participants:
            await interaction.response.send_message("⚠️ 対抗戦の参加者ではありません。", ephemeral=True)
            return
        await interaction.response.send_message(
            "クリア種別を選択してください：",
            view=MatchClearTypeView(self.match, self.round_idx, uid, interaction.user.display_name),
            ephemeral=True,
        )

    @discord.ui.button(label="🔄 代わりに別の人のリザルトを入力する", style=discord.ButtonStyle.secondary, emoji="👥", custom_id="match_score_proxy_btn")
    async def proxy_input_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in self.match.participants:
            await interaction.response.send_message("⚠️ 対抗戦の参加者ではありません。", ephemeral=True)
            return
        await interaction.response.send_message(
            "代わりに入力するメンバーを選択してください：",
            view=ProxyScoreSelectView(self.match, self.round_idx, interaction.guild),
            ephemeral=True,
        )


# ==========================================
# 4. リザルト集計＆確認・結果発表
# ==========================================
async def compute_round_score_data(match: MatchData, round_idx: int, song_info: dict):
    round_inputs = match.temp_user_scores.get(round_idx, {})
    rows = await search_songs(song_info["title"], parse_base_level(song_info["level"]), parse_base_level(song_info["level"]))
    max_combo = 1000
    for title, difficulty, _, combo in rows:
        if title == song_info["title"] and difficulty == song_info["difficulty"] and combo and combo > 0:
            max_combo = combo
            break
    max_possible_points = max_combo * 3

    def calc_team(team_ids):
        res = {}
        for uid in team_ids:
            v = round_inputs.get(uid, {"great": 0, "good": 0, "bad": 0, "miss": 0})
            great, good, bad, miss = v["great"], v["good"], v["bad"], v["miss"]
            perfect = max(0, max_combo - (great + good + bad + miss))
            base_pts = (perfect * 3) + (great * 2) + good
            hd = match.handicaps.get(uid, 0)
            final_pts = min(max_possible_points, base_pts + hd)
            res[uid] = {
                "perfect": perfect,
                "great": great,
                "good": good,
                "bad": bad,
                "miss": miss,
                "points": final_pts,
                "applied_handicap": final_pts - base_pts,
            }
        return res

    return {"song": song_info, "team_a_results": calc_team(match.team_a), "team_b_results": calc_team(match.team_b)}


def build_round_confirm_embed(match: MatchData, round_idx: int, score_data: dict, member_names: dict, confirmed_users=None) -> discord.Embed:
    song_info = score_data["song"]
    confirmed_users = confirmed_users or set()
    a_lines = [
        f"・{member_names.get(uid, f'<@{uid}>')}：P:{r['perfect']} / G:{r['great']} / Gd:{r['good']} / B:{r['bad']} / M:{r['miss']} (**{r['points']} pt**)"
        for uid, r in score_data["team_a_results"].items()
    ]
    b_lines = [
        f"・{member_names.get(uid, f'<@{uid}>')}：P:{r['perfect']} / G:{r['great']} / Gd:{r['good']} / B:{r['bad']} / M:{r['miss']} (**{r['points']} pt**)"
        for uid, r in score_data["team_b_results"].items()
    ]
    conf_names = [member_names.get(pid, f"ID:{pid}") for pid in match.participants if pid in confirmed_users]
    unconf_names = [member_names.get(pid, f"ID:{pid}") for pid in match.participants if pid not in confirmed_users]

    embed = discord.Embed(
        title=f"📋 第 {round_idx} 曲目【{song_info['difficulty']} {song_info['level']}】{song_info['title']} のリザルト確認",
        description="全員のスコア入力が完了しました！問題なければ「✅ 確認完了！」を押してください。",
        color=discord.Color.gold(),
    )
    embed.add_field(name="🔴 TEAM A", value="\n".join(a_lines) or "なし", inline=False)
    embed.add_field(name="🔵 TEAM B", value="\n".join(b_lines) or "なし", inline=False)
    embed.add_field(name="✅ 確認済み", value="、".join(conf_names) or "なし", inline=False)
    embed.add_field(name="⏳ 未確認", value="、".join(unconf_names) or "なし", inline=False)
    return embed


async def create_score_result_if_ready(interaction: discord.Interaction, match: MatchData, round_idx: int, song_info: dict, member_names: dict):
    round_inputs = match.temp_user_scores.get(round_idx, {})
    if not all(uid in round_inputs for uid in match.participants):
        return
    if round_idx in match.finalizing_rounds or round_idx in match.round_scores or round_idx in match.score_confirm_messages:
        return
    match.finalizing_rounds.add(round_idx)
    try:
        score_data = await compute_round_score_data(match, round_idx, song_info)
        embed = build_round_confirm_embed(match, round_idx, score_data, member_names)
        view = ScoreConfirmView(match, round_idx, score_data, member_names)
        match.score_confirm_views[round_idx] = view
        match.score_confirm_messages[round_idx] = await interaction.channel.send(embed=embed, view=view)
        persist_match(match)
    finally:
        match.finalizing_rounds.discard(round_idx)


class ScoreConfirmView(discord.ui.View):
    def __init__(self, match: MatchData, round_idx: int, score_data: dict, member_names: dict):
        super().__init__(timeout=None)
        self.match = match
        self.round_idx = round_idx
        self.score_data = score_data
        self.member_names = member_names
        self.confirmed_users = set(match.confirmed_users.get(round_idx, set()))
        if len(self.confirmed_users) >= len(match.participants):
            for child in self.children:
                if child.custom_id == "proceed_btn":
                    child.disabled = False
                    child.label = "🚀 決定して次へ進む"
                    child.style = discord.ButtonStyle.primary

    @discord.ui.button(label="確認完了！", style=discord.ButtonStyle.success, emoji="✅", row=0, custom_id="match_confirm_btn")
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid not in self.match.participants:
            await interaction.response.send_message("⚠️ 参加者ではありません。", ephemeral=True)
            return
        self.confirmed_users.add(uid)
        self.match.confirmed_users[self.round_idx] = set(self.confirmed_users)
        persist_match(self.match)
        conf_names = [self.member_names.get(pid, f"ID:{pid}") for pid in self.match.participants if pid in self.confirmed_users]
        unconf_names = [self.member_names.get(pid, f"ID:{pid}") for pid in self.match.participants if pid not in self.confirmed_users]

        embed = interaction.message.embeds[0]
        embed.set_field_at(2, name="✅ 確認済み", value="、".join(conf_names) or "なし", inline=False)
        embed.set_field_at(3, name="⏳ 未確認", value="、".join(unconf_names) or "なし", inline=False)

        if len(self.confirmed_users) >= len(self.match.participants):
            for child in self.children:
                if child.custom_id == "proceed_btn":
                    child.disabled = False
                    child.label = "🚀 決定して次へ進む"
                    child.style = discord.ButtonStyle.primary

        await interaction.response.edit_message(embed=embed, view=self)
        await interaction.followup.send("✅ 確認を記録しました！", ephemeral=True)

    @discord.ui.button(label="⏳ 全員の確認待ち", style=discord.ButtonStyle.secondary, disabled=True, custom_id="proceed_btn", row=1)
    async def proceed_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        match = self.match
        round_idx = self.round_idx

        if round_idx in match.advancing_rounds or round_idx in match.round_scores:
            if not interaction.response.is_done():
                await interaction.response.defer()
            return

        match.advancing_rounds.add(round_idx)
        try:
            song_info = match.selected_songs[round_idx - 1]
            round_data = await compute_round_score_data(match, round_idx, song_info)
            match.round_scores[round_idx] = round_data

            for item in self.children:
                item.disabled = True
            if not interaction.response.is_done():
                await interaction.response.edit_message(view=self)
            else:
                await _safe_edit_message(interaction.message, view=self)

            match.final_score_a = sum(p["points"] for r in match.round_scores.values() for p in r["team_a_results"].values())
            match.final_score_b = sum(p["points"] for r in match.round_scores.values() for p in r["team_b_results"].values())
            if round_idx >= len(match.selected_songs):
                # ポイント付与前に終了状態を保存し、復元時の再付与を防ぐ
                match.finished = True
            persist_match(match)

            sum_a = sum(p["points"] for p in round_data["team_a_results"].values())
            sum_b = sum(p["points"] for p in round_data["team_b_results"].values())

            await interaction.channel.send(
                embed=discord.Embed(
                    title=f"✅ 第 {round_idx} 曲目のスコアを記録しました！",
                    description=(
                        f"🔴 TEAM A: **{sum_a} pt** / 🔵 TEAM B: **{sum_b} pt**\n"
                        f"累計: 🔴 **{match.final_score_a} pt** / 🔵 **{match.final_score_b} pt**"
                    ),
                    color=discord.Color.green(),
                )
            )

            if round_idx < len(match.selected_songs):
                next_round = round_idx + 1
                match.current_round = next_round
                await send_score_input_panel(interaction.channel, match, next_round)
            else:
                winner = "A" if match.final_score_a > match.final_score_b else ("B" if match.final_score_b > match.final_score_a else "DRAW")
                winner_text = (
                    "🎉 **勝利チーム: 🔴 TEAM A ！！** 🎉" if winner == "A"
                    else ("🎉 **勝利チーム: 🔵 TEAM B ！！** 🎉" if winner == "B" else "🤝 **引き分けです！** 🤝")
                )
                color = discord.Color.red() if winner == "A" else (discord.Color.blue() if winner == "B" else discord.Color.gold())

                user_pts: dict[int, int] = {uid: 0 for uid in match.participants}
                for r in match.round_scores.values():
                    for uid, p in r["team_a_results"].items():
                        user_pts[uid] = user_pts.get(uid, 0) + p["points"]
                    for uid, p in r["team_b_results"].items():
                        user_pts[uid] = user_pts.get(uid, 0) + p["points"]

                gains = calc_match_points_gains(match.team_a, match.team_b, user_pts, winner)
                for uid, pts_gain in gains.items():
                    add_player_points(match.guild_id or guild_id_of(match.thread), uid, self.member_names.get(uid, f"ID:{uid}"), pts_gain)

                await interaction.channel.send(
                    embed=discord.Embed(
                        title="🏆 すべての対抗戦が終了しました！ 最終結果発表",
                        description=f"{winner_text}\n\n🔴 TEAM A: **{match.final_score_a} pt** / 🔵 TEAM B: **{match.final_score_b} pt**",
                        color=color,
                    )
                )
                await send_match_public_result(interaction.client, match, winner_text, color, gains)
                delete_match_state(match)

                target_thread = match.thread if isinstance(match.thread, discord.Thread) else (
                    interaction.channel if isinstance(interaction.channel, discord.Thread) else None
                )
                if target_thread:
                    match.thread = target_thread
                    schedule_match_thread_close(match, target_thread)
        finally:
            match.advancing_rounds.discard(round_idx)


async def send_match_public_result(bot: commands.Bot, match: MatchData, winner_text: str, color: discord.Color, gains: dict[int, float]):
    channel_id = get_match_result_channel_id(match.guild_id or guild_id_of(match.thread))
    if not channel_id:
        return
    try:
        target_channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    except Exception:
        return
    if not target_channel:
        return

    song_lines = []
    for r_idx in sorted(match.round_scores.keys()):
        r_data = match.round_scores[r_idx]
        s = r_data["song"]
        round_score_a = sum(p["points"] for p in r_data["team_a_results"].values())
        round_score_b = sum(p["points"] for p in r_data["team_b_results"].values())
        song_lines.append(
            f"**第{r_idx}曲**: 【{s['difficulty']} {s['level']}】{s['title']} — 🔴 **{round_score_a} pt** / 🔵 **{round_score_b} pt**"
        )

    pts_lines = [f"<@{uid}>: **+{g:.2f} pts**" for uid, g in gains.items()]

    embed = discord.Embed(
        title="⚔️ プロセカ対抗戦 最終結果",
        description=f"{winner_text}\n\n🔴 **TEAM A**: **{match.final_score_a} pt**\n🔵 **TEAM B**: **{match.final_score_b} pt**",
        color=color,
    )
    embed.add_field(name="🎵 プレイ楽曲とスコア", value="\n".join(song_lines) or "なし", inline=False)
    embed.add_field(name="✨ たまり場ポイント獲得", value="\n".join(pts_lines) or "なし", inline=False)
    await target_channel.send(embed=embed)


# ==========================================
# 5. ハンデ設定＆チーム・ルール設定UI
# ==========================================
class HandicapInputModal(discord.ui.Modal):
    def __init__(self, match: MatchData, target_user_id: int, target_display_name: str):
        super().__init__(title=f"ハンデ設定: {target_display_name[:20]}")
        self.match = match
        self.target_user_id = target_user_id
        self.target_display_name = target_display_name
        self.handicap_input = discord.ui.TextInput(
            label="付与するハンデ点数（0以上の整数）",
            default=str(match.handicaps.get(target_user_id, 0)),
            required=True,
        )
        self.add_item(self.handicap_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            pts = int(self.handicap_input.value.strip())
            if pts < 0:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("⚠️ 0以上の整数を入力してください。", ephemeral=True)
            return
        if pts == 0:
            self.match.handicaps.pop(self.target_user_id, None)
        else:
            self.match.handicaps[self.target_user_id] = pts
        persist_match(self.match)
        await interaction.response.send_message(f"⚖️ **{self.target_display_name}** のハンデを **{pts} pt** に設定しました。", ephemeral=True)


class HandicapUserSelectView(discord.ui.View):
    def __init__(self, match: MatchData, participants_members):
        super().__init__(timeout=180)
        self.match = match
        self.member_map = {m.id: m.display_name for m in participants_members}
        options = [discord.SelectOption(label=m.display_name[:100], value=str(m.id)) for m in participants_members]
        select = discord.ui.Select(placeholder="ハンデを設定する参加者を選択", options=options)

        async def cb(interaction: discord.Interaction):
            if interaction.user.id != self.match.host_id:
                await interaction.response.send_message("⚠️ 主催者しか設定できません。", ephemeral=True)
                return
            tid = int(select.values[0])
            await interaction.response.send_modal(HandicapInputModal(self.match, tid, self.member_map.get(tid, f"ID:{tid}")))

        select.callback = cb
        self.add_item(select)


class MatchSetupModal(discord.ui.Modal, title="対抗戦の環境設定"):
    songs_input = discord.ui.TextInput(label="チームごとの選曲数", default="3", required=True)
    ban_input = discord.ui.TextInput(label="チームごとのBAN数", default="1", required=True)
    min_level_input = discord.ui.TextInput(label="最低レベル (例: 25)", default="25", required=True)
    max_level_input = discord.ui.TextInput(label="最高レベル (例: 37)", default="37", required=True)
    difficulties_input = discord.ui.TextInput(label="対象難易度", default="EXPERT,MASTER,APPEND", required=True)

    def __init__(self, match_cog, match_id, team_a_user_ids):
        super().__init__()
        self.match_cog = match_cog
        self.match_id = match_id
        self.team_a_user_ids = team_a_user_ids

    async def on_submit(self, interaction: discord.Interaction):
        match = self.match_cog.matches.get(self.match_id)
        if not match:
            return
        cancel_match_thread_close(match)
        songs_per_team = int(self.songs_input.value)
        ban_count = int(self.ban_input.value)
        min_level = parse_base_level(self.min_level_input.value)
        max_level = parse_base_level(self.max_level_input.value)
        allowed_diffs = [
            d.strip().upper()
            for d in self.difficulties_input.value.split(",")
            if d.strip().upper() in ["EXPERT", "MASTER", "APPEND"]
        ] or ["EXPERT", "MASTER", "APPEND"]

        team_a = self.team_a_user_ids
        team_b = [uid for uid in match.participants if uid not in team_a]
        if len(team_a) != len(team_b):
            await interaction.response.send_message("⚠️ チームの人数がアンバランスです。", ephemeral=True)
            return

        match.team_a = team_a
        match.team_b = team_b
        match.songs_per_team = songs_per_team
        match.ban_count = ban_count
        match.min_level = min_level
        match.max_level = max_level
        match.allowed_difficulties = allowed_diffs
        match.started = True

        await interaction.response.send_message(embed=build_song_select_embed(match), view=ChooseSongPhaseView(match))
        match.song_select_message = await interaction.original_response()
        persist_match(match)


class TeamSelectView(discord.ui.View):
    def __init__(self, match_cog, match_id, participants_members):
        super().__init__(timeout=180)
        self.match_cog = match_cog
        self.match_id = match_id
        team_size = max(1, len(participants_members) // 2)
        options = [discord.SelectOption(label=m.display_name, value=str(m.id)) for m in participants_members]
        select = discord.ui.Select(
            placeholder=f"🔴 TEAM Aのメンバーを選択（{team_size}人）",
            min_values=team_size,
            max_values=team_size,
            options=options,
        )

        async def cb(interaction: discord.Interaction):
            match = self.match_cog.matches.get(self.match_id)
            if match and interaction.user.id != match.host_id:
                await interaction.response.send_message("⚠️ 主催者しか設定できません。", ephemeral=True)
                return
            await interaction.response.send_modal(MatchSetupModal(self.match_cog, self.match_id, [int(x) for x in select.values]))

        select.callback = cb
        self.add_item(select)


class MatchControlView(discord.ui.View):
    def __init__(self, match_cog, match_id):
        super().__init__(timeout=None)
        self.match_cog = match_cog
        self.match_id = match_id

    @discord.ui.button(label="⚙️ 対抗戦のチーム・ルール設定を開く", style=discord.ButtonStyle.primary, emoji="🛠️", row=0, custom_id="match_open_setup_btn")
    async def open_setup_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        match = self.match_cog.matches.get(self.match_id)
        if not match or interaction.user.id != match.host_id:
            await interaction.followup.send("⚠️ 権限がありません。", ephemeral=True)
            return
        cancel_match_thread_close(match)
        members = []
        for uid in match.participants:
            m = interaction.guild.get_member(uid) or await interaction.guild.fetch_member(uid)
            if m:
                members.append(m)
        await interaction.followup.send(
            "👥 **TEAM A** のメンバーを選択してください。",
            view=TeamSelectView(self.match_cog, self.match_id, members),
            ephemeral=True,
        )

    @discord.ui.button(label="⚖️ ハンデ設定", style=discord.ButtonStyle.secondary, emoji="⚖️", row=0, custom_id="match_open_handicap_btn")
    async def open_handicap_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        match = self.match_cog.matches.get(self.match_id)
        if not match or interaction.user.id != match.host_id:
            await interaction.followup.send("⚠️ 権限がありません。", ephemeral=True)
            return
        members = []
        for uid in match.participants:
            m = interaction.guild.get_member(uid) or await interaction.guild.fetch_member(uid)
            if m:
                members.append(m)
        await interaction.followup.send(
            "⚖️ ハンデを設定する参加者を選択してください。",
            view=HandicapUserSelectView(match, members),
            ephemeral=True,
        )


async def restore_matches(match_cog: MatchCog):
    """保存済み対抗戦を復元し、現在フェーズのパネルを再登録する。"""
    import logging

    logger = logging.getLogger(__name__)
    for session_key, state in load_states(MATCH_MODE):
        try:
            match = match_from_state(state)
            if match.match_id is None:
                match.match_id = int(session_key)
            if match.finished:
                # ポイント付与済み（または付与直前で終了保存済み）なので再開しない
                delete_state(MATCH_MODE, session_key)
                continue
            thread = await resolve_channel(match_cog.bot, state.get("thread_id"))
            if thread is None:
                logger.warning("対抗戦の復元を破棄しました（スレッドが見つかりません）: match_id=%s", session_key)
                delete_state(MATCH_MODE, session_key)
                continue
            match.thread = thread
            match_cog.matches[match.match_id] = match
            panel_ids = state.get("panel_ids") or {}

            async def rebind_or_post(message_id, embed, view, content=None):
                message = await fetch_panel_message(thread, message_id)
                if message is not None:
                    match_cog.bot.add_view(view, message_id=message.id)
                    if embed is not None:
                        await _safe_edit_message(message, embed=embed)
                    return message
                return await thread.send(content=content, embed=embed, view=view)

            control_msg = await fetch_panel_message(thread, panel_ids.get("control"))
            if control_msg is not None:
                match.control_message = control_msg
                match_cog.bot.add_view(MatchControlView(match_cog, match.match_id), message_id=control_msg.id)

            note = "♻️ Bot再起動のため対抗戦を復元しました。古いパネルが反応しない場合はこちらを使ってください。"
            if not match.started:
                if control_msg is None:
                    match.control_message = await thread.send(
                        f"{note}\nまずは下のボタンから**「チーム分けとルール設定」**を行ってください！",
                        view=MatchControlView(match_cog, match.match_id),
                    )
                else:
                    await thread.send(note)
            elif not match.all_songs:
                match.song_select_message = await rebind_or_post(
                    panel_ids.get("song_select"),
                    build_song_select_embed(match),
                    ChooseSongPhaseView(match),
                    content=note,
                )
            elif not match.selected_songs:
                match.ban_status_message = await rebind_or_post(
                    panel_ids.get("ban_status"),
                    build_ban_phase_embed(match),
                    BanSongPhaseView(match),
                    content=note,
                )
            else:
                round_idx = match.current_round
                if round_idx in match.round_scores and round_idx < len(match.selected_songs):
                    round_idx += 1
                    match.current_round = round_idx
                round_inputs = match.temp_user_scores.get(round_idx, {})
                if round_idx not in match.round_scores and all(uid in round_inputs for uid in match.participants):
                    guild = getattr(thread, "guild", None)
                    member_names = {}
                    for uid in match.participants:
                        member = guild.get_member(uid) if guild else None
                        member_names[uid] = member.display_name if member else f"ID:{uid}"
                    score_data = await compute_round_score_data(match, round_idx, match.selected_songs[round_idx - 1])
                    view = ScoreConfirmView(match, round_idx, score_data, member_names)
                    match.score_confirm_views[round_idx] = view
                    confirm_ids = panel_ids.get("score_confirm") or {}
                    match.score_confirm_messages[round_idx] = await rebind_or_post(
                        confirm_ids.get(str(round_idx)),
                        build_round_confirm_embed(match, round_idx, score_data, member_names, view.confirmed_users),
                        view,
                        content=note,
                    )
                elif round_idx not in match.round_scores:
                    match.sent_score_panels.discard(round_idx)
                    panel_msg_ids = panel_ids.get("score_panel") or {}
                    existing = await fetch_panel_message(thread, panel_msg_ids.get(str(round_idx)))
                    if existing is not None:
                        match.score_panel_messages[round_idx] = existing
                        match.sent_score_panels.add(round_idx)
                        match_cog.bot.add_view(
                            IndividualScoreInputView(match, round_idx), message_id=existing.id
                        )
                        await _safe_edit_message(
                            existing, embed=build_score_input_panel_embed(match, round_idx)
                        )
                        await thread.send(note)
                    else:
                        await thread.send(note)
                        await send_score_input_panel(thread, match, round_idx)
            persist_match(match)
            logger.info("対抗戦を復元しました: match_id=%s", match.match_id)
        except Exception:
            logger.exception("対抗戦の復元に失敗しました: match_id=%s", session_key)


async def setup(bot):
    await bot.add_cog(MatchCog(bot))