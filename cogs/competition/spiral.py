import asyncio
import logging
import random
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import commands
from database.database import DB_PATH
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
SPIRAL_MODE = "spiral"
from cogs.competition.rating import add_player_points, update_points_ranking_board

# 溜場螺旋の総曲数（6曲で終了）
MAX_SPIRAL_ROUNDS: int = 6

# 終了からスレッドをクローズするまでの待機時間（秒：10分）
AUTO_CLOSE_SECONDS: int = 600

# 従来の2倍に設定: (FC増加量, AP増加量)
RATE_GAIN_BY_COUNT: dict[int, tuple[float, float]] = {
    2: (0.6, 1.0),
    3: (0.4, 0.8),
    4: (0.4, 0.8),
    5: (0.4, 0.8),
}


def set_spiral_result_channel_id(guild_id: int, channel_id: int):
    set_config_value(guild_id, "spiral_result_channel_id", str(channel_id))


def get_spiral_result_channel_id(guild_id: int) -> int | None:
    value = get_config_value(guild_id, "spiral_result_channel_id")
    return int(value) if value else None


def calc_spiral_score(difficulty: int, clear_type: str) -> int:
    if clear_type == "AP":
        if difficulty >= 34:
            return difficulty * 8
        if difficulty in (32, 33):
            return difficulty * 6
        if difficulty in (30, 31):
            return difficulty * 4
        return 0
    if clear_type == "FC":
        if difficulty >= 34:
            return difficulty * 5
        if difficulty in (32, 33):
            return difficulty * 3
        if difficulty in (30, 31):
            return difficulty * 2
        return 0
    return 0


def calc_spiral_points_from_score(score: int) -> float:
    return round(max(0, int(score)) / 10.0, 2)


@dataclass
class SpiralPlayerState:
    user_id: int
    display_name: str
    score: int = 0
    best_clear: str = "なし"
    best_level: int = 0

    def record_clear(self, clear_type: str, level: int):
        rank_order = {"なし": 0, "その他": 1, "FC": 2, "AP": 3}
        cur_r = rank_order.get(self.best_clear, 0)
        new_r = rank_order.get(clear_type, 0)
        if new_r > cur_r or (new_r == cur_r and level > self.best_level):
            self.best_clear = clear_type
            self.best_level = level


@dataclass
class SpiralSession:
    host_id: int
    thread: discord.Thread
    guild_id: int = 0
    participants: list[int] = field(default_factory=list)
    players: dict[int, SpiralPlayerState] = field(default_factory=dict)
    difficulty_rate: float = 30.0
    pick_order: list[int] = field(default_factory=list)
    turn_index: int = 0
    round_num: int = 0
    current_song: dict | None = None
    round_inputs: dict[int, str] = field(default_factory=dict)
    played_history: list[dict] = field(default_factory=list)
    result_panel_message: discord.Message | None = None
    lobby_message: discord.Message | None = None
    started: bool = False
    finished: bool = False
    close_task: asyncio.Task | None = field(default=None, repr=False)


def schedule_spiral_thread_close(session: SpiralSession, delay: int = AUTO_CLOSE_SECONDS):
    if session.close_task and not session.close_task.done():
        return

    async def _close_after_delay():
        try:
            await asyncio.sleep(delay)
            if session.thread and not session.thread.archived:
                await session.thread.send("⏱️ 終了から10分が経過したため、スレッドをクローズします。")
                await session.thread.edit(archived=True, locked=True)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"溜場螺旋 スレッド自動クローズ失敗 (thread_id={session.thread.id}): {e}")

    session.close_task = asyncio.create_task(_close_after_delay())


class SpiralSessionManager:
    def __init__(self):
        self.sessions: dict[int, SpiralSession] = {}


manager = SpiralSessionManager()


