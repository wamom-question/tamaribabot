"""OCRプロバイダ選択・レスポンス変換・失敗時フォールバックのテスト（HTTPはモック）。"""
import asyncio

from database.ocr_client import (
    get_provider,
    ocr_enabled,
    parse_ocr_response,
    recognize_result_image,
)


def run(coro):
    return asyncio.run(coro)


def test_provider_selection():
    assert get_provider({}) == "none"
    assert get_provider({"OCR_PROVIDER": "api"}) == "api"
    assert get_provider({"OCR_PROVIDER": "SEKAI-CALC"}) == "sekai-calc"
    assert get_provider({"OCR_PROVIDER": "unknown"}) == "none"
    assert not ocr_enabled({})
    assert ocr_enabled({"OCR_PROVIDER": "api"})


def test_parse_solo_result():
    result = parse_ocr_response({
        "api_version": "1",
        "results": [{
            "player": 1, "song_title": "Calc.", "song_difficulty": "MASTER",
            "perfect": 1294, "great": 1, "good": 0, "bad": 0, "miss": 0,
            "score": 3884,
        }],
    })
    assert result.ok
    counts = result.counts[0]
    assert (counts.perfect, counts.great, counts.good) == (1294, 1, 0)
    assert counts.song_title == "Calc."
    assert counts.clear_type == "FC"


def test_parse_clear_types():
    ap = parse_ocr_response({"results": [
        {"player": 1, "perfect": 100, "great": 0, "good": 0, "bad": 0, "miss": 0}]})
    assert ap.counts[0].clear_type == "AP"
    # GOODはFC維持
    fc = parse_ocr_response({"results": [
        {"player": 1, "perfect": 90, "great": 5, "good": 5, "bad": 0, "miss": 0}]})
    assert fc.counts[0].clear_type == "FC"
    other = parse_ocr_response({"results": [
        {"player": 1, "perfect": 90, "great": 5, "good": 0, "bad": 1, "miss": 0}]})
    assert other.counts[0].clear_type == "その他"


def test_parse_multi_skips_error_and_disconnected():
    result = parse_ocr_response({"results": [
        {"player": 1, "perfect": 100, "great": 0, "good": 0, "bad": 0, "miss": 0},
        {"player": 2, "error": "ocr failed"},
        {"player": 3, "perfect": 0, "great": 0, "good": 0, "bad": 0, "miss": 0,
         "disconnected": True},
    ]})
    assert result.ok
    assert [c.player for c in result.counts] == [1]


def test_parse_empty_and_error():
    assert not parse_ocr_response({"results": []}).ok
    assert not parse_ocr_response({"error": "busy"}).ok
    assert not parse_ocr_response(None).ok


def test_recognize_none_provider():
    result = run(recognize_result_image(b"img", env={}))
    assert not result.ok


def test_recognize_api_sends_key_and_parses():
    seen = {}

    async def transport(url, headers, image, filename, content_type, timeout):
        seen.update(url=url, headers=headers)
        return 200, {"results": [
            {"player": 1, "perfect": 10, "great": 0, "good": 0, "bad": 0, "miss": 0}]}

    result = run(recognize_result_image(
        b"img",
        env={"OCR_PROVIDER": "api", "OCR_API_KEY": "nlo_test"},
        transport=transport,
    ))
    assert result.ok
    assert seen["url"] == "https://nenelobo-calc.wamom.f5.si/ocr"
    assert seen["headers"] == {"X-API-Key": "nlo_test"}


def test_recognize_sekai_calc_default_url_no_key():
    seen = {}

    async def transport(url, headers, image, filename, content_type, timeout):
        seen.update(url=url, headers=headers)
        return 200, {"results": [
            {"player": 1, "perfect": 10, "great": 2, "good": 0, "bad": 0, "miss": 0}]}

    result = run(recognize_result_image(
        b"img", env={"OCR_PROVIDER": "sekai-calc"}, transport=transport))
    assert result.ok
    assert seen["url"] == "http://sekai-calc:5000/ocr"
    assert seen["headers"] == {}


def test_recognize_http_errors_fall_back():
    async def rate_limited(*args):
        return 429, {"error": "busy", "code": "queue_full"}

    result = run(recognize_result_image(
        b"img", env={"OCR_PROVIDER": "api"}, transport=rate_limited))
    assert not result.ok
    assert "混雑" in result.error

    async def unauthorized(*args):
        return 401, {"error": "unauthorized"}

    result = run(recognize_result_image(
        b"img", env={"OCR_PROVIDER": "api"}, transport=unauthorized))
    assert not result.ok
    assert "APIキー" in result.error


def test_recognize_connection_failure_falls_back():
    async def boom(*args):
        raise ConnectionError("refused")

    result = run(recognize_result_image(
        b"img", env={"OCR_PROVIDER": "sekai-calc"}, transport=boom))
    assert not result.ok
    assert "接続できません" in result.error
