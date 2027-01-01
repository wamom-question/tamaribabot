import pytest

from database.database import parse_level_value


class TestParseLevelValue:
    def test_plain_level(self):
        assert parse_level_value("29") == (29, "29")

    def test_plus_level(self):
        assert parse_level_value("29+") == (29, "29+")

    def test_fullwidth_plus_is_normalized(self):
        assert parse_level_value("29＋") == (29, "29+")

    def test_int_input(self):
        assert parse_level_value(30) == (30, "30")

    def test_surrounding_whitespace(self):
        assert parse_level_value(" 31 ") == (31, "31")

    @pytest.mark.parametrize("raw", ["", "-", "abc", "29.5", "+29", "29++"])
    def test_invalid_values_raise(self, raw):
        with pytest.raises(ValueError):
            parse_level_value(raw)