def spiral_to_state(session: SpiralSession) -> dict:
    return {
        "host_id": session.host_id,
        "guild_id": session.guild_id or guild_id_of(session.thread),
        "thread_id": session.thread.id if session.thread is not None else None,
        "participants": list(session.participants),
        "players": {
            uid: {
                "display_name": st.display_name,
                "score": st.score,
                "best_clear": st.best_clear,
                "best_level": st.best_level,
            }
            for uid, st in session.players.items()
        },
        "difficulty_rate": session.difficulty_rate,
        "pick_order": list(session.pick_order),
        "turn_index": session.turn_index,
        "round_num": session.round_num,
        "current_song": session.current_song,
        "round_inputs": dict(session.round_inputs),
        "played_history": session.played_history,
        "started": session.started,
        "finished": session.finished,
        "lobby_message_id": session.lobby_message.id if session.lobby_message else None,
        "result_panel_message_id": (
            session.result_panel_message.id if session.result_panel_message else None
        ),
    }


def spiral_from_state(state: dict, thread) -> SpiralSession:
    session = SpiralSession(host_id=state["host_id"], thread=thread, guild_id=state.get("guild_id") or guild_id_of(thread))
    session.participants = list(state.get("participants") or [])
    session.players = {
        int(uid): SpiralPlayerState(
            user_id=int(uid),
            display_name=data.get("display_name", f"ID:{uid}"),
            score=data.get("score", 0),
            best_clear=data.get("best_clear", "なし"),
            best_level=data.get("best_level", 0),
        )
        for uid, data in (state.get("players") or {}).items()
    }
    session.difficulty_rate = state.get("difficulty_rate", 30.0)
    session.pick_order = list(state.get("pick_order") or [])
    session.turn_index = state.get("turn_index", 0)
    session.round_num = state.get("round_num", 0)
    session.current_song = state.get("current_song")
    session.round_inputs = int_key_dict(state.get("round_inputs"))
    session.played_history = state.get("played_history") or []
    session.started = bool(state.get("started"))
    session.finished = bool(state.get("finished"))
    return session


def persist_spiral(session: SpiralSession) -> None:
    if session.thread is None:
        return
    save_state(SPIRAL_MODE, session.thread.id, spiral_to_state(session), guild_id=session.guild_id or guild_id_of(session.thread))


def delete_spiral_state(session: SpiralSession) -> None:
    if session.thread is None:
        return
    delete_state(SPIRAL_MODE, session.thread.id)


async def fetch_songs_for_level(base_level: int, count: int = 3) -> list[dict]:
    if not Path(DB_PATH).exists():
        return [
            {"title": f"課題曲 Lv.{base_level}", "difficulty": "MASTER", "level": str(base_level), "base_level": base_level}
            for _ in range(count)
        ]

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(
        "SELECT title, difficulty, level, base_level FROM songs WHERE base_level = ? AND difficulty = 'MASTER'",
        (base_level,),
    )
    rows = cursor.fetchall()
    conn.close()

    pool = [
        {
            "title": r["title"],
            "difficulty": "MASTER",
            "level": str(r["level"]),
            "base_level": int(r["base_level"]),
        }
        for r in rows
    ]
    if not pool:
        return [
            {"title": f"課題曲 Lv.{base_level}", "difficulty": "MASTER", "level": str(base_level), "base_level": base_level}
            for _ in range(count)
        ]

    if len(pool) >= count:
        return random.sample(pool, count)
    return [random.choice(pool) for _ in range(count)]


def build_realtime_score_markdown_table(session: SpiralSession) -> str:
    """参加者ごとの現在スコア・最高記録・たまり場ポイントをマークダウン表形式で返す"""
    lines = [
        "| プレイヤー | 入力 | スコア | 最高記録 | 獲得pt |",
        "| :--- | :---: | ---: | :---: | ---: |",
    ]
    for uid in session.participants:
        st = session.players.get(uid)
        name = (st.display_name if st else f"ID:{uid}").replace("|", "｜")[:16]
        inp_mark = "✅" if uid in session.round_inputs else "⏳"
        score_val = st.score if st else 0
        best_val = (
            f"{st.best_clear} Lv.{st.best_level}"
            if st and st.best_clear != "なし"
            else "-"
        )
        pts_val = calc_spiral_points_from_score(score_val)
        lines.append(f"| {name} | {inp_mark} | {score_val} | {best_val} | +{pts_val:.2f} |")
    return "```markdown\n" + "\n".join(lines) + "\n```"


