"""The opt-in official-audio swap in mixes, song radio and editorial playlists (issue #124)."""

from __future__ import annotations

import asyncio
import threading
import time
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant_models.enums import MediaType

import ytmusic_free as ytm


OMV = "MUSIC_VIDEO_TYPE_OMV"
UGC = "MUSIC_VIDEO_TYPE_UGC"


@pytest.fixture
def provider(provider):
    """The shared provider with the option on; it is off by default."""
    provider._prefer_official_audio = True
    return provider


def _track(
    video_id: str = "video000001",
    *,
    title: str = "Café Song (Official Music Video)",
    artist: str = "The Artist",
    artist_id: str | None = "UCartist",
    video_type: str | None = OMV,
    **extra,
):
    result = {
        "videoId": video_id,
        "title": title,
        "artists": [{"name": artist, "id": artist_id}],
    }
    if video_type is not None:
        result["videoType"] = video_type
    result.update(extra)
    return result


def _audio(
    video_id: str = "audio000001",
    *,
    title: str = "Cafe Song",
    artist: str = "The Artist",
    artist_id: str | None = "UCartist",
    video_type: str | None = ytm.VIDEO_TYPE_ATV,
    **extra,
):
    result = {
        "videoId": video_id,
        "title": title,
        "artists": [{"name": artist, "id": artist_id}],
        "resultType": "song",
    }
    if video_type is not None:
        result["videoType"] = video_type
    result.update(extra)
    return result


def test_title_matching_removes_only_video_labels():
    cleaned = ytm._audio_song_title("Café Song (Live) [Official Music Video]")
    assert cleaned == "Café Song (Live)"
    assert ytm._audio_text_key(cleaned) == ytm._audio_text_key("CAFE-SONG: LIVE")
    assert ytm._audio_song_title("Song (Remix)") == "Song (Remix)"
    assert ytm._audio_song_title("Song (Acoustic)") == "Song (Acoustic)"


@pytest.mark.parametrize(
    "label",
    [
        "(Official Video)",
        "(Official HD Video)",
        "(Official 4K Music Video)",
        "[HD Official Video]",
        "(HD Video)",
        "(Official Video HD)",
        "(Official Audio HQ)",
        "(Official Audio)",
        "[Audio]",
        "(Lyric Video)",
        "(Official Lyrics Video)",
        "(Lyrics)",
        "(Visualizer)",
        "[Official Visualiser]",
        "- Official Audio",
    ],
)
def test_upload_labels_are_not_part_of_the_title(label):
    assert ytm._audio_song_title(f"Song {label}") == "Song"


@pytest.mark.parametrize(
    "title", ["Song (Live Video)", "Song (HD Remix)", "Song (Audio Remix)", "Lyrics", "Song (Live at Audio)"]
)
def test_titles_that_only_resemble_a_label_are_kept(title):
    assert ytm._audio_song_title(title) == title


@pytest.mark.parametrize(
    ("source", "candidate", "matches"),
    [
        ("Song (feat. Guest) [Official Video]", "Song", True),
        ("Song", "Song [ft. Guest]", True),
        ("Song (feat. Guest) (Live)", "Song (feat. Guest)", False),
        ("Song", "Song (feat. Guest) [Remix]", False),
        ("Song (Feather)", "Song", False),
        # Two different credits are two different recordings.
        ("Song (feat. A)", "Song (feat. B)", False),
        ("Song (feat. A)", "Song (feat. A & B)", False),
        ("Song (feat. A & B)", "Song [ft. B, A]", True),
        ("Song (featuring Zoë and B)", "Song (feat. Zoe & B)", True),
    ],
)
def test_a_guest_credit_does_not_prevent_a_match(provider, source, candidate, matches):
    client = MagicMock()
    client.search.return_value = [_audio(title=candidate)]
    provider._ytmusic = client

    resolved = asyncio.run(provider._resolve_preferred_audio(_track(title=source)))

    assert (resolved["videoId"] == "audio000001") is matches


@pytest.mark.parametrize(("candidate", "matches"), [("$$$", True), ("?!", False)])
def test_a_title_of_symbols_alone_matches_only_itself(provider, candidate, matches):
    """It has no letters or digits to compare, which made all such titles equal."""
    client = MagicMock()
    client.search.return_value = [_audio(title=candidate)]
    provider._ytmusic = client

    resolved = asyncio.run(
        provider._resolve_preferred_audio(_track(title="$$$ (Official Audio)"))
    )

    assert (resolved["videoId"] == "audio000001") is matches


def test_the_release_with_the_same_guest_credit_wins(provider):
    client = MagicMock()
    client.search.return_value = [
        _audio("audio-guest", title="Song (feat. Guest)"),
        _audio("audio-solo0", title="Song"),
    ]
    provider._ytmusic = client

    solo = asyncio.run(provider._resolve_preferred_audio(_track(title="Song")))
    guest = asyncio.run(
        provider._resolve_preferred_audio(_track("video000002", title="Song (feat. Guest)"))
    )

    assert (solo["videoId"], guest["videoId"]) == ("audio-solo0", "audio-guest")


def test_typed_atv_is_kept_without_any_api_lookup(provider):
    client = MagicMock()
    provider._ytmusic = client
    original = _audio(duration="9:59", album={"id": "album", "name": "Album"})

    resolved = asyncio.run(provider._resolve_preferred_audio(original))

    assert resolved == original
    assert resolved is not original
    client.get_watch_playlist.assert_not_called()
    client.search.assert_not_called()


def test_missing_original_type_uses_only_the_exact_queue_entry(provider):
    client = MagicMock()
    original = _track(video_type=None)
    exact = _audio(original["videoId"], title=original["title"])
    client.get_watch_playlist.return_value = {
        "tracks": [_audio("unrelated01"), exact]
    }
    provider._ytmusic = client

    resolved = asyncio.run(provider._resolve_preferred_audio(original))

    assert resolved["videoId"] == original["videoId"]
    assert resolved["videoType"] == ytm.VIDEO_TYPE_ATV
    client.search.assert_not_called()


