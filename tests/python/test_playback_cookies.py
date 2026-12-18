"""Synthetic sessions only: extraction must use the selected account safely."""

import asyncio
from http.cookiejar import CookieJar
from types import SimpleNamespace
from urllib.request import Request
from unittest.mock import Mock

import pytest
import yt_dlp
import ytmusic_free as ytm

from music_assistant_models.errors import UnplayableMediaError
from ytmusic_free.playback_cookies import load_playback_cookies, parse_cookie_header


def test_cookie_scope_and_values():
    ydl = SimpleNamespace(cookiejar=CookieJar())
    load_playback_cookies(ydl, "__Secure-3PAPISID=synthetic; SID=another=value")
    cookies = {cookie.name: cookie for cookie in ydl.cookiejar}
    assert cookies["SID"].value == "another=value"
    assert all(c.secure and c.discard and c.expires is None for c in cookies.values())
    allowed = Request("https://music.youtube.com/watch")
    ydl.cookiejar.add_cookie_header(allowed)
    assert allowed.get_header("Cookie")
    for url in ("http://youtube.com/", "https://youtube.com.example.invalid/",
                "https://media.googlevideo.com/"):
        request = Request(url)
        ydl.cookiejar.add_cookie_header(request)
        assert request.get_header("Cookie") is None


@pytest.mark.parametrize("header", ["SID=secret", "Cookie: secret", "__Secure-3PAPISID=",
                                     "__Secure-3PAPISID=secret\nSID=other"])
def test_invalid_cookie_is_credential_safe(header):
    ydl = SimpleNamespace(cookiejar=CookieJar())
    with pytest.raises(ValueError) as exc:
        load_playback_cookies(ydl, header)
    assert "secret" not in str(exc.value)
    assert not list(ydl.cookiejar)


def test_parser_shared_with_library_auth(provider):
    raw = "Cookie: __Secure-3PAPISID=synthetic; SID=another=value; PREF=with space"
    parsed = parse_cookie_header(raw)
    assert parsed["SID"] == "another=value" and parsed["PREF"] == "with space"
    headers = provider._build_auth_headers(raw)
    assert headers["cookie"] == "__Secure-3PAPISID=synthetic; SID=another=value; PREF=with space"
    ydl = SimpleNamespace(cookiejar=CookieJar())
    load_playback_cookies(ydl, raw)
    assert {c.name: c.value for c in ydl.cookiejar} == parsed


BOT_CHECK = "Sign in to confirm you're not a bot"


def _configure(provider, **overrides):
    values = {"auth_type": "cookie", "cookie_header": "__Secure-3PAPISID=synthetic",
              "cookie_playback_fallback": True, "auth_user": 0, **overrides}
    provider.config = Mock()
    provider.config.get_value.side_effect = values.get
    provider._authenticated = True
    provider._warned_stale_ytdlp = True
    return values


def _extractor(provider, outcomes, formats=None):
    observed = []
    outcomes = iter(outcomes)

    class Extractor(yt_dlp.YoutubeDL):
        def extract_info(self, url, download=False):
            observed.append(({c.name: c.value for c in self.cookiejar},
                             self.params["extractor_args"]["youtube"]))
            assert "Cookie" not in self.params.get("http_headers", {})
            result = next(outcomes)
            if isinstance(result, str):
                raise yt_dlp.utils.DownloadError(result)
            if isinstance(result, dict):
                return result
            return {"formats": formats or [{"format_id": "251", "url": "https://example.invalid/audio",
                                  "ext": "webm", "vcodec": "none", "acodec": "opus"}]}

    provider._yt_dlp_module = SimpleNamespace(YoutubeDL=Extractor, utils=yt_dlp.utils)
    return observed


def test_anonymous_success_never_sends_cookie(provider):
    _configure(provider)
    observed = _extractor(provider, [True])
    asyncio.run(provider._get_stream_format("synthetic01"))
    assert observed == [({}, {"skip": ["translated_subs", "dash"]})]
    assert provider._cookie_playback_until == 0


def test_bot_retry_and_fixed_one_hour_window(provider, monkeypatch):
    _configure(provider)
    clock = [1000.0]
    monkeypatch.setattr(ytm.time, "monotonic", lambda: clock[0])
    observed = _extractor(provider, [BOT_CHECK, True, True, True])
    asyncio.run(provider._get_stream_format("synthetic01"))
    assert provider._cookie_playback_until == 4600
    clock[0] = 4599
    asyncio.run(provider._get_stream_format("synthetic02"))
    assert provider._cookie_playback_until == 4600
    clock[0] = 4600
    asyncio.run(provider._get_stream_format("synthetic03"))
    assert [bool(cookies) for cookies, _ in observed] == [False, True, True, False]
    assert observed[1][1] == {"skip": ["translated_subs", "dash", "hls"],
                              "player_client": ["default", "-web_embedded"]}