def build_spiral_result_panel_embed(session: SpiralSession) -> discord.Embed:
    chosen = session.current_song or {"title": "-", "difficulty": "MASTER", "level": "-"}
    status_lines = []
    for uid in session.participants:
        st = session.players.get(uid)
        uname = st.display_name if st else f"ID:{uid}"
        if uid in session.round_inputs:
            status_lines.append(f"<@{uid}> ({uname}): ✅ **入力済み**")
        else:
            status_lines.append(f"<@{uid}> ({uname}): ⏳ **未入力**")

    embed = discord.Embed(
        title=f"🌀 溜場螺旋 - 第 {session.round_num}/{MAX_SPIRAL_ROUNDS} 曲リザルト入力",
        description=(
            f"課題曲: **【{chosen['difficulty']} {chosen['level']}】{chosen['title']}**\n"
            f"現在の難易度レート: **{session.difficulty_rate:.2f}**\n\n"
            "各自下のボタンからリザルトを入力してください！"
        ),
        color=discord.Color.purple(),
    )
    embed.add_field(
        name="📊 入力状況（リアルタイム）",
        value="\n".join(status_lines) or "なし",
        inline=False,
    )
    embed.add_field(
        name="📈 リアルタイム スコア＆たまり場ポイント表",
        value=build_realtime_score_markdown_table(session),
        inline=False,
    )
    return embed


class SpiralCandidateSelectView(discord.ui.View):
    def __init__(self, session: SpiralSession, candidates: list[dict], picker_id: int):
        super().__init__(timeout=300)
        self.session = session
        self.candidates = candidates
        self.picker_id = picker_id

        options = [
            discord.SelectOption(
                label=f"【{c['difficulty']} {c['level']}】{c['title']}"[:100],
                value=str(idx),
            )
            for idx, c in enumerate(candidates)
        ]
        self.select = discord.ui.Select(placeholder="3曲からプレイする1曲を選択してください", options=options)
        self.select.callback = self.on_pick
        self.add_item(self.select)

    async def on_pick(self, interaction: discord.Interaction):
        if interaction.user.id != self.picker_id:
            await interaction.response.send_message("⚠️ 今回の選曲担当者の人のみが選択できます。", ephemeral=True)
            return

        chosen = self.candidates[int(self.select.values[0])]
        self.session.current_song = chosen
        self.session.round_inputs = {}
        self.session.round_num += 1

        for item in self.children:
            item.disabled = True
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass

        await interaction.response.send_message(
            f"🎵 **第 {self.session.round_num}/{MAX_SPIRAL_ROUNDS} 曲: 【{chosen['difficulty']} {chosen['level']}】{chosen['title']}** が選ばれました！",
        )

        self.session.result_panel_message = await self.session.thread.send(
            embed=build_spiral_result_panel_embed(self.session),
            view=SpiralResultActionView(self.session),
        )
        persist_spiral(self.session)


