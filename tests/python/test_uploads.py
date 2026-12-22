"""Tests for the user's uploaded songs (YouTube Music Library → Uploads).

Covers the library sync, the synthesised "Uploaded Songs" playlist, upload
artists and albums, and the cookie-backed stream resolution that only uploads
use. All offline: the ytmusicapi client and yt-dlp are stubbed.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import types
from unittest.mock import MagicMock

import pytest
import yt_dlp

import ytmusic_free
from ytmusic_free import (
    UPLOAD_ALBUM_ID_PREFIX,
    UPLOAD_ARTIST_ID_PREFIX,
    UPLOADS_PLAYLIST_ID,
    UPLOADS_PLAYLIST_NAME,
)

COOKIE = "SAPISID=abc; __Secure-3PAPISID=abc; SID=s1"
ARTIST_ID = f"{UPLOAD_ARTIST_ID_PREFIX}_detaila_po_artist1"
ALBUM_ID = f"{UPLOAD_ALBUM_ID_PREFIX}_detailb_po_album1"


def _upload(video_id: str, title: str = "Trees Hate You (1985)", artist: str = "Gaming Cinematics 4K") -> dict:
    """An upload as ytmusicapi.get_library_upload_songs returns it."""
    return {
        "entityId": f"t_po_{video_id}",
        "videoId": video_id,
        "title": title,
        "duration": "1:01",
        "duration_seconds": 61,
        "artists": [{"name": artist, "id": ARTIST_ID}],
        "album": None,
        "likeStatus": "INDIFFERENT",
        "thumbnails": [],
    }


def _song(video_id: str) -> dict:
    return {
        "videoId": video_id,
        "title": "Catalog Song",
        "artists": [{"name": "Someone", "id": "UCsomeone"}],
        "duration_seconds": 200,
    }


def _consume(agen) -> list:
    async def run():
        return [item async for item in agen]

    return asyncio.run(run())


def _authed(provider, *, songs=(), uploads=(), playlists=(), sync_uploads=True) -> MagicMock:
    provider._authenticated = True
    provider._sync_uploads = sync_uploads
    # handle_async_init keeps the cookie only while the uploads option is on.
    provider._cookie = COOKIE if sync_uploads else ""
    client = MagicMock()
    client.get_library_songs = MagicMock(return_value=list(songs))
    client.get_library_upload_songs = MagicMock(return_value=list(uploads))
    client.get_library_playlists = MagicMock(return_value=list(playlists))
    client.get_account_info = MagicMock(return_value={"accountName": "Real User"})
    provider._ytmusic = client
    return client


# --- library sync -----------------------------------------------------------


def test_library_tracks_include_uploads(provider):
    client = _authed(provider, songs=[_song("cat1")], uploads=[_upload("up1")])

    tracks = _consume(provider.get_library_tracks())

    assert [t.item_id for t in tracks] == ["cat1", "up1"]
    client.get_library_upload_songs.assert_called_once_with(limit=None)
    upload = tracks[1]
    assert upload.name == "Trees Hate You (1985)"
    assert upload.artists[0].item_id == ARTIST_ID
    mapping = next(iter(upload.provider_mappings))
    assert mapping.is_unique is True
    assert mapping.audio_format.content_type == ytmusic_free.ContentType.M4A


def test_uploads_are_off_by_default():
    from ytmusic_free import CONF_SYNC_UPLOADS, _build_config_entries

    entry = next(e for e in _build_config_entries() if e.key == CONF_SYNC_UPLOADS)
    assert entry.default_value is False
    assert entry.depends_on == ytmusic_free.CONF_AUTH_TYPE


def test_option_off_means_no_uploads_anywhere(provider):
    client = _authed(
        provider,
        songs=[_song("cat1")],
        uploads=[_upload("up1")],
        playlists=[{"playlistId": "PL1", "title": "Mine"}],
        sync_uploads=False,
    )

    tracks = _consume(provider.get_library_tracks())
    playlists = _consume(provider.get_library_playlists())

    assert [t.item_id for t in tracks] == ["cat1"]
    assert [p.item_id for p in playlists] == ["PL1"]
    assert asyncio.run(provider.get_playlist_tracks(UPLOADS_PLAYLIST_ID)) == []
    with pytest.raises(ytmusic_free.MediaNotFoundError):
        asyncio.run(provider.get_playlist(UPLOADS_PLAYLIST_ID))
    client.get_library_upload_songs.assert_not_called()


def test_option_off_never_retries_a_private_video_with_the_cookie(provider):
    _authed(provider, sync_uploads=False)
    calls: list = []
    provider._yt_dlp_module = _fake_yt_dlp(calls, private_without_cookie=True)

    with pytest.raises(ytmusic_free.UnplayableMediaError):
        asyncio.run(provider._get_stream_format("up1"))
    assert len(calls) == 1
    assert calls[0]["cookies"] == {}


def test_untagged_upload_gets_the_unknown_artist_placeholder(provider):
    untagged = _upload("up1", "EndlessRP Intro.mp3")
    untagged["artists"] = []
    _authed(provider, uploads=[untagged])

    tracks = _consume(provider.get_library_tracks())

    assert [t.item_id for t in tracks] == ["up1"]
    assert tracks[0].artists[0].name == "Unknown Artist"
    assert untagged["artists"] == [], "the cached payload must not be mutated"


def test_catalog_tracks_are_not_marked_unique(provider):
    _authed(provider, songs=[_song("cat1")])
    track = _consume(provider.get_library_tracks())[0]
    assert getattr(next(iter(track.provider_mappings)), "is_unique", None) in (None, False)


def test_uploads_only_account_does_not_trip_the_empty_library_guard(provider):
    client = _authed(provider, uploads=[_upload("up1")])

    tracks = _consume(provider.get_library_tracks())

    assert [t.item_id for t in tracks] == ["up1"]
    client.get_account_info.assert_not_called()


def test_failed_uploads_call_fails_the_sync_instead_of_dropping_uploads(provider):
    client = _authed(provider, songs=[_song("cat1")])
    client.get_library_upload_songs = MagicMock(side_effect=RuntimeError("HTTP 500"))

    with pytest.raises(RuntimeError, match="HTTP 500"):
        _consume(provider.get_library_tracks())


def test_sync_remembers_uploads_by_video_id(provider):
    _authed(provider, uploads=[_upload("up1"), _upload("up2")])
    _consume(provider.get_library_tracks())
    assert set(provider._uploads_by_video) == {"up1", "up2"}


# --- uploads playlist -----------------------------------------------------------


def test_library_playlists_offer_the_uploads_playlist_when_there_are_uploads(provider):
    _authed(provider, uploads=[_upload("up1")], playlists=[{"playlistId": "PL1", "title": "Mine"}])

    playlists = _consume(provider.get_library_playlists())

    assert [p.item_id for p in playlists] == ["PL1", UPLOADS_PLAYLIST_ID]
    assert playlists[-1].name == UPLOADS_PLAYLIST_NAME
    assert playlists[-1].is_editable is False


def test_no_uploads_playlist_without_uploads(provider):
    _authed(provider, playlists=[{"playlistId": "PL1", "title": "Mine"}])
    assert [p.item_id for p in _consume(provider.get_library_playlists())] == ["PL1"]


def test_uploads_playlist_resolves_and_lists_every_upload_in_order(provider):
    _authed(provider, uploads=[_upload("up1", "First"), _upload("up2", "Second")])

    playlist = asyncio.run(provider.get_playlist(UPLOADS_PLAYLIST_ID))
    tracks = asyncio.run(provider.get_playlist_tracks(UPLOADS_PLAYLIST_ID))

    assert playlist.name == UPLOADS_PLAYLIST_NAME
    assert [(t.item_id, t.position) for t in tracks] == [("up1", 1), ("up2", 2)]
    assert asyncio.run(provider.get_playlist_tracks(UPLOADS_PLAYLIST_ID, page=1)) == []


def test_uploads_playlist_is_empty_when_anonymous(provider):
    assert asyncio.run(provider.get_playlist_tracks(UPLOADS_PLAYLIST_ID)) == []


# --- track, artist and album lookups ------------------------------------------


def test_get_track_prefers_the_upload_listing_over_get_song(provider):
    client = _authed(provider)
    provider._uploads_by_video = {"up1": _upload("up1")}

    track = asyncio.run(provider.get_track("up1"))

    assert track.name == "Trees Hate You (1985)"
    assert track.artists[0].name == "Gaming Cinematics 4K"
    client.get_song.assert_not_called()


def test_upload_artist_resolves_its_name_from_the_credit(provider):
    client = _authed(provider)
    client.get_library_upload_artist = MagicMock(return_value=[_upload("up1")])

    artist = asyncio.run(provider.get_artist(ARTIST_ID))

    assert artist.name == "Gaming Cinematics 4K"
    assert artist.item_id == ARTIST_ID
    client.get_library_upload_artist.assert_called_once_with(ARTIST_ID, 1)


def test_upload_artist_top_tracks_are_their_uploads(provider):
    client = _authed(provider)
    client.get_library_upload_artist = MagicMock(return_value=[_upload("up1"), _upload("up2")])

    tracks = asyncio.run(provider.get_artist_toptracks(ARTIST_ID))

    assert [t.item_id for t in tracks] == ["up1", "up2"]


def test_upload_album_tracks_inherit_the_album_artist(provider):
    client = _authed(provider)
    track = _upload("up1")
    track["artists"] = None
    client.get_library_upload_album = MagicMock(return_value={
        "title": "18 Months",
        "type": "Album",
        "artist": {"name": "Calvin Harris", "id": ARTIST_ID},
        "thumbnails": [],
        "tracks": [track],
    })

    tracks = asyncio.run(provider.get_album_tracks(ALBUM_ID))

    assert [t.item_id for t in tracks] == ["up1"]
    assert tracks[0].artists[0].name == "Calvin Harris"
    client.get_album.assert_not_called()


# --- cookie handling for streams -------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("ERROR: [youtube] abc: Private video. If the owner has granted you access, please sign in.", True),
        ("ERROR: [youtube] abc: Sign in to confirm you're not a bot", False),
        ("ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users.", False),
        ("ERROR: [youtube] abc: Video unavailable", False),
    ],
)
def test_private_video_error_detection(message, expected):
    assert ytmusic_free._is_private_video_error(Exception(message)) is expected


def _fake_yt_dlp(calls: list, *, private_without_cookie: bool, error: str = "Private video. Please sign in."):
    """A yt_dlp stand-in that records each call's cookies and extractor args."""
    formats = [
        {"format_id": "141", "ext": "m4a", "acodec": "mp4a.40.2", "vcodec": "none", "abr": 256, "url": "https://p"},
        {"format_id": "140", "ext": "m4a", "acodec": "mp4a.40.2", "vcodec": "none", "abr": 130, "url": "https://x"},
    ]
    real = yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "simulate": True})

    class _FakeYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.cookiejar = http.cookiejar.CookieJar()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            cookies = {c.name: c for c in self.cookiejar}
            calls.append({"cookies": cookies, "youtube": self.opts["extractor_args"]["youtube"]})
            if private_without_cookie and not cookies:
                raise yt_dlp.utils.DownloadError(f"ERROR: [youtube] up1: {error}")
            return {"formats": [dict(f) for f in formats]}

        def build_format_selector(self, spec):
            return real.build_format_selector(spec)

    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = _FakeYoutubeDL
    module.utils = yt_dlp.utils
    return module


