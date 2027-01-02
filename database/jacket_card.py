"""ジャケットアセットキャッシュ＋カード画像生成。

songs.json の jacket（assetbundleName）からジャケット画像を
data/assets/jackets/ へローカルキャッシュし、Pillow で
ジャケット付きカード画像を生成する。

取得元はネネロボ assetdata-downloader と同じ
https://storage.sekai.best/sekai-jp-assets/music/jacket/<name>/<name>.png
ジャケット画像自体はリポジトリに同梱しない（各自のキャッシュに取得する）。

キャッシュは容量上限（JACKET_CACHE_MAX_MB、既定2048MB）と
再取得条件（JACKET_CACHE_TTL_DAYS、既定90日）を持つ。
上限を超えたら古いものから削除する。
"""
import io
import json
import os
import time
import urllib.request
from pathlib import Path

JACKET_BASE_URL = "https://storage.sekai.best/sekai-jp-assets/music/jacket"
SONGS_JSON_PATH = Path(os.getenv("SONGS_JSON_PATH", "songs.json"))


def cache_dir() -> Path:
    return Path(os.getenv("JACKET_CACHE_DIR", "data/assets/jackets"))


def _max_bytes() -> int:
    return int(os.getenv("JACKET_CACHE_MAX_MB", "2048")) * 1024 * 1024


def _ttl_seconds() -> float:
    return float(os.getenv("JACKET_CACHE_TTL_DAYS", "90")) * 86400


def find_jacket_name(title: str, songs_json_path=SONGS_JSON_PATH) -> str | None:
    """songs.json から曲名でジャケット名（assetbundleName）を引く。"""
    try:
        data = json.loads(Path(songs_json_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    for song in data.get("songs", []):
        if song.get("title") == title:
            return song.get("jacket")
    return None


def _prune_cache(directory: Path) -> None:
    files = [p for p in directory.glob("*.png") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    if total <= _max_bytes():
        return
    for p in sorted(files, key=lambda p: p.stat().st_mtime):
        if total <= _max_bytes():
            break
        total -= p.stat().st_size
        p.unlink(missing_ok=True)


def ensure_jacket(jacket_name: str, directory: Path | None = None) -> Path | None:
    """ジャケット画像をキャッシュへ取得してパスを返す。失敗時は None。"""
    if not jacket_name or "/" in jacket_name or ".." in jacket_name:
        return None
    directory = directory or cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / f"{jacket_name}.png"
    if dest.exists() and time.time() - dest.stat().st_mtime < _ttl_seconds():
        return dest
    url = f"{JACKET_BASE_URL}/{jacket_name}/{jacket_name}.png"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "TamaribaBot-custom"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
    except Exception:
        return dest if dest.exists() else None
    tmp = dest.with_suffix(".png.tmp")
    tmp.write_bytes(payload)
    tmp.replace(dest)
    _prune_cache(directory)
    return dest


def render_song_card(title: str, difficulty: str, level: str,
                     jacket_path: Path | None = None) -> bytes:
    """ジャケット付きカード画像（PNGバイト列）を生成する。"""
    from PIL import Image, ImageDraw, ImageFont

    width, height = 800, 450
    card = Image.new("RGB", (width, height), (24, 24, 38))
    draw = ImageDraw.Draw(card)

    jacket_size = 360
    if jacket_path and Path(jacket_path).exists():
        try:
            jacket = Image.open(jacket_path).convert("RGB").resize((jacket_size, jacket_size))
            card.paste(jacket, (45, 45))
        except Exception:
            draw.rectangle([45, 45, 45 + jacket_size, 45 + jacket_size], fill=(60, 60, 80))
    else:
        draw.rectangle([45, 45, 45 + jacket_size, 45 + jacket_size], fill=(60, 60, 80))

    def font(size: int):
        for candidate in (
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ):
            if Path(candidate).exists():
                try:
                    return ImageFont.truetype(candidate, size)
                except Exception:
                    pass
        return ImageFont.load_default()

    x = 45 + jacket_size + 40
    draw.text((x, 90), title, fill=(255, 255, 255), font=font(34))
    draw.text((x, 170), difficulty, fill=(180, 180, 255), font=font(30))
    draw.text((x, 230), f"Lv.{level}", fill=(255, 220, 120), font=font(44))

    buf = io.BytesIO()
    card.save(buf, format="PNG")
    return buf.getvalue()


def make_song_card_file(title: str, difficulty: str, level: str) -> bytes | None:
    """曲名からジャケットを取得してカード画像を作る。失敗時は None。"""
    try:
        jacket_name = find_jacket_name(title)
        jacket_path = ensure_jacket(jacket_name) if jacket_name else None
        return render_song_card(title, difficulty, level, jacket_path)
    except Exception:
        return None
