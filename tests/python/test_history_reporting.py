"""Tests for reporting played tracks to the YouTube Music history (opt-in).

All offline: the ytmusicapi client is a stub that records every stats request.
"""

from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from music_assistant_models.enums import MediaType

import ytmusic_free

VIDEO_ID = "abcdefghijk"
PLAYBACK_URL = f"https://s.youtube.com/api/stats/playback?docid={VIDEO_ID}&ver=2&len=200&el="
WATCHTIME_URL = f"https://s.youtube.com/api/stats/watchtime?docid={VIDEO_ID}&len=200"


def _song(
    playback_url: str | None = PLAYBACK_URL, watchtime_url: str | None = WATCHTIME_URL
) -> dict:
    tracking: dict = {}
    if playback_url:
        tracking["videostatsPlaybackUrl"] = {"baseUrl": playback_url}
    if watchtime_url:
        tracking["videostatsWatchtimeUrl"] = {"baseUrl": watchtime_url}
    return {"videoDetails": {"videoId": VIDEO_ID}, "playbackTracking": tracking}


def _response(status_code: int) -> MagicMock:
    return MagicMock(status_code=status_code)


@pytest.fixture
def client(provider) -> MagicMock:
    """Turn the option on and give the provider a client whose pings succeed.

    The track counts as just streamed by this provider, as for a real playback.
    """
    provider._report_history = True
    provider._history_warned = False
    provider._history_playbacks = {}
    provider._history_streamed = {VIDEO_ID: time.monotonic()}
    provider._history_lock = asyncio.Lock()
    stub = MagicMock()
    stub.get_song = MagicMock(return_value=_song())
    stub._send_get_request = MagicMock(return_value=_response(204))
    provider._ytmusic = stub
    return stub


def _played(
    provider,
    position: int,
    *,
    is_playing: bool = True,
    fully_played: bool = False,
    item_id: str = VIDEO_ID,
    media_type: MediaType = MediaType.TRACK,
) -> None:
    asyncio.run(
        provider.on_played(
            media_type=media_type,
            prov_item_id=item_id,
            fully_played=fully_played,
            position=position,
            media_item=None,
            is_playing=is_playing,
        )
    )


def _pings(client: MagicMock) -> list[tuple[str, dict[str, list[str]]]]:
    """Path and query of every stats request, in the order they were sent."""
    sent = []
    for call in client._send_get_request.call_args_list:
        parsed = urlparse(call.args[0])
        sent.append((parsed.path, parse_qs(parsed.query, keep_blank_values=True)))
    return sent


def _segments(client: MagicMock) -> list[tuple[str, str]]:
    return [
        (query["st"][0], query["et"][0])
        for path, query in _pings(client)
        if path == "/api/stats/watchtime"
    ]


def test_history_option_is_off_by_default_and_cookie_only():
    entry = next(
        e for e in ytmusic_free._build_config_entries() if e.key == ytmusic_free.CONF_REPORT_HISTORY
    )
    assert entry.default_value is False
    assert entry.depends_on == ytmusic_free.CONF_AUTH_TYPE
    assert entry.depends_on_value == ytmusic_free.AUTH_TYPE_COOKIE


def test_nothing_is_reported_while_the_option_is_off(provider, client):
    provider._report_history = False

    _played(provider, 30)
    _played(provider, 200, is_playing=False, fully_played=True)

    client.get_song.assert_not_called()
    client._send_get_request.assert_not_called()


def test_a_listened_track_is_added_to_the_history(provider, client):
    _played(provider, 30)

    client.get_song.assert_called_once_with(VIDEO_ID)
    (start_path, start), (watch_path, watch) = _pings(client)
    assert start_path == "/api/stats/playback"
    assert len(start["cpn"][0]) == 16
    assert set(start["cpn"][0]) <= set(ytmusic_free.CPN_ALPHABET)
    assert start["cmt"] == ["0"]
    assert start["c"] == ["WEB_REMIX"]
    assert watch_path == "/api/stats/watchtime"
    assert watch["cpn"] == start["cpn"]
    assert watch["ver"] == ["2"]
    assert (watch["st"], watch["et"], watch["cmt"]) == (["0"], ["30"], ["30"])


def test_values_youtube_put_in_the_address_are_kept(provider, client):
    _played(provider, 30)

    _, start = _pings(client)[0]
    assert start["ver"] == ["2"]
    assert start["docid"] == [VIDEO_ID]
    assert start["el"] == [""]


def test_later_reports_continue_the_same_playback(provider, client):
    _played(provider, 30)
    _played(provider, 60)
    _played(provider, 75, is_playing=False, fully_played=True)

    client.get_song.assert_called_once()
    assert _segments(client) == [("0", "30"), ("30", "60"), ("60", "75")]
    assert len({query["cpn"][0] for _, query in _pings(client)}) == 1
    assert provider._history_playbacks == {}


def test_the_next_play_of_a_track_is_a_new_playback(provider, client):
    _played(provider, 200, is_playing=False, fully_played=True)
    _played(provider, 30)

    assert client.get_song.call_count == 2
    starts = [query["cpn"][0] for path, query in _pings(client) if path == "/api/stats/playback"]
    assert len(starts) == 2
    assert starts[0] != starts[1]


def test_a_pause_keeps_the_playback(provider, client):
    _played(provider, 30)
    _played(provider, 45, is_playing=False)
    _played(provider, 60)

    client.get_song.assert_called_once()
    assert _segments(client) == [("0", "30"), ("30", "45"), ("45", "60")]
    assert len({query["cpn"][0] for _, query in _pings(client)}) == 1