class SpiralConfirmClearTypeView(discord.ui.View):
    def __init__(self, session: SpiralSession, user_id: int, clear_type: str):
        super().__init__(timeout=180)
        self.session = session
        self.user_id = user_id
        self.clear_type = clear_type

    @discord.ui.button(label="✅ はい、確定する", style=discord.ButtonStyle.success)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass
        await record_spiral_result(interaction, self.session, self.user_id, self.clear_type)

    @discord.ui.button(label="❌ キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="キャンセルしました。再度「リザルト入力」から選択してください。", view=None)


class SpiralClearTypeSelectView(discord.ui.View):
    def __init__(self, session: SpiralSession, user_id: int):
        super().__init__(timeout=180)
        self.session = session
        self.user_id = user_id
        if ocr_enabled():
            ocr_btn = discord.ui.Button(label="📷 画像から入力", style=discord.ButtonStyle.primary, row=1)
            ocr_btn.callback = self.ocr_btn
            self.add_item(ocr_btn)

    async def ocr_btn(self, interaction: discord.Interaction):
        async def on_confirm(inter: discord.Interaction, counts):
            await record_spiral_result(inter, self.session, self.user_id, counts.clear_type)

        async def on_manual(inter: discord.Interaction):
            await inter.response.send_message(
                "クリア種別を選択してください：",
                view=SpiralClearTypeSelectView(self.session, self.user_id),
                ephemeral=True,
            )

        await start_ocr_input(interaction, on_confirm, on_manual)

    @discord.ui.button(label="AP", style=discord.ButtonStyle.success)
    async def ap_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "APで間違いないですか？",
            view=SpiralConfirmClearTypeView(self.session, self.user_id, "AP"),
            ephemeral=True,
        )

    @discord.ui.button(label="FC", style=discord.ButtonStyle.primary)
    async def fc_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "FCで間違いないですか？",
            view=SpiralConfirmClearTypeView(self.session, self.user_id, "FC"),
            ephemeral=True,
        )

    @discord.ui.button(label="その他", style=discord.ButtonStyle.secondary)
    async def other_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "その他（FC/APなし）で間違いないですか？",
            view=SpiralConfirmClearTypeView(self.session, self.user_id, "その他"),
            ephemeral=True,
        )


async def record_spiral_result(
    interaction: discord.Interaction,
    session: SpiralSession,
    user_id: int,
    clear_type: str,
):
    if session.finished or not session.current_song:
        await interaction.response.send_message("⚠️ 受付中のラウンドがありません。", ephemeral=True)
        return

    session.round_inputs[user_id] = clear_type
    persist_spiral(session)
    await interaction.response.send_message(f"✅ **{clear_type}** でリザルトを記録しました！", ephemeral=True)

    if session.result_panel_message:
        try:
            await session.result_panel_message.edit(embed=build_spiral_result_panel_embed(session))
        except Exception:
            pass

    if all(uid in session.round_inputs for uid in session.participants):
        await finalize_spiral_round(session)


async def finalize_spiral_round(session: SpiralSession):
    song = session.current_song
    if not song:
        return

    lvl_num = int(song["base_level"])
    count = len(session.participants)
    fc_gain, ap_gain = RATE_GAIN_BY_COUNT.get(count, (0.4, 0.8))

    rate_delta = 0.0
    for uid in session.participants:
        ctype = session.round_inputs.get(uid, "その他")
        p_state = session.players[uid]
        p_state.record_clear(ctype, lvl_num)
        pts = calc_spiral_score(lvl_num, ctype)
        p_state.score += pts

        if ctype == "AP":
            rate_delta += ap_gain
        elif ctype == "FC":
            rate_delta += fc_gain

    rate_delta = round(rate_delta, 2)
    session.difficulty_rate = round(session.difficulty_rate + rate_delta, 2)

    session.played_history.append({
        "title": song["title"],
        "difficulty": song["difficulty"],
        "level": song["level"],
        "rate_delta": rate_delta,
    })
    if session.round_num >= MAX_SPIRAL_ROUNDS:
        # ポイント付与前に終了状態を保存し、復元時の再付与を防ぐ
        session.finished = True
    else:
        # 次の選曲担当を保存前に進めておき、復元時に同じ担当へ戻らないようにする
        session.turn_index = (session.turn_index + 1) % len(session.pick_order)
    persist_spiral(session)

    if session.result_panel_message:
        try:
            await session.result_panel_message.edit(embed=build_spiral_result_panel_embed(session))
        except Exception:
            pass

    await session.thread.send(
        f"📈 **第 {session.round_num}/{MAX_SPIRAL_ROUNDS} 曲集計完了！**\n"
        f"・楽曲: 【{song['difficulty']} {song['level']}】{song['title']}\n"
        f"・難易度レート上昇: **+{rate_delta:.2f}** → 現在レート: **{session.difficulty_rate:.2f}**\n"
        f"{build_realtime_score_markdown_table(session)}"
    )

    if session.round_num >= MAX_SPIRAL_ROUNDS:
        await session.thread.send(f"🏁 全{MAX_SPIRAL_ROUNDS}曲が終了しました！最終結果を集計します。")
        await publish_spiral_result(session.thread._state._get_client(), session)
        return

    await send_next_spiral_turn(session)


