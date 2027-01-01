import logging

import discord
from discord import app_commands
from discord.ext import commands

from database.game_sessions import (
    delete_state,
    fetch_panel_message,
    load_states,
    resolve_channel,
    save_state,
)

logger = logging.getLogger(__name__)
RECRUITMENT_MODE = "recruitment"


def recruitment_to_state(recruitment: dict) -> dict:
    thread = recruitment.get("thread")
    return {
        "id": recruitment["id"],
        "guild_id": recruitment.get("guild_id") or 0,
        "host_id": recruitment["host_id"],
        "host_name": recruitment["host_name"],
        "max_people": recruitment["max_people"],
        "time": recruitment["time"],
        "description": recruitment["description"],
        "participants": list(recruitment["participants"]),
        "closed": recruitment["closed"],
        "started": recruitment["started"],
        "thread_id": thread.id if thread is not None else recruitment.get("thread_id"),
        "channel_id": recruitment.get("channel_id"),
        "message_id": recruitment.get("message_id"),
    }


def recruitment_from_state(state: dict) -> dict:
    return {
        "id": state["id"],
        "guild_id": state.get("guild_id") or 0,
        "host_id": state["host_id"],
        "host_name": state["host_name"],
        "max_people": state["max_people"],
        "time": state["time"],
        "description": state["description"],
        "participants": list(state["participants"]),
        "closed": bool(state.get("closed")),
        "started": bool(state.get("started")),
        "thread": None,
        "thread_id": state.get("thread_id"),
        "channel_id": state.get("channel_id"),
        "message_id": state.get("message_id"),
    }


def persist_recruitment(recruitment: dict) -> None:
    save_state(RECRUITMENT_MODE, recruitment["id"], recruitment_to_state(recruitment), guild_id=recruitment.get("guild_id") or 0)


