import asyncio
import io
import random
import re
from pathlib import Path
from typing import List, Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

DB_PATH = Path("data/community.db")

from database.jacket_card import make_song_card_file


def parse_base_level(lvl) -> int:
    m = re.match(r"^(\d+)", str(lvl).strip().replace("＋", "+"))
    return int(m.group(1)) if m else int(lvl)


async def fetch_candidate_songs(
    difficulties: List[str],
    min_level: int,
    max_level: int,
    excluded_titles: List[str]
) -> List[dict]:
    """指定された条件に一致する楽曲をDBから取得する"""
    if not DB_PATH.exists():
        return []

    min_base = parse_base_level(min_level)
    max_base = parse_base_level(max_level)

    placeholders = ",".join("?" for _ in difficulties)
    query = f"""
        SELECT title, difficulty, level
        FROM songs
        WHERE difficulty IN ({placeholders})
          AND base_level BETWEEN ? AND ?
    """
    params = [*difficulties, min_base, max_base]

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()

    excluded_set = set(excluded_titles)
    return [
        {"title": r["title"], "difficulty": r["difficulty"], "level": str(r["level"])}
        for r in rows
        if r["title"] not in excluded_set
    ]



async def attach_song_card(embed: discord.Embed, song: dict):
    """ジャケット付きカード画像を生成してEmbedに添付する。失敗時は添付なし。"""
    payload = await asyncio.to_thread(
        make_song_card_file, song["title"], song["difficulty"], str(song["level"])
    )
    if not payload:
        return None
    embed.set_image(url="attachment://song_card.png")
    return discord.File(io.BytesIO(payload), filename="song_card.png")

