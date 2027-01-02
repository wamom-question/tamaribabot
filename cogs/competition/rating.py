import sqlite3
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import commands
from database.database import DB_PATH
from database.config_store import ensure_config_table, get_config_value, set_config_values
from database.guild_scope import claim_legacy_data, ensure_guild_schema
from database.pg_store import (
    database_url_configured,
    pg_ensure_user_points_registered,
    pg_get_player_points,
    pg_ranking_rows,
    pg_set_player_points,
)

SURVIVOR_BASE_VALUES: dict[str, float] = {
    "beginner": 5.0,
    "intermediate": 10.0,
    "advanced": 20.0,
    "super": 30.0,
    "append_beginner": 8.0,
    "append_intermediate": 15.0,
    "append_advanced": 30.0,
    "append_super": 50.0,
    "expert_only": 10.0,
}

TEAM_SURVIVOR_SOLO_TABLE: dict[int, float] = {
    25: 0.0, 26: 0.0, 27: 0.0,
    28: 1.0,
    29: 2.0,
    30: 3.0,
    31: 5.0,
    32: 10.0,
    33: 15.0,
    34: 20.0,
    35: 30.0,
    36: 50.0,
    37: 100.0,
    38: 150.0,
}

TEAM_SURVIVOR_COOP_TABLE: dict[int, float] = {
    25: 0.0, 26: 0.0, 27: 0.0,
    28: 0.0,
    29: 0.0,
    30: 1.0,
    31: 2.0,
    32: 5.0,
    33: 10.0,
    34: 15.0,
    35: 20.0,
    36: 30.0,
    37: 50.0,
    38: 100.0,
}

RANK_MULTIPLIERS_DESC: list[float] = [3.0, 2.0, 1.5, 1.0]