def test_catalog_streams_never_get_the_cookie(provider):
    _authed(provider)
    calls: list = []
    provider._yt_dlp_module = _fake_yt_dlp(calls, private_without_cookie=False)

    asyncio.run(provider._get_stream_format("cat1"))

    # Anonymous: no cookies and yt-dlp's own client choice.
    assert len(calls) == 1
    assert calls[0]["cookies"] == {}
    assert "player_client" not in calls[0]["youtube"]
    assert "hls" not in calls[0]["youtube"]["skip"]


def test_known_upload_streams_with_the_cookie_in_memory(provider):
    _authed(provider)
    provider._uploads_by_video = {"up1": _upload("up1")}
    calls: list = []
    provider._yt_dlp_module = _fake_yt_dlp(calls, private_without_cookie=True)

    asyncio.run(provider._get_stream_format("up1"))

    assert len(calls) == 1
    cookie = calls[0]["cookies"]["SAPISID"]
    assert cookie.value == "abc"
    assert cookie.domain == ".youtube.com"
    assert cookie.secure is True


def test_cookie_path_uses_the_signed_in_client_settings(provider):
    _authed(provider)
    provider._uploads_by_video = {"up1": _upload("up1")}
    calls: list = []
    provider._yt_dlp_module = _fake_yt_dlp(calls, private_without_cookie=True)

    fmt = asyncio.run(provider._get_stream_format("up1"))

    youtube = calls[0]["youtube"]
    assert youtube["player_client"] == ["default", "-web_embedded"]
    assert "hls" in youtube["skip"]
    assert fmt["format_id"] == "140"  # itag 141 (Premium AAC) is never picked


