# main.py

from database.database import DB_PATH, Database
from database.pg_store import ensure_pg_schema, get_database_url, migrate_from_sqlite
import logging
import os
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv


# .env ファイルから環境変数を読み込む
load_dotenv()

# ログ設定（標準出力が基本。LOG_FILE指定時のみファイルにも出す）
_log_handlers: list[logging.Handler] = [logging.StreamHandler()]
_log_file = os.getenv("LOG_FILE")
if _log_file:
    _log_handlers.append(logging.FileHandler(_log_file, encoding="utf-8"))

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    handlers=_log_handlers,
)

logger = logging.getLogger("CommunityHubBot")


class CommunityHubBot(commands.Bot):

    def __init__(self):
        # DiscordのIntent設定
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True

        super().__init__(
            command_prefix="!",
            intents=intents,
        )

        self.db = Database()

    async def setup_hook(self):
        # PostgreSQL必須（DATABASE_URL未設定ならここで止まる）
        get_database_url()
        ensure_pg_schema()
        migrated = migrate_from_sqlite(DB_PATH)
        if migrated["config"] or migrated["ratings"]:
            logger.info(
                "SQLiteからPostgreSQLへ移行しました: 設定%d件 / ポイント%d件",
                migrated["config"], migrated["ratings"],
            )
        await self.db.initialize()

        """Bot起動時に一度だけ実行される処理"""

        logger.info("Cogの読み込みを開始します...")

        cogs_dir = Path(__file__).parent / "cogs"

        # cogsフォルダ内のPythonファイルを検索
        if cogs_dir.exists():
            for file in cogs_dir.rglob("*.py"):

                # __init__.py は読み込まない
                if file.name == "__init__.py":
                    continue

                # ファイルパスをCogのモジュール名に変換
                relative_path = file.relative_to(
                    Path(__file__).parent
                ).with_suffix("")

                extension = ".".join(relative_path.parts)

                try:
                    await self.load_extension(extension)
                    logger.info(f"読み込み成功: {extension}")

                except Exception:
                    logger.exception(f"読み込み失敗: {extension}")

        # スラッシュコマンドをDiscordに同期
        await self.tree.sync()

        logger.info("スラッシュコマンドの同期が完了しました！")

    async def on_ready(self):
        """Discordへの接続完了時に実行"""

        logger.info(f"ログイン成功: {self.user}")
        logger.info(f"Bot ID: {self.user.id}")

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        """コマンド実行時のエラーを利用者へ短く返し、想定外のものはログに残す"""

        # Cog側で個別のエラーハンドラが処理済みの場合は何もしない
        if ctx.command is not None and ctx.command.has_error_handler():
            return
        if ctx.cog is not None and ctx.cog.has_error_handler():
            return

        if isinstance(error, commands.CommandNotFound):
            await ctx.send("⚠️ そのコマンドは存在しません。")
        elif isinstance(error, commands.MissingPermissions):
            await ctx.send("⚠️ このコマンドを実行する権限がありません。")
        elif isinstance(error, commands.BotMissingPermissions):
            await ctx.send("⚠️ Botに必要な権限が不足しています。サーバー管理者に確認してください。")
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(f"⚠️ 引数が不足しています: `{error.param.name}`")
        elif isinstance(error, commands.BadArgument):
            await ctx.send("⚠️ 引数の形式が正しくありません。")
        elif isinstance(error, commands.NoPrivateMessage):
            await ctx.send("⚠️ このコマンドはDMでは使えません。")
        elif isinstance(error, commands.CheckFailure):
            await ctx.send("⚠️ このコマンドを実行できません。")
        else:
            logger.exception(
                "コマンド実行中にエラーが発生しました: %s",
                ctx.command.qualified_name if ctx.command else "(不明)",
                exc_info=error,
            )
            await ctx.send("⚠️ コマンドの実行中にエラーが発生しました。")


# Botの起動
def main():
    token = os.getenv("DISCORD_TOKEN")

    if not token:
        raise RuntimeError(
            "DISCORD_TOKENが設定されていません。.envを確認してください。"
        )

    bot = CommunityHubBot()
    bot.run(token)


if __name__ == "__main__":
    main()