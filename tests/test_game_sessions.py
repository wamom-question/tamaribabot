"""進行中ゲーム状態の永続化（保存層・直列化・復元）のテスト。"""
import asyncio
import json

import pytest

discord = pytest.importorskip("discord")
if not hasattr(discord, "Intents"):
    pytest.skip("discord.py実物が無い環境ではスキップ", allow_module_level=True)

from database.game_sessions import delete_state, load_states, save_state  # noqa: E402


# ---------- 保存層 ----------

def test_save_load_delete_roundtrip(tmp_path):
    db = tmp_path / "test.db"
    save_state("match", 123, {"a": 1, "名前": "テスト"}, guild_id=111, db_path=db)
    save_state("match", 123, {"a": 2}, guild_id=111, db_path=db)  # 上書き
    save_state("spiral", 999, {"b": 3}, guild_id=111, db_path=db)

    assert load_states("match", db_path=db) == [("123", {"a": 2})]
    assert load_states("spiral", db_path=db) == [("999", {"b": 3})]

    delete_state("match", 123, db_path=db)
    assert load_states("match", db_path=db) == []


# ---------- 各モードの直列化ラウンドトリップ ----------

def _json_roundtrip(state):
    return json.loads(json.dumps(state, ensure_ascii=False))


def test_match_state_roundtrip():
    from cogs.competition.match import MatchData, match_from_state, match_to_state

    match = MatchData(host_id=1, participants=[1, 2, 3, 4])
    match.match_id = 10
    match.team_a = [1, 2]
    match.team_b = [3, 4]
    match.handicaps = {2: 50}
    match.team_a_songs = [{"title": "曲A", "difficulty": "MASTER", "level": "30", "picked_by": 1}]
    match.selected_songs = [{"title": "曲A", "difficulty": "MASTER", "level": "30"}]
    match.current_round = 2
    match.temp_user_scores = {2: {1: {"great": 1, "good": 0, "bad": 0, "miss": 0}}}
    match.round_scores = {
        1: {
            "song": {"title": "曲A", "difficulty": "MASTER", "level": "30"},
            "team_a_results": {1: {"points": 100}},
            "team_b_results": {3: {"points": 90}},
        }
    }
    match.confirmed_users = {2: {1, 3}}
    match.started = True

    restored = match_from_state(_json_roundtrip(match_to_state(match)))
    assert restored.match_id == 10
    assert restored.handicaps == {2: 50}
    assert restored.temp_user_scores[2][1]["great"] == 1
    assert restored.round_scores[1]["team_a_results"][1]["points"] == 100
    assert restored.confirmed_users == {2: {1, 3}}
    assert restored.started is True


def test_spiral_state_roundtrip():
    from cogs.competition.spiral import (
        SpiralPlayerState,
        SpiralSession,
        spiral_from_state,
        spiral_to_state,
    )

    class FakeThread:
        id = 555

    session = SpiralSession(host_id=1, thread=FakeThread())
    session.participants = [1, 2]
    session.players = {
        1: SpiralPlayerState(user_id=1, display_name="A", score=120, best_clear="FC", best_level=31),
        2: SpiralPlayerState(user_id=2, display_name="B"),
    }
    session.difficulty_rate = 31.4
    session.pick_order = [2, 1]
    session.round_num = 2
    session.current_song = {"title": "曲", "difficulty": "MASTER", "level": "31", "base_level": 31}
    session.round_inputs = {1: "FC"}
    session.started = True

    restored = spiral_from_state(_json_roundtrip(spiral_to_state(session)), FakeThread())
    assert restored.players[1].score == 120
    assert restored.players[1].best_clear == "FC"
    assert restored.round_inputs == {1: "FC"}
    assert restored.difficulty_rate == 31.4


def test_team_survivor_state_roundtrip():
    from cogs.competition.survivor_team import (
        TeamSurvivorGameSession,
        team_survivor_from_state,
        team_survivor_to_state,
    )

    class FakeThread:
        id = 777

    class FakeHost:
        id = 1
        display_name = "ホスト"

    session = TeamSurvivorGameSession(bot=None, host=FakeHost(), thread=FakeThread())
    session.participants = {1: {"name": "A", "life": 20, "retired": False}}
    session.config = {"mode_type": "solo", "start_level": 27}
    session.current_level = 29
    session.input_status = {1: "入力済み"}
    session.input_results = {1: {"is_ap": False, "good": 1, "bad": 0, "miss": 0}}

    restored = team_survivor_from_state(
        _json_roundtrip(team_survivor_to_state(session)), bot=None, thread=FakeThread()
    )
    assert restored.host_id == 1
    assert restored.participants[1]["life"] == 20
    assert restored.input_status == {1: "入力済み"}
    assert restored.current_level == 29