def test_unknown_private_video_is_retried_with_the_cookie(provider):
    _authed(provider)
    calls: list = []
    provider._yt_dlp_module = _fake_yt_dlp(calls, private_without_cookie=True)

    fmt = asyncio.run(provider._get_stream_format("up1"))

    assert calls[0]["cookies"] == {}
    assert "player_client" not in calls[0]["youtube"]
    assert "SAPISID" in calls[1]["cookies"]
    assert calls[1]["youtube"]["player_client"] == ["default", "-web_embedded"]
    assert fmt["format_id"] == "140"


def test_age_gated_catalog_track_is_not_retried_with_the_cookie(provider):
    _authed(provider)
    calls: list = []
    provider._yt_dlp_module = _fake_yt_dlp(
        calls, private_without_cookie=True, error="Sign in to confirm your age."
    )

    with pytest.raises(ytmusic_free.UnplayableMediaError):
        asyncio.run(provider._get_stream_format("cat1"))
    assert len(calls) == 1
    assert calls[0]["cookies"] == {}


def test_private_video_stays_unplayable_when_anonymous(provider):
    calls: list = []
    provider._yt_dlp_module = _fake_yt_dlp(calls, private_without_cookie=True)

    with pytest.raises(ytmusic_free.UnplayableMediaError):
        asyncio.run(provider._get_stream_format("up1"))
    assert len(calls) == 1


