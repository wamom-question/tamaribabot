"""database/song_update.py の変換ロジックのテスト。"""

from database.song_update import (
    build_catalog,
    catalog_to_rows,
    diff_rows,
    format_diff,
    read_csv_rows,
    read_songs_json,
    rows_to_csv_text,
    update_songs_csv,
    update_songs_json,
)

NOW_MS = 1_800_000_000_000


def _music(music_id, title, published_at=1_600_000_000_000):
    return {
        "id": music_id,
        "title": title,
        "publishedAt": published_at,
        "assetbundleName": f"jacket_s_{music_id:03d}",
    }


def _diff(music_id, difficulty, level, notes, is_plus=False):
    return {
        "musicId": music_id,
        "musicDifficulty": difficulty,
        "playLevel": level,
        "isPlus": is_plus,
        "totalNoteCount": notes,
    }


def test_build_catalog_plus_and_missing_append():
    musics = [_music(1, "曲A"), _music(2, "曲B")]
    difficulties = [
        _diff(1, "expert", 27, 983),
        _diff(1, "master", 30, 1131, is_plus=True),
        _diff(2, "expert", 22, 961),
        _diff(2, "master", 26, 1147),
        _diff(2, "append", 26, 1353),
        _diff(2, "easy", 5, 220),  # 対象外難易度は無視
    ]
    catalog, warnings = build_catalog(musics, difficulties, now_ms=NOW_MS)
    assert warnings == []
    assert catalog["songs"][0] == {
        "id": 1,
        "title": "曲A",
        "jacket": "jacket_s_001",
        "difficulties": {
            "expert": {"level": 27, "plus": False, "notes": 983},
            "master": {"level": 30, "plus": True, "notes": 1131},
        },
    }
    assert catalog_to_rows(catalog) == [
        ["曲A", "27", "30+", "-", "983", "1131", "-"],
        ["曲B", "22", "26", "26", "961", "1147", "1353"],
    ]


def test_build_catalog_excludes_future_and_limited_out_of_period():
    musics = [
        _music(1, "通常曲"),
        _music(2, "未公開曲", published_at=NOW_MS + 1000),
        _music(3, "期間限定・期間外"),
        _music(4, "期間限定・期間内"),
    ]
    difficulties = [_diff(i, "master", 30, 1000) for i in (1, 2, 3, 4)]
    limited = [
        {"musicId": 3, "startAt": NOW_MS - 2000, "endAt": NOW_MS - 1000},
        {"musicId": 4, "startAt": NOW_MS - 1000, "endAt": NOW_MS + 1000},
    ]
    catalog, _ = build_catalog(musics, difficulties, limited, now_ms=NOW_MS)
    assert [song["title"] for song in catalog["songs"]] == [
        "通常曲",
        "期間限定・期間内",
    ]


def test_build_catalog_merges_duplicate_titles():
    musics = [_music(1, "同名曲"), _music(2, "同名曲")]
    difficulties = [
        _diff(1, "expert", 30, 1520),
        _diff(1, "master", 35, 1742),
        _diff(2, "append", 36, 4500),
    ]
    catalog, warnings = build_catalog(musics, difficulties, now_ms=NOW_MS)
    assert catalog_to_rows(catalog) == [
        ["同名曲", "30", "35", "36", "1520", "1742", "4500"]
    ]
    assert len(warnings) == 1


def test_diff_rows():
    old = {
        "既存曲": ["既存曲", "27", "30+", "-", "983", "1131", "-"],
        "消える曲": ["消える曲", "25", "29", "-", "1363", "1586", "-"],
        "変わる曲": ["変わる曲", "23", "28+", "-", "545", "", "693"],
    }
    new = [
        ["既存曲", "27", "30+", "-", "983", "1131", "-"],
        ["変わる曲", "23", "28+", "-", "545", "693", "-"],
        ["新曲", "23", "29+", "-", "713", "1062", "-"],
    ]
    diff = diff_rows(old, new)
    assert [row[0] for row in diff["added"]] == ["新曲"]
    assert [row[0] for row in diff["removed"]] == ["消える曲"]
    assert [pair[0][0] for pair in diff["changed"]] == ["変わる曲"]
    assert "追加 1曲 / 削除 1曲 / 変更 1曲" in format_diff(diff)


def _sample_data():
    return {
        "musics": [_music(1, "新曲")],
        "musicDifficulties": [
            _diff(1, "expert", 23, 713),
            _diff(1, "master", 29, 1062, is_plus=True),
        ],
        "limitedTimeMusics": [],
    }


def test_update_songs_json_writes_and_reads_back(tmp_path):
    json_path = tmp_path / "songs.json"
    csv_path = tmp_path / "songs.csv"
    csv_path.write_text("旧曲,25,29,-,1363,1586,-\n", encoding="utf-8")
    count, diff, _ = update_songs_json(
        json_path, data=_sample_data(), now_ms=NOW_MS, fallback_csv_path=csv_path
    )
    assert count == 1
    # 既存JSONが無い初回はCSVと比較する
    assert [row[0] for row in diff["added"]] == ["新曲"]
    assert [row[0] for row in diff["removed"]] == ["旧曲"]
    catalog = read_songs_json(json_path)
    assert catalog["songs"][0]["difficulties"]["master"] == {
        "level": 29,
        "plus": True,
        "notes": 1062,
    }
    assert not (tmp_path / "songs.json.tmp").exists()


def test_update_songs_csv_compat(tmp_path):
    csv_path = tmp_path / "songs.csv"
    csv_path.write_text("旧曲,25,29,-,1363,1586,-\n", encoding="utf-8")
    count, diff, _ = update_songs_csv(csv_path, data=_sample_data(), now_ms=NOW_MS)
    assert count == 1
    assert [row[0] for row in diff["added"]] == ["新曲"]
    assert read_csv_rows(csv_path) == {
        "新曲": ["新曲", "23", "29+", "-", "713", "1062", "-"]
    }


def test_rows_to_csv_text_quotes_titles_with_commas():
    text = rows_to_csv_text([["曲,名", "27", "30+", "-", "983", "1131", "-"]])
    assert text == '"曲,名",27,30+,-,983,1131,-\n'
