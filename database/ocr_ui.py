"""リザルト画像入力の共通UIヘルパー。

「画像から入力」ボタンから呼ばれる想定で、
画像アップロード待ち → OCR → 判定数の提示 → 確定 / 手入力で直す、
までの流れをモード共通で持つ。確定時の処理（apply_*_result 等への
受け渡し）は on_confirm コールバックで各モードが持つ。
"""
from __future__ import annotations

import asyncio
import logging

import discord

from database.ocr_client import OcrCounts, recognize_result_image

logger = logging.getLogger(__name__)

UPLOAD_TIMEOUT_SECONDS = 120
_IMAGE_CONTENT_TYPES = {"image/png", "image/jpeg", "image/webp"}


class OcrConfirmView(discord.ui.View):
    """OCR結果の確認。マルチ画像ではプレイヤー選択も兼ねる。"""

    def __init__(self, counts_list: list[OcrCounts], on_confirm, on_manual):
        super().__init__(timeout=180)
        self.counts_list = counts_list
        self.on_confirm = on_confirm
        self.on_manual = on_manual
        self.selected = counts_list[0] if len(counts_list) == 1 else None

        if len(counts_list) > 1:
            options = [
                discord.SelectOption(
                    label=f"プレイヤー{c.player}: {c.summary()}"[:100],
                    value=str(idx),
                )
                for idx, c in enumerate(counts_list)
            ]
            select = discord.ui.Select(
                placeholder="自分のリザルトを選んでください", options=options
            )
            select.callback = self._on_select
            self.add_item(select)

        confirm_btn = discord.ui.Button(
            label="✅ この内容で確定", style=discord.ButtonStyle.success
        )
        confirm_btn.callback = self._on_confirm
        self.add_item(confirm_btn)

        manual_btn = discord.ui.Button(
            label="✍️ 手入力で直す", style=discord.ButtonStyle.secondary
        )
        manual_btn.callback = self._on_manual
        self.add_item(manual_btn)

    async def _on_select(self, interaction: discord.Interaction):
        idx = int(interaction.data["values"][0])
        self.selected = self.counts_list[idx]
        await interaction.response.send_message(
            f"プレイヤー{self.selected.player}を選択しました。"
            "「この内容で確定」を押してください。",
            ephemeral=True,
        )

    async def _on_confirm(self, interaction: discord.Interaction):
        if self.selected is None:
            await interaction.response.send_message(
                "⚠️ 先に自分のリザルトを選んでください。", ephemeral=True
            )
            return
        for item in self.children:
            item.disabled = True
        try:
            await interaction.message.edit(view=self)
        except Exception:
            pass
        await self.on_confirm(interaction, self.selected)

    async def _on_manual(self, interaction: discord.Interaction):
        await self.on_manual(interaction)


class OcrFallbackView(discord.ui.View):
    """OCR失敗時に手入力へ誘導するだけのView。"""

    def __init__(self, on_manual):
        super().__init__(timeout=180)
        manual_btn = discord.ui.Button(
            label="✍️ 手入力する", style=discord.ButtonStyle.primary
        )

        async def _callback(interaction: discord.Interaction):
            await on_manual(interaction)

        manual_btn.callback = _callback
        self.add_item(manual_btn)


async def start_ocr_input(interaction: discord.Interaction, on_confirm, on_manual):
    """画像アップロードを待ってOCRし、確認Viewを出す。

    アップロード待ちは押した本人・同じチャンネル・タイムアウト付きに
    限定し、他人の画像を拾わない。
    on_confirm: async (interaction, OcrCounts)
    on_manual:  async (interaction)  手入力UIを出す
    """
    await interaction.response.send_message(
        "📷 リザルト画像をこのチャンネルにアップロードしてください"
        f"（{UPLOAD_TIMEOUT_SECONDS}秒以内）。手入力に戻る場合はそのまま"
        "「リザルト入力」からどうぞ。",
        ephemeral=True,
    )
    bot = interaction.client
    channel_id = interaction.channel_id
    user_id = interaction.user.id

    def check(message: discord.Message) -> bool:
        if message.author.id != user_id or message.channel.id != channel_id:
            return False
        return any(
            (att.content_type or "").split(";")[0] in _IMAGE_CONTENT_TYPES
            for att in message.attachments
        )

    try:
        message = await bot.wait_for(
            "message", check=check, timeout=UPLOAD_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        await interaction.followup.send(
            "⏰ 画像のアップロード待ちがタイムアウトしました。手入力してください。",
            view=OcrFallbackView(on_manual),
            ephemeral=True,
        )
        return

    attachment = next(
        att for att in message.attachments
        if (att.content_type or "").split(";")[0] in _IMAGE_CONTENT_TYPES
    )
    await interaction.followup.send("🔍 画像を読み取っています…", ephemeral=True)
    try:
        image = await attachment.read()
    except Exception:
        logger.exception("添付画像のダウンロードに失敗")
        await interaction.followup.send(
            "⚠️ 画像をダウンロードできませんでした。手入力してください。",
            view=OcrFallbackView(on_manual),
            ephemeral=True,
        )
        return

    result = await recognize_result_image(
        image,
        filename=attachment.filename or "result.png",
        content_type=(attachment.content_type or "image/png").split(";")[0],
    )
    if not result.ok:
        await interaction.followup.send(
            f"⚠️ {result.error or 'OCRに失敗しました'}。手入力してください。",
            view=OcrFallbackView(on_manual),
            ephemeral=True,
        )
        return

    lines = []
    for c in result.counts:
        song = f"【{c.song_difficulty}】{c.song_title} " if c.song_title else ""
        lines.append(f"プレイヤー{c.player}: {song}{c.summary()}")
    await interaction.followup.send(
        "📷 読み取り結果です。間違いなければ確定してください。\n" + "\n".join(lines),
        view=OcrConfirmView(result.counts, on_confirm, on_manual),
        ephemeral=True,
    )
