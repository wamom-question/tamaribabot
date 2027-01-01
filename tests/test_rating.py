import pytest

from cogs.competition.rating import (
    calc_match_points_gains,
    calc_survivor_rating_gain,
    calc_team_survivor_rating_gain,
)


class TestCalcMatchPointsGains:
    def test_draw_gives_zero_to_everyone(self):
        gains = calc_match_points_gains([1, 2], [3, 4], {1: 100, 2: 90, 3: 80, 4: 70}, "DRAW")
        assert gains == {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}

    def test_winner_base_10_loser_base_6_with_rank_multipliers(self):
        # 5人チーム: 倍率は [3.0, 2.0, 1.5, 1.0] で、5人目は1.0
        team_a = [1, 2, 3, 4, 5]
        team_b = [6, 7, 8, 9, 10]
        points = {1: 500, 2: 400, 3: 300, 4: 200, 5: 100,
                  6: 500, 7: 400, 8: 300, 9: 200, 10: 100}
        gains = calc_match_points_gains(team_a, team_b, points, "A")
        assert gains[1] == 30.0   # 10 * 3.0
        assert gains[2] == 20.0   # 10 * 2.0
        assert gains[3] == 15.0   # 10 * 1.5
        assert gains[4] == 10.0   # 10 * 1.0
        assert gains[5] == 10.0   # 10 * 1.0（倍率リストの外）
        assert gains[6] == 18.0   # 6 * 3.0
        assert gains[10] == 6.0   # 6 * 1.0

    def test_small_team_multipliers_are_bottom_aligned(self):
        # 2人チーム: 倍率は下位側に寄せて [1.5, 1.0]
        gains = calc_match_points_gains([1, 2], [3, 4], {1: 10, 2: 5, 3: 10, 4: 5}, "B")
        assert gains[3] == 15.0   # 勝ち 10 * 1.5
        assert gains[4] == 10.0   # 勝ち 10 * 1.0
        assert gains[1] == 9.0    # 負け 6 * 1.5
        assert gains[2] == 6.0    # 負け 6 * 1.0

    def test_ranking_uses_individual_points(self):
        gains = calc_match_points_gains([1, 2], [3, 4], {1: 5, 2: 10, 3: 5, 4: 10}, "A")
        assert gains[2] > gains[1]
        assert gains[4] > gains[3]


class TestCalcSurvivorRatingGain:
    def test_full_life_gives_base_value(self):
        assert calc_survivor_rating_gain("advanced", life=20, max_life=20) == 20.0

    def test_half_life_gives_half_base_value(self):
        assert calc_survivor_rating_gain("advanced", life=10, max_life=20) == 10.0

    def test_zero_life_gives_zero(self):
        assert calc_survivor_rating_gain("super", life=0, max_life=30) == 0.0

    def test_unknown_mode_gives_zero(self):
        assert calc_survivor_rating_gain("unknown", life=20, max_life=20) == 0.0

    def test_endurance_scales_with_songs_rule_and_tier(self):
        # APPEND限定・上級: 曲数 * 2.0 * 3.0
        assert calc_survivor_rating_gain("endurance_apd_advanced", endured_songs=10) == 60.0
        # MASTER限定・初級: 曲数 * 1.0 * 1.0
        assert calc_survivor_rating_gain("endurance_mas_beginner", endured_songs=10) == 10.0


class TestCalcTeamSurvivorRatingGain:
    def test_solo_table(self):
        assert calc_team_survivor_rating_gain("solo", 30) == 3.0
        assert calc_team_survivor_rating_gain("solo", 37) == 100.0

    def test_coop_table(self):
        assert calc_team_survivor_rating_gain("coop", 30) == 1.0
        assert calc_team_survivor_rating_gain("coop", 37) == 50.0

    def test_level_is_clamped(self):
        assert calc_team_survivor_rating_gain("solo", 10) == calc_team_survivor_rating_gain("solo", 25)
        assert calc_team_survivor_rating_gain("solo", 99) == calc_team_survivor_rating_gain("solo", 38)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