async def send_next_spiral_turn(session: SpiralSession):
    if session.round_num >= MAX_SPIRAL_ROUNDS or session.finished:
        return
    next_picker_id = session.pick_order[session.turn_index]
    target_lvl = int(session.difficulty_rate)
    candidates = await fetch_songs_for_level(target_lvl, 3)

    embed = discord.Embed(
        title=f"🌀 溜場螺旋 - 第 {session.round_num + 1}/{MAX_SPIRAL_ROUNDS} 曲の選曲 (現在レート: {session.difficulty_rate:.2f} / 対象Lv.{target_lvl})",
        description=f"選曲担当: <@{next_picker_id}>\n提示された3曲から1曲を選んでください！",
        color=discord.Color.blurple(),
    )
    cand_lines = "\n".join(f"{i + 1}. 【{c['difficulty']} {c['level']}】{c['title']}" for i, c in enumerate(candidates))
    embed.add_field(name="候補3曲 (MASTER限定)", value=cand_lines, inline=False)

    await session.thread.send(embed=embed, view=SpiralCandidateSelectView(session, candidates, next_picker_id))


class SpiralResultActionView(discord.ui.View):
    def __init__(self, session: SpiralSession):
        super().__init__(timeout=None)
        self.session = session

    @discord.ui.button(label="📝 リザルト入力", style=discord.ButtonStyle.primary, emoji="✍️", custom_id="spiral_result_input_btn")
    async def input_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in self.session.participants:
            await interaction.response.send_message("⚠️ 参加者ではありません。", ephemeral=True)
            return
        if self.session.finished:
            await interaction.response.send_message("⚠️ このラウンドはすでに終了しています。", ephemeral=True)
            return
        await interaction.response.send_message(
            "クリア種別を選択してください：",
            view=SpiralClearTypeSelectView(self.session, interaction.user.id),
            ephemeral=True,
        )

    @discord.ui.button(label="🏁 螺旋を終了して結果発表", style=discord.ButtonStyle.danger, custom_id="spiral_finish_btn")
    async def finish_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in self.session.participants:
            await interaction.response.send_message("⚠️ 参加者ではありません。", ephemeral=True)
            return
        if self.session.finished:
            await interaction.response.send_message("⚠️ すでに終了しています。", ephemeral=True)
            return

        self.session.finished = True
        persist_spiral(self.session)
        for item in self.children:
            item.disabled = True
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass

        await interaction.response.send_message("🏁 溜場螺旋を終了し、結果を集計します！")
        await publish_spiral_result(interaction.client, self.session)


async def publish_spiral_result(bot: commands.Bot, session: SpiralSession):
    member_lines = []
    rate_gain_lines = []

    for uid in session.participants:
        st = session.players[uid]
        best_str = f"{st.best_clear} (Lv.{st.best_level})" if st.best_clear != "なし" else "記録なし"
        pts_add = calc_spiral_points_from_score(st.score)
        new_pts, _ = add_player_points(session.guild_id or guild_id_of(session.thread), uid, st.display_name, pts_add)
        member_lines.append(
            f"・<@{uid}>: 最高 **{best_str}** / スコア **{st.score}** pt (たまり場ポイント **+{pts_add:.2f} pts** → **{new_pts:.2f} pts**)"
        )

    await update_points_ranking_board(bot, session.guild_id or guild_id_of(session.thread))

    for idx, h in enumerate(session.played_history, start=1):
        rate_gain_lines.append(
            f"{idx}. 【{h['difficulty']} {h['level']}】{h['title']} — レート **+{h['rate_delta']:.2f}**"
        )

    embed = discord.Embed(
        title="🌀 溜場螺旋 最終結果パネル",
        color=discord.Color.gold(),
    )
    embed.add_field(name="👥 参加者と最高FC(AP) / ポイント加算", value="\n".join(member_lines) or "なし", inline=False)
    embed.add_field(name="📊 最終スコア＆ポイント表", value=build_realtime_score_markdown_table(session), inline=False)
    embed.add_field(name="🎵 プレイした曲と難易度レートの上がり幅", value="\n".join(rate_gain_lines) or "なし", inline=False)
    embed.add_field(name="📊 最終難易度レート", value=f"**{session.difficulty_rate:.2f}**", inline=False)

    await session.thread.send(embed=embed)

    ch_id = get_spiral_result_channel_id(session.guild_id or guild_id_of(session.thread))
    if ch_id:
        try:
            ch = bot.get_channel(ch_id) or await bot.fetch_channel(ch_id)
            if ch:
                await ch.send(embed=embed)
        except Exception as e:
            print(f"溜場螺旋 結果チャンネル送信失敗: {e}")

    schedule_spiral_thread_close(session)

    # 終了したセッションを残し続けない（スレッドクローズはsession参照で動く）
    if manager.sessions.get(session.thread.id) is session:
        del manager.sessions[session.thread.id]
    delete_spiral_state(session)