def _ensure_points_table(db_path=DB_PATH):
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS player_ratings (
            guild_id INTEGER NOT NULL DEFAULT 0,
            user_id INTEGER NOT NULL,
            user_name TEXT,
            rating REAL NOT NULL DEFAULT 0.0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (guild_id, user_id)
        )
    """)
    conn.commit()
    ensure_guild_schema(conn)
    conn.close()
    ensure_config_table(db_path)


def ensure_user_points_registered(guild_id: int, user_id: int, user_name: str, db_path=DB_PATH) -> float:
    if database_url_configured():
        return pg_ensure_user_points_registered(guild_id, user_id, user_name)
    _ensure_points_table(db_path)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute("""
        INSERT OR IGNORE INTO player_ratings (guild_id, user_id, user_name, rating, updated_at)
        VALUES (?, ?, ?, 0.0, CURRENT_TIMESTAMP)
    """, (int(guild_id), user_id, user_name))
    cursor.execute(
        "SELECT rating FROM player_ratings WHERE guild_id = ? AND user_id = ?",
        (int(guild_id), user_id),
    )
    row = cursor.fetchone()
    conn.commit()
    conn.close()
    return float(row[0]) if row else 0.0


def get_player_points(guild_id: int, user_id: int, db_path=DB_PATH) -> float:
    if database_url_configured():
        return pg_get_player_points(guild_id, user_id)
    _ensure_points_table(db_path)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute(
        "SELECT rating FROM player_ratings WHERE guild_id = ? AND user_id = ?",
        (int(guild_id), user_id),
    )
    row = cursor.fetchone()
    conn.close()
    return float(row[0]) if row else 0.0


def set_player_points(guild_id: int, user_id: int, user_name: str, points: float, db_path=DB_PATH) -> float:
    if database_url_configured():
        return pg_set_player_points(guild_id, user_id, user_name, points)
    _ensure_points_table(db_path)
    val = round(max(0.0, float(points)), 2)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute("""
        INSERT INTO player_ratings (guild_id, user_id, user_name, rating, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(guild_id, user_id) DO UPDATE SET
            user_name = excluded.user_name,
            rating = excluded.rating,
            updated_at = CURRENT_TIMESTAMP
    """, (int(guild_id), user_id, user_name, val))
    conn.commit()
    conn.close()
    return val


def add_player_points(guild_id: int, user_id: int, user_name: str, delta: float, db_path=DB_PATH) -> tuple[float, float]:
    current = ensure_user_points_registered(guild_id, user_id, user_name, db_path)
    updated = set_player_points(guild_id, user_id, user_name, current + delta, db_path)
    return updated, round(updated - current, 2)


def _get_bottom_aligned_multipliers(team_size: int) -> list[float]:
    if team_size <= 0:
        return []
    if team_size >= len(RANK_MULTIPLIERS_DESC):
        return list(RANK_MULTIPLIERS_DESC[:team_size])
    return list(RANK_MULTIPLIERS_DESC[-team_size:])


def calc_match_points_gains(
    team_a_ids: list[int],
    team_b_ids: list[int],
    user_points_map: dict[int, int],
    winner: str,
) -> dict[int, float]:
    if winner == "DRAW":
        return {uid: 0.0 for uid in (team_a_ids + team_b_ids)}

    gains: dict[int, float] = {}
    for team_key, members in [("A", team_a_ids), ("B", team_b_ids)]:
        base_pts = 10.0 if winner == team_key else 6.0
        sorted_members = sorted(members, key=lambda u: user_points_map.get(u, 0), reverse=True)
        mults = _get_bottom_aligned_multipliers(len(sorted_members))
        for idx, uid in enumerate(sorted_members):
            mult = mults[idx] if idx < len(mults) else 1.0
            gains[uid] = round(base_pts * mult, 2)

    return gains


def calc_survivor_rating_gain(
    mode_key: str,
    life: int = 0,
    max_life: int = 30,
    endured_songs: int = 0,
) -> float:
    if mode_key.startswith("endurance_"):
        parts = mode_key.split("_")
        rule_type = parts[1] if len(parts) > 1 else "mas"
        tier_type = parts[2] if len(parts) > 2 else "beginner"
        song_mult = {"mas": 1.0, "apd": 2.0, "mix": 1.5}.get(rule_type, 1.0)
        tier_mult = {"beginner": 1.0, "intermediate": 2.0, "advanced": 3.0}.get(tier_type, 1.0)
        return round(endured_songs * song_mult * tier_mult, 2)

    base = SURVIVOR_BASE_VALUES.get(mode_key, 0.0)
    if max_life <= 0:
        return 0.0
    ratio = max(0.0, life / max_life)
    return round(base * ratio, 2)


def calc_team_survivor_rating_gain(mode_type: str, eliminated_level: int) -> float:
    lvl = max(25, min(38, int(eliminated_level)))
    if mode_type == "coop":
        return float(TEAM_SURVIVOR_COOP_TABLE.get(lvl, 0.0))
    return float(TEAM_SURVIVOR_SOLO_TABLE.get(lvl, 0.0))


def build_points_ranking_embed(guild_id: int, db_path=DB_PATH) -> discord.Embed:
    if database_url_configured():
        rows = pg_ranking_rows(guild_id)
        return _ranking_embed_from_rows(rows)
    _ensure_points_table(db_path)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    claim_legacy_data(conn, guild_id)
    cursor.execute("""
        SELECT user_id, user_name, rating
        FROM player_ratings
        WHERE guild_id = ? AND rating > 0
        ORDER BY rating DESC, updated_at ASC
        LIMIT 10
    """, (int(guild_id),))
    rows = cursor.fetchall()
    conn.close()
    return _ranking_embed_from_rows(rows)


def _ranking_embed_from_rows(rows) -> discord.Embed:
    embed = discord.Embed(
        title="🏆 たまり場ポイント ランキング TOP10 🏆",
        description="たまり場ポイントが 0 pts を超えるメンバーの上位10名です。",
        color=discord.Color.gold(),
    )

    if not rows:
        embed.add_field(name="ランキング", value="現在、0 pts を超えているメンバーはいません。", inline=False)
    else:
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = []
        for idx, (uid, uname, pts) in enumerate(rows, start=1):
            badge = medals.get(idx, f"**{idx}位**")
            lines.append(f"{badge} <@{uid}> ― **{pts:.2f} pts**")
        embed.add_field(name="上位10名", value="\n".join(lines), inline=False)

    embed.set_footer(text="更新ボタンまたはポイント変動時に更新されます")
    return embed


async def update_points_ranking_board(bot: commands.Bot, guild_id: int, db_path=DB_PATH):
    _ensure_points_table(db_path)
    channel_id = get_config_value(guild_id, "points_ranking_channel_id", db_path)
    message_id = get_config_value(guild_id, "points_ranking_message_id", db_path)

    if not channel_id or not message_id:
        return

    try:
        channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
        message = await channel.fetch_message(int(message_id))
        await message.edit(embed=build_points_ranking_embed(guild_id, db_path))
    except Exception as e:
        print(f"たまり場ポイントランキングの更新に失敗しました: {e}")


class PointsCheckPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="✨ 自分のたまり場ポイントを確認する", style=discord.ButtonStyle.primary, custom_id="points_check_self_btn")
    async def check_self_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        pts = ensure_user_points_registered(interaction.guild_id, interaction.user.id, interaction.user.display_name)
        await interaction.response.send_message(
            f"✨ **{interaction.user.display_name}** のたまり場ポイント: **{pts:.2f} pts**",
            ephemeral=True,
        )


class PointsRankingPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔄 ランキングを更新", style=discord.ButtonStyle.secondary, custom_id="points_ranking_refresh_btn")
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=build_points_ranking_embed(interaction.guild_id), view=self)


class RatingCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(PointsCheckPanelView())
        self.bot.add_view(PointsRankingPanelView())

    @app_commands.command(name="ポイント確認パネル設置", description="たまり場ポイント確認パネルを設置します")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup_points_check(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="✨ たまり場ポイント確認パネル",
            description="下のボタンを押すと、自分の現在のたまり場ポイントを確認できます。",
            color=discord.Color.blue(),
        )
        await interaction.response.send_message(embed=embed, view=PointsCheckPanelView())

    @app_commands.command(name="ポイントランキング設置", description="たまり場ポイントランキング（TOP10）を設置します")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup_points_ranking(self, interaction: discord.Interaction):
        _ensure_points_table()
        await interaction.response.send_message(embed=build_points_ranking_embed(interaction.guild_id), view=PointsRankingPanelView())
        msg = await interaction.original_response()
        set_config_values(interaction.guild_id, {
            "points_ranking_channel_id": str(interaction.channel_id),
            "points_ranking_message_id": str(msg.id),
        })


async def setup(bot: commands.Bot):
    await bot.add_cog(RatingCog(bot))