@pytest.mark.parametrize("overrides,verified", [
    ({"cookie_playback_fallback": False}, True),
    ({"cookie_playback_fallback": None}, True),
    ({"auth_type": "none"}, True), ({"brand_account": "brand"}, True),
    ({"auth_user": 1}, True), ({"auth_user": "2"}, True),
    ({"cookie_header": ""}, True), ({}, False),
])
def test_ineligible_cookie_never_retries_bot_check(provider, overrides, verified):
    _configure(provider, **overrides)
    provider._authenticated = verified
    provider._cookie_playback_until = float("inf")
    observed = _extractor(provider, [BOT_CHECK])
    with pytest.raises(UnplayableMediaError, match="not a bot"):
        asyncio.run(provider._get_stream_format("synthetic01"))
    assert len(observed) == 1 and not observed[0][0]
    assert provider._cookie_playback_until == 0


@pytest.mark.parametrize("error", ["HTTP Error 403", "Video unavailable", "Sign in to confirm your age", "timed out"])
def test_other_errors_do_not_activate_cookie(provider, error):
    _configure(provider)
    observed = _extractor(provider, [error])
    with pytest.raises(UnplayableMediaError, match=error):
        asyncio.run(provider._get_stream_format("synthetic01"))
    assert len(observed) == 1 and not observed[0][0]


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("cookie", ["SID=invalid", "__Secure-3PAPISID=synthetic"])
def test_cookie_problem_falls_back_to_anonymous(provider, cached, cookie):
    _configure(provider, cookie_header=cookie)
    if cached:
        provider._cookie_playback_until = float("inf")
    outcomes = ([] if cached else [BOT_CHECK]) + ([] if cookie == "SID=invalid" else ["cookie rejected"]) + [True]
    observed = _extractor(provider, outcomes)
    asyncio.run(provider._get_stream_format("synthetic01"))
    assert not observed[-1][0] and provider._cookie_playback_until == 0


@pytest.mark.parametrize("manual_selector", [False, True])
def test_authenticated_path_excludes_premium_aac(provider, monkeypatch, manual_selector):
    _configure(provider)
    formats = [{"format_id": str(itag), "url": "https://example.invalid/audio", "ext": ext,
                "vcodec": "none", "acodec": codec, "abr": abr, "tbr": abr}
               for itag, ext, codec, abr in [(251, "webm", "opus", 160), (141, "m4a", "aac", 256)]]
    _extractor(provider, [BOT_CHECK, True], formats)
    if manual_selector:
        monkeypatch.setattr(yt_dlp.YoutubeDL, "build_format_selector", lambda *args: lambda ctx: iter(()))
    result = asyncio.run(provider._get_stream_format("synthetic01"))
    assert result["format_id"] == "251"


def test_cookie_fallback_config_defaults_off():
    entry = next(e for e in ytm._build_config_entries() if e.key == "cookie_playback_fallback")
    assert entry.default_value is False
    assert entry.depends_on == "auth_type" and entry.depends_on_value == "cookie"


def test_url_refresh_within_cookie_window_preserves_encode_check(provider):
    _configure(provider)
    def fmt(signature):
        return {"formats": [{"format_id": "251", "url":
                f"https://example.invalid/audio?itag=251&clen=123456&lmt={signature}",
                "ext": "webm", "vcodec": "none", "acodec": "opus"}]}

    observed = _extractor(provider, [BOT_CHECK, fmt("100"), fmt("100"), fmt("200")])

    async def refresh():
        initial = await provider._get_stream_format("synthetic01")
        details = SimpleNamespace(item_id="synthetic01", data={"video_id": "synthetic01"})
        url, _ = await provider._fresh_stream_url(details, initial["url"], 100, 1)
        assert ytm._stream_encode(url) == ("251", "123456", "100")
        with pytest.raises(UnplayableMediaError, match="different file"):
            await provider._fresh_stream_url(details, url, 200, 2)

    asyncio.run(refresh())
    assert [bool(cookies) for cookies, _ in observed] == [False, True, True, True]


def test_empty_cookie_keeps_anonymous_behavior():
    ydl = SimpleNamespace(cookiejar=CookieJar())
    load_playback_cookies(ydl, "")
    assert len(ydl.cookiejar) == 0


def test_invalid_config_fails_before_network(provider):
    class NoNetworkExtractor:
        cookiejar = CookieJar()

        def extract_info(self, *args, **kwargs):
            pytest.fail("Invalid cookie must fail before extraction")

    with pytest.raises(ValueError, match="__Secure-3PAPISID"):
        ydl = NoNetworkExtractor()
        load_playback_cookies(ydl, "SID=secret")
        ydl.extract_info("https://music.youtube.com/watch?v=synthetic01")