class SpiralLobbyControlView(discord.ui.View):
    def __init__(self, session: SpiralSession):
        super().__init__(timeout=None)
        self.session = session

    @discord.ui.button(label="🚀 開始する", style=discord.ButtonStyle.success, custom_id="spiral_lobby_start_btn")
    async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.session.host_id:
            await interaction.response.send_message("⚠️ 作成者本人のみが開始できます。", ephemeral=True)
            return
        if self.session.started:
            await interaction.response.send_message("⚠️ すでに開始しています。", ephemeral=True)
            return

        mentioned_ids: list[int] = [self.session.host_id]
        name_map: dict[int, str] = {self.session.host_id: interaction.user.display_name}

        async for msg in self.session.thread.history(limit=50):
            for u in msg.mentions:
                if not u.bot and u.id not in mentioned_ids:
                    mentioned_ids.append(u.id)
                    name_map[u.id] = u.display_name

        if not (2 <= len(mentioned_ids) <= 5):
            await interaction.response.send_message(
                f"⚠️ 溜場螺旋の参加人数は2〜5人にしてください（現在: {len(mentioned_ids)}人）。参加者をメンションしてください。",
                ephemeral=True,
            )
            return

        self.session.started = True
        self.session.participants = mentioned_ids
        self.session.players = {
            uid: SpiralPlayerState(user_id=uid, display_name=name_map.get(uid, f"ID:{uid}"))
            for uid in mentioned_ids
        }
        self.session.difficulty_rate = 30.0
        self.session.pick_order = list(mentioned_ids)
        random.shuffle(self.session.pick_order)
        self.session.turn_index = 0

        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        persist_spiral(self.session)
        order_text = " → ".join(f"<@{uid}>" for uid in self.session.pick_order)
        await self.session.thread.send(
            f"🎉 **溜場螺旋スタート！（全{MAX_SPIRAL_ROUNDS}曲 / MASTER限定）**\n"
            f"・初期難易度レート: **30.00**\n"
            f"・選曲順: {order_text}"
        )
        await send_next_spiral_turn(self.session)


class SpiralJoinPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🌀 溜場螺旋に参加", style=discord.ButtonStyle.primary, custom_id="spiral_join_btn")
    async def join_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        thread_name = f"溜場螺旋-{interaction.user.display_name}"
        try:
            thread = await channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.private_thread,
                invitable=False,
            )
        except Exception:
            thread = await channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.public_thread,
            )

        await thread.add_user(interaction.user)
        session = SpiralSession(host_id=interaction.user.id, thread=thread, guild_id=interaction.guild_id or guild_id_of(thread))
        manager.sessions[thread.id] = session

        await interaction.response.send_message(f"✅ プライベートスレッドを作成しました！ 👉 {thread.mention}", ephemeral=True)
        session.lobby_message = await thread.send(
            f"🌀 **溜場螺旋ロビー（全{MAX_SPIRAL_ROUNDS}曲）**\n"
            f"作成者: <@{interaction.user.id}>\n"
            "一緒に遊ぶメンバー（合計2〜5人）をこのスレッド内でメンションしてから、**「開始する」** ボタンを押してください！",
            view=SpiralLobbyControlView(session),
        )
        persist_spiral(session)


class SpiralCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._restored = False

    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(SpiralJoinPanelView())
        if self._restored:
            return
        self._restored = True
        await restore_spirals(self.bot)

    @app_commands.command(name="溜場螺旋パネル設置", description="溜場螺旋の参加パネルを設置します")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup_spiral(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🌀 新コンテンツ「溜場螺旋」",
            description=f"下のボタンからプライベートスレッドを作成し、メンバーをメンションして開始してください！（全{MAX_SPIRAL_ROUNDS}曲 / MASTER限定）",
            color=discord.Color.purple(),
        )
        await interaction.response.send_message(embed=embed, view=SpiralJoinPanelView())

    @app_commands.command(name="溜場螺旋結果チャンネル設定", description="溜場螺旋の結果送信チャンネルを登録します")
    @app_commands.describe(チャンネル="結果を送信するチャンネル（省略時はこのチャンネル）")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def set_spiral_result_channel_cmd(self, interaction: discord.Interaction, チャンネル: discord.TextChannel | discord.Thread | None = None):
        target = チャンネル or interaction.channel
        set_spiral_result_channel_id(interaction.guild_id, target.id)
        await interaction.response.send_message(
            f"✅ 溜場螺旋の結果送信チャンネルを {target.mention} に登録しました。",
            ephemeral=True,
        )


async def restore_spirals(bot: commands.Bot):
    """保存済み螺旋セッションを復元し、現在フェーズのパネルを再登録する。"""
    for session_key, state in load_states(SPIRAL_MODE):
        try:
            if state.get("finished"):
                delete_state(SPIRAL_MODE, session_key)
                continue
            thread = await resolve_channel(bot, state.get("thread_id") or session_key)
            if thread is None:
                logger.warning("螺旋の復元を破棄しました（スレッドが見つかりません）: thread_id=%s", session_key)
                delete_state(SPIRAL_MODE, session_key)
                continue
            session = spiral_from_state(state, thread)
            manager.sessions[thread.id] = session
            note = "♻️ Bot再起動のため溜場螺旋を復元しました。古いパネルが反応しない場合はこちらを使ってください。"

            if not session.started:
                message = await fetch_panel_message(thread, state.get("lobby_message_id"))
                if message is not None:
                    session.lobby_message = message
                    bot.add_view(SpiralLobbyControlView(session), message_id=message.id)
                    await thread.send(note)
                else:
                    session.lobby_message = await thread.send(
                        f"{note}\n🌀 **溜場螺旋ロビー（全{MAX_SPIRAL_ROUNDS}曲）**\n"
                        f"作成者: <@{session.host_id}>\n"
                        "一緒に遊ぶメンバー（合計2〜5人）をこのスレッド内でメンションしてから、**「開始する」** ボタンを押してください！",
                        view=SpiralLobbyControlView(session),
                    )
            elif session.current_song and len(session.played_history) < session.round_num:
                # リザルト入力フェーズ
                message = await fetch_panel_message(thread, state.get("result_panel_message_id"))
                if message is not None:
                    session.result_panel_message = message
                    bot.add_view(SpiralResultActionView(session), message_id=message.id)
                    try:
                        await message.edit(embed=build_spiral_result_panel_embed(session))
                    except Exception:
                        pass
                    await thread.send(note)
                else:
                    await thread.send(note)
                    session.result_panel_message = await thread.send(
                        embed=build_spiral_result_panel_embed(session),
                        view=SpiralResultActionView(session),
                    )
                if session.participants and all(
                    uid in session.round_inputs for uid in session.participants
                ):
                    await finalize_spiral_round(session)
                    continue
            else:
                # 選曲フェーズ（候補は出し直す）
                await thread.send(note)
                await send_next_spiral_turn(session)
            persist_spiral(session)
            logger.info("螺旋を復元しました: thread_id=%s", thread.id)
        except Exception:
            logger.exception("螺旋の復元に失敗しました: thread_id=%s", session_key)


async def setup(bot: commands.Bot):
    await bot.add_cog(SpiralCog(bot))