def test_pasted_cookie_prefix_is_stripped():
    cookies = ytmusic_free.playback_cookies.parse_cookie_header("Cookie: " + COOKIE)
    assert "__Secure-3PAPISID" in cookies
    assert not any(name.lower().startswith("cookie") for name in cookies)


# --- account restriction ----------------------------------------------------------


@pytest.mark.parametrize(
    ("brand_account", "auth_user", "expected"),
    [(None, 0, True), ("", "0", True), ("123456789012345678901", 0, False), (None, 1, False)],
)
def test_uploads_play_only_for_a_personal_account_at_index_zero(provider, brand_account, auth_user, expected):
    provider.config = MagicMock()
    provider.config.get_value = MagicMock(
        side_effect=lambda key: auth_user if key == ytmusic_free.CONF_AUTH_USER else None
    )
    assert provider._uploads_playable_account(brand_account) is expected


# --- library add / remove ---------------------------------------------------------


def _item(media_type, item_id, instance_id):
    mapping = types.SimpleNamespace(provider_instance=instance_id, item_id=item_id)
    return types.SimpleNamespace(media_type=media_type, provider_mappings=[mapping])


@pytest.mark.parametrize(
    ("media_type", "item_id"),
    [
        (ytmusic_free.MediaType.PLAYLIST, UPLOADS_PLAYLIST_ID),
        (ytmusic_free.MediaType.ARTIST, ARTIST_ID),
        (ytmusic_free.MediaType.ALBUM, ALBUM_ID),
        (ytmusic_free.MediaType.TRACK, "up1"),
    ],
)
def test_upload_items_never_reach_youtube_on_library_edits(provider, media_type, item_id):
    client = _authed(provider)
    provider._uploads_by_video = {"up1": _upload("up1")}

    assert asyncio.run(provider.library_add(_item(media_type, item_id, provider.instance_id))) is True
    assert asyncio.run(provider.library_remove(item_id, media_type)) is False

    client.rate_playlist.assert_not_called()
    client.subscribe_artists.assert_not_called()
    client.unsubscribe_artists.assert_not_called()
    client.rate_song.assert_not_called()


def test_catalog_track_library_remove_still_unlikes(provider):
    client = _authed(provider)
    provider._uploads_by_video = {"up1": _upload("up1")}

    assert asyncio.run(provider.library_remove("cat1", ytmusic_free.MediaType.TRACK)) is True
    client.rate_song.assert_called_once_with("cat1", "INDIFFERENT")


def test_upload_album_mapping_is_unique(provider):
    album = provider._parse_album({"title": "18 Months", "artists": []}, ALBUM_ID)
    assert all(m.is_unique for m in album.provider_mappings)


def test_drop_premium_formats_compares_the_base_itag():
    formats = [{"format_id": "141"}, {"format_id": "141-drc"}, {"format_id": "140"}, {"format_id": "251-drc"}]
    kept = ytmusic_free.playback_cookies.drop_premium_formats(formats)
    assert [f["format_id"] for f in kept] == ["140", "251-drc"]


def test_upload_track_edit_before_any_sync_loads_the_uploads_once(provider):
    client = _authed(provider, uploads=[_upload("up1")])
    provider._uploads_by_video = {}

    assert asyncio.run(provider.library_remove("up1", ytmusic_free.MediaType.TRACK)) is False
    assert asyncio.run(provider.library_add(_item(ytmusic_free.MediaType.TRACK, "up1", provider.instance_id))) is True

    client.get_library_upload_songs.assert_called_once()
    client.rate_song.assert_not_called()
