"""Tests for the opt-in fast start (visionos HLS audio, no pre-roll wait).

All offline: yt-dlp and the playlist fetch are fakes, and the usual stream
is a stubbed ``_get_stream_format``. Any fast-path failure must hand the
track to that usual path, never fail it.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType

import ytmusic_free as ytm

VIDEO_ID = "abcdefghijk"
USER_AGENT = "visionos-test"


def _fast_format(**overrides):
    fmt = {
        "format_id": "234",
        "protocol": "m3u8_native",
        "url": f"https://media.example/hls/expire/{int(time.time()) + 3600}/playlist.m3u8",
        "http_headers": {"User-Agent": USER_AGENT},
    }
    fmt.update(overrides)
    return fmt


class _FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._body


class _FakeSession:
    def __init__(self, status=200, body="#EXTM3U\n#EXT-X-ENDLIST\n"):
        self.status = status
        self.body = body
        self.requests = []

    def get(self, url, headers=None, timeout=None):
        self.requests.append((url, headers, timeout))
        return _FakeResponse(self.status, self.body)


def _install_fallback(provider):
    calls = []

    async def _fmt(video_id):
        calls.append(video_id)
        return {"url": "https://stream.example/usual", "ext": "m4a"}

    provider._get_stream_format = _fmt
    return calls


def _install_fast(provider, *, formats=None, error=None, sleep=0.0, session=None):
    """A yt-dlp fake that answers with ``formats`` (or raises ``error``)."""
    calls = []

    class _FakeYoutubeDL:
        def __init__(self, opts):
            calls.append(("opts", opts))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            calls.append(("extract", url))
            if sleep:
                time.sleep(sleep)
            if error is not None:
                raise error
            return {"formats": formats if formats is not None else [_fast_format()]}

    provider._yt_dlp_module = SimpleNamespace(YoutubeDL=_FakeYoutubeDL)
    provider.mass = SimpleNamespace(http_session=session or _FakeSession())
    provider._fast_song_start = True
    provider._cookie_playback_until = 0.0
    provider._uploads_by_video = {}
    provider._history_streamed = {}
    return calls


def _extracts(calls):
    return [url for kind, url in calls if kind == "extract"]


def _run(provider, item_id=VIDEO_ID, media_type=MediaType.TRACK):
    return asyncio.run(provider.get_stream_details(item_id, media_type))


def _expect_fallback(provider, calls, fallback_calls):
    details = _run(provider)
    assert details.stream_type == StreamType.CUSTOM
    assert fallback_calls == [VIDEO_ID]
    assert provider._fast_stream_failures == 1
    assert provider._fast_stream_paused_until == 0.0


def test_the_option_is_off_by_default():
    entry = next(
        e for e in ytm._build_config_entries() if e.key == ytm.CONF_FAST_SONG_START
    )
    assert entry.default_value is False
    assert entry.required is False
    assert ytm.YoutubeMusicFreeProvider._fast_song_start is False
    # The description has to say what enabling it gives up.
    assert "Opus" in entry.description and "130 kbps" in entry.description


def test_off_by_default_uses_the_usual_path(provider):
    _install_fallback(provider)
    calls = _install_fast(provider)
    provider._fast_song_start = False

    details = _run(provider)

    assert details.stream_type == StreamType.CUSTOM
    assert _extracts(calls) == []


def test_fast_path_returns_http_stream_details(provider):
    _install_fallback(provider)
    calls = _install_fast(provider)
    session = provider.mass.http_session

    details = _run(provider)

    assert details.stream_type == StreamType.HTTP
    assert details.item_id == VIDEO_ID
    assert details.path.endswith("/playlist.m3u8")
    assert details.can_seek is True
    assert details.allow_seek is True
    assert details.audio_format.content_type == ContentType.AAC
    assert details.audio_format.sample_rate == 44100
    assert details.audio_format.channels == 2
    assert details.audio_format.bit_rate == 130
    assert details.extra_input_args == ["-user_agent", USER_AGENT]
    assert 3598 <= details.expiration <= 3600
    url, headers, timeout = session.requests[0]
    assert url == details.path
    assert headers == {"User-Agent": USER_AGENT}
    assert timeout.total == ytm.FAST_STREAM_CHECK_TIMEOUT
    opts = next(opts for kind, opts in calls if kind == "opts")
    assert opts["extractor_args"]["youtube"]["player_client"] == ["visionos"]
    assert opts["socket_timeout"] == ytm.FAST_STREAM_LOOKUP_TIMEOUT
    assert provider._fast_stream_failures == 0


def test_fast_path_without_an_expire_segment_uses_the_default(provider):
    _install_fallback(provider)
    _install_fast(
        provider, formats=[_fast_format(url="https://media.example/hls/playlist.m3u8")]
    )

    details = _run(provider)

    assert details.expiration == ytm.DEFAULT_STREAM_URL_EXPIRATION


def test_fast_path_marks_the_track_streamed_for_history(provider):
    _install_fallback(provider)
    _install_fast(provider)
    provider._report_history = True

    _run(provider)

    assert VIDEO_ID in provider._history_streamed


def test_fast_path_applies_when_prefer_quality_is_on(provider):
    """Enabling the switch is the explicit trade: quality users who turn it
    on get the faster AAC stream, not the highest-bitrate Opus one."""
    _install_fallback(provider)
    _install_fast(provider)
    provider._prefer_quality = True

    assert _run(provider).stream_type == StreamType.HTTP


def test_lookup_error_falls_back(provider):
    fallback_calls = _install_fallback(provider)
    _install_fast(provider, error=RuntimeError("boom"))

    _expect_fallback(provider, None, fallback_calls)


def test_lookup_timeout_falls_back(provider, monkeypatch):
    monkeypatch.setattr(ytm, "FAST_STREAM_LOOKUP_TIMEOUT", 0.05)
    fallback_calls = _install_fallback(provider)
    _install_fast(provider, sleep=0.2)

    _expect_fallback(provider, None, fallback_calls)


def test_missing_format_234_falls_back(provider):
    fallback_calls = _install_fallback(provider)
    _install_fast(
        provider,
        formats=[
            {
                "format_id": "233",
                "protocol": "m3u8_native",
                "url": "https://media.example/233",
            },
            {
                "format_id": "251",
                "protocol": "https",
                "url": "https://media.example/251",
            },
        ],
    )

    _expect_fallback(provider, None, fallback_calls)


def test_gated_format_234_falls_back(provider):
    fallback_calls = _install_fallback(provider)
    _install_fast(provider, formats=[_fast_format(available_at=time.time() + 30)])

    _expect_fallback(provider, None, fallback_calls)


def test_playlist_not_200_falls_back(provider):
    fallback_calls = _install_fallback(provider)
    _install_fast(provider, session=_FakeSession(status=403, body="#EXT-X-ENDLIST"))

    _expect_fallback(provider, None, fallback_calls)


def test_playlist_without_endlist_falls_back(provider):
    fallback_calls = _install_fallback(provider)
    _install_fast(
        provider, session=_FakeSession(body="#EXTM3U\n#EXTINF:1,\nsegment.ts")
    )

    _expect_fallback(provider, None, fallback_calls)


def test_upload_uses_the_usual_path(provider):
    _install_fallback(provider)
    calls = _install_fast(provider)
    provider._uploads_by_video = {VIDEO_ID: {}}

    assert _run(provider).stream_type == StreamType.CUSTOM
    assert _extracts(calls) == []


def test_trimmed_track_uses_the_usual_path(provider):
    _install_fallback(provider)
    calls = _install_fast(provider)

    assert _run(provider, f"{VIDEO_ID}@15-222").stream_type == StreamType.CUSTOM
    assert _extracts(calls) == []


def test_podcast_episode_uses_the_usual_path(provider):
    _install_fallback(provider)
    calls = _install_fast(provider)

    details = _run(provider, f"PLshow|{VIDEO_ID}", MediaType.PODCAST_EPISODE)

    assert details.stream_type == StreamType.CUSTOM
    assert _extracts(calls) == []


def test_inside_the_cookie_window_uses_the_usual_path(provider):
    _install_fallback(provider)
    calls = _install_fast(provider)
    provider._cookie_playback_until = time.monotonic() + 3600

    assert _run(provider).stream_type == StreamType.CUSTOM
    assert _extracts(calls) == []


def test_three_failures_pause_the_route_for_thirty_minutes(provider):
    _install_fallback(provider)
    calls = _install_fast(provider, error=RuntimeError("boom"))

    for _ in range(3):
        assert _run(provider).stream_type == StreamType.CUSTOM
    assert provider._fast_stream_failures == 0
    assert (
        time.monotonic() + 1790
        <= provider._fast_stream_paused_until
        <= time.monotonic() + 1801
    )

    assert _run(provider).stream_type == StreamType.CUSTOM
    assert len(_extracts(calls)) == 3


def test_a_success_resets_the_failure_count(provider):
    _install_fallback(provider)
    _install_fast(provider, error=RuntimeError("boom"))
    _run(provider)
    _run(provider)

    _install_fast(provider)
    assert _run(provider).stream_type == StreamType.HTTP
    assert provider._fast_stream_failures == 0

    _install_fast(provider, error=RuntimeError("boom"))
    _run(provider)
    _run(provider)
    assert provider._fast_stream_failures == 2
    assert provider._fast_stream_paused_until == 0.0


def test_unavailable_videos_do_not_count_as_failures(provider):
    _install_fallback(provider)
    calls = _install_fast(provider, error=RuntimeError("Video unavailable"))

    for _ in range(3):
        assert _run(provider).stream_type == StreamType.CUSTOM

    assert provider._fast_stream_failures == 0
    assert provider._fast_stream_paused_until == 0.0
    assert len(_extracts(calls)) == 3


class _StubConfig:
    def __init__(self, values):
        self._values = values

    def get_value(self, key):
        return self._values.get(key)


def _setup_instance(monkeypatch, values):
    instance = ytm.YoutubeMusicFreeProvider(mass=None, manifest=None, config=None)
    instance.config = _StubConfig(values)

    async def _noop():
        return None

    monkeypatch.setattr(instance, "_install_packages", _noop)
    monkeypatch.setattr(instance, "_purge_legacy_auth_file", _noop)
    monkeypatch.setattr(
        instance, "_create_ytmusic_client", lambda auth=None, user=None: MagicMock()
    )
    asyncio.run(instance.handle_async_init())
    return instance


@pytest.mark.parametrize("value", [True, False])
def test_fast_song_start_setting_reaches_the_provider(monkeypatch, value):
    instance = _setup_instance(monkeypatch, {ytm.CONF_FAST_SONG_START: value})
    assert instance._fast_song_start is value


def test_fast_song_start_defaults_to_off_at_init(monkeypatch):
    assert _setup_instance(monkeypatch, {})._fast_song_start is False