def test_unrelated_first_queue_entry_does_not_verify_the_candidate(provider):
    client = MagicMock()
    original = _track(video_type=None)
    client.get_watch_playlist.return_value = {"tracks": [_audio("unrelated01")]}
    client.search.return_value = []
    provider._ytmusic = client

    assert asyncio.run(provider._resolve_preferred_audio(original)) == original


def test_typed_and_untyped_atv_counterparts_are_preferred(provider):
    typed = _audio("counterpart1", duration="2:00")
    client = MagicMock()
    provider._ytmusic = client
    resolved = asyncio.run(
        provider._resolve_preferred_audio(_track(counterpart=typed))
    )
    assert resolved["videoId"] == "counterpart1"
    client.search.assert_not_called()
    client.get_watch_playlist.assert_not_called()

    provider._audio_replacement_cache.clear()
    untyped = _audio("counterpart2", video_type=None)
    verified = _audio("counterpart2", length="3:01")
    client.get_watch_playlist.return_value = {"tracks": [verified]}
    resolved = asyncio.run(
        provider._resolve_preferred_audio(
            _track("video000002", counterpart=untyped)
        )
    )
    assert resolved["videoId"] == "counterpart2"
    assert resolved["videoType"] == ytm.VIDEO_TYPE_ATV


@pytest.mark.parametrize("video_type", [OMV, UGC, "MUSIC_VIDEO_TYPE_UNKNOWN"])
def test_all_non_atv_types_search_by_clean_title_and_artist(provider, video_type):
    client = MagicMock()
    client.search.return_value = [
        _audio(
            title="Cafe Song (Live)",
            artist="THE ARTIST",
            artist_id=None,
            duration="0:42",
        )
    ]
    provider._ytmusic = client
    original = _track(
        title="Café Song (Live) (Official Music Video)",
        video_type=video_type,
        duration=9999,
        album={"id": "video-album", "name": "Wrong Album"},
    )

    resolved = asyncio.run(provider._resolve_preferred_audio(original))

    assert resolved["videoId"] == "audio000001"
    assert resolved["duration"] == "0:42"  # Duration is output metadata, not a match key.
    assert "album" not in resolved
    client.search.assert_called_once_with(
        "The Artist Café Song (Live)",
        filter="songs",
        limit=ytm.AUDIO_REPLACEMENT_SEARCH_LIMIT,
    )


def test_artist_id_can_match_when_the_display_names_differ(provider):
    client = MagicMock()
    client.search.return_value = [_audio(artist="Localized Artist")]
    provider._ytmusic = client

    resolved = asyncio.run(provider._resolve_preferred_audio(_track()))

    assert resolved["videoId"] == "audio000001"


def test_search_rejects_bad_candidates_and_verifies_a_missing_type(provider):
    original = _track()
    untyped = _audio("rightaudio1", video_type=None)
    client = MagicMock()
    client.search.return_value = [
        _audio(original["videoId"]),
        _audio("unavailable", isAvailable=False),
        _audio("wrongtitle1", title="Cafe Song (Remix)"),
        _audio("wrongartist", artist="Cover Band", artist_id="UCcover"),
        _audio("musicvideo1", video_type=OMV),
        untyped,
    ]
    client.get_watch_playlist.return_value = {
        "tracks": [_audio("another-id"), _audio("rightaudio1")]
    }
    provider._ytmusic = client

    resolved = asyncio.run(provider._resolve_preferred_audio(original))

    assert resolved["videoId"] == "rightaudio1"
    client.get_watch_playlist.assert_called_once_with(videoId="rightaudio1", limit=1)


def test_only_five_matching_candidates_are_examined(provider):
    client = MagicMock()
    client.search.return_value = [
        _audio(f"candidate{i}", video_type=None) for i in range(8)
    ]
    client.get_watch_playlist.return_value = {"tracks": []}
    provider._ytmusic = client

    assert asyncio.run(provider._resolve_preferred_audio(_track())) == _track()
    assert client.get_watch_playlist.call_count == ytm.AUDIO_REPLACEMENT_VERIFY_LIMIT


def test_positive_and_confirmed_negative_resolutions_are_cached(provider):
    client = MagicMock()
    client.search.return_value = [_audio()]
    provider._ytmusic = client
    original = _track()

    first = asyncio.run(provider._resolve_preferred_audio(original))
    second = asyncio.run(provider._resolve_preferred_audio(original))
    assert first == second
    assert client.search.call_count == 1

    provider._audio_replacement_cache.clear()
    client.search.reset_mock()
    client.search.return_value = []
    assert asyncio.run(provider._resolve_preferred_audio(original)) == original
    assert asyncio.run(provider._resolve_preferred_audio(original)) == original
    assert client.search.call_count == 1


def test_resolution_cache_expires_after_one_day(provider):
    client = MagicMock()
    client.search.side_effect = [
        [_audio("audio000001")],
        [_audio("audio000002")],
    ]
    provider._ytmusic = client
    original = _track()

    assert asyncio.run(provider._resolve_preferred_audio(original))["videoId"] == "audio000001"
    _, value = provider._audio_replacement_cache[original["videoId"]]
    provider._audio_replacement_cache[original["videoId"]] = (
        time.monotonic() - ytm.AUDIO_REPLACEMENT_CACHE_TTL - 1,
        value,
    )

    assert asyncio.run(provider._resolve_preferred_audio(original))["videoId"] == "audio000002"
    assert client.search.call_count == 2


