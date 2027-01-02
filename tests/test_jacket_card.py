"""jacket_card の単体テスト（ネットワーク取得はモック）。"""
import json
import os
import time

import pytest

pytest.importorskip("PIL")

from database import jacket_card


def test_find_jacket_name(tmp_path):
    songs = tmp_path / "songs.json"
    songs.write_text(json.dumps({"songs": [
        {"id": 1, "title": "Tell Your World", "jacket": "jacket_s_001"},
    ]}), encoding="utf-8")
    assert jacket_card.find_jacket_name("Tell Your World", songs) == "jacket_s_001"
    assert jacket_card.find_jacket_name("無い曲", songs) is None


def test_render_song_card_png():
    payload = jacket_card.render_song_card("Tell Your World", "MASTER", "26")
    assert payload[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(payload) > 1000


def test_ensure_jacket_uses_cache(tmp_path, monkeypatch):
    dest = tmp_path / "jacket_s_001.png"
    dest.write_bytes(b"cached")
    # ネットワークへ行ったら失敗するようにしておく
    monkeypatch.setattr(jacket_card.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))
    assert jacket_card.ensure_jacket("jacket_s_001", tmp_path) == dest


def test_ensure_jacket_rejects_path_traversal(tmp_path):
    assert jacket_card.ensure_jacket("../evil", tmp_path) is None


def test_prune_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("JACKET_CACHE_MAX_MB", "0")
    old = tmp_path / "old.png"
    old.write_bytes(b"x" * 100)
    past = time.time() - 1000
    os.utime(old, (past, past))
    new = tmp_path / "new.png"
    new.write_bytes(b"y" * 100)
    jacket_card._prune_cache(tmp_path)
    assert not old.exists()