def test_survivor_state_roundtrip():
    from cogs.competition.survivor import (
        SurvivorGame,
        survivor_from_state,
        survivor_to_state,
    )

    class FakeThread:
        id = 888

    class FakeUser:
        id = 42
        display_name = "挑戦者"

    game = SurvivorGame(bot=None, user=FakeUser(), thread=FakeThread(), mode_key="beginner")
    game.current_stage = 3
    game.life = 12
    game.used_songs = ["曲A", "曲B"]
    game.current_song = {"title": "曲C", "difficulty": "MASTER", "level": "27"}
    game.current_song_level = 27
    game.current_song_diff = "MASTER"

    restored = survivor_from_state(
        _json_roundtrip(survivor_to_state(game)), bot=None, thread=FakeThread()
    )
    assert restored.user.id == 42
    assert restored.current_stage == 3
    assert restored.life == 12
    assert restored.current_song["title"] == "曲C"
    assert restored.stage_snapshots[3]["life_before"] == 12


def test_recruitment_state_roundtrip():
    from cogs.competition.recruitment import recruitment_from_state, recruitment_to_state

    recruitment = {
        "id": 5,
        "host_id": 1,
        "host_name": "主催",
        "max_people": 4,
        "time": "21時",
        "description": "説明",
        "participants": [1, 2],
        "closed": False,
        "started": False,
        "thread": None,
        "thread_id": None,
        "channel_id": 100,
        "message_id": 200,
    }
    restored = recruitment_from_state(_json_roundtrip(recruitment_to_state(recruitment)))
    assert restored["participants"] == [1, 2]
    assert restored["message_id"] == 200


# ---------- モックでの「保存→再起動相当→復元」 ----------

class FakeMessage:
    def __init__(self, message_id, channel):
        self.id = message_id
        self.channel = channel
        self.embeds = []

    async def edit(self, **kwargs):
        return self


class FakeChannel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.guild = None
        self.sent = []
        self.messages = {}
        self._next_id = 1000

    async def send(self, content=None, embed=None, view=None):
        self._next_id += 1
        message = FakeMessage(self._next_id, self)
        self.messages[message.id] = message
        self.sent.append((content, embed, view))
        return message

    async def fetch_message(self, message_id):
        if message_id not in self.messages:
            raise Exception("not found")
        return self.messages[message_id]


class FakeBot:
    def __init__(self, channels):
        self.channels = channels
        self.added_views = []

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        if channel_id not in self.channels:
            raise Exception("not found")
        return self.channels[channel_id]

    def add_view(self, view, message_id=None):
        self.added_views.append((view, message_id))

    def get_cog(self, name):
        return None


def _patch_store(monkeypatch, module, db):
    monkeypatch.setattr(module, "load_states", lambda mode: load_states(mode, db_path=db))
    monkeypatch.setattr(module, "delete_state", lambda mode, key: delete_state(mode, key, db_path=db))
    monkeypatch.setattr(
        module, "save_state", lambda mode, key, state, guild_id=0: save_state(mode, key, state, guild_id=guild_id, db_path=db)
    )


def test_restore_spiral_after_restart(tmp_path, monkeypatch):
    import cogs.competition.spiral as spiral_mod
    from cogs.competition.spiral import SpiralPlayerState, SpiralSession, spiral_to_state

    db = tmp_path / "test.db"
    thread = FakeChannel(555)
    session = SpiralSession(host_id=1, thread=thread)
    session.participants = [1, 2]
    session.players = {
        1: SpiralPlayerState(user_id=1, display_name="A"),
        2: SpiralPlayerState(user_id=2, display_name="B"),
    }
    session.pick_order = [1, 2]
    session.round_num = 1
    session.current_song = {"title": "曲", "difficulty": "MASTER", "level": "30", "base_level": 30}
    session.round_inputs = {1: "AP"}
    session.started = True
    save_state("spiral", 555, spiral_to_state(session), guild_id=111, db_path=db)

    _patch_store(monkeypatch, spiral_mod, db)
    spiral_mod.manager.sessions.clear()
    bot = FakeBot({555: thread})
    asyncio.run(spiral_mod.restore_spirals(bot))

    restored = spiral_mod.manager.sessions[555]
    assert restored.round_inputs == {1: "AP"}
    assert restored.current_song["title"] == "曲"
    # 新規パネルが投稿されている
    assert any(view is not None for _, _, view in thread.sent)


def test_restore_match_after_restart(tmp_path, monkeypatch):
    import cogs.competition.match as match_mod
    from cogs.competition.match import MatchData, MatchCog, match_to_state

    db = tmp_path / "test.db"
    thread = FakeChannel(444)
    match = MatchData(host_id=1, participants=[1, 2])
    match.match_id = 7
    match.thread = thread
    match.team_a = [1]
    match.team_b = [2]
    match.started = True
    save_state("match", 7, match_to_state(match), guild_id=111, db_path=db)

    _patch_store(monkeypatch, match_mod, db)
    bot = FakeBot({444: thread})
    cog = MatchCog(bot)
    asyncio.run(match_mod.restore_matches(cog))

    assert cog.matches[7].team_a == [1]
    assert any(view is not None for _, _, view in thread.sent)


def test_restore_discards_missing_thread(tmp_path, monkeypatch):
    import cogs.competition.spiral as spiral_mod

    db = tmp_path / "test.db"
    save_state("spiral", 404, {"host_id": 1, "thread_id": 404}, guild_id=111, db_path=db)
    _patch_store(monkeypatch, spiral_mod, db)
    bot = FakeBot({})
    asyncio.run(spiral_mod.restore_spirals(bot))
    assert load_states("spiral", db_path=db) == []