class RecruitmentCog(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self.recruitments = {}
        self._restored = False

    @commands.Cog.listener()
    async def on_ready(self):
        if self._restored:
            return
        self._restored = True
        await restore_recruitments(self)

    def create_recruitment_embed(self, recruitment):
        participants = recruitment["participants"]
        max_people = recruitment["max_people"]

        if participants:
            participant_text = "\n".join(
                f"{i + 1}. <@{user_id}>"
                for i, user_id in enumerate(participants)
            )
        else:
            participant_text = "まだ参加者はいません"

        if recruitment["started"]:
            embed = discord.Embed(
                title="🎵 プロセカ対抗戦",
                description="⚔️ **対抗戦が開始しました！**\n\n観戦者はぜひVCへ！🎤",
                color=discord.Color.green(),
            )
        else:
            embed = discord.Embed(
                title="🎵 プロセカ対抗戦 募集",
                description=recruitment["description"],
                color=discord.Color.blue(),
            )

            embed.add_field(
                name="🕐 開催時間",
                value=recruitment["time"],
                inline=False,
            )

        embed.add_field(
            name=f"👥 参加者 {len(participants)} / {max_people}",
            value=participant_text,
            inline=False,
        )

        embed.set_footer(text=f"募集主: {recruitment['host_name']}")

        return embed

    @app_commands.command(
        name="対抗戦募集",
        description="プロセカ対抗戦の参加者を募集します"
    )
    @app_commands.guild_only()
    @app_commands.describe(
        人数="募集する人数",
        時間="開催日時",
        説明="募集内容の説明"
    )
    async def recruitment(
        self,
        interaction: discord.Interaction,
        人数: int,
        時間: str,
        説明: str
    ):
        if 人数 < 2:
            await interaction.response.send_message(
                "⚠️ 募集人数は2人以上にしてください。",
                ephemeral=True
            )
            return

        if 人数 > 10:
            await interaction.response.send_message(
                "⚠️ 募集人数は10人以下にしてください。\n\n"
                "プロセカ対抗戦は1チーム最大5人です。",
                ephemeral=True
            )
            return

        # 複数ギルドで衝突しないよう、全体一意なinteraction IDを募集IDにする
        recruitment_id = interaction.id

        recruitment_data = {
            "id": recruitment_id,
            "guild_id": interaction.guild_id or 0,
            "host_id": interaction.user.id,
            "host_name": interaction.user.display_name,
            "max_people": 人数,
            "time": 時間,
            "description": 説明,
            "participants": [interaction.user.id],
            "closed": False,
            "started": False,
            "thread": None,
            "thread_id": None,
            "channel_id": interaction.channel_id,
            "message_id": None,
        }

        self.recruitments[recruitment_id] = recruitment_data

        embed = self.create_recruitment_embed(recruitment_data)
        view = RecruitmentView(self, recruitment_id)

        await interaction.response.send_message(
            embed=embed,
            view=view
        )
        message = await interaction.original_response()
        recruitment_data["message_id"] = message.id
        recruitment_data["channel_id"] = message.channel.id
        persist_recruitment(recruitment_data)


class RecruitmentView(discord.ui.View):

    def __init__(self, cog, recruitment_id):
        super().__init__(timeout=None)
        self.cog = cog
        self.recruitment_id = recruitment_id
        recruitment = cog.recruitments.get(recruitment_id)
        if recruitment is not None and recruitment.get("started"):
            self._show_end_button()
        elif recruitment is not None and recruitment.get("closed"):
            self.join_button.disabled = True

    def _show_end_button(self):
        self.clear_items()
        end_button = discord.ui.Button(
            label="対抗戦終了",
            style=discord.ButtonStyle.danger,
            emoji="🏁",
            custom_id="recruit_end_btn",
        )
        end_button.callback = self._end_button_callback
        self.add_item(end_button)

    async def _end_button_callback(self, end_interaction: discord.Interaction):
        from cogs.competition.match import (
            MatchData,
            delete_match_state,
            schedule_match_thread_close,
        )

        match_id = self.recruitment_id
        match_cog = self.cog.bot.get_cog("MatchCog")
        recruitment_data = self.cog.recruitments.get(match_id)

        if recruitment_data is not None:
            if end_interaction.user.id != recruitment_data["host_id"]:
                await end_interaction.response.send_message(
                    "⚠️ 募集主しか対抗戦を終了できません。",
                    ephemeral=True
                )
                return

        active_match = match_cog.matches.pop(match_id, None) if match_cog else None
        if active_match is not None:
            delete_match_state(active_match)
        self.cog.recruitments.pop(match_id, None)
        delete_state(RECRUITMENT_MODE, match_id)

        self.clear_items()

        await end_interaction.response.edit_message(
            content=(
                "🏁 **今日の対抗戦は終了しました！**\n\n"
                "参加してくれたみんなありがとうございました！\n"
                "⏳ *終了から10分後、スレッドは自動的にクローズされます。*"
            ),
            embed=None,
            view=self
        )

        target_thread = None
        if active_match and isinstance(active_match.thread, discord.Thread):
            target_thread = active_match.thread
        elif recruitment_data and isinstance(recruitment_data.get("thread"), discord.Thread):
            target_thread = recruitment_data["thread"]
        elif recruitment_data and recruitment_data.get("thread_id"):
            target_thread = await resolve_channel(self.cog.bot, recruitment_data["thread_id"])

        if target_thread:
            helper_match = active_match or MatchData(
                host_id=end_interaction.user.id,
                participants=[],
                thread=target_thread,
            )
            schedule_match_thread_close(helper_match, target_thread)

    @discord.ui.button(
        label="参加",
        style=discord.ButtonStyle.success,
        emoji="🟢",
        custom_id="recruit_join_btn"
    )
    async def join_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        recruitment = self.cog.recruitments.get(self.recruitment_id)

        if recruitment is None:
            await interaction.response.send_message(
                "⚠️ この募集は存在しません。",
                ephemeral=True
            )
            return

        if recruitment["closed"]:
            await interaction.response.send_message(
                "🔒 この募集は終了しています。",
                ephemeral=True
            )
            return

        user_id = interaction.user.id

        if user_id in recruitment["participants"]:
            await interaction.response.send_message(
                "⚠️ すでに参加しています！",
                ephemeral=True
            )
            return

        recruitment["participants"].append(user_id)
        persist_recruitment(recruitment)

        if len(recruitment["participants"]) >= recruitment["max_people"]:
            recruitment["closed"] = True
            self.join_button.disabled = True
            persist_recruitment(recruitment)

        await interaction.response.edit_message(
            embed=self.cog.create_recruitment_embed(recruitment),
            view=self
        )

    @discord.ui.button(
        label="辞退",
        style=discord.ButtonStyle.danger,
        emoji="🔴",
        custom_id="recruit_leave_btn"
    )
    async def leave_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        recruitment = self.cog.recruitments.get(self.recruitment_id)

        if recruitment is None:
            await interaction.response.send_message(
                "⚠️ この募集は存在しません。",
                ephemeral=True
            )
            return

        user_id = interaction.user.id

        if user_id not in recruitment["participants"]:
            await interaction.response.send_message(
                "⚠️ あなたは参加していません。",
                ephemeral=True
            )
            return

        recruitment["participants"].remove(user_id)
        recruitment["closed"] = False
        self.join_button.disabled = False
        persist_recruitment(recruitment)

        await interaction.response.edit_message(
            embed=self.cog.create_recruitment_embed(recruitment),
            view=self
        )

    @discord.ui.button(
        label="募集削除",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="recruit_delete_btn"
    )
    async def delete_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        recruitment = self.cog.recruitments.get(self.recruitment_id)

        if recruitment is None:
            await interaction.response.send_message(
                "⚠️ この募集はすでに削除されています。",
                ephemeral=True
            )
            return

        if interaction.user.id != recruitment["host_id"]:
            await interaction.response.send_message(
                "⚠️ 募集主しか募集を削除できません。",
                ephemeral=True
            )
            return

        del self.cog.recruitments[self.recruitment_id]
        delete_state(RECRUITMENT_MODE, self.recruitment_id)

        await interaction.response.edit_message(
            content="🗑️ **この募集は削除されました。**",
            embed=None,
            view=None
        )

    @discord.ui.button(
        label="対抗戦開始",
        style=discord.ButtonStyle.primary,
        emoji="⚔️",
        custom_id="recruit_start_btn"
    )
    async def start_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        recruitment = self.cog.recruitments.get(self.recruitment_id)

        if recruitment is None:
            await interaction.response.send_message(
                "⚠️ この募集は存在しません。",
                ephemeral=True
            )
            return

        if interaction.user.id != recruitment["host_id"]:
            await interaction.response.send_message(
                "⚠️ 募集主しか対抗戦を開始できません。",
                ephemeral=True
            )
            return

        if recruitment["started"]:
            await interaction.response.send_message(
                "⚠️ 対抗戦はすでに開始しています。",
                ephemeral=True
            )
            return

        participants = recruitment["participants"]

        if len(participants) < 2:
            await interaction.response.send_message(
                "⚠️ 参加者が2人以上必要です。",
                ephemeral=True
            )
            return

        if len(participants) % 2 != 0:
            await interaction.response.send_message(
                "⚠️ 参加者が奇数です。\n\n"
                "観戦する人に募集パネルから辞退してもらってください。",
                ephemeral=True
            )
            return

        team_size = len(participants) // 2

        if team_size > 5:
            await interaction.response.send_message(
                "⚠️ 1チームの最大人数は5人です。",
                ephemeral=True
            )
            return

        match_cog = self.cog.bot.get_cog("MatchCog")

        if match_cog is None:
            await interaction.response.send_message(
                "⚠️ 対抗戦システムの読み込みに失敗しています。",
                ephemeral=True
            )
            return

        from cogs.competition.match import (
            MatchData,
            MatchControlView,
            cancel_match_thread_close,
            persist_match,
        )

        match_id = self.recruitment_id

        match = MatchData(
            host_id=recruitment["host_id"],
            participants=list(participants),
            guild_id=recruitment.get("guild_id") or interaction.guild_id or 0,
        )
        match.match_id = match_id

        match_cog.matches[match_id] = match

        recruitment["started"] = True
        recruitment["closed"] = True
        persist_recruitment(recruitment)

        self._show_end_button()

        await interaction.response.edit_message(
            embed=self.cog.create_recruitment_embed(recruitment),
            view=self
        )

        try:
            thread_name = f"⚔️ プロセカ対抗戦ルーム ({recruitment['time']})"
            try:
                thread = await interaction.message.create_thread(
                    name=thread_name,
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    auto_archive_duration=1440,
                )
            except Exception:
                thread = await interaction.message.create_thread(
                    name=thread_name,
                    auto_archive_duration=1440,
                )

            for uid in participants:
                member = interaction.guild.get_member(uid) if interaction.guild else None
                if member and not member.bot:
                    try:
                        await thread.add_user(member)
                    except Exception:
                        pass

            match.thread = thread
            recruitment["thread"] = thread
            recruitment["thread_id"] = thread.id
            cancel_match_thread_close(match)
            persist_recruitment(recruitment)

            participant_mentions = " ".join(
                f"<@{user_id}>" for user_id in participants
            )

            control_view = MatchControlView(
                match_cog,
                match_id
            )

            match.control_message = await thread.send(
                f"⚔️ **対抗戦専用スレッドが作成されました！**\n\n"
                f"招待メンバー: {participant_mentions}\n\n"
                f"🔴 **TEAM A**: (未設定)\n"
                f"🔵 **TEAM B**: (未設定)\n\n"
                "まずは下のボタンから**「チーム分けとルール設定」**を行ってください！\n"
                "主催者は `/曲選択` コマンドで曲を登録してください！",
                view=control_view
            )

            persist_match(match)
            await interaction.followup.send(
                f"✅ 対抗戦を開始し、専用スレッドを作成しました！ 👉 {thread.mention}",
                ephemeral=True
            )

        except Exception:
            import logging

            logging.exception("対抗戦スレッド作成エラー")

            await interaction.followup.send(
                "⚠️ スレッドの作成に失敗しました。"
                "Botの権限を確認してください。",
                ephemeral=True
            )


async def restore_recruitments(cog: RecruitmentCog):
    """保存済み募集を復元し、募集パネルを再登録する。"""
    for session_key, state in load_states(RECRUITMENT_MODE):
        try:
            recruitment = recruitment_from_state(state)
            channel = await resolve_channel(cog.bot, recruitment.get("channel_id"))
            if channel is None:
                logger.warning("募集の復元を破棄しました（チャンネルが見つかりません）: id=%s", session_key)
                delete_state(RECRUITMENT_MODE, session_key)
                continue
            if recruitment.get("thread_id"):
                recruitment["thread"] = await resolve_channel(cog.bot, recruitment["thread_id"])
            cog.recruitments[recruitment["id"]] = recruitment

            view = RecruitmentView(cog, recruitment["id"])
            message = await fetch_panel_message(channel, recruitment.get("message_id"))
            if message is not None:
                cog.bot.add_view(view, message_id=message.id)
                try:
                    await message.edit(embed=cog.create_recruitment_embed(recruitment), view=view)
                except Exception:
                    pass
            else:
                message = await channel.send(
                    content="♻️ Bot再起動のため募集を復元しました。",
                    embed=cog.create_recruitment_embed(recruitment),
                    view=view,
                )
                recruitment["message_id"] = message.id
                recruitment["channel_id"] = message.channel.id
                persist_recruitment(recruitment)
            logger.info("募集を復元しました: id=%s", recruitment["id"])
        except Exception:
            logger.exception("募集の復元に失敗しました: id=%s", session_key)


async def setup(bot):
    await bot.add_cog(RecruitmentCog(bot))