def test_resolution_cache_has_a_hard_lru_size_limit(provider):
    async def _initialize():
        provider._ensure_audio_replacement_state()

    asyncio.run(_initialize())
    for index in range(ytm.AUDIO_REPLACEMENT_CACHE_SIZE + 1):
        provider._cache_audio_replacement(
            f"video{index}", _audio(f"audio{index}")
        )

    assert len(provider._audio_replacement_cache) == ytm.AUDIO_REPLACEMENT_CACHE_SIZE
    assert "video0" not in provider._audio_replacement_cache
    assert f"video{ytm.AUDIO_REPLACEMENT_CACHE_SIZE}" in provider._audio_replacement_cache


def test_api_errors_are_not_negative_cached(provider):
    client = MagicMock()
    client.search.side_effect = [RuntimeError("temporary"), [_audio()]]
    provider._ytmusic = client
    original = _track()

    assert asyncio.run(provider._resolve_preferred_audio(original)) == original
    assert asyncio.run(provider._resolve_preferred_audio(original))["videoId"] == "audio000001"
    assert client.search.call_count == 2


def test_duplicate_inflight_resolution_is_coalesced(provider):
    client = MagicMock()
    release = threading.Event()

    def _search(*args, **kwargs):
        release.wait(timeout=1)
        return [_audio()]

    client.search.side_effect = _search
    provider._ytmusic = client

    async def _run():
        first = asyncio.create_task(provider._resolve_preferred_audio(_track()))
        second = asyncio.create_task(provider._resolve_preferred_audio(_track()))
        await asyncio.sleep(0)
        release.set()
        return await asyncio.gather(first, second)

    results = asyncio.run(_run())
    assert [item["videoId"] for item in results] == ["audio000001", "audio000001"]
    assert client.search.call_count == 1


