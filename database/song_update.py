"""マスターデータから songs.json（主形式）と songs.csv（互換用）を生成する。

取得元は Sekai-World の sekai-master-db-diff（NENELoBo の
assetdata-downloader と同じ取得元・同じファイル）。
カタログの形は NENELoBo の bot/songpick.js buildCatalog に寄せている:
songs[] が {id, title, jacket, difficulties: {expert: {level, notes}}}。
ただし buildCatalog は isPlus を落としているため、TamaribaBot の
レベル表記「29+」に必要な plus だけ各難易度に追加した。
phrase / tags / collaboration 等は TamaribaBot では使わないので含めない。

除外条件も buildCatalog と同じ考え方:
- publishedAt が未来の曲（未公開）
- limitedTimeMusics に載っていて、現在が公開期間外の曲
  （期間限定メドレーやフル尺版など。同名曲の重複もこれで解消される）
"""

import csv
import io
import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MASTER_DATA_BASE_URL = (
    "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff"
    "/refs/heads/main"
)
MASTER_DATA_FILES = ("musics.json", "musicDifficulties.json", "limitedTimeMusics.json")

# TamaribaBot が使う難易度（CSV列順もこの順）
DIFFICULTIES = ("expert", "master", "append")


def fetch_master_data(base_url=MASTER_DATA_BASE_URL, timeout=30):
    """マスターデータ3ファイルを取得して dict で返す。"""
    data = {}
    for name in MASTER_DATA_FILES:
        url = f"{base_url}/{name}"
        request = urllib.request.Request(
            url, headers={"User-Agent": "TamaribaBot song updater"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data[name.removesuffix(".json")] = json.loads(
                response.read().decode("utf-8")
            )
    return data


def load_master_data_from_dir(directory):
    """ローカルに置いたマスターデータJSONを読む（オフライン検証用）。"""
    directory = Path(directory)
    data = {}
    for name in MASTER_DATA_FILES:
        path = directory / name
        if path.exists():
            data[name.removesuffix(".json")] = json.loads(
                path.read_text(encoding="utf-8")
            )
    return data


def _limited_time_excluded_ids(entries, now_ms):
    """公開期間外の期間限定曲ID集合。複数期間あれば1つでも期間内なら含める。

    NENELoBo songpick.js の limitedTimeExcludedIds と同じ判定。
    """
    periods_by_music = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        music_id = entry.get("musicId")
        start_at = entry.get("startAt")
        end_at = entry.get("endAt")
        if not isinstance(music_id, int):
            continue
        if not isinstance(start_at, (int, float)) or not isinstance(
            end_at, (int, float)
        ):
            continue
        periods_by_music.setdefault(music_id, []).append((start_at, end_at))
    return {
        music_id
        for music_id, periods in periods_by_music.items()
        if not any(start <= now_ms <= end for start, end in periods)
    }


def build_catalog(musics, music_difficulties, limited_time_musics=None, now_ms=None):
    """マスターデータからカタログ dict を生成する。戻り値は (catalog, warnings)。

    catalog は {"generatedAt": ISO8601, "source": URL, "songs": [...]}。
    songs は曲ID順で、各要素は
    {id, title, jacket, difficulties: {expert: {level, plus, notes}, ...}}。
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    excluded_ids = _limited_time_excluded_ids(limited_time_musics, now_ms)

    difficulties_by_music = {}
    for diff in music_difficulties or []:
        if not isinstance(diff, dict):
            continue
        difficulty = diff.get("musicDifficulty")
        if difficulty not in DIFFICULTIES:
            continue
        difficulties_by_music.setdefault(diff.get("musicId"), {})[difficulty] = {
            "level": diff["playLevel"],
            "plus": bool(diff.get("isPlus")),
            "notes": diff["totalNoteCount"],
        }

    songs = []
    seen_titles = {}
    warnings = []
    for music in sorted(musics or [], key=lambda m: m.get("id", 0)):
        if not isinstance(music, dict) or not isinstance(music.get("id"), int):
            continue
        published_at = music.get("publishedAt")
        if isinstance(published_at, (int, float)) and published_at > now_ms:
            continue  # 未公開
        if music["id"] in excluded_ids:
            continue  # 期間限定・期間外
        title = (music.get("title") or "").strip()
        difficulties = difficulties_by_music.get(music["id"], {})
        if not title or not difficulties:
            continue
        if title in seen_titles:
            # DBは曲名＋難易度で一意なため、同名曲は難易度を補完して統合する
            warnings.append(f"同名曲を統合: {title} (id={music['id']})")
            existing = seen_titles[title]
            for difficulty, value in difficulties.items():
                existing["difficulties"].setdefault(difficulty, value)
            continue
        song = {
            "id": music["id"],
            "title": title,
            "jacket": music.get("assetbundleName"),
            "difficulties": {
                difficulty: difficulties[difficulty]
                for difficulty in DIFFICULTIES
                if difficulty in difficulties
            },
        }
        seen_titles[title] = song
        songs.append(song)

    catalog = {
        "generatedAt": datetime.fromtimestamp(
            now_ms / 1000, tz=timezone.utc
        ).isoformat(),
        "source": MASTER_DATA_BASE_URL,
        "songs": songs,
    }
    return catalog, warnings


def level_label(difficulty_value):
    """{level: 29, plus: True} -> '29+'"""
    return f"{difficulty_value['level']}{'+' if difficulty_value.get('plus') else ''}"


def catalog_to_rows(catalog):
    """カタログを従来 songs.csv 形式の7列行リストに変換する。"""
    rows = []
    for song in catalog.get("songs", []):
        difficulties = song.get("difficulties", {})
        levels = [
            level_label(difficulties[d]) if d in difficulties else "-"
            for d in DIFFICULTIES
        ]
        combos = [
            str(difficulties[d]["notes"]) if d in difficulties else "-"
            for d in DIFFICULTIES
        ]
        rows.append([song["title"], *levels, *combos])
    return rows


def rows_to_csv_text(rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerows(rows)
    return buffer.getvalue()


def read_csv_rows(csv_path):
    """既存 songs.csv を {曲名: 行} で読む。無ければ空dict。"""
    csv_path = Path(csv_path)
    if not csv_path.exists():
        return {}
    rows = {}
    with open(csv_path, mode="r", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) >= 7 and row[0].strip():
                rows[row[0].strip()] = [row[0].strip(), *row[1:7]]
    return rows


def read_songs_json(json_path):
    """songs.json を読む。無ければ None。"""
    json_path = Path(json_path)
    if not json_path.exists():
        return None
    return json.loads(json_path.read_text(encoding="utf-8"))


def diff_rows(old_rows, new_rows):
    """既存CSV形式 {曲名: 行} と新しい行リストの差分。"""
    new_by_title = {row[0]: row for row in new_rows}
    added = [new_by_title[t] for t in new_by_title if t not in old_rows]
    removed = [old_rows[t] for t in old_rows if t not in new_by_title]
    changed = [
        (old_rows[t], new_by_title[t])
        for t in new_by_title
        if t in old_rows and old_rows[t][1:] != new_by_title[t][1:]
    ]
    return {"added": added, "removed": removed, "changed": changed}


def diff_catalogs(old_catalog, new_catalog):
    """songs.json 同士の差分（CSV形式の行で表示する）。"""
    old_rows = {row[0]: row for row in catalog_to_rows(old_catalog or {"songs": []})}
    return diff_rows(old_rows, catalog_to_rows(new_catalog))


def format_diff(diff):
    lines = [
        f"追加 {len(diff['added'])}曲 / 削除 {len(diff['removed'])}曲 / "
        f"変更 {len(diff['changed'])}曲"
    ]
    for row in diff["added"]:
        lines.append(f"  + {','.join(row)}")
    for row in diff["removed"]:
        lines.append(f"  - {','.join(row)}")
    for old, new in diff["changed"]:
        lines.append(f"  ~ {old[0]}: {','.join(old[1:])} -> {','.join(new[1:])}")
    return "\n".join(lines)


def _write_atomic(path, text):
    """一時ファイル経由で置き換える（途中で落ちても壊れない）。"""
    path = Path(path)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def update_songs_json(json_path, data=None, now_ms=None, fallback_csv_path=None):
    """マスターデータから songs.json を生成して書き換える。

    差分は既存 songs.json と比較し、無ければ fallback_csv_path の
    songs.csv と比較する（移行時の確認用）。
    戻り値は (生成曲数, 差分dict, warnings)。
    """
    if data is None:
        data = fetch_master_data()
    catalog, warnings = build_catalog(
        data.get("musics"),
        data.get("musicDifficulties"),
        data.get("limitedTimeMusics"),
        now_ms=now_ms,
    )
    if not catalog["songs"]:
        raise ValueError("生成結果が0曲のため、既存の曲データを保持します")
    old_catalog = read_songs_json(json_path)
    if old_catalog is not None:
        diff = diff_catalogs(old_catalog, catalog)
    elif fallback_csv_path is not None:
        diff = diff_rows(read_csv_rows(fallback_csv_path), catalog_to_rows(catalog))
    else:
        diff = diff_catalogs(None, catalog)
    _write_atomic(
        json_path, json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
    )
    return len(catalog["songs"]), diff, warnings


def update_songs_csv(csv_path, data=None, now_ms=None):
    """互換用: 従来形式の songs.csv を生成して書き換える。"""
    if data is None:
        data = fetch_master_data()
    catalog, warnings = build_catalog(
        data.get("musics"),
        data.get("musicDifficulties"),
        data.get("limitedTimeMusics"),
        now_ms=now_ms,
    )
    rows = catalog_to_rows(catalog)
    if not rows:
        raise ValueError("生成結果が0曲のため、既存の songs.csv を保持します")
    diff = diff_rows(read_csv_rows(csv_path), rows)
    _write_atomic(csv_path, rows_to_csv_text(rows))
    return len(rows), diff, warnings
