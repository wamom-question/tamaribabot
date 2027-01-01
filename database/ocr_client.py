"""リザルトOCRプロバイダの抽象化。

環境変数 OCR_PROVIDER で方式を選ぶ:
- none（既定）: OCR無効。手入力のみ
- api: ネネロボ公開API（OCR_API_URL / OCR_API_KEY）
- sekai-calc: 同梱サイドカー（OCR_SEKAI_CALC_URL）

どちらも POST /ocr に multipart の image を送り、
{"results": [{"player": 1, "perfect": ..., ...}]} を返す同じ形なので、
レスポンス変換は共通。失敗は例外にせず OcrResult(ok=False) で返し、
呼び出し側で手入力へ誘導する。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

PROVIDER_NONE = "none"
PROVIDER_API = "api"
PROVIDER_SEKAI_CALC = "sekai-calc"
_VALID_PROVIDERS = {PROVIDER_NONE, PROVIDER_API, PROVIDER_SEKAI_CALC}

DEFAULT_API_URL = "https://nenelobo-calc.wamom.f5.si"
DEFAULT_SEKAI_CALC_URL = "http://sekai-calc:5000"
# 公開APIは数十秒かかることがある（docs/api.md: タイムアウト120秒以上推奨）
DEFAULT_TIMEOUT_SECONDS = 150


@dataclass
class OcrCounts:
    perfect: int = 0
    great: int = 0
    good: int = 0
    bad: int = 0
    miss: int = 0
    player: int = 1
    song_title: str | None = None
    song_difficulty: str | None = None

    @property
    def clear_type(self) -> str:
        """AP / FC / その他。FCはBAD・MISS無し（GOODはFC維持）。"""
        if self.great == 0 and self.good == 0 and self.bad == 0 and self.miss == 0:
            return "AP"
        if self.bad == 0 and self.miss == 0:
            return "FC"
        return "その他"

    def summary(self) -> str:
        return (
            f"PERFECT {self.perfect} / GREAT {self.great} / GOOD {self.good} "
            f"/ BAD {self.bad} / MISS {self.miss}（{self.clear_type}）"
        )


@dataclass
class OcrResult:
    ok: bool
    counts: list[OcrCounts] = field(default_factory=list)
    error: str | None = None


def get_provider(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    provider = (env.get("OCR_PROVIDER") or PROVIDER_NONE).strip().lower()
    if provider not in _VALID_PROVIDERS:
        logger.warning("OCR_PROVIDER=%r は未対応のため none として扱います", provider)
        return PROVIDER_NONE
    return provider


def ocr_enabled(env: dict | None = None) -> bool:
    return get_provider(env) != PROVIDER_NONE


def _endpoint_and_headers(provider: str, env: dict) -> tuple[str, dict]:
    if provider == PROVIDER_API:
        base = (env.get("OCR_API_URL") or DEFAULT_API_URL).rstrip("/")
        headers = {}
        api_key = (env.get("OCR_API_KEY") or "").strip()
        if api_key:
            headers["X-API-Key"] = api_key
        return f"{base}/ocr", headers
    base = (env.get("OCR_SEKAI_CALC_URL") or DEFAULT_SEKAI_CALC_URL).rstrip("/")
    return f"{base}/ocr", {}


def parse_ocr_response(payload: object) -> OcrResult:
    """API / SEKAI-calc 共通のレスポンスJSONを OcrResult に変換する。"""
    if not isinstance(payload, dict):
        return OcrResult(ok=False, error="OCRレスポンスの形式が不正です")
    if payload.get("error"):
        return OcrResult(ok=False, error=str(payload["error"]))
    rows = payload.get("results")
    if not isinstance(rows, list) or not rows:
        return OcrResult(ok=False, error="リザルトを認識できませんでした")

    counts: list[OcrCounts] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("error") or row.get("disconnected"):
            continue
        try:
            counts.append(OcrCounts(
                perfect=int(row.get("perfect") or 0),
                great=int(row.get("great") or 0),
                good=int(row.get("good") or 0),
                bad=int(row.get("bad") or 0),
                miss=int(row.get("miss") or 0),
                player=int(row.get("player") or len(counts) + 1),
                song_title=row.get("song_title"),
                song_difficulty=row.get("song_difficulty"),
            ))
        except (TypeError, ValueError):
            continue
    if not counts:
        return OcrResult(ok=False, error="リザルトを認識できませんでした")
    return OcrResult(ok=True, counts=counts)


async def _post_image(url: str, headers: dict, image: bytes, filename: str,
                      content_type: str, timeout: float) -> tuple[int, object]:
    import aiohttp

    form = aiohttp.FormData()
    form.add_field("image", image, filename=filename, content_type=content_type)
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        async with session.post(url, data=form, headers=headers) as resp:
            try:
                payload = await resp.json(content_type=None)
            except Exception:
                payload = None
            return resp.status, payload


async def recognize_result_image(
    image: bytes,
    filename: str = "result.png",
    content_type: str = "image/png",
    env: dict | None = None,
    transport=None,
) -> OcrResult:
    """画像をOCRして判定数を返す。失敗しても例外は投げない。

    transport はテスト用の差し替え口で、
    async (url, headers, image, filename, content_type, timeout) -> (status, payload)。
    """
    env = os.environ if env is None else env
    provider = get_provider(env)
    if provider == PROVIDER_NONE:
        return OcrResult(ok=False, error="OCRが無効です（OCR_PROVIDER=none）")

    url, headers = _endpoint_and_headers(provider, env)
    try:
        timeout = float(env.get("OCR_TIMEOUT_SECONDS") or DEFAULT_TIMEOUT_SECONDS)
    except ValueError:
        timeout = DEFAULT_TIMEOUT_SECONDS
    post = transport or _post_image
    try:
        status, payload = await post(url, headers, image, filename, content_type, timeout)
    except Exception as exc:  # 接続失敗・タイムアウト等は手入力へ誘導
        logger.warning("OCRリクエスト失敗 (%s): %s", provider, exc)
        return OcrResult(ok=False, error="OCRサーバーに接続できませんでした")

    if status != 200:
        message = None
        if isinstance(payload, dict):
            message = payload.get("message") or payload.get("error")
        logger.warning("OCRエラー応答 (%s): HTTP %s %s", provider, status, message)
        if status == 429:
            return OcrResult(ok=False, error="OCRが混雑しています。少し待つか手入力してください")
        if status == 401:
            return OcrResult(ok=False, error="OCR APIキーが正しくありません")
        return OcrResult(ok=False, error=f"OCRでエラーが発生しました（HTTP {status}）")
    return parse_ocr_response(payload)
