"""Tests for asking the visionos client first (no pre-roll window).

All offline: yt-dlp is a fake that answers differently per client.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

import ytmusic_free as ytm

VIDEO_ID = "abcdefghijk"


def _format(format_id="251", abr=130, **extra):
    return {
        "format_id": format_id,
        "vcodec": "none",
        "protocol": "https",
        "abr": abr,
        "url": f"https://media.example/{format_id}",
        **extra,
    }


def _install(provider, fast):
    """Fake yt-dlp. ``fast`` is the visionos answer: formats, or an exception."""
    calls = []

    class _FakeYoutubeDL:
        def __init__(self, opts):
            youtube = opts["extractor_args"]["youtube"]
            self.client = youtube.get("player_client", ["default"])[0]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            calls.append(self.client)
            if self.client == "default":
                return {"formats": [_format("usual")]}
            if isinstance(fast, Exception):
                raise fast
            return {"formats": fast}

        def build_format_selector(self, spec):
            return lambda ctx: iter(ctx["formats"][-1:])

    provider._yt_dlp_module = SimpleNamespace(
        YoutubeDL=_FakeYoutubeDL, utils=SimpleNamespace(DownloadError=OSError)
    )
    provider._fast_lookup_paused_until = 0.0
    provider._cookie = ""
    provider._uploads_by_video = {}
    return calls


def _resolve(provider):
    return asyncio.run(provider._get_stream_format(VIDEO_ID))["format_id"]


def test_visionos_answer_is_used_without_a_second_lookup(provider):
    calls = _install(provider, [_format("251")])

    assert _resolve(provider) == "251"
    assert calls == ["visionos"]


@pytest.mark.parametrize(
    "answer",
    [
        [],
        [_format(abr=48)],
        [_format(protocol="m3u8_native")],
        [_format(available_at=time.time() + 60)],
        OSError("HTTP Error 503: Service Unavailable"),
    ],
    ids=["nothing", "low-bitrate", "hls-only", "pre-roll-window", "error"],
)
def test_anything_less_uses_the_usual_lookup(provider, answer):
    calls = _install(provider, answer)

    assert _resolve(provider) == "usual"
    assert calls == ["visionos", "default"]
    assert provider._fast_lookup_failures == 1


def test_a_missing_video_is_not_counted(provider):
    _install(provider, OSError("[youtube] x: Video unavailable"))

    assert _resolve(provider) == "usual"
    assert provider._fast_lookup_failures == 0


def test_repeated_failures_pause_and_say_so(provider, caplog):
    calls = _install(provider, [])

    with caplog.at_level("INFO"):
        for _ in range(ytm.FAST_LOOKUP_MAX_FAILURES + 1):
            _resolve(provider)

    assert calls.count("visionos") == ytm.FAST_LOOKUP_MAX_FAILURES
    assert "Fast lookup failed" in caplog.text


def test_a_slow_answer_is_given_up_on(provider, monkeypatch):
    calls = _install(provider, [_format()])
    monkeypatch.setattr(ytm, "FAST_LOOKUP_TIMEOUT", 0.01)
    monkeypatch.setattr(provider, "_lookup_fast_format", lambda _id: time.sleep(0.1))

    assert _resolve(provider) == "usual"
    assert calls == ["default"]


def test_cookie_playback_skips_the_anonymous_fast_lookup(provider):
    calls = _install(provider, [_format()])
    provider._authenticated = True
    provider._cookie = "SID=x"
    provider._uploads_by_video = {VIDEO_ID: object()}
    provider._try_fast_format = None  # calling it would raise

    with pytest.raises(Exception):  # noqa: B017 - the fake cannot load cookies
        _resolve(provider)
    assert "visionos" not in calls