@pytest.mark.parametrize(
    "reports",
    [[(30, True), (210, True), (30, True)], [(100, False), (30, True)]],
    ids=["repeat", "replay-after-skip"],
)
def test_a_track_playing_again_is_a_new_playback(provider, client, reports):
    for position, is_playing in reports:
        _played(provider, position, is_playing=is_playing)

    assert client.get_song.call_count == 2


@pytest.mark.parametrize(
    ("reports", "segments"),
    [
        ([160, 70, 190, 100], [("0", "160"), ("160", "190")]),
        ([130, 70, 100, 160], [("0", "130"), ("130", "160")]),
    ],
    ids=["second-queue-behind", "seek-back"],
)
def test_a_step_back_past_the_first_minute_continues_the_playback(
    provider, client, reports, segments
):
    for position in reports:
        _played(provider, position)

    client.get_song.assert_called_once()
    assert _segments(client) == segments


def test_a_track_not_streamed_here_is_not_reported(provider, client):
    """A track marked played through the API arrives as played to its end."""
    provider._history_streamed = {}

    _played(provider, 200, is_playing=False, fully_played=True)

    client.get_song.assert_not_called()
    client._send_get_request.assert_not_called()


def test_streaming_a_track_here_lets_its_play_be_reported(provider, client):
    provider._history_streamed = {}

    async def _fmt(video_id):
        return {"url": "https://stream.example/x", "ext": "m4a"}

    provider._get_stream_format = _fmt
    asyncio.run(provider.get_stream_details(VIDEO_ID, MediaType.TRACK))
    _played(provider, 30)

    client.get_song.assert_called_once_with(VIDEO_ID)


def test_a_replay_skipped_early_ends_the_old_playback(provider, client):
    _played(provider, 100, is_playing=False)
    _played(provider, 12, is_playing=False)

    client.get_song.assert_called_once()
    assert provider._history_playbacks == {}


def test_without_a_watchtime_address_only_the_play_is_reported(provider, client):
    client.get_song.return_value = _song(watchtime_url=None)

    _played(provider, 30)
    _played(provider, 60)
    _played(provider, 30)

    assert [path for path, _ in _pings(client)] == ["/api/stats/playback"] * 2


@pytest.mark.parametrize(
    ("position", "is_playing"),
    [(12, False), (29, True), (0, False)],
    ids=["skipped", "still-too-short", "marked-unplayed"],
)
def test_skips_and_unplayed_marks_are_not_reported(provider, client, position, is_playing):
    _played(provider, position, is_playing=is_playing)

    client.get_song.assert_not_called()
    client._send_get_request.assert_not_called()


def test_a_short_track_played_to_its_end_counts(provider, client):
    _played(provider, 20, is_playing=False, fully_played=True)

    client.get_song.assert_called_once_with(VIDEO_ID)
    assert [path for path, _ in _pings(client)] == ["/api/stats/playback", "/api/stats/watchtime"]
    assert provider._history_playbacks == {}


def test_an_abandoned_playback_is_started_over(provider, client):
    _played(provider, 30)
    provider._history_playbacks[VIDEO_ID].reported_at -= (
        ytmusic_free.HISTORY_PLAYBACK_STALE_AFTER + 1
    )

    _played(provider, 60)

    assert client.get_song.call_count == 2
    assert _segments(client) == [("0", "30"), ("0", "60")]


def test_trimmed_tracks_report_the_position_in_the_video(provider, client):
    _played(provider, 30, item_id=ytmusic_free._encode_track_id(VIDEO_ID, 15, 222))

    client.get_song.assert_called_once_with(VIDEO_ID)
    (_, start), (_, watch) = _pings(client)
    assert start["cmt"] == ["15"]
    assert (watch["st"], watch["et"]) == (["15"], ["45"])


def test_only_tracks_are_reported(provider, client):
    _played(provider, 600, media_type=MediaType.PODCAST_EPISODE, item_id=f"PLshow|{VIDEO_ID}")

    client.get_song.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "https://tracker.example.com/api/stats/playback?x=1",
        "http://s.youtube.com/api/stats/playback?x=1",
        "https://s.youtube.com.example.net/api/stats/playback?x=1",
        "https://notyoutube.com/api/stats/playback?x=1",
    ],
)
def test_a_tracking_address_outside_youtube_never_gets_the_cookie(provider, client, url):
    client.get_song.return_value = _song(playback_url=url)

    _played(provider, 30)

    client._send_get_request.assert_not_called()
    assert provider._history_playbacks == {}


def test_a_failed_lookup_is_warned_about_once_and_never_raises(provider, client, caplog):
    client.get_song.side_effect = RuntimeError("boom")

    with caplog.at_level(logging.DEBUG):
        _played(provider, 30)
        _played(provider, 60)

    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    client._send_get_request.assert_not_called()
    assert provider._history_playbacks == {}


def test_a_rejected_announcement_is_tried_again_on_the_next_report(provider, client):
    client._send_get_request.side_effect = [_response(403), _response(204), _response(204)]

    _played(provider, 30)
    assert provider._history_playbacks == {}
    _played(provider, 60)

    assert client.get_song.call_count == 2
    assert VIDEO_ID in provider._history_playbacks
    assert _segments(client) == [("0", "60")]


def test_a_failed_watchtime_report_is_covered_by_the_next_one(provider, client):
    client._send_get_request.side_effect = [_response(204), _response(500), _response(204)]

    _played(provider, 30)
    _played(provider, 60)

    assert _segments(client) == [("0", "30"), ("0", "60")]