def test_resolution_concurrency_is_bounded(provider):
    client = MagicMock()
    active = 0
    maximum = 0
    lock = threading.Lock()

    def _search(*args, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return []

    client.search.side_effect = _search
    provider._ytmusic = client
    items = [_track(f"video{i:06d}") for i in range(12)]

    assert asyncio.run(provider._resolve_preferred_audio_batch(items)) == items
    assert maximum == ytm.AUDIO_REPLACEMENT_CONCURRENCY


def test_one_tracks_candidates_are_verified_concurrently(provider):
    """A track's matching candidates are checked in parallel, not in series."""
    client = MagicMock()
    active = 0
    maximum = 0
    lock = threading.Lock()

    def _watch(*args, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"tracks": []}

    client.search.return_value = [
        _audio(f"candidate{i}", video_type=None)
        for i in range(ytm.AUDIO_REPLACEMENT_VERIFY_LIMIT)
    ]
    client.get_watch_playlist.side_effect = _watch
    provider._ytmusic = client

    assert asyncio.run(provider._resolve_preferred_audio(_track())) == _track()
    assert maximum == ytm.AUDIO_REPLACEMENT_VERIFY_LIMIT


def test_original_and_counterpart_lookups_overlap(provider):
    """The original and its counterpart are independent, so they check together."""
    client = MagicMock()
    active = 0
    maximum = 0
    lock = threading.Lock()

    def _watch(*args, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"tracks": []}

    client.get_watch_playlist.side_effect = _watch
    client.search.return_value = []
    provider._ytmusic = client
    original = _track(
        video_type=None, counterpart=_audio("counterpart1", video_type=None)
    )

    assert asyncio.run(provider._resolve_preferred_audio(original)) == original
    assert maximum == 2


def test_first_verified_candidate_in_search_order_wins(provider):
    """When several candidates verify, the earliest in search order is used."""
    client = MagicMock()
    client.search.return_value = [
        _audio("audio-first", video_type=None),
        _audio("audio-second", video_type=None),
    ]

    def _watch(videoId, limit):  # noqa: A002, N803 - mirrors the ytmusicapi kwargs
        return {"tracks": [_audio(videoId)]}

    client.get_watch_playlist.side_effect = _watch
    provider._ytmusic = client

    resolved = asyncio.run(provider._resolve_preferred_audio(_track()))

    assert resolved["videoId"] == "audio-first"


def test_a_failed_candidate_does_not_block_a_later_match(provider):
    """Parallel verification must not skip the candidates behind a failure."""
    client = MagicMock()
    client.search.return_value = [
        _audio("audio-fails", video_type=None),
        _audio("audio-wins", video_type=None),
    ]

    def _watch(videoId, limit):  # noqa: A002, N803 - mirrors the ytmusicapi kwargs
        if videoId == "audio-fails":
            return {"tracks": []}
        return {"tracks": [_audio(videoId)]}

    client.get_watch_playlist.side_effect = _watch
    provider._ytmusic = client

    resolved = asyncio.run(provider._resolve_preferred_audio(_track()))

    assert resolved["videoId"] == "audio-wins"


def test_candidate_lookup_errors_are_not_negative_cached(provider):
    client = MagicMock()
    client.search.return_value = [_audio("candidate0", video_type=None)]
    client.get_watch_playlist.side_effect = [
        RuntimeError("temporary"),
        {"tracks": [_audio("candidate0")]},
    ]
    provider._ytmusic = client
    original = _track()

    assert asyncio.run(provider._resolve_preferred_audio(original)) == original
    resolved = asyncio.run(provider._resolve_preferred_audio(original))
    assert resolved["videoId"] == "candidate0"
    assert client.get_watch_playlist.call_count == 2


def test_batch_deduplicates_after_two_sources_resolve_to_one_atv(provider):
    client = MagicMock()
    client.search.return_value = [_audio()]
    provider._ytmusic = client
    items = [
        _track("video000001"),
        _track("video000002", video_type=UGC),
    ]

    resolved = asyncio.run(provider._resolve_preferred_audio_batch(items))

    assert [item["videoId"] for item in resolved] == ["audio000001"]


def test_text_search_is_left_alone(provider):
    """Videos stay findable below the songs, even with the option on (#77)."""
    client = MagicMock()
    by_filter = {
        "songs": [{**_track("video000001"), "resultType": "song"}],
        "videos": [{**_track("upload0001", video_type=UGC), "resultType": "video"}],
    }
    client.search.side_effect = lambda query, filter, limit: by_filter[filter]  # noqa: A002
    provider._ytmusic = client

    results = asyncio.run(provider.search("wanted", [MediaType.TRACK], limit=5))

    assert [track.item_id for track in results.tracks] == ["video000001", "upload0001"]
    assert client.search.call_count == 2, "one call per tab, no lookups on top"
    client.get_watch_playlist.assert_not_called()


def test_mix_replacement_deduplicates_and_reindexes_positions(provider):
    counterpart = _audio("audio000001", length="1:01")
    client = MagicMock()
    client.get_watch_playlist.return_value = {
        "tracks": [
            _track("video000001", counterpart=counterpart),
            _track("video000002", video_type=UGC),
            _track("video000003", title="No Match", artist="Nobody"),
        ]
    }

    def _search(query, filter, limit):  # noqa: A002
        return [_audio()] if query.startswith("The Artist") else []

    client.search.side_effect = _search
    provider._ytmusic = client

    tracks = asyncio.run(provider._get_radio_playlist_tracks("RDmix"))

    assert [track.item_id for track in tracks] == ["audio000001", "video000003"]
    assert [track.position for track in tracks] == [1, 2]
    assert tracks[0].duration == 61


def test_a_mix_without_any_match_keeps_its_videos(provider):
    client = MagicMock()
    client.get_watch_playlist.return_value = {
        "tracks": [_track("video000001"), _track("video000002")]
    }
    client.search.return_value = []
    provider._ytmusic = client

    tracks = asyncio.run(provider.get_playlist_tracks("RDvideo000001"))

    assert [track.item_id for track in tracks] == ["video000001", "video000002"]
    client.get_playlist.assert_not_called()


def test_similar_tracks_use_replacement_metadata(provider):
    client = MagicMock()
    client.get_watch_playlist.return_value = {
        "tracks": [_track("video000001", video_type=UGC, duration=9999)]
    }
    client.search.return_value = [
        _audio(
            duration="0:42",
            album={"id": "audio-album", "name": "Audio Album"},
        )
    ]
    provider._ytmusic = client

    tracks = asyncio.run(provider.get_similar_tracks("seed0000001"))

    assert [track.item_id for track in tracks] == ["audio000001"]
    assert tracks[0].duration == 42
    assert tracks[0].album.item_id == "audio-album"


def test_ordinary_playlist_does_not_replace_music_videos(provider):
    client = MagicMock()
    client.get_playlist.return_value = {
        "tracks": [_track("video000001", video_type=OMV)]
    }
    provider._ytmusic = client

    tracks = asyncio.run(provider.get_playlist_tracks("PLordinary"))

    assert [track.item_id for track in tracks] == ["video000001"]
    client.search.assert_not_called()
    client.get_watch_playlist.assert_not_called()


def test_featured_editorial_playlist_replaces_deduplicates_and_reindexes(provider):
    first_audio = _audio(
        "audio000001",
        duration="1:01",
        album={"id": "album-audio", "name": "Audio Album"},
    )
    second_audio = _audio(
        "audio000002",
        title="Second Song",
        duration="0:42",
    )
    client = MagicMock()
    client.get_playlist.return_value = {
        "trackCount": 4,
        "tracks": [
            _track("video000001", counterpart=first_audio),
            _track(
                "video000002",
                title="Second Song (Official Music Video)",
                video_type=UGC,
            ),
            _track("video000003", title="No Matching Audio", artist="Nobody"),
            _track("video000004", counterpart=first_audio),
        ],
    }

    def _search(query, filter, limit):  # noqa: A002
        return [second_audio] if query.startswith("The Artist Second Song") else []

    client.search.side_effect = _search
    provider._ytmusic = client

    tracks = asyncio.run(
        provider.get_playlist_tracks(
            "RDCLAK5uy_k6PkYWus1Mt-aKrbb0Ne8SkA2BgAk1Yy4"
        )
    )

    assert [track.item_id for track in tracks] == [
        "audio000001",
        "audio000002",
        "video000003",
    ]
    assert [track.position for track in tracks] == [1, 2, 3]
    assert [track.duration for track in tracks][:2] == [61, 42]
    assert tracks[0].album.item_id == "album-audio"
    client.get_playlist.assert_called_once()


def test_featured_editorial_playlist_keeps_full_playlist_endpoint(provider):
    client = MagicMock()
    client.get_playlist.return_value = {
        "trackCount": 2,
        "tracks": [_audio("audio000001"), _audio("audio000002")],
    }
    provider._ytmusic = client

    tracks = asyncio.run(
        provider.get_playlist_tracks(
            "RDCLAK5uy_k6PkYWus1Mt-aKrbb0Ne8SkA2BgAk1Yy4"
        )
    )

    assert [track.item_id for track in tracks] == ["audio000001", "audio000002"]
    client.get_playlist.assert_called_once_with(
        "RDCLAK5uy_k6PkYWus1Mt-aKrbb0Ne8SkA2BgAk1Yy4", limit=None
    )
    # The watch queue is read once, for counterpart hints only; typed ATV
    # items never trigger a per-track verification.
    client.get_watch_playlist.assert_called_once_with(
        playlistId="RDCLAK5uy_k6PkYWus1Mt-aKrbb0Ne8SkA2BgAk1Yy4",
        limit=ytm.RADIO_PLAYLIST_LIMIT,
    )
    client.search.assert_not_called()


EDITORIAL = "RDCLAK5uy_k6PkYWus1Mt-aKrbb0Ne8SkA2BgAk1Yy4"


def test_editorial_watch_hints_supply_counterparts_without_search(provider):
    """A same-id watch entry's counterpart replaces the per-track search."""
    client = MagicMock()
    client.get_playlist.return_value = {
        "trackCount": 2,
        "tracks": [_track("video000001"), _track("video000002")],
    }
    client.get_watch_playlist.return_value = {
        "tracks": [
            _track("video000001", counterpart=_audio("audio000001")),
            # A different id's counterpart must never be borrowed.
            _track("unrelated01", counterpart=_audio("audio000099")),
        ]
    }
    client.search.return_value = []
    provider._ytmusic = client

    tracks = asyncio.run(provider.get_playlist_tracks(EDITORIAL))

    assert [track.item_id for track in tracks] == ["audio000001", "video000002"]
    # Only the track without a hint fell back to the Songs search.
    assert client.search.call_count == 1
    client.get_watch_playlist.assert_called_once()


def test_editorial_watch_hint_failure_keeps_the_search_path(provider):
    client = MagicMock()
    client.get_playlist.return_value = {"trackCount": 1, "tracks": [_track()]}
    client.get_watch_playlist.side_effect = RuntimeError("queue unavailable")
    client.search.return_value = [_audio()]
    provider._ytmusic = client

    tracks = asyncio.run(provider.get_playlist_tracks(EDITORIAL))

    assert [track.item_id for track in tracks] == ["audio000001"]
    client.search.assert_called_once()


def test_apply_watch_hint_keeps_existing_fields():
    own = _audio("own00000001")
    item = _track(counterpart=own)
    hints = {item["videoId"]: _track(counterpart=_audio("other000001"), video_type=UGC)}

    merged = ytm._apply_watch_hint(item, hints)

    assert merged["counterpart"] is own
    assert merged["videoType"] == OMV
    assert ytm._apply_watch_hint(item, {}) is item


def test_requests_not_tracks_are_bounded(provider):
    """Verifications of several tracks share one request ceiling."""
    client = MagicMock()
    active = 0
    maximum = 0
    lock = threading.Lock()

    def _watch(*args, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"tracks": []}

    client.get_watch_playlist.side_effect = _watch
    client.search.return_value = [
        _audio(f"cand{i:07d}", video_type=None)
        for i in range(ytm.AUDIO_REPLACEMENT_VERIFY_LIMIT)
    ]
    provider._ytmusic = client
    items = [_track(f"video{i:06d}") for i in range(6)]

    assert asyncio.run(provider._resolve_preferred_audio_batch(items)) == items
    # 6 tracks x 5 candidates = 30 lookups, never more than the ceiling at once.
    assert maximum == ytm.AUDIO_REPLACEMENT_CONCURRENCY


class _FakeCache:
    def __init__(self):
        self.store = {}
        self.expirations = []

    async def get(self, key, checksum=None, default=None, **kwargs):
        value, stored_checksum = self.store.get(key, (default, None))
        if checksum is not None and stored_checksum != checksum:
            return default
        return value

    async def set(self, key, data, expiration=0, checksum=None, **kwargs):
        self.store[key] = (data, checksum)
        self.expirations.append(expiration)


def _with_cache(provider):
    mass = MagicMock()
    mass.cache = _FakeCache()
    provider.mass = mass
    provider.instance_id = "ytmusic_free--test"
    return mass.cache


def test_resolution_survives_a_restart_through_the_ma_cache(provider):
    cache = _with_cache(provider)
    client = MagicMock()
    client.search.return_value = [_audio()]
    provider._ytmusic = client

    first = asyncio.run(provider._resolve_preferred_audio(_track()))
    provider._audio_replacement_cache.clear()  # what a restart loses
    second = asyncio.run(provider._resolve_preferred_audio(_track()))

    assert first["videoId"] == second["videoId"] == "audio000001"
    assert client.search.call_count == 1
    assert len(cache.store) == 1


def test_persisted_resolutions_expire_after_one_day(provider):
    cache = _with_cache(provider)
    provider._ytmusic = MagicMock()
    provider._ytmusic.search.return_value = [_audio()]

    asyncio.run(provider._resolve_preferred_audio(_track()))

    assert cache.expirations == [ytm.AUDIO_REPLACEMENT_CACHE_TTL]


def test_resolutions_made_under_older_rules_are_ignored(provider, monkeypatch):
    _with_cache(provider)
    client = MagicMock()
    client.search.return_value = [_audio()]
    provider._ytmusic = client
    asyncio.run(provider._resolve_preferred_audio(_track()))
    provider._audio_replacement_cache.clear()  # what an update loses

    monkeypatch.setattr(ytm, "ATV_RESOLUTION_CACHE_VERSION", "newer")
    asyncio.run(provider._resolve_preferred_audio(_track()))

    assert client.search.call_count == 2


def test_an_official_track_keeps_the_details_of_its_own_list(provider):
    """A mix carries no explicit badge, so its entry must not replace the playlist's."""
    cache = _with_cache(provider)
    client = MagicMock()
    client.get_watch_playlist.return_value = {"tracks": [_audio()]}
    client.get_playlist.return_value = {"trackCount": 1, "tracks": [_audio(isExplicit=True)]}
    provider._ytmusic = client

    asyncio.run(provider.get_playlist_tracks("RDvideo000001"))
    tracks = asyncio.run(provider.get_playlist_tracks(EDITORIAL))

    assert [(t.item_id, t.metadata.explicit) for t in tracks] == [("audio000001", True)]
    assert cache.store == {}, "nothing was looked up, so there is nothing to remember"


def test_unload_stops_the_lookup_threads(provider):
    provider._ytmusic = MagicMock()
    provider._ytmusic.search.return_value = [_audio()]

    async def _run():
        await provider._resolve_preferred_audio(_track())
        executor = provider._audio_replacement_executor
        await provider.unload()
        return executor

    executor = asyncio.run(_run())
    with pytest.raises(RuntimeError, match="shutdown"):
        executor.submit(int)


def test_persisted_negative_is_honoured(provider):
    cache = _with_cache(provider)
    client = MagicMock()
    client.search.return_value = []
    provider._ytmusic = client

    assert asyncio.run(provider._resolve_preferred_audio(_track())) == _track()
    provider._audio_replacement_cache.clear()
    assert asyncio.run(provider._resolve_preferred_audio(_track())) == _track()
    assert client.search.call_count == 1
    assert list(cache.store.values())[0][0] == {"atv": None}


def test_errors_are_not_persisted(provider):
    cache = _with_cache(provider)
    client = MagicMock()
    client.search.side_effect = RuntimeError("temporary")
    provider._ytmusic = client

    assert asyncio.run(provider._resolve_preferred_audio(_track())) == _track()
    assert cache.store == {}


def test_a_broken_ma_cache_never_blocks_resolution(provider):
    mass = MagicMock()
    mass.cache.get.side_effect = RuntimeError("db locked")
    mass.cache.set.side_effect = RuntimeError("db locked")
    provider.mass = mass
    client = MagicMock()
    client.search.return_value = [_audio()]
    provider._ytmusic = client

    resolved = asyncio.run(provider._resolve_preferred_audio(_track()))

    assert resolved["videoId"] == "audio000001"


def test_the_option_is_off_by_default():
    entry = next(
        e for e in ytm._build_config_entries() if e.key == ytm.CONF_PREFER_OFFICIAL_AUDIO
    )
    assert entry.default_value is False
    assert entry.required is False
    assert ytm.YoutubeMusicFreeProvider._prefer_official_audio is False


@pytest.mark.parametrize("playlist_id", ["RDvideo000001", EDITORIAL])
def test_switched_off_playlists_keep_their_videos_without_extra_requests(
    provider, playlist_id
):
    provider._prefer_official_audio = False
    tracks_raw = [
        _track("video000001", counterpart=_audio()),
        _track("video000002", video_type=UGC),
    ]
    client = MagicMock()
    client.get_watch_playlist.return_value = {"tracks": tracks_raw}
    client.get_playlist.return_value = {"trackCount": 2, "tracks": tracks_raw}
    provider._ytmusic = client

    tracks = asyncio.run(provider.get_playlist_tracks(playlist_id))

    assert [track.item_id for track in tracks] == ["video000001", "video000002"]
    client.search.assert_not_called()
    assert client.get_watch_playlist.call_count + client.get_playlist.call_count == 1


def test_switched_off_song_radio_keeps_its_videos(provider):
    provider._prefer_official_audio = False
    client = MagicMock()
    client.get_watch_playlist.return_value = {
        "tracks": [_track("video000001", counterpart=_audio())]
    }
    provider._ytmusic = client

    tracks = asyncio.run(provider.get_similar_tracks("seed0000001"))

    assert [track.item_id for track in tracks] == ["video000001"]
    client.search.assert_not_called()
    client.get_watch_playlist.assert_called_once()


def test_editorial_ytdlp_fallback_swaps_and_keeps_the_duration(provider):
    client = MagicMock()
    client.get_playlist.side_effect = KeyError("contents")
    client.get_watch_playlist.side_effect = RuntimeError("queue unavailable")
    client.search.return_value = [_audio(duration="0:42")]
    provider._ytmusic = client
    ydl = MagicMock()
    ydl.__enter__.return_value.extract_info.return_value = {
        "entries": [
            {"id": "video000001", "title": "Cafe Song", "uploader": "The Artist", "duration": 99}
        ]
    }
    provider._yt_dlp_module = types.SimpleNamespace(YoutubeDL=lambda opts: ydl)

    tracks = asyncio.run(provider.get_playlist_tracks(EDITORIAL))

    assert [(t.item_id, t.position, t.duration) for t in tracks] == [("audio000001", 1, 42)]


def test_a_partly_read_editorial_playlist_is_swapped_and_numbered(provider):
    """The entries yt-dlp adds are swapped like the ones YouTube Music listed."""
    client = MagicMock()
    client.get_playlist.return_value = {
        "trackCount": 3,
        "tracks": [_track("video000001", title="Song 1"), _track("video000002", title="Song 2")],
    }
    client.get_watch_playlist.return_value = {"tracks": []}
    official = {f"The Artist Song {n}": _audio(f"audio00000{n}", title=f"Song {n}") for n in (1, 3)}
    client.search.side_effect = lambda query, **kwargs: [official[query]] if query in official else []
    provider._ytmusic = client
    ydl = MagicMock()
    ydl.__enter__.return_value.extract_info.return_value = {
        "entries": [
            {"id": f"video00000{n}", "title": f"Song {n}", "uploader": "The Artist"} for n in (3, 1, 2)
        ]
    }
    provider._yt_dlp_module = types.SimpleNamespace(YoutubeDL=lambda opts: ydl)

    tracks = asyncio.run(provider.get_playlist_tracks(EDITORIAL))

    assert [(track.item_id, track.position) for track in tracks] == [
        ("audio000003", 1),
        ("audio000001", 2),
        ("video000002", 3),
    ]


@pytest.mark.parametrize(
    "video_type", [ytm.VIDEO_TYPE_PODCAST_EPISODE, ytm.VIDEO_TYPE_UPLOAD]
)
def test_podcast_episodes_and_own_uploads_are_kept_as_they_are(provider, video_type):
    client = MagicMock()
    provider._ytmusic = client
    original = _track(video_type=video_type)

    assert asyncio.run(provider._resolve_preferred_audio(original)) == original
    client.search.assert_not_called()
    client.get_watch_playlist.assert_not_called()


def test_a_localized_client_that_finds_nothing_searches_in_english(provider):
    """The shipped ytmusicapi answers localized filtered searches with nothing (#111)."""
    provider._language = "ja"
    provider._ytmusic = MagicMock()
    provider._ytmusic.search.return_value = []
    provider._ytmusic_english = MagicMock()
    provider._ytmusic_english.search.return_value = [_audio()]

    resolved = asyncio.run(provider._resolve_preferred_audio(_track()))

    assert resolved["videoId"] == "audio000001"
    provider._ytmusic_english.search.assert_called_once_with(
        query="The Artist Café Song",
        filter="songs",
        limit=ytm.AUDIO_REPLACEMENT_SEARCH_LIMIT,
    )


def test_persisted_resolutions_belong_to_the_instance(provider):
    """So the cache clear on a language change removes them as well."""
    mass = MagicMock()
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.set = AsyncMock()
    provider.mass = mass
    provider.instance_id = "ytmusic_free--test"
    provider._ytmusic = MagicMock()
    provider._ytmusic.search.return_value = [_audio()]

    asyncio.run(provider._resolve_preferred_audio(_track()))

    assert mass.cache.get.await_args.kwargs["provider"] == "ytmusic_free--test"
    assert mass.cache.set.await_args.kwargs["provider"] == "ytmusic_free--test"


@pytest.mark.parametrize(
    ("stored", "enabled", "cleared"),
    [
        (None, False, False),
        (None, True, True),
        ("en:", True, True),
        ("en::official_audio", True, False),
        ("en::official_audio", False, True),
    ],
)
def test_toggling_the_option_clears_the_cached_lists(provider, stored, enabled, cleared):
    provider._prefer_official_audio = enabled
    cache = MagicMock()
    cache.get = AsyncMock(return_value=stored)
    cache.set = AsyncMock()
    cache.delete = AsyncMock()
    cache.clear = AsyncMock()
    provider.instance_id = "ytmusic_free--test"
    provider.mass = types.SimpleNamespace(cache=cache)

    asyncio.run(provider._apply_metadata_locale())

    assert cache.delete.await_count == int(cleared)
    assert cache.clear.await_count == int(cleared)
    if cleared:
        cache.clear.assert_awaited_once_with(provider_filter="ytmusic_free--test://")


def _search_failing_for(artist):
    def _search(query, filter, limit):  # noqa: A002 - mirrors the ytmusicapi kwargs
        if query.startswith(artist):
            raise RuntimeError("rate limited")
        return [_audio()] if query.startswith("The Artist") else []

    return _search


@pytest.mark.parametrize("source", ["mix", "editorial", "similar"])
def test_tracks_without_official_audio_stay_in_the_list(provider, source):
    """Neither a failed lookup nor a confirmed miss shortens a list."""
    tracks_raw = [
        _track("video000001"),
        _track("video000002", title="Limited", artist="Unlucky"),
        _track("video000003", title="No Match", artist="Nobody"),
    ]
    client = MagicMock()
    client.get_watch_playlist.return_value = {"tracks": tracks_raw}
    client.get_playlist.return_value = {"trackCount": 3, "tracks": tracks_raw}
    client.search.side_effect = _search_failing_for("Unlucky")
    provider._ytmusic = client

    if source == "similar":
        tracks = asyncio.run(provider.get_similar_tracks("seed0000001"))
    else:
        playlist_id = EDITORIAL if source == "editorial" else "RDvideo000001"
        tracks = asyncio.run(provider.get_playlist_tracks(playlist_id))

    assert [track.item_id for track in tracks] == ["audio000001", "video000002", "video000003"]


def test_an_unexpected_resolver_error_keeps_the_track(provider):
    provider._ytmusic = MagicMock()
    provider._resolve_preferred_audio_uncached = AsyncMock(side_effect=ValueError("bug"))

    assert asyncio.run(provider._resolve_preferred_audio(_track())) == _track()


@pytest.mark.parametrize("restarted", [False, True], ids=["in-memory", "persisted"])
def test_a_cached_no_match_does_not_hide_a_mixs_counterpart(provider, restarted):
    """A long editorial playlist has no counterpart for the video; the mix does."""
    cache = _with_cache(provider)
    client = MagicMock()
    client.get_playlist.return_value = {"trackCount": 1, "tracks": [_track()]}
    client.get_watch_playlist.return_value = {"tracks": []}
    client.search.return_value = []
    provider._ytmusic = client
    tracks = asyncio.run(provider.get_playlist_tracks(EDITORIAL))
    assert [track.item_id for track in tracks] == ["video000001"]
    assert cache.store["atv.video000001"][0] == {"atv": None}
    if restarted:
        provider._audio_replacement_cache.clear()

    client.reset_mock()
    client.get_watch_playlist.return_value = {
        "tracks": [_track(counterpart=_audio("audio000001"))]
    }
    tracks = asyncio.run(provider.get_playlist_tracks("RDvideo000001"))

    assert [track.item_id for track in tracks] == ["audio000001"]
    client.get_watch_playlist.assert_called_once()  # the mix itself, no lookups on top
    client.search.assert_not_called()
    # The match replaces the miss, so a list without the counterpart gains it too.
    assert cache.store["atv.video000001"][0]["atv"]["videoId"] == "audio000001"
    assert asyncio.run(provider._resolve_preferred_audio(_track()))["videoId"] == "audio000001"


def test_a_failed_counterpart_check_after_a_cached_no_match_keeps_the_track(provider):
    client = MagicMock()
    client.search.return_value = []
    provider._ytmusic = client
    assert asyncio.run(provider._resolve_preferred_audio(_track())) == _track()

    client.get_watch_playlist.side_effect = RuntimeError("rate limited")
    item = _track(counterpart=_audio(video_type=None))
    assert asyncio.run(provider._resolve_preferred_audio(item)) == item


def test_joining_a_lookup_without_the_counterpart_still_uses_it(provider):
    client = MagicMock()
    release = threading.Event()

    def _search(*args, **kwargs):
        release.wait(timeout=1)
        return []

    client.search.side_effect = _search
    provider._ytmusic = client

    async def _run():
        plain = asyncio.create_task(provider._resolve_preferred_audio(_track()))
        await asyncio.sleep(0)
        informed = asyncio.create_task(
            provider._resolve_preferred_audio(_track(counterpart=_audio()))
        )
        await asyncio.sleep(0)
        release.set()
        return await asyncio.gather(plain, informed)

    plain, informed = asyncio.run(_run())
    assert plain == _track()
    assert informed["videoId"] == "audio000001"
    assert client.search.call_count == 1


def test_cancelling_one_list_does_not_cancel_a_shared_lookup(provider):
    client = MagicMock()
    release = threading.Event()

    def _search(*args, **kwargs):
        release.wait(timeout=1)
        return [_audio()]

    client.search.side_effect = _search
    provider._ytmusic = client

    async def _run():
        first = asyncio.create_task(provider._resolve_preferred_audio(_track()))
        second = asyncio.create_task(provider._resolve_preferred_audio(_track()))
        await asyncio.sleep(0.01)
        first.cancel()
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        await asyncio.sleep(0)
        assert provider._audio_replacement_inflight == {}
        return results

    cancelled, kept = asyncio.run(_run())
    assert isinstance(cancelled, asyncio.CancelledError)
    assert kept["videoId"] == "audio000001"
    assert client.search.call_count == 1


@pytest.mark.parametrize("readable", [True, False], ids=["get_playlist", "yt-dlp"])
def test_a_mix_is_still_swapped_when_the_watch_endpoint_fails(provider, readable):
    client = MagicMock()
    client.get_watch_playlist.side_effect = RuntimeError("queue unavailable")
    client.search.return_value = [_audio()]
    if readable:
        client.get_playlist.return_value = {"trackCount": 1, "tracks": [_track()]}
    else:
        client.get_playlist.side_effect = KeyError("contents")
    provider._ytmusic = client
    ydl = MagicMock()
    ydl.__enter__.return_value.extract_info.return_value = {
        "entries": [{"id": "video000001", "title": "Cafe Song", "uploader": "The Artist"}]
    }
    provider._yt_dlp_module = types.SimpleNamespace(YoutubeDL=lambda opts: ydl)

    tracks = asyncio.run(provider.get_playlist_tracks("RDvideo000001"))

    assert [track.item_id for track in tracks] == ["audio000001"]


def test_a_signed_in_instance_searches_the_catalog_anonymously(provider):
    """Signed in, the Songs tab often leaves out the very song asked for."""
    provider._authenticated = True
    provider._ytmusic = MagicMock()
    anonymous = MagicMock()
    anonymous.search.side_effect = lambda query, **kwargs: [
        _audio("audio-" + query[-1], title=f"Song {query[-1]}")
    ]
    provider._create_ytmusic_client = MagicMock(return_value=anonymous)

    resolved = asyncio.run(
        provider._resolve_preferred_audio_batch(
            [_track(f"video{n}", title=f"Song {n}") for n in range(5)]
        )
    )

    assert [item["videoId"] for item in resolved] == [f"audio-{n}" for n in range(5)]
    provider._ytmusic.search.assert_not_called()
    provider._create_ytmusic_client.assert_called_once_with()  # shared, and no cookie


def test_an_unusable_anonymous_client_keeps_the_tracks(provider):
    provider._authenticated = True
    provider._ytmusic = MagicMock()
    provider._create_ytmusic_client = MagicMock(side_effect=RuntimeError("offline"))

    assert asyncio.run(provider._resolve_preferred_audio_batch([_track()])) == [_track()]


def test_raw_ytdlp_titles_neither_empty_a_mix_nor_poison_the_cache(provider):
    """yt-dlp names the artist in the title, which never equals the catalog title."""

    def _watch(playlistId=None, videoId=None, limit=None):  # noqa: N803 - mirrors the ytmusicapi kwargs
        if playlistId:
            raise RuntimeError("queue unavailable")
        # Answered, because a failed lookup is not remembered whatever the title.
        return {"tracks": []}

    cache = _with_cache(provider)
    client = MagicMock()
    client.get_watch_playlist.side_effect = _watch
    client.get_playlist.side_effect = KeyError("contents")
    client.search.return_value = [_audio(title="Africa", artist="TOTO")]
    provider._ytmusic = client
    ydl = MagicMock()
    ydl.__enter__.return_value.extract_info.return_value = {
        "entries": [
            {
                "id": "video000001",
                "title": "Toto - Africa (Official HD Video)",
                "uploader": "TOTO",
                "duration": 272,
            }
        ]
    }
    provider._yt_dlp_module = types.SimpleNamespace(YoutubeDL=lambda opts: ydl)

    tracks = asyncio.run(provider.get_playlist_tracks("RDvideo000001"))

    assert [(t.item_id, t.position, t.duration) for t in tracks] == [("video000001", 1, 272)]
    client.search.assert_called_once()
    assert cache.store.get("atv.video000001") is None
    assert "video000001" not in provider._audio_replacement_cache

    clean = _track(title="Africa", artist="TOTO")
    assert asyncio.run(provider._resolve_preferred_audio(clean))["videoId"] == "audio000001"


def test_a_catalog_title_does_not_join_a_raw_titles_lookup(provider):
    client = MagicMock()
    client.search.return_value = [_audio(title="Africa", artist="TOTO")]
    provider._ytmusic = client

    async def _run():
        return await asyncio.gather(
            provider._resolve_preferred_audio(
                _track(title="Toto - Africa", artist="TOTO"), raw_title=True
            ),
            provider._resolve_preferred_audio(_track(title="Africa", artist="TOTO")),
        )

    raw, clean = asyncio.run(_run())
    assert raw["videoId"] == "video000001"
    assert clean["videoId"] == "audio000001"