class GachaRerollView(discord.ui.View):
    def __init__(
        self,
        difficulties: List[str],
        min_level: int,
        max_level: int,
        excluded_titles: List[str],
        current_song_title: str
    ):
        super().__init__(timeout=600)
        self.difficulties = difficulties
        self.min_level = min_level
        self.max_level = max_level
        self.excluded_titles = list(excluded_titles)
        self.current_song_title = current_song_title

    async def _reroll(self, interaction: discord.Interaction, exclude_current: bool):
        if exclude_current and self.current_song_title not in self.excluded_titles:
            self.excluded_titles.append(self.current_song_title)

        candidates = await fetch_candidate_songs(
            self.difficulties,
            self.min_level,
            self.max_level,
            self.excluded_titles
        )

        if not candidates:
            await interaction.response.send_message(
                "⚠️ 条件に一致する残りの楽曲がありません！（すべて除外されたか、該当曲がありません）",
                ephemeral=True
            )
            return

        chosen = random.choice(candidates)

        embed = build_gacha_embed(
            chosen,
            self.difficulties,
            self.min_level,
            self.max_level,
            self.excluded_titles
        )

        for child in self.children:
            child.disabled = True
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass

        card_file = await attach_song_card(embed, chosen)
        new_view = GachaRerollView(
            self.difficulties,
            self.min_level,
            self.max_level,
            self.excluded_titles,
            chosen["title"]
        )
        await interaction.response.send_message(embed=embed, view=new_view, file=card_file) if card_file else await interaction.response.send_message(embed=embed, view=new_view)

    @discord.ui.button(label="同じ条件で再度選曲する", style=discord.ButtonStyle.primary, emoji="🔄")
    async def reroll_same(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._reroll(interaction, exclude_current=False)

    @discord.ui.button(label="この曲を除外して同じ条件で再度選曲する", style=discord.ButtonStyle.danger, emoji="🚫")
    async def reroll_exclude(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._reroll(interaction, exclude_current=True)


def build_gacha_embed(
    song: dict,
    difficulties: List[str],
    min_level: int,
    max_level: int,
    excluded_titles: List[str]
) -> discord.Embed:
    diff_colors = {
        "EXPERT": discord.Color.red(),
        "MASTER": discord.Color.purple(),
        "APPEND": discord.Color.magenta()
    }
    color = diff_colors.get(song["difficulty"], discord.Color.blue())

    embed = discord.Embed(
        title="🎲 選曲ガチャ結果",
        description=(
            f"選ばれた曲は **{song['title']}** です🎉\n"
            f"難易度：**{song['difficulty']} Lv.{song['level']}**"
        ),
        color=color
    )

    level_range_str = f"Lv.{min_level}" if min_level == max_level else f"Lv.{min_level} ～ {max_level}"
    embed.add_field(
        name="検索条件",
        value=f"対象: {' / '.join(difficulties)}｜範囲: {level_range_str}",
        inline=False
    )

    if excluded_titles:
        excluded_display = "、".join(excluded_titles)
        if len(excluded_display) > 900:
            excluded_display = excluded_display[:900] + " ...ほか"
        embed.add_field(
            name=f"除外中の曲 ({len(excluded_titles)}曲)",
            value=excluded_display,
            inline=False
        )

    return embed


class SongGachaCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def song_title_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str
    ) -> List[app_commands.Choice[str]]:
        if not DB_PATH.exists():
            return []

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT DISTINCT title FROM songs WHERE title LIKE ? ORDER BY title ASC LIMIT 25",
                (f"%{current}%",)
            )
            rows = await cursor.fetchall()

        return [app_commands.Choice(name=r[0][:100], value=r[0]) for r in rows]

    @app_commands.command(name="選曲ガチャ", description="条件を指定してランダムに楽曲を選出します")
    @app_commands.describe(
        対象難易度="選曲対象にする難易度（複数組み合わせ可）",
        最低難易度="選曲範囲の最低レベル（例: 28）",
        最高難易度="選曲範囲の最高レベル（空欄の場合は最低難易度のみ）",
        除外曲1="除外する曲1（曲名の一部で検索可能）",
        除外曲2="除外する曲2",
        除外曲3="除外する曲3",
        除外曲4="除外する曲4",
        除外曲5="除外する曲5",
    )
    @app_commands.choices(
        対象難易度=[
            app_commands.Choice(name="EXPERT のみ", value="EXPERT"),
            app_commands.Choice(name="MASTER のみ", value="MASTER"),
            app_commands.Choice(name="APPEND のみ", value="APPEND"),
            app_commands.Choice(name="EXPERT + MASTER", value="EXPERT,MASTER"),
            app_commands.Choice(name="MASTER + APPEND", value="MASTER,APPEND"),
            app_commands.Choice(name="EXPERT + APPEND", value="EXPERT,APPEND"),
            app_commands.Choice(name="全難易度 (EXPERT + MASTER + APPEND)", value="EXPERT,MASTER,APPEND"),
        ]
    )
    @app_commands.autocomplete(
        除外曲1=song_title_autocomplete,
        除外曲2=song_title_autocomplete,
        除外曲3=song_title_autocomplete,
        除外曲4=song_title_autocomplete,
        除外曲5=song_title_autocomplete,
    )
    async def song_gacha(
        self,
        interaction: discord.Interaction,
        対象難易度: str,
        最低難易度: app_commands.Range[int, 1, 40],
        最高難易度: Optional[app_commands.Range[int, 1, 40]] = None,
        除外曲1: Optional[str] = None,
        除外曲2: Optional[str] = None,
        除外曲3: Optional[str] = None,
        除外曲4: Optional[str] = None,
        除外曲5: Optional[str] = None,
    ):
        actual_max = 最低難易度 if 最高難易度 is None else 最高難易度

        if actual_max < 最低難易度:
            await interaction.response.send_message(
                "⚠️ 最高難易度は最低難易度以上の数値を指定してください。",
                ephemeral=True
            )
            return

        difficulties = 対象難易度.split(",")

        raw_excludes = [除外曲1, 除外曲2, 除外曲3, 除外曲4, 除外曲5]
        excluded_titles = []
        for title in raw_excludes:
            if title and title.strip() and title.strip() not in excluded_titles:
                excluded_titles.append(title.strip())

        candidates = await fetch_candidate_songs(
            difficulties,
            最低難易度,
            actual_max,
            excluded_titles
        )

        if not candidates:
            await interaction.response.send_message(
                "⚠️ 指定された条件に一致する楽曲が見つかりませんでした。条件を広げてお試しください。",
                ephemeral=True
            )
            return

        chosen = random.choice(candidates)

        embed = build_gacha_embed(
            chosen,
            difficulties,
            最低難易度,
            actual_max,
            excluded_titles
        )
        view = GachaRerollView(
            difficulties=difficulties,
            min_level=最低難易度,
            max_level=actual_max,
            excluded_titles=excluded_titles,
            current_song_title=chosen["title"]
        )
        card_file = await attach_song_card(embed, chosen)
        if card_file:
            await interaction.response.send_message(embed=embed, view=view, file=card_file)
        else:
            await interaction.response.send_message(embed=embed, view=view)


async def setup(bot: commands.Bot):
    await bot.add_cog(SongGachaCog(bot))