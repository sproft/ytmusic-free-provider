"""YouTube Music (Free) provider for Music Assistant.

Streams YouTube Music without a premium subscription by:
- Using ytmusicapi for search/metadata (optionally with browser cookie auth)
- Using yt-dlp with the iOS client to extract stream URLs (no PO token needed)

Authentication is optional. Without it, search/browse/playback work fine.
With browser cookie authentication, library sync and recommendations unlock.

Note: This uses YouTube's internal APIs in an unofficial manner, similar to how
apps like SimpMusic work. This may break if YouTube changes their API.
"""

from __future__ import annotations

# The one place this provider's version is recorded. A release is cut by pushing
# a tag, and .github/workflows/release.yml refuses to publish when the tag and
# this string disagree, so a release and the code inside it can never claim
# different numbers.
#
# It lives here rather than in manifest.json for two reasons. Only the
# ytmusic_free/ directory ships (.dockerignore is "*" then "!ytmusic_free", and
# both installers copy just this directory), so a repo-root VERSION file would
# never reach an install. And Music Assistant would throw it away anyway:
# ProviderManifest has no version field and mashumaro drops unknown keys, so the
# manifest object handed to the provider never carries one. See issue #68.
__version__ = "1.7.3"

import asyncio
import copy
import importlib
import json
import logging
import os
import re
import secrets
import time
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import AsyncGenerator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import partial, wraps
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption, ConfigValueType
from music_assistant_models.enums import (
    AlbumType,
    ConfigEntryType,
    ContentType,
    EventType,
    ImageType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    SetupFailedError,
    UnplayableMediaError,
)

try:
    # The structured provider error behind the auth notice. Music Assistant 2.9
    # stored last_error as a plain string and has neither this class nor
    # update_provider_last_error, so there the notice is skipped and the log
    # warning is all the user gets.
    from music_assistant_models.config_entries import ProviderError
except ImportError:  # pragma: no cover - Music Assistant 2.9.x
    ProviderError = None
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    MediaType,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    RecommendationFolder,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.util import infer_album_type, install_package, parse_title_and_version
from music_assistant.models.music_provider import MusicProvider

from .playback_cookies import (
    apply_signed_in_options,
    drop_premium_formats,
    load_playback_cookies,
    parse_cookie_header,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant import MusicAssistant
    from music_assistant.models import ProviderInstanceType


YTM_DOMAIN = "https://music.youtube.com"
VARIOUS_ARTISTS_YTM_ID = "UCUTXlgdcKU5vfzFqHOWIvkA"
DEFAULT_STREAM_URL_EXPIRATION = 3600  # 1 hour

# Songs the user uploaded to YouTube Music (Library → Uploads). Their artists and
# albums live under these browse-id prefixes rather than as channels, the same
# ids the official ytmusic provider recognises.
UPLOAD_ARTIST_ID_PREFIX = "FEmusic_library_privately_owned_artist"
UPLOAD_ALBUM_ID_PREFIX = "FEmusic_library_privately_owned_release"
# A provider-local playlist listing every upload. Not a YouTube id: YouTube has
# no playlist for uploads, so this one is synthesised from the uploads list.
UPLOADS_PLAYLIST_ID = "ytmusic_free_uploads"
UPLOADS_PLAYLIST_NAME = "Uploaded Songs"

# googlevideo answers 403 to any request whose Range header is missing or
# open-ended ("bytes=0-"), while a bounded "bytes=0-1023" against the very same
# URL answers 206 (the rqh=1 URL parameter; enforcement observed 2026-08-19,
# breaking every install at once with extraction still green). ffmpeg only ever
# opens URLs the unbounded way, so the URL cannot be handed to Music Assistant
# as StreamType.HTTP; the provider fetches the bytes itself in bounded chunks
# instead.
#
# Bounded is not enough: the range's *size* is capped too. Measured on
# 2026-08-19 against a real ANDROID_VR URL: 1 MiB answers 206 and 2 MiB
# answers 403 (the earlier 10 MiB, chosen to mirror yt-dlp's http_chunk_size,
# 403d in production while every diagnostic that probed with small ranges
# passed). 1 MiB is the largest measured-good size; get_audio_stream also
# halves the chunk on a 403 down to STREAM_CHUNK_FLOOR before failing, so a
# future tightening of the cap degrades to smaller requests instead of
# breaking playback outright.
STREAM_CHUNK_SIZE = 1024 * 1024

# Give-up point for that halving. Below this, request overhead dominates and a
# 403 is clearly not about the range size anymore (1 KiB probes pass even when
# 10 MiB fails), so keep shrinking would only mask a different failure. A 403
# at the floor means the URL itself has stopped serving; see
# MAX_STREAM_URL_REFRESHES for what happens next.
STREAM_CHUNK_FLOOR = 64 * 1024

# How many fresh URLs get_audio_stream resolves for one track, in a row and
# without a byte of progress, before it gives up and the track is skipped.
#
# Since early October 2026 some googlevideo URLs only serve the first minute or
# so of the file (about 1 MB of Opus) and answer 403 to every range past it,
# however small, from the very first request on. Measured on 2026-10-06 against
# the VISIONOS URLs that yt-dlp's defaults extract: 13 of 163 extractions,
# across a 31-track radio queue and repeated extractions of five of its tracks.
# Before this the track simply stopped about a minute in and Music Assistant
# moved on to the next one.
#
# The cap is a property of the individual URL. The next extraction of the same
# track almost always serves the whole file, and it serves the same encode, so
# the stream resumes on the fresh URL at the byte where the capped one
# stopped. Two capped URLs in a row were observed too, hence more than one
# attempt. Waiting does not help: a capped URL still refused 150 seconds later.
MAX_STREAM_URL_REFRESHES = 4

# How much of a chunk's body to hand over per yield. Purely a buffering knob
# for the pipe into ffmpeg; it has no effect on the HTTP requests.
STREAM_YIELD_SIZE = 64 * 1024

# Longest pre-roll window we will hold a track start for. A single skippable
# ad is around 5 seconds (issue #51 measured 4 to 5) but yt-dlp sums a whole
# pod, and two non-skippable ads back to back reach the mid-thirties, so this
# has to clear that or it would refuse legitimate waits.
#
# Past it we hand the URL over *immediately* rather than sleeping the cap and
# handing it over anyway. Waiting 45 seconds and then serving a URL we already
# know is still gated is the worst of both outcomes: the user gets the silence
# and the failure. Failing at once at least skips to the next track promptly.
MAX_PREROLL_WAIT = 45.0

# The opt-in fast start (CONF_FAST_SONG_START). The visionos client's format
# 234 is HLS AAC with no pre-roll window, so ffmpeg can open its playlist at
# once instead of sitting out the tv_samsung client's ad window. It is a
# different trade than the usual stream, so it stays off unless asked for.
FAST_STREAM_LOOKUP_TIMEOUT = 5.0
FAST_STREAM_CHECK_TIMEOUT = 3.0
FAST_STREAM_FORMAT_ID = "234"
FAST_STREAM_MAX_FAILURES = 3
FAST_STREAM_PAUSE_SECONDS = 30 * 60

# The oldest yt-dlp that can still stream at all. YouTube killed the
# android_vr client on 2026-08-17: its URLs serve at most ~1 MiB in total and
# then answer 403 to every request, bounded or not, paced or not (all of it
# measured 2026-08-19), so no fetch strategy on this side can play a full
# track from them. yt-dlp dropped android_vr from its default clients in
# nightly 2026.08.18 (yt-dlp/yt-dlp#17461); those defaults extract via
# visionos, verified the same day to serve whole files with no PO token.
#
# The ``.dev0`` spelling is load-bearing twice over: it is the version PyPI
# actually carries for the nightly, and PEP 440 only lets pip consider
# pre-releases when the specifier itself names one, so this floor installs
# nightlies without any --pre flag. Replace with the next stable release once
# one exists above it.
MIN_YTDLP_REQUIREMENT = "yt-dlp[default]>=2026.8.18.122307.dev0"

# The same floor as a comparable date tuple, for warning at stream time when
# the *imported* module is still older: install_package upgrades the package
# on disk, but a Python process that already imported yt_dlp keeps the old
# module until Music Assistant restarts.
MIN_YTDLP_VERSION_FOR_PLAYBACK = (2026, 8, 18)

# ``available_at`` first appeared in yt-dlp 2025.08.20, but it only became
# ad-derived in 2025.12.08. On the releases in between it is a flat six seconds
# in the future on *every* non-live format, ad or not, so honouring it there
# would put six seconds of silence in front of every single track. Older
# releases omit the field entirely and need no guard.
#
# The manifest floor now excludes that range, but this check still has to
# exist: pip does not upgrade an already-satisfied requirement, so an install
# that first resolved under the old floor keeps whatever yt-dlp it landed on
# and never sees the new one.
MIN_YTDLP_VERSION_FOR_PREROLL = (2025, 12, 8)

# Song radio and the personal mixes are effectively endless, so a full fetch has
# no natural stopping point. Ask for a queue's worth and stop there.
#
# This is a floor, not a ceiling: ytmusicapi documents the argument as the
# minimum to return, and stops requesting continuations once it holds that
# many, so a real result overshoots by whatever the last batch contained. 100
# here measured 147 tracks for song radio.
#
# It is also the whole fetch rather than a first page. get_watch_playlist takes
# a limit but exposes no offset, so a second page could only be had by
# refetching from the start and slicing off what we already returned, and radio
# does not hand back a stable sequence across calls, so those slices would
# duplicate some tracks and skip others. get_playlist_tracks accordingly
# returns nothing for page > 0.
RADIO_PLAYLIST_LIMIT = 100

# How long a playlist's track list is reused before it is fetched again.
# Short, because the whole point is that auto-generated mixes change: long
# enough that browsing one twice shows the same thing, short enough that it
# still turns over during a day. Music Assistant bypasses this entirely for
# playback and refill, so it only ever affects what you are looking at, never
# what you are hearing. Same figure the official ytmusic provider uses.
PLAYLIST_TRACKS_CACHE_TTL = 3 * 3600

# Stored as the cache checksum on the playlist lookups (get_playlist,
# get_playlist_tracks). Music Assistant treats an entry whose checksum differs
# as a miss, so bumping this whenever a change alters what either lookup
# returns (how _parse_playlist reads a playlist, or which tracks
# get_playlist_tracks lists) retires each old entry on its next lookup instead
# of at the end of PLAYLIST_TRACKS_CACHE_TTL. Without it a fix can stay
# invisible on a live install for hours: the empty ids fixed below kept being
# served from the cache until they expired, and Music Assistant serves an
# expired entry once more before it refreshes.
# 2: keep the requested playlist id when the detail payload omits it, and fill
#    from yt-dlp when YouTube Music lists entries but none of them is playable
#    (issue #103).
# 3: number the tracks in list order after a fill from yt-dlp.
# 4: leave out the deleted and private videos yt-dlp lists, and list a song once
#    when YouTube Music plays it under another video id than the playlist holds.
# 5: list the videos YouTube Music greys out although they can be played.
# 6: leave out the videos that cannot be played when yt-dlp fills in a playlist.
# 7: leave out members-only videos as well.
PLAYLIST_CACHE_VERSION = "7"

# The titles yt-dlp has for a deleted or private video. Which one it reports
# depends on the page layout YouTube answers with.
_YTDLP_DEAD_VIDEO_TITLES = (None, "", "[Deleted video]", "[Private video]")

# Catalogue metadata: an album's title, artwork and release year do not change
# after it is published, and an artist's discography changes a few times a year
# at most. Long lifetimes here are what make the album-year lookup below
# affordable, and they cut the request volume that raises the bot-detection risk
# raised in issue #53. Same figures the official ytmusic provider uses.
CATALOG_CACHE_TTL = 30 * 24 * 3600
ARTIST_CACHE_TTL = 7 * 24 * 3600

# Stored as the cache checksum on the long-lived lookups that return tracks
# (get_track, get_album_tracks, get_artist_toptracks). Music Assistant treats an
# entry whose checksum differs as a miss, so bumping this when a change alters
# what tracks contain retires each old entry on its next lookup, well before its
# 30 days run out. Albums and artists are left alone so the album-year lookups
# keep their warm cache; the short-lived caches turn over on their own.
# 2: THUMB fallback for video uploads (issue #90).
# 3: get_track links the artists to their pages (issue #135).
# 4: drop what failed requests had left behind, such as songs named after their video id.
TRACK_CACHE_VERSION = "4"

# Stored as the cache checksum on get_artist_albums. Music Assistant treats an
# entry whose checksum differs as a miss, so bumping this when a change alters
# which releases an artist page lists retires each cached list on its next
# lookup instead of after ARTIST_CACHE_TTL. Kept apart from TRACK_CACHE_VERSION:
# a track parser change leaves these lists as they are, and the album-year
# lookups never read them.
# 2: list each release shelf in full instead of its preview, singles and EPs
#    included (issue #109).
# 3: drop the empty lists failed requests had left behind.
ARTIST_ALBUMS_CACHE_VERSION = "3"

# The shelves of an artist page that hold releases, in the order the releases
# are listed. get_artist embeds a preview of about ten items per shelf. A shelf
# with more carries the browseId and params that get_artist_albums takes for
# the full list (issue #109). "singles" is the shelf YouTube Music titles
# "Singles & EPs".
ARTIST_RELEASE_SHELVES = ("albums", "singles")

# Most releases fetched per shelf. Music Assistant caps a provider's artist
# discography at the same figure (ARTIST_ALBUMS_LIMIT), so that opening one
# artist never costs a number of requests that grows with the catalogue. It is
# also the size of the first page YouTube Music serves, so a shelf costs one
# request. Measured on 2026-12-18: 26 albums for Metallica, 92 singles and EPs
# for Taylor Swift, 129 albums for Hans Zimmer (capped to the first 100 in
# YouTube Music's own order, which starts with the newest) and well over 300
# singles for Johann Sebastian Bach.
ARTIST_RELEASES_LIMIT = 100

# Song radio is meant to differ each time it is asked for, so it gets a short
# window: long enough that paging through a queue is stable, short enough that
# asking again tomorrow gives you different music.
SIMILAR_TRACKS_CACHE_TTL = 24 * 3600

# The raw home feed behind the recommendation rows (issue #96). One hour is the
# figure upstream uses for its own recommendation payloads, and what the
# official ytmusic provider cached get_home for on 2.9. Music Assistant 2.10
# asks for the rows and then for each row's items in separate calls, and every
# one of them reads this one entry, so the whole Discover page costs a single
# get_home call. The raw payload is cached rather than the parsed rows so the AI
# filter runs on every read and a blocklist edit applies at once.
HOME_FEED_CACHE_TTL = 3600

# Passed to get_home as its limit. ytmusicapi treats it as a minimum: it keeps
# requesting continuation pages until it holds at least this many rows, and
# never slices the result. The first page carries only a few rows and each
# continuation request about three more, one sequential request each.
# Twenty because logged-in feeds put the shelves people look for far down: in
# the feed shared on issue #96, "Albums for you", "New releases" and "Mixed for
# you" came 12th to 14th, and the order changes from one fetch to the next, so
# the six that 1.2.2 asked for never reached them. That feed ran out at 19
# shelves. The extra requests only show on a cold cache, since a warm entry is
# refreshed in the background. On Music Assistant 2.10 the rows call runs under
# a 5 s timeout, and a cold fetch that overruns it skips the rows for that one
# page load while still filling the cache. The value is also the feed's cache
# checksum, see _get_home_feed.
HOME_FEED_ROW_LIMIT = 20

# Row ids are this prefix plus a slug of the row title, see _home_row_ids.
HOME_ROW_ID_PREFIX = "ytm_rec_"

# Album lookups run to fill in release years on tracks that only carry an album
# id. Bounded on both axes: at most this many at once, so a cold cache does not
# arrive as a burst of parallel requests, and never more than this many distinct
# albums per call, so one pathological playlist cannot turn into hundreds.
ALBUM_YEAR_LOOKUP_CONCURRENCY = 4
ALBUM_YEAR_LOOKUP_LIMIT = 40

# Features that work without a YTM account
BASE_FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.ARTIST_TOPTRACKS,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.BROWSE,
}

# Additional features unlocked by browser cookie authentication
AUTHENTICATED_FEATURES = {
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.LIBRARY_ARTISTS_EDIT,
    ProviderFeature.LIBRARY_ALBUMS_EDIT,
    ProviderFeature.LIBRARY_PLAYLISTS_EDIT,
    # A YTM "library track" is a liked song, so add/remove map to rating the
    # song. Without this a delete only touched Music Assistant's database and
    # the next sync re-imported the like (issue #82).
    ProviderFeature.LIBRARY_TRACKS_EDIT,
    # Like / dislike / clear a track's rating on YouTube Music. MA 2.11+ sends
    # True/False/None; older releases pass False for unfavorite (see
    # set_favorite).
    ProviderFeature.FAVORITE_TRACKS_EDIT,
    # Subscribed shows. Safe to declare unconditionally alongside the others
    # only because get_library_podcasts goes through the same guards as every
    # other library method: without auth it raises rather than reporting an
    # empty library, so Music Assistant never reads it as "unsubscribe from
    # everything". See issue #55.
    ProviderFeature.LIBRARY_PODCASTS,
}

# YTM search filter per media type. YTM has no multi-type search, so a search
# spanning several types runs one filtered call per type and merges the results.
SEARCH_FILTER_BY_TYPE = {
    MediaType.ARTIST: "artists",
    MediaType.ALBUM: "albums",
    MediaType.TRACK: "songs",
    MediaType.PLAYLIST: "playlists",
    MediaType.PODCAST: "podcasts",
}

# Second search pass for tracks (issue #77). The "songs" filter only sees the
# YTM catalog, so live recordings and other plain-YouTube uploads never
# surface through it; the "videos" tab does index them. Kept out of
# SEARCH_FILTER_BY_TYPE because it is an addition to the TRACK search, not a
# type of its own.
SEARCH_FILTER_VIDEOS = "videos"

# The "videos" filter also returns podcast episodes (their resultType is
# forced to "video" by the filter); those belong to the podcast domain, not in
# track results.
VIDEO_TYPE_PODCAST_EPISODE = "MUSIC_VIDEO_TYPE_PODCAST_EPISODE"

# YouTube Music distinguishes its album audio (Art Tracks) from official music
# videos and ordinary uploads with these values. Search and watch responses do
# not always carry the field, so a missing value must be verified rather than
# guessed from the result tab, title or artwork.
VIDEO_TYPE_ATV = "MUSIC_VIDEO_TYPE_ATV"
VIDEO_TYPE_UGC = "MUSIC_VIDEO_TYPE_UGC"

# A song the user uploaded to their own library: already audio, and private, so
# no catalog recording should stand in for it.
VIDEO_TYPE_UPLOAD = "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"

# Replacing a video with album audio may need one Songs search and several
# exact-id watch lookups. Keep that work bounded: a personal mix can contain
# more than a hundred entries, and firing every lookup at once is an easy way
# to trip YouTube's rate limiting. The bound applies to requests in flight, not
# to tracks, so a track waiting on one slow search never idles a slot that its
# neighbours could use. The resolver also runs those requests on its own
# thread pool of the same size, so on a low-core host it neither starves nor is
# starved by yt-dlp stream extraction in Music Assistant's shared executor.
AUDIO_REPLACEMENT_CONCURRENCY = 8
AUDIO_REPLACEMENT_SEARCH_LIMIT = 10
AUDIO_REPLACEMENT_VERIFY_LIMIT = 5

# Resolution is stable enough to reuse during a day, including a confirmed
# "no matching ATV" result, but not forever: availability and catalogue
# entries can change. The size cap prevents a long-lived provider instance
# from accumulating one entry for every radio track it has ever seen.
AUDIO_REPLACEMENT_CACHE_TTL = 24 * 3600
AUDIO_REPLACEMENT_CACHE_SIZE = 1000
# Resolutions are also written to Music Assistant's cache so a restart or a
# provider reload does not pay for every lookup again. Bump the version when
# the resolution rules change, so results made under the old rules are
# ignored rather than trusted.
# 2: a title of symbols alone matches only itself.
ATV_RESOLUTION_CACHE_VERSION = "2"

# How much better a video has to match the query than the best catalog song
# before it is ranked ahead of the songs, as a fraction of the query's tokens.
# Videos are ranked below songs by default, but Music Assistant shares one
# capped result window between every enabled provider, so a tail-ranked video
# is invisible as soon as the user has a second provider (issue #77). A video
# that covers substantially more of the query than any song does is what the
# user was searching for, so it has to survive that cut.
VIDEO_PROMOTION_MARGIN = 0.25

# Podcast episode ids carry their show with them: "<podcastId>|<videoId>". Music
# Assistant looks an episode up on its own, without the show for context, and
# PodcastEpisode requires a podcast, so the id has to be enough to rebuild both.
# Matches the official ytmusic provider's separator, and "|" cannot appear in a
# YouTube id or playlist id. See issue #52.
PODCAST_EPISODE_SPLITTER = "|"

# Search returns a show as "MPSP" + its playlist id, while get_podcast expects
# the bare playlist id. Strip on the way in so one id shape flows through.
PODCAST_BROWSE_PREFIX = "MPSP"

# Episodes per show. get_podcast pages beyond this, but a queue's worth of the
# most recent episodes is what a browse is for, and every extra page is another
# request against a service that rate-limits.
PODCAST_EPISODE_LIMIT = 100

# Shows in the library. Higher than the episode limit because this is a flat
# list of subscriptions rather than a per-show fetch, and a truncated library
# is the one thing Music Assistant reads as "you unsubscribed".
LIBRARY_PODCAST_LIMIT = 9999

# YouTube returns two auto-generated playlists alongside real subscriptions:
# "New Episodes" (RDPN) and "Saved episodes" (SE). They are not shows, they do
# not answer to get_podcast, and syncing them into the library would put two
# permanent pseudo-subscriptions there that the user cannot remove. The official
# ytmusic provider skips them for the same reason.
PERSONAL_PODCAST_PLAYLIST_IDS = frozenset({"RDPN", "SE"})

# Playlists that exist only inside a signed-in account: liked songs ("LM") and
# the auto-generated podcast lists above. The yt-dlp fallback runs without
# cookies, so for these it can never return anything; YouTube answers "The
# playlist does not exist", which reads like data loss in the log (issue #82).
PRIVATE_PLAYLIST_IDS = frozenset({"LM"}) | PERSONAL_PODCAST_PLAYLIST_IDS

# Shows and episodes change far more slowly than a mix does: a new episode
# appears weekly at best, and the description and artwork essentially never
# change. Same stale-while-revalidate treatment as playlist tracks.
PODCAST_CACHE_TTL = 6 * 3600

# "3 hr 46 min", "31 min", "1 hr". YouTube spells episode lengths in words
# rather than the clock format used for tracks, so _parse_timestamp cannot read
# them.
DURATION_WORDS_RE = re.compile(
    r"(?:(?P<hours>\d+)\s*(?:hours?|hrs?|h)\b)?\s*"
    r"(?:(?P<minutes>\d+)\s*(?:minutes?|mins?|m)\b)?\s*"
    r"(?:(?P<seconds>\d+)\s*(?:seconds?|secs?|s)\b)?",
    re.IGNORECASE,
)

CONF_AUTH_TYPE = "auth_type"
CONF_COOKIE = "cookie_header"
CONF_COOKIE_PLAYBACK_FALLBACK = "cookie_playback_fallback"
COOKIE_PLAYBACK_TTL = 3600
CONF_BRAND_ACCOUNT = "brand_account"
CONF_AUTH_USER = "auth_user"
CONF_SYNC_UPLOADS = "sync_uploads"
CONF_PREFER_AUDIO_QUALITY = "prefer_audio_quality"
CONF_FILTER_AI_MUSIC = "filter_ai_music"
CONF_AI_BLOCKLIST = "ai_blocklist"
CONF_AI_BLOCKLIST_URL = "ai_blocklist_url"
CONF_REPORT_HISTORY = "report_history"
CONF_LANGUAGE = "language"
CONF_LOCATION = "location"
CONF_PREFER_OFFICIAL_AUDIO = "prefer_official_audio"
CONF_FAST_SONG_START = "fast_song_start"

# Seconds a track has to play before it counts as listened; shorter plays are skips.
HISTORY_MIN_SECONDS = 30

# A playback without a report for this long is over; the next play of the track starts anew.
HISTORY_PLAYBACK_STALE_AFTER = 1800

# A step back to within this many seconds of the start is the track playing again
# (Music Assistant's first report of a new pass comes at 30 s). Any other step back
# is a seek, or another queue playing the same track, and continues the playback.
HISTORY_REPLAY_WITHIN = 60

# Characters of the client playback nonce (cpn), YouTube's id for one playback.
CPN_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"

# The languages YouTube Music answers in, keyed by ytmusicapi's codes (its
# SUPPORTED_LANGUAGES). English is ytmusicapi's default, and with it and no
# location the provider builds its clients exactly as before these settings
# existed (issue #111).
DEFAULT_LANGUAGE = "en"
METADATA_LANGUAGES: dict[str, str] = {
    "en": "English",
    "ar": "Arabic",
    "cs": "Czech",
    "de": "German",
    "es": "Spanish",
    "fr": "French",
    "hi": "Hindi",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "nl": "Dutch",
    "pt": "Portuguese",
    "ru": "Russian",
    "tr": "Turkish",
    "ur": "Urdu",
    "zh_CN": "Chinese (Simplified)",
    "zh_TW": "Chinese (Traditional)",
}

# Where an instance keeps the language and location its cached lookups were
# fetched in, see _apply_metadata_locale. Persistent and long-lived, so neither a
# cache clear nor the expiry cleanup makes a later start mistake it for a change.
METADATA_LOCALE_CACHE_KEY = "metadata_locale"
METADATA_LOCALE_CACHE_TTL = 10 * 365 * 86400

# How long a fetched remote blocklist is trusted before a refresh is scheduled.
# These lists change on the order of days, and the refresh happens in the
# background off a stale read, so nothing waits on it. See issue #53.
AI_BLOCKLIST_TTL = 12 * 3600

# Seconds to wait on the remote list before giving up. Short on purpose: a
# slow or dead host must not delay the radio call that noticed the staleness.
AI_BLOCKLIST_TIMEOUT = 15

# How long to leave a failed fetch alone before trying again. Without this the
# staleness check re-fires on every filtered call, because a failure never
# advances the fetched-at stamp, producing a request per queue build and a
# warning line to match.
AI_BLOCKLIST_RETRY_AFTER = 600

# A YouTube channel id. Used to tell "block this exact channel" apart from
# "block anything by this artist name", because names collide and ids do not.
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")

AUTH_TYPE_NONE = "none"
AUTH_TYPE_COOKIE = "cookie"

# Releases before multi-instance support wrote the browser auth headers to this
# fixed path inside the MA container and handed ytmusicapi the filename. Auth is
# now kept in memory, so the file is dead weight holding a plaintext cookie.
# Deleted on setup so an upgrade cleans up after the old code. See issue #40.
LEGACY_AUTH_FILE = "/data/ytmusic_browser_auth.json"

# Cookie names that __Secure-3PAPISID alone cannot replace. A cookie capture
# that passes the hard check but is missing these often validates at init
# (single trivial call) and then fails for broader library queries minutes
# or hours later, with no obvious error to the user. See issue #6.
RECOMMENDED_AUTH_COOKIES = ("__Secure-1PSID", "__Secure-3PSID", "SAPISID")

# Patterns in exception messages that suggest an auth lapse, as opposed to a
# transient network or parsing error. ytmusicapi surfaces httpx.HTTPStatusError
# with the response status in the message.
#
# A bare "401" substring was too loose: it matched any message that happened to
# contain those digits anywhere, and the strings we pass through here routinely
# carry video ids and track titles. "Error 401 while fetching abc401xyz" and
# "no formats for video 4012ab" were indistinguishable, so an ordinary
# extraction failure could be reported to the user as an expired cookie. Anchor
# the status to how an HTTP error actually spells it instead.
# 403 is deliberately absent. It has its own meaning here (the owned-playlist
# no-op path) and reporting it as an expired cookie would send people to
# re-capture a cookie that is fine.
AUTH_LAPSE_ERROR_PATTERN = re.compile(
    r"(?:\b401\s+(?:Client\s+)?Error\b"
    r"|\bstatus[_ ]code[=: ]+401\b"
    r"|\bHTTP\s+401\b"
    r"|\bUnauthorized\b"
    r"|\bnot\s+authenticated\b"
    # Not after "Proxy ": an HTTP proxy's 407 "Proxy Authentication Required"
    # is about the proxy's own credentials, and the cookie is fine.
    r"|\b(?<!proxy\s)authentication\s+(?:failed|required)\b"
    # ytmusicapi's own wording when the client has no credentials at all
    # (YTMusic._check_auth raises YTMusicUserError with exactly this text).
    r"|\bprovide\s+authentication\b)",
    re.IGNORECASE,
)

# The notice shown in the Music Assistant UI while cookie authentication is
# configured but not working (issue #92). Before it, the only sign was a warning
# in the log: search and playback kept working, so nothing looked wrong while
# library sync had stopped. Music Assistant renders it as the provider's error,
# with an "Authentication required" badge in the provider list and the text as
# Markdown on the provider's settings page.
AUTH_NOTICE_COOKIE_FAILED = (
    "Cookie authentication failed, so this provider is running in anonymous "
    "mode. Search and playback still work, but library sync and recommendations "
    "are off. Copy a fresh Cookie header from a signed-in music.youtube.com tab "
    "into the Cookie header field of this provider's settings and save. "
    "Error: `{reason}`"
)
AUTH_NOTICE_COOKIE_UNVERIFIED = (
    "The cookie could not be checked at startup, so this provider is running in "
    "anonymous mode. Search and playback still work, but library sync and "
    "recommendations are off. The error does not point at the cookie, so reload "
    "this provider once music.youtube.com is reachable again. Error: `{reason}`"
)
AUTH_NOTICE_COOKIE_MISSING = (
    "Cookie authentication is selected but the Cookie header field is empty, so "
    "this provider is running in anonymous mode. Search and playback still work, "
    "but library sync and recommendations are off. Paste the Cookie header from a "
    "signed-in music.youtube.com tab and save, or set Authentication to "
    "None (anonymous)."
)
AUTH_NOTICE_COOKIE_LAPSED = (
    "YouTube stopped accepting the cookie while this provider was running, so "
    "library sync is failing. Copy a fresh Cookie header from a signed-in "
    "music.youtube.com tab into the Cookie header field of this provider's "
    "settings and save. Error: `{reason}`"
)

# The notice quotes the error so a bug report can be made from a screenshot,
# but some of them (the 401 from Google) run to several sentences.
AUTH_NOTICE_REASON_MAX = 200

# A cookie pair as it appears inside an error message: name= then the value.
_COOKIE_VALUE_RE = re.compile(r"([\w.-]+=)[^;\s'\"]+")

# Music Assistant's core search controller sanitizes the query before handing it
# to a provider, replacing every "/" with a space and stripping "'"
# (controllers/music.py: search_query.replace("/", " ").replace("'", "")). This
# destroys the "://" and path separators of a pasted URL, so urlparse can no
# longer recognize it. These regexes recover the YouTube id from either the
# original URL or that mangled form. A YouTube video id is 11 chars of
# [A-Za-z0-9_-]; playlist ids are longer and use the same alphabet.
_YT_HOST_TOKEN = re.compile(r"(?:^|[^\w.])(?:music\.|m\.|www\.)?youtube\.com(?:[/\s?]|$)", re.I)
_YT_SHORT_TOKEN = re.compile(r"(?:^|[^\w.])youtu\.be[/\s]+([\w-]{11})", re.I)
_YT_VIDEO_ID = re.compile(r"[?&\s]v=([\w-]{11})", re.I)
_YT_LIST_ID = re.compile(r"[?&\s]list=([\w-]{10,})", re.I)

# A thumbnail that is a frame of the video has the video id in its address.
_YT_FRAME_VIDEO_ID = re.compile(r"ytimg\.com/vi(?:_webp)?/([\w-]{11})/")

# "RD" covers two different things, and the difference decides which endpoint
# can answer for an id. Issue #47.
#
# Radio proper: song radio ("RD<videoId>", "RDAMVM<videoId>") and the
# auto-generated personal mixes ("My Supermix" RDTMAK5uy_...). Nothing that
# works for a normal playlist works on song radio: youtube.com/playlist?list=RD
# answers "This playlist type is unviewable", and ytmusicapi's get_playlist
# raises a KeyError parsing the response. Only a watch URL or
# get_watch_playlist will do.
#
# Editorial playlists: "RDCLAK5uy_..." is not radio at all. These are YouTube
# Music's own curated playlists ("'80s Pop", "Happy Pop Hits"), they answer
# get_playlist normally, and they are most of what the home feed hands out. The
# watch endpoint does answer for them, but it stops at a queue's length, so
# sending them there loses tracks: measured live, "'80s Pop" is 200 tracks
# through get_playlist and 101 through the watch endpoint.
_YT_RADIO_PREFIX = "RD"
_YT_EDITORIAL_PREFIX = "RDCLAK5uy_"
# Song radio embeds its seed video id ("RD<videoId>", "RDAMVM<videoId>"); the
# personal mixes do not, so they need a seed supplied from elsewhere. The
# trailing {11} anchor is what tells the two apart: RDTMAK5uy_kset8Dis... is far
# longer than a video id, so it correctly fails to match.
_YT_RADIO_SEED_RE = re.compile(r"^RD(?:AMVM)?([\w-]{11})$")

# Trim spec: an optional "@start-end" suffix a user appends to a pasted link to
# play only part of a video (e.g. to skip an intro or an unrelated end-card).
# Examples: "@15-222", "@0:15-3:42", "@1m30s-", "@-3:42". The "@", ":" and "-"
# characters all survive MA's query sanitization (which only strips "/" and
# "'"), so this works whether typed into the search box or used in a raw URL.
# A YouTube video id is [A-Za-z0-9_-]{11} and never contains "@", so the same
# "VIDEOID@start-end" encoding is reused as the persistent track item_id.
_YT_TRIM_RE = re.compile(r"@\s*([0-9hms:.]*)\s*-\s*([0-9hms:.]*)\s*$", re.I)
# A single timestamp token: bare seconds ("15", "15.5"), clock form ("3:42",
# "1:02:03") or unit form ("1m30s", "2h", "90s").
_TS_CLOCK_RE = re.compile(r"^\d+(?::\d{1,2}){0,2}(?:\.\d+)?$")
_TS_UNIT_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", re.I)


class _LookupFailed(Exception):
    """A lookup without a usable answer. Carries what its caller gets instead."""

    def __init__(self, stand_in: Any) -> None:
        super().__init__("no usable answer from YouTube Music")
        self.stand_in = stand_in


def _cache_answers(expiration: int, **options: Any) -> Callable[[Any], Any]:
    """Apply ``use_cache`` to a lookup, but not to what it falls back to when it fails.

    Music Assistant caches whatever a method returns. One failed request therefore left a
    song named after its video id for 30 days, or an artist page without albums for 7, and
    it replaced the good entry that a background refresh was meant to renew. Nothing is
    cached when the method raises, so a failed lookup raises ``_LookupFailed`` and the
    caller gets its stand-in from here.
    """

    def _decorator(lookup: Any) -> Any:
        cached = use_cache(expiration, **options)(lookup)

        @wraps(cached)
        async def _wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return await cached(self, *args, **kwargs)
            except _LookupFailed as err:
                # Callers that ask at the same time get the same exception, and Music
                # Assistant changes the items it is handed.
                return copy.deepcopy(err.stand_in)

        return _wrapper

    return _decorator


def _parse_timestamp(value: str) -> int | None:
    """Parse a timestamp token into whole seconds, or ``None`` if invalid.

    Accepts bare seconds (``"15"``), clock form (``"3:42"`` / ``"1:02:03"``) and
    unit form (``"1m30s"`` / ``"2h"`` / ``"90s"``). An empty string means
    "unbounded" and returns ``None`` (callers treat that as no bound).
    """
    if not value:
        return None
    token = value.strip().lower()
    if not token:
        return None
    if _TS_CLOCK_RE.match(token):
        parts = token.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        seconds = 0.0
        for num in nums:
            seconds = seconds * 60 + num
        return int(seconds)
    if (match := _TS_UNIT_RE.match(token)) and any(match.groups()):
        hours, minutes, secs = (int(g) if g else 0 for g in match.groups())
        return hours * 3600 + minutes * 60 + secs
    return None


def _split_trim_spec(query: str) -> tuple[str, int | None, int | None]:
    """Strip a trailing ``@start-end`` trim spec off ``query``.

    Returns ``(query_without_spec, start, end)``. ``start``/``end`` are whole
    seconds or ``None`` when unbounded/absent. An unparseable or empty spec is
    left untouched on the returned query so it can't accidentally hide text.
    """
    if not isinstance(query, str) or "@" not in query:
        return query, None, None
    match = _YT_TRIM_RE.search(query)
    if not match:
        return query, None, None
    start = _parse_timestamp(match.group(1))
    end = _parse_timestamp(match.group(2))
    if start is None and end is None:
        # Not a recognizable trim window (e.g. "@-"); leave the suffix on the
        # query so a genuine text search isn't silently altered.
        return query, None, None
    trimmed = query[: match.start()].rstrip()
    if start is not None and end is not None and start >= end:
        # Nonsensical window (start >= end): ignore the bounds, but still strip
        # the recognized "@start-end" suffix so it can't corrupt URL resolution.
        return trimmed, None, None
    return trimmed, start, end


def _encode_track_id(video_id: str, start: int | None, end: int | None) -> str:
    """Encode an optional trim window into a persistent track item_id."""
    if start is None and end is None:
        return video_id
    start_str = str(start) if start is not None else ""
    end_str = str(end) if end is not None else ""
    return f"{video_id}@{start_str}-{end_str}"


def _split_track_id(item_id: str) -> tuple[str, int | None, int | None]:
    """Split an item_id into ``(video_id, start, end)``.

    The inverse of :func:`_encode_track_id`. Ids without an ``@`` suffix (the
    common case for normal search results) pass through unchanged.
    """
    if not isinstance(item_id, str) or "@" not in item_id:
        return item_id, None, None
    video_id, _, spec = item_id.partition("@")
    start_str, _, end_str = spec.partition("-")
    start = int(start_str) if start_str.isdigit() else None
    end = int(end_str) if end_str.isdigit() else None
    return video_id, start, end


def _format_trim_label(start: int | None, end: int | None) -> str:
    """Human-readable label for a trim window, e.g. ``"0:15–3:42"``."""

    def _fmt(secs: int) -> str:
        minutes, sec = divmod(secs, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{sec:02d}"
        return f"{minutes}:{sec:02d}"

    start_str = _fmt(start) if start is not None else ""
    end_str = _fmt(end) if end is not None else ""
    return f"{start_str}\u2013{end_str}"


def _strip_browse_prefix(playlist_id: str) -> str:
    """Drop ytmusicapi's "VL" browse prefix (e.g. "VLPLxxx" -> "PLxxx")."""
    return playlist_id[2:] if playlist_id.startswith("VL") else playlist_id


def _is_private_playlist_id(playlist_id: str) -> bool:
    """Is this a per-account playlist that only an authenticated call can read?

    See ``PRIVATE_PLAYLIST_IDS``. For these the unauthenticated yt-dlp
    fallback is guaranteed to fail, so callers skip it rather than log a
    misleading "playlist does not exist" for a playlist that plainly exists.
    """
    return _strip_browse_prefix(playlist_id) in PRIVATE_PLAYLIST_IDS


def _is_radio_playlist_id(playlist_id: str) -> bool:
    """Does this id carry the "RD" prefix, whatever kind of RD it turns out to be?

    True for song radio, personal mixes and editorial playlists alike. Use
    ``_is_watch_only_playlist_id`` to decide where to fetch tracks from; this
    one answers the narrower question of whether a watch URL is even a
    possibility, which is what seeding one depends on.
    """
    return _strip_browse_prefix(playlist_id).startswith(_YT_RADIO_PREFIX)


def _is_watch_only_playlist_id(playlist_id: str) -> bool:
    """Is the watch endpoint the only one that will hand back this id's tracks?

    Song radio and the personal mixes, yes. Editorial "RDCLAK5uy_..."
    playlists, no: they read normally through ``get_playlist``, and that is the
    route that returns all of their tracks rather than a queue's worth.
    """
    bare_id = _strip_browse_prefix(playlist_id)
    return bare_id.startswith(_YT_RADIO_PREFIX) and not bare_id.startswith(
        _YT_EDITORIAL_PREFIX
    )


def _is_editorial_playlist_id(playlist_id: str) -> bool:
    """Whether this is a YouTube-curated playlist surfaced by the home feed."""
    return _strip_browse_prefix(playlist_id).startswith(_YT_EDITORIAL_PREFIX)


def _radio_seed_video_id(playlist_id: str) -> str | None:
    """Return the video id a song-radio id is built from, when it carries one.

    Personal mixes (``RDTMAK5uy_...``) and editorial playlists
    (``RDCLAK5uy_...``) carry no seed and return None; a caller that needs one
    has to take it from the first track instead.
    """
    match = _YT_RADIO_SEED_RE.match(_strip_browse_prefix(playlist_id))
    return match.group(1) if match else None


def _greyed_out_video_id(entry: dict[str, Any]) -> str | None:
    """Return the video of a playlist entry that YouTube Music greys out.

    YouTube Music names it only in the user's own playlists, but the thumbnail of a
    video is one of its frames. None for running live streams and premieres, which the
    provider cannot play: they are the entries without a duration.
    """
    if entry.get("isAvailable", True) or not entry.get("duration_seconds"):
        return None
    if video_id := entry.get("videoId"):
        return str(video_id)
    for thumbnail in entry.get("thumbnails") or []:
        if match := _YT_FRAME_VIDEO_ID.search(thumbnail.get("url") or ""):
            return match.group(1)
    return None


def _audio_text_key(text: str) -> str:
    """Return a punctuation-, accent- and case-insensitive comparison key."""
    normalized = unicodedata.normalize("NFKD", str(text or "").casefold())
    return "".join(char for char in normalized if char.isalnum())


def _audio_song_title(title: str) -> str:
    """Remove generic upload labels without discarding recording qualifiers.

    ``(Official Music Video)``, ``(Official HD Video)``, ``(Lyric Video)``,
    ``(Official Audio)`` and ``(Visualizer)`` are presentation metadata, while ``(Live)``, ``(Remix)``
    and ``(Acoustic)`` identify a different recording and must stay in the
    title used for matching.
    """
    quality = r"(?:hd|hq|4k)"
    video_label = (
        rf"(?:{quality}\s+)?(?:official\s+)?(?:{quality}\s+)?"
        r"(?:(?:(?:music|lyrics?)\s+)?video|audio|lyrics|visuali[sz]er)"
        rf"(?:\s+{quality})?"
    )
    cleaned = re.sub(
        rf"\(\s*{video_label}\s*\)|\[\s*{video_label}\s*\]",
        "",
        str(title or ""),
        flags=re.IGNORECASE,
    )
    return re.sub(
        rf"\s*[-–—|:]\s*{video_label}\s*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()


_GUEST_CREDIT_RE = re.compile(
    r"\(\s*(?:feat|ft|featuring)\b([^()]*)\)|\[\s*(?:feat|ft|featuring)\b([^\[\]]*)\]",
    re.IGNORECASE,
)
_GUEST_SEPARATOR_RE = re.compile(r"[,;&+/]|\b(?:and|with|x)\b", re.IGNORECASE)


def _audio_title_key(title: str) -> str:
    """Return a title's comparison key.

    A bracketed guest credit is left out, since only some releases spell it out. A
    title of symbols alone ("$$$") has no letters or digits to compare, and an empty
    key would equal every other such title, so it is compared as written.
    """
    bare = _GUEST_CREDIT_RE.sub("", title).strip()
    return _audio_text_key(bare) or bare


def _audio_guest_keys(title: str) -> set[str]:
    """Return the normalized names in a title's bracketed guest credits."""
    return {
        key
        for groups in _GUEST_CREDIT_RE.findall(title)
        for name in _GUEST_SEPARATOR_RE.split(" ".join(groups))
        if (key := _audio_text_key(name))
    }


def _audio_artist_keys(artists: object) -> tuple[set[str], set[str]]:
    """Return stable ids and normalized names from a YTM artist list."""
    ids: set[str] = set()
    names: set[str] = set()
    if not isinstance(artists, list):
        return ids, names
    for artist in artists:
        if not isinstance(artist, dict):
            continue
        for key in ("id", "channelId", "browseId"):
            if value := artist.get(key):
                ids.add(str(value))
        if name := _audio_text_key(artist.get("name") or artist.get("artist") or ""):
            names.add(name)
    return ids, names


def _usable_audio_metadata(track_obj: dict[str, Any]) -> bool:
    """Whether an ATV object carries enough of its own data for parsing."""
    return bool(
        track_obj.get("videoId")
        and track_obj.get("title")
        and isinstance(track_obj.get("artists"), list)
        and track_obj["artists"]
    )


def _apply_watch_hint(
    track_obj: dict[str, Any], hints: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Borrow the counterpart and type from the same-id watch-queue entry.

    Only an entry with exactly the same video id is used, so this never
    attaches another recording's audio. Fields already on the item win.
    """
    hint = hints.get(str(track_obj.get("videoId") or ""))
    if not hint:
        return track_obj
    merged = dict(track_obj)
    counterpart = hint.get("counterpart")
    if not merged.get("counterpart") and isinstance(counterpart, dict):
        merged["counterpart"] = counterpart
    if not merged.get("videoType") and hint.get("videoType"):
        merged["videoType"] = hint["videoType"]
    return merged


def _normalize_watch_track(track_obj: dict[str, Any]) -> dict[str, Any]:
    """Reshape a watch/radio track into the shape ``_parse_track`` expects.

    ``get_watch_playlist`` spells duration as a clock string under ``length``
    and puts artwork under ``thumbnail`` (singular). ``_parse_track`` only
    understands a numeric ``duration``/``duration_seconds`` and a
    ``thumbnails`` list, so without this every mix track renders with no
    duration and no artwork.
    """
    normalized = dict(track_obj)
    if "duration_seconds" not in normalized:
        raw_duration = normalized.get("duration")
        if "duration" not in normalized or raw_duration is None:
            raw_duration = normalized.get("length")
        elif str(raw_duration).isdigit():
            raw_duration = None
        seconds = _parse_timestamp(str(raw_duration or ""))
        if seconds:
            normalized["duration"] = seconds
    if not normalized.get("thumbnails") and (thumb := normalized.get("thumbnail")):
        normalized["thumbnails"] = thumb if isinstance(thumb, list) else [thumb]
    return normalized


def _merge_artist_shelf(
    full: list[dict[str, Any]], preview: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Combine an artist shelf's full release list with its preview.

    ``get_artist_albums`` returns every release but drops the explicit badge
    that the preview entries from ``get_artist`` carry, so the preview's fields
    fill the gaps on the releases both lists share. Preview releases missing
    from the full list are kept at the end: a full list that comes back short
    must not leave the artist page with fewer releases than before (issue #109).
    """
    preview_by_id = {item["browseId"]: item for item in preview if item.get("browseId")}
    merged: list[dict[str, Any]] = []
    for item in full:
        if not isinstance(item, dict):
            continue
        release = dict(item)
        for key, value in preview_by_id.get(release.get("browseId"), {}).items():
            release.setdefault(key, value)
        merged.append(release)
    listed = {release.get("browseId") for release in merged}
    merged.extend(dict(item) for item in preview if item.get("browseId") not in listed)
    return merged


def _rank_audio_format(fmt: dict[str, Any], prefer_quality: bool) -> tuple[float, float]:
    """Sort key for audio-only yt-dlp formats. Higher is better.

    Mirrors the yt-dlp selector used in ``_get_stream_format`` so the manual
    fallback and the selector cannot disagree about what "best" means:

    * quality mode ranks purely on bitrate, matching ``bestaudio``
    * compatibility mode puts AAC ahead of everything else and only then
      ranks on bitrate, matching ``bestaudio[ext=m4a]/bestaudio``

    Bitrate comes from ``abr`` and falls back to ``tbr``; for an audio-only
    format the two are equivalent, and a missing value sorts last rather than
    raising. Anything unparseable is treated as 0 for the same reason.
    """
    raw_bitrate = fmt.get("abr")
    if raw_bitrate is None:
        raw_bitrate = fmt.get("tbr")
    try:
        bitrate = float(raw_bitrate)
    except (TypeError, ValueError):
        bitrate = 0.0

    if prefer_quality:
        return (0.0, bitrate)

    # ``ext`` alone is not enough: a format can be AAC in an mp4 container, so
    # check the codec too. yt-dlp spells AAC as "mp4a.40.x".
    acodec = str(fmt.get("acodec") or "").lower()
    is_aac = fmt.get("ext") == "m4a" or acodec.startswith(("mp4a", "aac"))
    return (1.0 if is_aac else 0.0, bitrate)


def _parse_duration_words(value: Any) -> int | None:
    """Seconds from a spelled-out duration like "3 hr 46 min".

    Returns None when nothing numeric is found, so a caller can leave the
    duration unset rather than claiming a track is zero seconds long.

    Tracks report a clock string ("3:46") that ``_parse_timestamp`` reads;
    podcast episodes report words instead, and the two are not interchangeable:
    "3 hr 46 min" read as a clock is nonsense, and "3:46" read as words finds no
    unit at all. Falls through to ``_parse_timestamp`` so either spelling works
    whichever endpoint it came from.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    match = DURATION_WORDS_RE.match(text)
    if match and any(match.groupdict().values()):
        hours = int(match["hours"] or 0)
        minutes = int(match["minutes"] or 0)
        seconds = int(match["seconds"] or 0)
        total = hours * 3600 + minutes * 60 + seconds
        if total > 0:
            return total

    return _parse_timestamp(text)


def _episode_item_id(podcast_id: str, video_id: str) -> str:
    """Build the composite id an episode is addressed by."""
    return f"{podcast_id}{PODCAST_EPISODE_SPLITTER}{video_id}"


def _split_episode_id(item_id: str) -> tuple[str, str]:
    """Split "<podcastId>|<videoId>" into its parts.

    A bare id with no separator is treated as the video id with no known show,
    because that is what a hand-written or legacy id looks like and refusing it
    outright would be less useful than resolving what we can.
    """
    podcast_id, sep, video_id = str(item_id).partition(PODCAST_EPISODE_SPLITTER)
    if not sep:
        return "", podcast_id
    return podcast_id, video_id


def _strip_podcast_browse_prefix(browse_id: str) -> str:
    """Turn a search result's "MPSP<playlistId>" into the bare playlist id."""
    return str(browse_id or "").removeprefix(PODCAST_BROWSE_PREFIX)


def _description_text(value: Any) -> str | None:
    """Read a description that may arrive as a string or a Description object.

    ``get_podcast`` returns plain strings; ``get_episode`` returns ytmusicapi's
    ``Description``, which stringifies to a repr rather than its text.
    """
    if value is None:
        return None
    text = getattr(value, "text", None)
    if isinstance(text, str):
        return text or None
    if isinstance(value, str):
        return value or None
    return None


def _normalize_artist_name(value: str) -> str:
    """Fold an artist name to a form two spellings of it can both match."""
    return " ".join(str(value).split()).casefold()


def _redact_cookie_values(text: str) -> str:
    """Blank every ``name=value`` pair in an error message.

    requests quotes a whole header value when it rejects one, and the notice is
    stored in plain text and shown to anyone the provider is shared with.
    """
    return _COOKIE_VALUE_RE.sub(r"\1<redacted>", text)


class _CookieRejected(RuntimeError):
    """The cookie itself is unusable: malformed, or signed out."""


@dataclass
class _HistoryPlayback:
    """A playback announced to YouTube that has not ended yet, see on_played."""

    cpn: str
    watchtime_url: str | None
    # Media time in seconds up to which the listening has been reported.
    position: int
    reported_at: float


def _auth_notice_reason(err: Exception) -> str:
    """Condense an auth error into one line that is safe inside a code span.

    The notice is rendered as Markdown, and a raw cookie error such as "Cookie
    must contain __Secure-3PAPISID" would lose its underscores to emphasis. The
    caller wraps this in backticks, so backticks inside it are swapped out.
    """
    text = " ".join(str(err).split()) or type(err).__name__
    text = _redact_cookie_values(text).replace("`", "'")
    if len(text) > AUTH_NOTICE_REASON_MAX:
        text = text[: AUTH_NOTICE_REASON_MAX - 3].rstrip() + "..."
    return text


def _search_tokens(value: str) -> set[str]:
    """Split text into comparable tokens for query matching.

    Punctuation is a separator rather than part of a token, so the dashes and
    dots a YouTube upload title is full of ("7 SECONDS. Live in Madrid
    (19-3-25)") do not stop its words from matching a plain typed query.
    """
    return {token for token in re.split(r"\W+", value.casefold()) if token}


def _query_match_score(query_tokens: set[str], track: Track) -> float:
    """How much of the query a track's title, version and artists cover, 0..1.

    Deliberately crude: it only measures how many of the words the user typed
    appear somewhere in the track, which is enough to tell a recording the
    query names outright from a fuzzy catalog match on one or two of its words.
    It is never used to rank results that YouTube Music already ordered against
    each other, only to decide whether a video beats the songs (issue #77).
    """
    if not query_tokens:
        return 0.0
    parts = [track.name, track.version, *(artist.name for artist in track.artists)]
    track_tokens = _search_tokens(" ".join(part for part in parts if part))
    return len(query_tokens & track_tokens) / len(query_tokens)


def _parse_blocklist(raw: str) -> tuple[frozenset[str], frozenset[str]]:
    """Parse a blocklist document into (channel ids, normalized names).

    Deliberately lenient about the format, because the whole point of the URL
    field is to point at a list somebody else maintains, and we do not get to
    dictate what they serve. Three shapes are understood:

    * a JSON array of strings
    * a JSON object with an ``artists``, ``channels`` or ``items`` array
    * plain text, one entry per line, ``#`` starting a comment

    Anything that parses as neither yields an empty pair rather than raising,
    so a list that changes shape under us degrades to "filter nothing" instead
    of breaking playback. Entries are classified by ``CHANNEL_ID_RE``: channel
    ids match exactly, everything else matches on a folded name.
    """
    entries: list[str] = []
    text = (raw or "").strip()
    if not text:
        return frozenset(), frozenset()

    # Tracked separately from `entries`: valid JSON in a shape we do not
    # recognise must yield nothing, not fall through to the line parser, which
    # would otherwise turn every line of the document into an "artist name".
    parsed_as_json = False
    if text[0] in "[{":
        with suppress(ValueError, TypeError, AttributeError):
            loaded = json.loads(text)
            parsed_as_json = True
            if isinstance(loaded, dict):
                for key in ("artists", "channels", "items"):
                    if isinstance(loaded.get(key), list):
                        loaded = loaded[key]
                        break
                else:
                    loaded = []
            if isinstance(loaded, list):
                for item in loaded:
                    if isinstance(item, str):
                        entries.append(item)
                    elif isinstance(item, dict):
                        # Objects are common in community lists; take whichever
                        # identifying field is present.
                        for key in ("channel_id", "channelId", "id", "name", "artist"):
                            if isinstance(item.get(key), str):
                                entries.append(item[key])
                                break

    if not parsed_as_json:
        if text.lstrip().startswith("<"):
            # An HTML error page served with a 200, which some hosts do instead
            # of a 404. Without this every line of it becomes a blocked artist.
            return frozenset(), frozenset()
        for line in text.splitlines():
            # Only a leading "#" is a comment, matching what the config field
            # and the README promise. Splitting on any "#" would truncate a
            # name that legitimately contains one.
            entry = line.strip()
            if entry and not entry.startswith("#"):
                entries.append(entry)

    channel_ids = {e.strip() for e in entries if CHANNEL_ID_RE.match(e.strip())}
    names = {
        _normalize_artist_name(e)
        for e in entries
        if e.strip() and not CHANNEL_ID_RE.match(e.strip())
    }
    return frozenset(channel_ids), frozenset(names - {""})


def _ytdlp_honours_preroll(version: str | None) -> bool:
    """Whether this yt-dlp's ``available_at`` actually tracks pre-roll ads.

    See ``MIN_YTDLP_VERSION_FOR_PREROLL``. An unreadable or unexpected version
    string returns True, because the field is only acted on when it is present
    *and* in the future: guessing "honour" costs a wait that a modern yt-dlp
    only asks for when there really is an ad, while guessing "ignore" would
    silently reinstate issue #51 for anyone whose version we failed to parse.
    """
    if not version:
        return True
    parts = version.split(".")[:3]
    try:
        parsed = tuple(int(part) for part in parts)
    except (TypeError, ValueError):
        return True
    if len(parsed) < 3:
        return True
    return parsed >= MIN_YTDLP_VERSION_FOR_PREROLL


def _is_private_video_error(err: Exception) -> bool:
    """Whether yt-dlp refused a video because it is private (as an upload is).

    Only "Private video" counts. Other sign-in prompts are not about privacy:
    "Sign in to confirm you're not a bot" is rate limiting, and "Sign in to
    confirm your age" is the age gate on a catalog track, which must stay
    anonymous like all catalog playback.
    """
    return "private video" in str(err).lower()


def _accept_language(language: str) -> str:
    """The Accept-Language header for a ytmusicapi language code (zh_CN as zh-CN).

    English keeps the exact header the cookie path always sent.
    """
    if language == DEFAULT_LANGUAGE:
        return "en-US,en;q=0.5"
    return f"{language.replace('_', '-')},en;q=0.5"


def _is_bot_check_error(err: Exception) -> bool:
    """Whether YouTube refused yt-dlp with "Sign in to confirm you're not a bot".

    The apostrophe varies (straight or curly), so the two halves are matched.
    """
    message = str(err).lower()
    return "sign in to confirm" in message and "not a bot" in message


def _ytdlp_can_stream(version: str | None) -> bool:
    """Whether this yt-dlp's default clients survive the android_vr shutdown.

    See ``MIN_YTDLP_VERSION_FOR_PLAYBACK``. Below the floor the defaults still
    include android_vr, whose URLs stop serving after ~1 MiB, so every track
    longer than a jingle dies mid-first-chunk. Only used to *warn*, never to
    refuse: an unreadable version returns True because a wrong warning every
    track is worse than a missing one, and the 403 itself still surfaces.
    """
    if not version:
        return True
    parts = version.split(".")[:3]
    try:
        parsed = tuple(int(part) for part in parts)
    except (TypeError, ValueError):
        return True
    if len(parsed) < 3:
        return True
    return parsed >= MIN_YTDLP_VERSION_FOR_PLAYBACK


def _preroll_wait_seconds(fmt: dict[str, Any], now: float | None = None) -> float:
    """Seconds to wait before ``fmt``'s URL can actually be fetched.

    When YouTube puts a pre-roll ad in front of a track it serves a media URL
    that is not valid yet, and answers a fetch before the ad window with a 403.
    yt-dlp models this as ``available_at``, a unix timestamp, and its own
    downloader blocks on it ("Sleeping N seconds as required by the site")
    before touching the URL.

    We do not download; we hand the URL to Music Assistant, which fetches it at
    once. So the wait has to happen here or the fetch 403s and the track is
    skipped as unplayable. That was issue #51: extraction reported success,
    playback failed, and nothing in between logged a reason.

    Mirrors yt-dlp's own ``max(f.get('available_at') or 0 for f in
    requested_formats)``: a merged format drops the field from the top level and
    keeps it only on its parts, so taking the max means the wait covers whichever
    part is gated latest. Absent, zero and unparseable all mean "no wait", so an
    older yt-dlp that predates the field degrades to today's behaviour rather
    than raising.

    Returned uncapped. Whether a given wait is worth serving belongs to the
    caller, which can tell "wait it out" apart from "too long to be real, fail
    now" and act differently; clamping here would collapse the two.

    yt-dlp also offers ``use_ad_playback_context``, which suppresses the wait at
    the source. It is not usable here: it only takes effect on the ``mweb`` and
    ``web_music`` player clients, and pinning a client is exactly what PR #44
    removed, for reasons that still hold.
    """
    now = time.time() if now is None else now
    parts = fmt.get("requested_formats") or [fmt]
    available_at = 0.0
    for part in parts:
        if not isinstance(part, dict):
            continue
        # OverflowError too: it is an ArithmeticError, not a ValueError, so an
        # oversized int would otherwise escape and break the never-raise
        # contract this docstring promises.
        with suppress(TypeError, ValueError, OverflowError):
            available_at = max(available_at, float(part.get("available_at") or 0))

    wait = available_at - now
    return wait if wait > 0 else 0.0


def _content_range_total(value: str | None) -> int | None:
    """Total byte size out of a ``Content-Range: bytes 0-1023/16492447`` header.

    None for an absent, malformed or ``*``-sized header, so the caller falls
    back to reading until a chunk comes back short instead of trusting a
    number that was never there.
    """
    if not value or "/" not in value:
        return None
    total = value.rsplit("/", 1)[1].strip()
    return int(total) if total.isdigit() else None


def _stream_encode(url: str | None) -> tuple[str, str, str] | None:
    """Identify the file behind a googlevideo URL as ``(itag, clen, lmt)``.

    Format, byte length and the encode's modification stamp. Two URLs that
    agree on all three serve byte-identical files, which is what lets a stream
    move from one URL to the other in the middle of the file. None when any of
    the three is missing, so a URL that cannot be identified is never spliced.
    """
    query = parse_qs(urlparse(url or "").query)
    encode = tuple(query.get(key, [""])[0] for key in ("itag", "clen", "lmt"))
    return encode if all(encode) else None


def _home_row_ids(titles: list[str]) -> list[str]:
    """Stable, unique recommendation row ids for the home feed titles, in order.

    Music Assistant 2.10 lists the rows and fetches each row's items in a
    separate call, so the id is the only thing tying the two together. The
    frontend also keys a row's state and the user's saved row order on it.

    No "/" ever appears in an id: 2.10's base browse keeps only the second path
    segment of a recommendations path, so a slash would cut the id short. A
    repeated title gets ``_2``, ``_3`` and so on. Ids are assigned over every
    row in payload order before anything is filtered, so a row the AI filter
    empties never renumbers the rows after it. Simple titles keep the id they
    had in 1.2.1 ("Quick picks" is still ``ytm_rec_quick_picks``). Issue #96.
    """
    used: set[str] = set()
    ids: list[str] = []
    for title in titles:
        slug = re.sub(r"\W+", "_", title.lower()).strip("_") or "row"
        row_id = f"{HOME_ROW_ID_PREFIX}{slug}"
        suffix = 1
        # A loop rather than a per-slug counter, so "Mix", "Mix" and "Mix 2"
        # cannot both end up as ytm_rec_mix_2.
        while row_id in used:
            suffix += 1
            row_id = f"{HOME_ROW_ID_PREFIX}{slug}_{suffix}"
        used.add(row_id)
        ids.append(row_id)
    return ids


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    # Declare all features upfront — library methods return empty when not authenticated
    return YoutubeMusicFreeProvider(mass, manifest, config, BASE_FEATURES | AUTHENTICATED_FEATURES)


async def get_config_entries(
    mass: MusicAssistant,  # noqa: ARG001
    instance_id: str | None = None,  # noqa: ARG001
    action: str | None = None,
    values: dict[str, ConfigValueType] | None = None,
) -> tuple[ConfigEntry, ...]:
    """Return Config entries to setup this provider.

    Only Music Assistant 2.9.x calls this module-level hook. 2.10 resolves
    config entries through the ``get_config_entries`` instance method on the
    provider class instead, with no fallback to this function (issue #78).
    Both delegate to :func:`_build_config_entries` so the two servers see the
    same entries.
    """
    return _build_config_entries()


def _build_config_entries() -> tuple[ConfigEntry, ...]:
    """The provider's config entries, shared by the 2.9 and 2.10 hooks.

    Every entry is optional with a usable default, deliberately: that is what
    lets Music Assistant 2.10 create an instance without a ``setup_flow``
    module, applying defaults and letting the cookie be added later from the
    options page, same as on 2.9.
    """
    return (
        ConfigEntry(
            key=CONF_AUTH_TYPE,
            type=ConfigEntryType.STRING,
            label="Authentication",
            default_value=AUTH_TYPE_NONE,
            required=False,
            options=(
                ConfigValueOption(title="None (anonymous)", value=AUTH_TYPE_NONE),
                ConfigValueOption(title="Browser cookie", value=AUTH_TYPE_COOKIE),
            ),
            description="Optional: authenticate with a browser cookie to unlock "
            "library sync and recommendations. Leave as 'None' for anonymous access.",
        ),
        ConfigEntry(
            key=CONF_COOKIE,
            type=ConfigEntryType.SECURE_STRING,
            label="Cookie header",
            default_value="",
            required=False,
            depends_on=CONF_AUTH_TYPE,
            # A scalar, not a list: both the 2.9 frontend and the 2.10 server
            # compare depends_on_value with plain equality, so a list never
            # matches anything and the gate silently stays open (or, on 2.10,
            # shut). Exact-match single value is the documented contract.
            depends_on_value=AUTH_TYPE_COOKIE,
            description="Paste your YouTube Music cookie from browser DevTools. "
            "Open music.youtube.com → DevTools → Network → copy the 'Cookie' header "
            "from any request. Must contain __Secure-3PAPISID.",
        ),
        ConfigEntry(
            key=CONF_COOKIE_PLAYBACK_FALLBACK,
            type=ConfigEntryType.BOOLEAN,
            label="Use browser cookie when anonymous playback is blocked",
            default_value=False,
            required=False,
            depends_on=CONF_AUTH_TYPE,
            depends_on_value=AUTH_TYPE_COOKIE,
            description="Retry with your verified cookie only when YouTube asks to confirm "
            "you are not a bot, then use it for one hour. Personal account index 0 only. "
            "Using your account for playback can expose it to YouTube restrictions.",
        ),
        ConfigEntry(
            key=CONF_BRAND_ACCOUNT,
            type=ConfigEntryType.STRING,
            label="Brand account ID (optional)",
            default_value="",
            required=False,
            depends_on=CONF_AUTH_TYPE,
            depends_on_value=AUTH_TYPE_COOKIE,
            description="Leave empty for personal account. For brand accounts, "
            "find your ID at myaccount.google.com/brandaccounts or check the "
            "X-Goog-PageId header in browser DevTools on music.youtube.com.",
        ),
        ConfigEntry(
            key=CONF_AUTH_USER,
            type=ConfigEntryType.INTEGER,
            label="Account index (advanced)",
            default_value=0,
            required=False,
            depends_on=CONF_AUTH_TYPE,
            depends_on_value=AUTH_TYPE_COOKIE,
            description="Which signed-in Google account the cookie should resolve to, "
            "taken from the X-Goog-AuthUser request header on music.youtube.com. "
            "Leave at 0 unless you captured the cookie from a browser with several "
            "Google accounts signed in: those accounts all share one cookie, and this "
            "index is the only thing that tells them apart.",
        ),
        ConfigEntry(
            key=CONF_SYNC_UPLOADS,
            type=ConfigEntryType.BOOLEAN,
            label="Include my uploaded songs",
            default_value=False,
            required=False,
            depends_on=CONF_AUTH_TYPE,
            depends_on_value=AUTH_TYPE_COOKIE,
            description="Sync the songs you uploaded to YouTube Music (Library → Uploads), "
            "list them in an \"Uploaded Songs\" playlist, and play them. Uploads are "
            "private, so playing one hands your cookie to yt-dlp for that request; it "
            "stays in memory and is never written to disk. Works only for a personal "
            "account at account index 0: yt-dlp cannot select a brand account or "
            "another signed-in account, so with either of those set, uploads are not "
            "listed. Off by default: catalog playback uses the cookie only with "
            "\"Use browser cookie when anonymous playback is blocked\" on.",
        ),
        ConfigEntry(
            key=CONF_REPORT_HISTORY,
            type=ConfigEntryType.BOOLEAN,
            label="Add played tracks to my YouTube Music history",
            default_value=False,
            required=False,
            depends_on=CONF_AUTH_TYPE,
            depends_on_value=AUTH_TYPE_COOKIE,
            description="Report every track played for at least 30 seconds to your YouTube "
            "Music account, with the same playback reports its web player sends. The tracks "
            "then show up in your history, which YouTube Music draws on for the home feed "
            "this provider shows as recommendations. Counts everything played from this "
            "provider, whoever plays it. Needs YouTube history to be on for the Google "
            "account, and works only for a personal account, not a brand account. Off by "
            "default.",
        ),
        ConfigEntry(
            key=CONF_PREFER_AUDIO_QUALITY,
            type=ConfigEntryType.BOOLEAN,
            label="Prefer highest audio quality",
            default_value=True,
            required=False,
            description="When enabled, selects the highest-bitrate audio stream available, "
            "which is usually Opus at roughly 130 to 160 kbps. Disable only if a player in "
            "your setup cannot handle Opus: that restricts playback to AAC, normally around "
            "128 kbps, though some accounts and regions are offered nothing better than a "
            "48 kbps AAC stream. Leave enabled unless you have a specific reason not to.",
        ),
        ConfigEntry(
            key=CONF_FAST_SONG_START,
            type=ConfigEntryType.BOOLEAN,
            label="Start songs faster",
            default_value=False,
            required=False,
            description="Start most songs in one to two seconds instead of about seven, by "
            "using a stream without YouTube's pre-roll ad window. It is AAC at about 130 kbps, "
            "even with the highest audio quality preferred; the usual stream is mostly Opus "
            "at about 130 to 160 kbps. If it is not available, the song plays the usual way. "
            "Off by default.",
        ),
        ConfigEntry(
            key=CONF_PREFER_OFFICIAL_AUDIO,
            type=ConfigEntryType.BOOLEAN,
            label="Prefer official audio over music videos",
            default_value=False,
            required=False,
            description="In mixes, song radio and YouTube Music's editorial playlists, play "
            "the album recording of a song instead of its music video or a user upload. "
            "Tracks with no confident match, such as many live recordings, stay as they are. "
            "Search results, your library and other playlists are never changed. "
            "Costs extra YouTube requests per track, so these lists load more slowly the "
            "first time. Changing it clears this provider's cached lookups. Off by default.",
        ),
        ConfigEntry(
            key=CONF_LANGUAGE,
            type=ConfigEntryType.STRING,
            label="Metadata language",
            default_value=DEFAULT_LANGUAGE,
            required=False,
            options=tuple(
                ConfigValueOption(title=title, value=code)
                for code, title in METADATA_LANGUAGES.items()
            ),
            description="The language YouTube Music answers in: track, album and artist "
            "names where YouTube has them in that language, shelf titles and the "
            "recommendation rows. On the ytmusicapi that Music Assistant currently ships, "
            "search results stay in English for most languages (see the README). "
            "Changing it clears this provider's cached lookups, so the new language "
            "shows up right away.",
        ),
        ConfigEntry(
            key=CONF_LOCATION,
            type=ConfigEntryType.STRING,
            label="Location",
            default_value="",
            required=False,
            description="Two-letter country code, for example JP or US, that YouTube "
            "Music tailors charts, recommendations and search to. Leave empty to let "
            "YouTube decide from the server's IP address.",
        ),
        ConfigEntry(
            key=CONF_FILTER_AI_MUSIC,
            type=ConfigEntryType.BOOLEAN,
            label="Filter AI-generated music",
            default_value=False,
            required=False,
            description="When enabled, tracks by artists on your blocklist are removed "
            "from radio, mixes, similar tracks and recommendations before they reach the "
            "queue. In recommendations the blocked artists' albums, their own artist "
            "cards and playlists they made are removed too. Search results, your library "
            "and playlists you chose yourself are never filtered, so looking something up "
            "still finds it. Off by default, and it does nothing until you give it a list "
            "below.",
        ),
        ConfigEntry(
            key=CONF_AI_BLOCKLIST,
            type=ConfigEntryType.STRING,
            label="Blocked artists",
            default_value="",
            required=False,
            depends_on=CONF_FILTER_AI_MUSIC,
            description="One entry per line, or separated by semicolons. An entry is "
            "either an artist name or a YouTube channel id (UC...). Semicolons rather "
            "than commas, because commas appear inside real names and splitting on them "
            "would turn 'Earth, Wind & Fire' into a rule blocking everyone called Earth. "
            "Names match loosely, ignoring case and extra spaces; channel ids match "
            "exactly and are the reliable choice when two artists share a name. Lines "
            "starting with # are ignored.",
        ),
        ConfigEntry(
            key=CONF_AI_BLOCKLIST_URL,
            type=ConfigEntryType.STRING,
            label="Blocklist URL (optional)",
            default_value="",
            required=False,
            depends_on=CONF_FILTER_AI_MUSIC,
            description="Optional: a URL serving a community-maintained list, merged with "
            "your own entries above. Accepts a JSON array of names or channel ids, a JSON "
            "object with an 'artists' key, or plain text one per line. Refreshed in the "
            "background about twice a day; if the URL is unreachable the last good list "
            "keeps working and nothing is filtered that was not already.",
        ),
    )


class YoutubeMusicFreeProvider(MusicProvider):
    """Provider for YouTube Music without premium subscription."""

    _ytmusic = None
    _yt_dlp_module = None
    _prefer_quality: bool = True
    # The metadata language and location (issue #111), set in handle_async_init
    # once checked against the installed ytmusicapi.
    _language: str = DEFAULT_LANGUAGE
    _location: str = ""
    # Anonymous English client for the filtered searches a localized client
    # cannot answer, see _text_search. Created on first use.
    _ytmusic_english = None
    # Anonymous client in the configured locale for the official-audio lookups
    # of a signed-in instance, see _catalog_client. Created on first use.
    _ytmusic_catalog = None
    # Set from the installed yt-dlp version the first time a stream is
    # resolved. Defaults to True so the pre-roll wait is on unless a version we
    # know to be wrong about it is detected: the guard exists to suppress one
    # bad release range, not to opt in to the fix. See issue #51.
    _preroll_supported: bool = True
    # Once-per-load latch for the stale-yt-dlp warning: the condition holds
    # for every single track until Music Assistant restarts, and one loud
    # warning reads better than one per queue item.
    _warned_stale_ytdlp: bool = False
    # AI-music filter (issue #53). Two sets rather than one, because channel
    # ids must match exactly while names have to survive spelling drift.
    _ai_filter_enabled: bool = False
    _ai_blocklist_url: str = ""
    _ai_blocked_channel_ids: frozenset[str] = frozenset()
    _ai_blocked_names: frozenset[str] = frozenset()
    # Entries typed into the config, kept apart from the fetched ones so a
    # refresh can replace the remote half without discarding the user's own.
    _ai_local_channel_ids: frozenset[str] = frozenset()
    _ai_local_names: frozenset[str] = frozenset()
    _ai_blocklist_fetched_at: float = 0.0
    # Last attempt, successful or not, so a dead URL backs off instead of
    # re-firing on every filtered call.
    _ai_blocklist_attempted_at: float = 0.0
    _ai_blocklist_refreshing: bool = False
    # Holds a reference to the in-flight background refresh so the event loop
    # does not garbage collect it mid-request.
    _ai_blocklist_task: object = None
    _authenticated: bool = False
    _cookie_playback_until: float = 0.0
    # Cache key for the home feed: "<brand account>:<account index>", set once
    # cookie auth succeeds. Music Assistant keys cache entries per instance on
    # the method's arguments, so without it switching the brand account or the
    # index would keep serving the previous account's feed for up to an hour.
    # Issue #96.
    _home_feed_account: str = ""
    _auth_lapse_warned: bool = False
    # The auth notice this instance wants shown in the Music Assistant UI, and
    # the one it last wrote there. None means no notice. See _sync_auth_notice.
    _auth_notice: str | None = None
    _auth_notice_shown: str | None = None
    # Error code the notice is written with. None means LoginFailed, shown as
    # "Authentication required"; a startup failure that does not point at the
    # cookie uses SetupFailedError, which gets Music Assistant's Reload button.
    _auth_notice_code: int | None = None
    # Waits for Music Assistant to finish loading the instance before the first
    # write; held so it is not garbage collected and so unload can cancel it.
    _auth_notice_task: object = None
    # Per-category flag: True once we've seen a non-empty sync. Used to tell a
    # genuinely empty library apart from a partial-auth HTTP 200 response that
    # ytmusicapi unwraps to []. See issue #10.
    # Annotation only, deliberately. Giving this a `= {}` default here would
    # make one dict shared by every instance, so a populated account would make
    # a second, genuinely empty account raise a false partial-auth error.
    _library_seen_nonempty: dict[str, bool]
    # The validated Cookie header, kept in memory only. Private uploads are the
    # one thing yt-dlp cannot stream anonymously, so _get_stream_format hands it
    # to yt-dlp for them (see load_playback_cookies), and for the opt-in
    # bot-check fallback. Empty when not authenticated, or when both options are
    # off or unplayable for this account.
    _cookie: str = ""
    # The "Include my uploaded songs" option. Opt-in: off, the provider neither
    # lists uploads nor ever hands the cookie to yt-dlp.
    _sync_uploads: bool = False
    # The "Use browser cookie when anonymous playback is blocked" option, on only
    # for a working cookie of a personal account at index 0 (see _get_stream_format).
    _cookie_playback_fallback: bool = False
    # Upload payloads by videoId, refreshed whenever the uploads are listed. Lets
    # get_track and _get_stream_format recognise an upload without a request.
    # The class default is an immutable empty mapping, so it cannot be shared
    # mutable state; _fetch_uploads always assigns a fresh dict per instance.
    _uploads_by_video: Mapping[str, dict[str, Any]] = MappingProxyType({})
    # The "Add played tracks to my YouTube Music history" option; on only once cookie auth works.
    _report_history: bool = False
    _history_warned: bool = False
    # Annotations only: handle_async_init assigns fresh ones per instance.
    _history_playbacks: dict[str, _HistoryPlayback]
    # When this provider last streamed (or reported) each video, see on_played.
    _history_streamed: dict[str, float]
    _history_lock: asyncio.Lock
    # The "Prefer official audio over music videos" option (issue #124). Opt-in:
    # off, no list is touched and not one extra request is made.
    _prefer_official_audio: bool = False
    # The "Start songs faster" option. Opt-in: off, every track takes the usual
    # path. Failures and the pause after them are per instance, like the cookie
    # window above, so one instance's broken client cannot slow another's.
    _fast_song_start: bool = False
    _fast_stream_failures: int = 0
    _fast_stream_paused_until: float = 0.0
    # These are likewise instance-only. In particular, a class-level cache
    # would leak one account's resolutions into another provider instance.
    _audio_replacement_cache: OrderedDict[
        str, tuple[float, dict[str, Any] | None]
    ]
    _audio_replacement_inflight: dict[
        tuple[str, bool], asyncio.Task[tuple[dict[str, Any] | None, bool]]
    ]
    _audio_replacement_semaphore: asyncio.Semaphore
    _audio_replacement_loop: asyncio.AbstractEventLoop

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the config entries for this provider instance.

        Music Assistant 2.10 resolves the options page through this instance
        method; the module-level hook above exists for 2.9.x, which never
        calls this one (issue #78). 2.10 also calls it on every load, before
        ``handle_async_init``, so it must not depend on state assigned there —
        the entries are static, so that holds trivially.
        """
        return _build_config_entries()

    async def handle_async_init(self) -> None:
        """Set up the YTMusicFree provider."""
        # First line out of the provider on every start, and deliberately before
        # anything that can fail. Bug reports arrive as log excerpts, and until
        # this existed the only answer to "which build are you running?" was
        # "whatever main was on the day I installed". Logged rather than read
        # from the manifest because Music Assistant drops the key. Issue #68.
        self.logger.info("YouTube Music (Free) provider version %s", __version__)
        self._cookie_playback_until = 0.0
        logging.getLogger("yt_dlp").setLevel(logging.WARNING)
        await self._install_packages()
        await self._purge_legacy_auth_file()
        self._library_seen_nonempty = {}
        self._uploads_by_video = {}
        self._cookie = ""
        self._cookie_playback_fallback = False
        self._report_history = False
        self._history_warned = False
        self._history_playbacks = {}
        self._history_streamed = {}
        self._history_lock = asyncio.Lock()
        # Explicit None check: a plain `or True` would swallow a configured
        # False and pin every instance to the high-quality selector.
        prefer_quality = self.config.get_value(CONF_PREFER_AUDIO_QUALITY)
        self._prefer_quality = True if prefer_quality is None else bool(prefer_quality)
        self._sync_uploads = bool(self.config.get_value(CONF_SYNC_UPLOADS))
        self._prefer_official_audio = bool(self.config.get_value(CONF_PREFER_OFFICIAL_AUDIO))
        self._fast_song_start = bool(self.config.get_value(CONF_FAST_SONG_START))
        self._fast_stream_failures = 0
        self._fast_stream_paused_until = 0.0
        # Before any client is built: _create_ytmusic_client and
        # _build_auth_headers both read the locale.
        self._language, self._location = await asyncio.to_thread(self._configured_locale)
        self._ytmusic_english = None
        self._ytmusic_catalog = None
        await self._apply_metadata_locale()

        self._load_ai_filter_config()
        if self._ai_filter_enabled and self._ai_blocklist_url:
            # Non-fatal on purpose: an unreachable list must not stop the
            # provider loading. The local entries are already in effect.
            await self._refresh_remote_blocklist()

        auth_type = self.config.get_value(CONF_AUTH_TYPE) or AUTH_TYPE_NONE
        if auth_type == AUTH_TYPE_COOKIE:
            # Stripped: a leading space left over from deleting a copied
            # "Cookie:" prefix makes requests reject the header outright.
            cookie = (self.config.get_value(CONF_COOKIE) or "").strip()
            if cookie:
                try:
                    brand_account = self.config.get_value(CONF_BRAND_ACCOUNT) or None
                    try:
                        auth_headers = self._build_auth_headers(
                            cookie, self._configured_auth_user()
                        )
                    except ValueError as err:
                        raise _CookieRejected(str(err)) from err
                    self._ytmusic = await asyncio.to_thread(
                        self._create_ytmusic_client, auth=auth_headers, user=brand_account
                    )
                    # Validate auth by making a lightweight library call.
                    #
                    # "Did it raise" is not enough on its own. A lapsed YouTube
                    # session does not answer 401: it answers HTTP 200 with a
                    # logged-out payload, which ytmusicapi unwraps to []. So the
                    # call below succeeds, and before this check the provider
                    # logged "library sync enabled" over a cookie that was
                    # already dead. That reassuring line was the reporter's
                    # first clue in issue #55 that something was wrong with the
                    # logging rather than with their troubleshooting.
                    songs = await asyncio.to_thread(
                        self._ytmusic.get_library_songs, limit=1
                    )
                    if not songs and await asyncio.to_thread(
                        self._probe_session_alive
                    ) is False:
                        raise _CookieRejected(
                            "the cookie was accepted but the account is not "
                            "signed in (YouTube answers a lapsed session with "
                            "an empty library rather than an auth error)"
                        )
                    self._authenticated = True
                    # Kept only when uploads or the bot-check fallback are enabled:
                    # it is needed solely for those, so with both off it is not held.
                    self._cookie = cookie if self._sync_uploads else ""
                    if self._cookie and not self._uploads_playable_account(brand_account):
                        # yt-dlp takes the identity from the watch page, so neither
                        # a brand account nor a non-zero account index reaches it:
                        # those uploads would list and then fail as private.
                        self._cookie = ""
                        self._sync_uploads = False
                        self.logger.warning(
                            "Include my uploaded songs is on, but uploads play only "
                            "for a personal account at account index 0; a brand "
                            "account or another index is set, so uploads are off"
                        )
                    if self.config.get_value(CONF_COOKIE_PLAYBACK_FALLBACK):
                        # The fallback plays as the same identity, with the same limits.
                        if self._uploads_playable_account(brand_account):
                            self._cookie_playback_fallback = True
                            self._cookie = cookie
                        else:
                            self.logger.warning(
                                "Use browser cookie when anonymous playback is blocked "
                                "is on, but it works only for a personal account at "
                                "account index 0; a brand account or another index is "
                                "set, so it is off"
                            )
                    self._report_history = bool(self.config.get_value(CONF_REPORT_HISTORY))
                    if self._report_history and brand_account:
                        # The stats pings send no X-Goog-PageId, so they cannot name one.
                        self._report_history = False
                        self.logger.warning(
                            "Add played tracks to my YouTube Music history is on, but it "
                            "works only for a personal account and a brand account is "
                            "set, so it is off"
                        )
                    self._home_feed_account = (
                        f"{brand_account or ''}:{self._configured_auth_user()}"
                    )
                    self._auth_lapse_warned = False
                    self.logger.info(
                        "YouTube Music (Free) initialized with cookie authentication — "
                        "library sync enabled"
                    )
                except Exception as err:
                    self._authenticated = False
                    # The notice is shown once Music Assistant has finished
                    # loading us: it clears the error field after a successful
                    # load, so a write from here would be wiped. See
                    # loaded_in_mass.
                    reason = _auth_notice_reason(err)
                    if self._blames_cookie(err):
                        self.logger.warning(
                            "Cookie authentication failed (%s), falling back to "
                            "anonymous mode. You may need to refresh your cookie.",
                            _redact_cookie_values(str(err)),
                        )
                        self._auth_notice = AUTH_NOTICE_COOKIE_FAILED.format(reason=reason)
                    else:
                        # A network error, a timeout, a 5xx or a response
                        # ytmusicapi could not parse. Telling the user to
                        # replace a cookie that may be fine sends them the
                        # wrong way, so this gets its own text, coded as a
                        # setup failure: Music Assistant then offers Reload.
                        self.logger.warning(
                            "Could not verify the cookie (%s), falling back to "
                            "anonymous mode. Reload the provider once YouTube "
                            "Music is reachable.",
                            _redact_cookie_values(str(err)),
                        )
                        self._auth_notice = AUTH_NOTICE_COOKIE_UNVERIFIED.format(
                            reason=reason
                        )
                        self._auth_notice_code = SetupFailedError.error_code
                    self._ytmusic = await asyncio.to_thread(self._create_ytmusic_client)
            else:
                # Cookie auth chosen and the field left empty. Every library
                # sync fails over it (_require_library_auth), so this used to
                # be the quietest way to end up without a library.
                self.logger.warning(
                    "Cookie authentication is selected but no cookie is set, "
                    "running in anonymous mode."
                )
                self._auth_notice = AUTH_NOTICE_COOKIE_MISSING
                self._ytmusic = await asyncio.to_thread(self._create_ytmusic_client)
        else:
            self._ytmusic = await asyncio.to_thread(self._create_ytmusic_client)

        if not self._authenticated:
            self.logger.info("YouTube Music (Free) initialized — anonymous mode")

    async def loaded_in_mass(self) -> None:
        """Arrange for the auth notice to be shown once loading has finished.

        Music Assistant clears the provider's error field after every successful
        load, so the notice cannot be written from ``handle_async_init``. On
        2.10.5 that clear also runs after this method returns, so it cannot be
        written from here either.

        The write runs in a task of its own that waits for ``initialized``.
        What keeps it after the clear is that the task only ever runs through
        the event loop: 2.11 clears before starting the post-load step, and
        2.10.5 clears synchronously right after starting it, before the loop
        gets a turn. The event alone does not order the two, because 2.10.5
        starts the post-load step eagerly and sets it before the clear. Waiting
        inline would deadlock: the event is only set once this method returns.
        test_notice_survives_the_servers_clear pins both orderings.
        """
        await super().loaded_in_mass()
        self._auth_notice_task = asyncio.get_running_loop().create_task(
            self._show_auth_notice_when_loaded()
        )

    async def unload(self, is_removed: bool = False) -> None:
        """Stop a pending auth notice from landing on an unloaded instance."""
        task = self._auth_notice_task
        if isinstance(task, asyncio.Task) and not task.done():
            task.cancel()
        executor = self.__dict__.pop("_audio_replacement_executor", None)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        await super().unload(is_removed)

    async def _show_auth_notice_when_loaded(self) -> None:
        """Write the auth notice as soon as Music Assistant has finished loading."""
        initialized = getattr(self, "initialized", None)
        if initialized is not None:
            await initialized.wait()
        self._sync_auth_notice()

    def _blames_cookie(self, err: Exception) -> bool:
        """Whether a startup auth failure is evidence against the cookie itself."""
        if isinstance(err, _CookieRejected) or self._is_auth_lapse(err):
            return True
        # ytmusicapi's own complaint about the credentials, and requests
        # refusing a header value the cookie made invalid. Matched by name, as
        # neither package can be imported in the unit suite.
        names = {cls.__name__ for cls in type(err).__mro__}
        return bool(names & {"YTMusicUserError", "InvalidHeader"})

    def _is_loaded(self) -> bool:
        """Whether Music Assistant has finished loading this instance."""
        initialized = getattr(self, "initialized", None)
        return initialized is not None and initialized.is_set()

    def _raise_auth_notice(self, err: Exception) -> None:
        """Show that a cookie which worked at startup has stopped working.

        Keeps the first notice rather than replacing it with every later error,
        so one lapse is one write. Before the instance has finished loading the
        pending task picks it up instead.
        """
        if self._auth_notice is not None:
            return
        self._auth_notice = AUTH_NOTICE_COOKIE_LAPSED.format(reason=_auth_notice_reason(err))
        self._auth_notice_code = None
        if self._is_loaded():
            self._sync_auth_notice()

    def _clear_auth_notice(self) -> None:
        """Withdraw a lapse notice once the session has proved to be alive."""
        if self._auth_notice is None:
            return
        self._auth_notice = None
        if self._is_loaded():
            self._sync_auth_notice()

    def _sync_auth_notice(self) -> None:
        """Bring the provider's error in the Music Assistant UI in line with ours.

        The error field is the one channel Music Assistant has for a provider
        that is running but needs attention: it puts a badge on the provider
        list, a banner on the provider's settings page and a hint on the home
        page, and it survives restarts until the next successful load clears it.
        It also has no softer level than an error, which is why the notice text
        says plainly what still works.

        Coded as LoginFailed by default, which Music Assistant shows as
        "Authentication required"; see ``_auth_notice_code`` for the exception.
        ``translation_key`` stays unset on purpose: with one, Music Assistant
        replaces the message with its generic "Login failed" text.

        Best effort throughout. Failing to show the notice must never break the
        provider it is about.
        """
        notice = self._auth_notice
        if notice == self._auth_notice_shown:
            return
        mass = self.mass
        update = getattr(getattr(mass, "config", None), "update_provider_last_error", None)
        if update is None or ProviderError is None:
            # Music Assistant 2.9.x, or no server at all in tests.
            return
        if not hasattr(mass, "providers"):
            self.logger.debug("The server has no provider list; auth notice not shown")
            return
        if not any(provider is self for provider in mass.providers):
            # Unloaded, or replaced by a reload whose own load just cleared the
            # field. Writing now would pin this instance's notice on that one.
            return
        code = self._auth_notice_code or LoginFailed.error_code
        try:
            update(
                self.instance_id,
                ProviderError(error_code=code, message=notice) if notice else None,
            )
            # update_provider_last_error sends no event of its own, and on
            # 2.10.5 the load's own PROVIDERS_UPDATED has already gone out.
            mass.signal_event(EventType.PROVIDERS_UPDATED, data=mass.providers)
        except Exception as err:
            self.logger.debug("Could not update the auth notice in the UI: %s", err)
            return
        self._auth_notice_shown = notice

    def _create_ytmusic_client(
        self, auth: dict[str, str] | None = None, user: str | None = None
    ):
        """Create a YTMusic client in the configured locale, optionally authenticated."""
        ytmusicapi = importlib.import_module("ytmusicapi")
        if auth:
            return ytmusicapi.YTMusic(auth=auth, user=user, **self._locale_kwargs())
        return ytmusicapi.YTMusic(**self._locale_kwargs())

    def _locale_kwargs(self) -> dict[str, str]:
        """YTMusic's language and location arguments; none at all for the defaults."""
        kwargs: dict[str, str] = {}
        if self._language != DEFAULT_LANGUAGE:
            kwargs["language"] = self._language
        if self._location:
            kwargs["location"] = self._location
        return kwargs

    def _configured_locale(self) -> tuple[str, str]:
        """The configured metadata language and location, checked against ytmusicapi.

        YTMusic raises on a language or location it does not know, which would
        leave the provider without any client, so an unknown value is logged and
        replaced by the default instead (issue #111).
        """
        language = str(self.config.get_value(CONF_LANGUAGE) or DEFAULT_LANGUAGE)
        location = str(self.config.get_value(CONF_LOCATION) or "").strip().upper()
        try:
            constants = importlib.import_module("ytmusicapi.constants")
        except ImportError:
            return language, location
        if language not in getattr(constants, "SUPPORTED_LANGUAGES", {language}):
            self.logger.warning(
                "Metadata language %r is not supported by the installed ytmusicapi; using English",
                language,
            )
            language = DEFAULT_LANGUAGE
        if location and location not in getattr(constants, "SUPPORTED_LOCATIONS", {location}):
            self.logger.warning(
                "Location %r is not a country code YouTube Music supports; leaving the "
                "location to YouTube",
                location,
            )
            location = ""
        return language, location

    async def _apply_metadata_locale(self) -> None:
        """Clear this instance's cached lookups when a setting they depend on changed.

        Cached catalog lookups and the home feed hold whatever language and
        location they were fetched in, and Music Assistant keys the cache on the
        method arguments only, so a new language would otherwise show up entry by
        entry as they expire, up to 30 days later. The locale of the current
        cache is kept under METADATA_LOCALE_CACHE_KEY; an instance without that
        entry has an English cache with no location, which is what every release
        before these settings fetched. Failing here only leaves the cache as it
        is, so it never stops the provider loading.

        The official-audio option (issue #124) changes which tracks the cached
        mixes and playlists hold, so it is part of the same entry. It is only
        appended when on, which keeps entries written before it existed valid.
        One entry rather than two, because clearing the cache removes both.

        Music Assistant 2.11 also keeps each assembled listing (a playlist's
        tracks) for 15 minutes, filed under the container's uri rather than this
        instance, so those are cleared separately. First, because the second
        call removes the entry above: when either fails, the next load retries.
        Before 2.11 there is nothing to match.
        """
        current = f"{self._language}:{self._location}"
        if self._prefer_official_audio:
            current += ":official_audio"
        try:
            cache = self.mass.cache
            stored = await cache.get(METADATA_LOCALE_CACHE_KEY, provider=self.instance_id)
            previous = stored or f"{DEFAULT_LANGUAGE}:"
            if previous != current:
                await cache.clear(provider_filter=f"{self.instance_id}://")
                await cache.delete(None, provider=self.instance_id)
                self.logger.info(
                    "Metadata language, location or official audio setting changed from "
                    "%s to %s; cleared this provider's cached lookups",
                    previous,
                    current,
                )
            if stored != current:
                await cache.set(
                    METADATA_LOCALE_CACHE_KEY,
                    current,
                    expiration=METADATA_LOCALE_CACHE_TTL,
                    provider=self.instance_id,
                    persistent=True,
                )
        except Exception as err:  # noqa: BLE001 - a stale cache must not fail the load
            self.logger.debug("Could not check the cached metadata locale: %s", err)

    @property
    def instance_name_postfix(self) -> str | None:
        """Return a per-instance label so two entries can be told apart.

        Never returns None or an empty string. Music Assistant's
        `default_name` computes a numeric fallback into a local variable but
        then formats `self.instance_name_postfix`, so a None here renders
        literally as "YouTube Music (Free) [None]" on every instance. The
        name is not only cosmetic: playlist owners fall back to it, so it
        would be written into library metadata.
        """
        brand_account = self.config.get_value(CONF_BRAND_ACCOUNT) if self.config else None
        if brand_account:
            return str(brand_account)
        if self.config and (auth_user := self._configured_auth_user()):
            return f"account {auth_user}"
        # Last resort, but always distinct: MA builds instance ids as
        # "<domain>--<uuid>", so the trailing fragment is unique per instance.
        return self.instance_id.rsplit("--", 1)[-1][:8]

    def _uploads_playable_account(self, brand_account: str | None) -> bool:
        """Whether yt-dlp would stream this account's uploads with the cookie.

        yt-dlp has no brand-account or account-index setting; with the cookie it
        plays as the personal account at index 0.
        """
        return not brand_account and self._configured_auth_user() == 0

    def _configured_auth_user(self) -> int:
        """Return the configured X-Goog-AuthUser index, defaulting to 0."""
        raw = self.config.get_value(CONF_AUTH_USER)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 0
        return value if value >= 0 else 0

    async def _purge_legacy_auth_file(self) -> None:
        """Delete the pre-multi-instance auth file if an older version left one.

        Best effort: a missing file is the normal case, and a read-only or
        absent /data must never keep the provider from starting.
        """

        def _remove() -> bool:
            if not os.path.exists(LEGACY_AUTH_FILE):
                return False
            os.remove(LEGACY_AUTH_FILE)
            return True

        try:
            removed = await asyncio.to_thread(_remove)
        except OSError as err:
            self.logger.debug("Could not remove legacy auth file %s: %s", LEGACY_AUTH_FILE, err)
            return
        if removed:
            self.logger.info(
                "Removed the legacy auth file %s. Credentials are now held in "
                "memory per provider instance and no longer written to disk.",
                LEGACY_AUTH_FILE,
            )

    def _build_auth_headers(self, cookie: str, auth_user: int = 0) -> dict[str, str]:
        """Build the browser auth headers for this instance, in memory.

        ytmusicapi takes a headers dict directly, so nothing is written to
        disk. That is what makes several instances safe to run side by side:
        a shared file would let two accounts overwrite each other's cookie,
        and whichever instance was mid-construction could authenticate as the
        wrong account. See issue #40.

        ``auth_user`` is the X-Goog-AuthUser index. It matters because a
        browser signed in to several Google accounts sends one identical
        cookie for all of them, so the cookie alone cannot say which account
        is meant. Config is read by the caller, keeping this method pure.
        """
        import hashlib

        cookies = parse_cookie_header(cookie)
        cookie = "; ".join(f"{name}={value}" for name, value in cookies.items())
        cookie_names = set(cookies)
        missing = [c for c in RECOMMENDED_AUTH_COOKIES if c not in cookie_names]
        if missing:
            self.logger.warning(
                "Cookie is missing recommended values: %s. The provider may "
                "validate at init and then fail library calls a few minutes later. "
                "Recapture the Cookie header from a `youtubei/v1/...` request on "
                "music.youtube.com (see issue #6 for the full set to include).",
                ", ".join(missing),
            )
        # Extract SAPISID from cookie
        sapisid = cookies.get("SAPISID") or cookies.get("__Secure-3PAPISID")
        if not sapisid:
            raise ValueError("Could not extract SAPISID from cookie")
        # Compute SAPISIDHASH — ytmusicapi needs this in the Authorization header
        # to detect auth type as BROWSER (see determine_auth_type in auth_parse.py).
        # ytmusicapi recomputes fresh hashes per-request, so this is only for detection.
        timestamp = str(int(time.time()))
        hash_input = f"{timestamp} {sapisid} {YTM_DOMAIN}"
        sapisid_hash = hashlib.sha1(hash_input.encode()).hexdigest()
        # Three of these keys are load-bearing for ytmusicapi and must stay:
        # "authorization" (containing SAPISIDHASH) is the only thing
        # determine_auth_type inspects to classify the session as BROWSER,
        # "cookie" must carry __Secure-3PAPISID, and one of "origin" /
        # "x-origin" is read once at construction. A fresh dict per call, so
        # instances never share a mutable headers object.
        return {
            "cookie": cookie,
            "user-agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "accept": "*/*",
            "accept-language": _accept_language(self._language),
            "content-type": "application/json",
            "x-goog-authuser": str(auth_user),
            "x-origin": YTM_DOMAIN,
            "origin": YTM_DOMAIN,
            "authorization": f"SAPISIDHASH {timestamp}_{sapisid_hash}",
        }

    def _ensure_audio_replacement_state(self) -> None:
        """Create this instance's bounded resolver state on the current loop."""
        if "_audio_replacement_cache" not in self.__dict__:
            self._audio_replacement_cache = OrderedDict()
        if "_audio_replacement_executor" not in self.__dict__:
            self._audio_replacement_executor = ThreadPoolExecutor(
                max_workers=AUDIO_REPLACEMENT_CONCURRENCY,
                thread_name_prefix="ytm-atv",
            )
        loop = asyncio.get_running_loop()
        if self.__dict__.get("_audio_replacement_loop") is not loop:
            # Production uses one loop for the lifetime of an instance. The
            # reset also makes direct method calls from separate asyncio.run
            # invocations safe in tests and diagnostic scripts.
            self._audio_replacement_loop = loop
            self._audio_replacement_semaphore = asyncio.Semaphore(
                AUDIO_REPLACEMENT_CONCURRENCY
            )
            self._audio_replacement_inflight = {}
            self._ytmusic_catalog_lock = asyncio.Lock()

    def _get_cached_audio_replacement(
        self, video_id: str
    ) -> tuple[bool, dict[str, Any] | None]:
        """Return ``(hit, value)`` so a cached negative remains distinguishable."""
        cached = self._audio_replacement_cache.pop(video_id, None)
        if cached is None:
            return False, None
        stored_at, value = cached
        if time.monotonic() - stored_at >= AUDIO_REPLACEMENT_CACHE_TTL:
            return False, None
        self._audio_replacement_cache[video_id] = (stored_at, value)
        return True, dict(value) if value is not None else None

    def _cache_audio_replacement(
        self, video_id: str, value: dict[str, Any] | None
    ) -> None:
        """Store a defensive copy and evict the least recently used entry."""
        self._audio_replacement_cache.pop(video_id, None)
        self._audio_replacement_cache[video_id] = (
            time.monotonic(),
            dict(value) if value is not None else None,
        )
        while len(self._audio_replacement_cache) > AUDIO_REPLACEMENT_CACHE_SIZE:
            self._audio_replacement_cache.popitem(last=False)

    async def _atv_request(
        self, func: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Any:
        """Run one blocking ytmusicapi call under the resolver's request bound."""
        async with self._audio_replacement_semaphore:
            return await asyncio.get_running_loop().run_in_executor(
                self._audio_replacement_executor, partial(func, *args, **kwargs)
            )

    def _persisted_atv_key(self, video_id: str) -> str:
        return f"atv.{video_id}"

    async def _read_persisted_atv(
        self, video_id: str
    ) -> tuple[bool, dict[str, Any] | None]:
        """Return ``(hit, value)`` from Music Assistant's cache.

        Stored wrapped as ``{"atv": value}`` so a remembered "no ATV" (``None``)
        stays distinguishable from a cache miss. Any cache problem is a miss.
        """
        cache = getattr(getattr(self, "mass", None), "cache", None)
        if cache is None:
            return False, None
        try:
            stored = await cache.get(
                self._persisted_atv_key(video_id),
                # Filed under the instance, so _apply_metadata_locale clears it too:
                # a stored resolution holds names in the language it was fetched in.
                provider=self.instance_id,
                checksum=ATV_RESOLUTION_CACHE_VERSION,
                default=None,
            )
        except Exception as err:  # noqa: BLE001 - the cache is only a shortcut
            self.logger.debug("ATV cache read failed for %s: %s", video_id, err)
            return False, None
        if not isinstance(stored, dict) or "atv" not in stored:
            return False, None
        value = stored["atv"]
        if value is not None and not isinstance(value, dict):
            return False, None
        return True, value

    async def _persist_atv(self, video_id: str, value: dict[str, Any] | None) -> None:
        cache = getattr(getattr(self, "mass", None), "cache", None)
        if cache is None:
            return
        try:
            await cache.set(
                self._persisted_atv_key(video_id),
                {"atv": value},
                provider=self.instance_id,
                expiration=AUDIO_REPLACEMENT_CACHE_TTL,
                checksum=ATV_RESOLUTION_CACHE_VERSION,
            )
        except Exception as err:  # noqa: BLE001 - the cache is only a shortcut
            self.logger.debug("ATV cache write failed for %s: %s", video_id, err)

    async def _verified_atv_candidate(
        self,
        candidate: dict[str, Any],
        *,
        allow_unavailable: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return a usable ATV candidate and whether verification hit an error.

        A typed, complete ATV needs no extra request. A missing type (or a
        sparse typed counterpart) is checked through its own watch queue, and
        only the entry whose id exactly matches the candidate can verify it.
        Metadata is merged only between those two same-id representations.
        """
        video_id = candidate.get("videoId")
        if not video_id or (
            not allow_unavailable and candidate.get("isAvailable") is False
        ):
            return None, False
        video_id = str(video_id)
        video_type = candidate.get("videoType")
        if video_type == VIDEO_TYPE_ATV and _usable_audio_metadata(candidate):
            return dict(candidate), False
        if video_type and video_type != VIDEO_TYPE_ATV:
            return None, False

        try:
            watch_playlist = await self._atv_request(
                self._ytmusic.get_watch_playlist,
                videoId=video_id,
                limit=1,
            )
        except Exception as err:  # noqa: BLE001 - one candidate may fail alone
            self.logger.debug("ATV type lookup failed for %s: %s", video_id, err)
            return None, True

        exact = next(
            (
                item
                for item in (watch_playlist or {}).get("tracks") or []
                if isinstance(item, dict) and str(item.get("videoId") or "") == video_id
            ),
            None,
        )
        if not exact or exact.get("videoType") != VIDEO_TYPE_ATV:
            return None, False
        merged = dict(candidate)
        merged.update(exact)
        merged["videoId"] = video_id
        merged["videoType"] = VIDEO_TYPE_ATV
        if not allow_unavailable and merged.get("isAvailable") is False:
            return None, False
        if not _usable_audio_metadata(merged):
            return None, False
        return merged, False

    async def _catalog_client(self) -> Any:
        """Return an anonymous client for looking a song up in the catalog.

        YouTube ranks the Songs tab per account, and for a signed-in one the
        song asked for by artist and title is often not among the results at
        all, while anonymously it comes first. A catalog lookup needs no
        account, so this also keeps hundreds of requests off the cookie.
        """
        if not self._authenticated:
            return self._ytmusic
        async with self._ytmusic_catalog_lock:
            if self._ytmusic_catalog is None:
                self._ytmusic_catalog = await self._atv_request(self._create_ytmusic_client)
        return self._ytmusic_catalog

    async def _search_songs_for_audio(self, query: str) -> list[dict[str, Any]]:
        """Search the Songs tab, in English when a localized client finds nothing.

        The same fallback ``_text_search`` needs: the ytmusicapi Music Assistant
        ships answers filtered searches with nothing in other languages, which
        here would read as "no official audio exists" (issue #111).
        """
        client = await self._catalog_client()
        results = await self._atv_request(
            client.search,
            query,
            filter="songs",
            limit=AUDIO_REPLACEMENT_SEARCH_LIMIT,
        )
        if results or self._language == DEFAULT_LANGUAGE:
            return results
        return await self._atv_request(
            self._english_search, query, "songs", AUDIO_REPLACEMENT_SEARCH_LIMIT
        )

    async def _resolve_preferred_audio_uncached(
        self, track_obj: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, bool]:
        """Resolve one music item to ATV, returning ``(value, cacheable)``."""
        original = dict(track_obj)
        original_id = str(original.get("videoId") or "")
        had_error = False

        # An explicitly typed ATV is already the desired recording. A
        # sparse one still needs same-id hydration before the parser can
        # safely consume it.
        if original.get("videoType") == VIDEO_TYPE_ATV:
            verified, error = await self._verified_atv_candidate(
                original, allow_unavailable=True
            )
            return verified, verified is not None or not error

        # Songs search results often omit videoType. Verify the original
        # itself, otherwise an actual Art Track would be excluded from the
        # fallback search merely because it has the same id. The original
        # and its counterpart are independent lookups, so they run
        # concurrently; gather preserves the submission order, so the
        # original still wins when both verify.
        checks = []
        if not original.get("videoType"):
            checks.append(
                self._verified_atv_candidate(original, allow_unavailable=True)
            )
        counterpart = original.get("counterpart")
        if isinstance(counterpart, dict) and counterpart.get("videoId"):
            checks.append(self._verified_atv_candidate(counterpart))
        for verified, error in await asyncio.gather(*checks):
            had_error |= error
            if verified is not None:
                return verified, True

        title = _audio_song_title(original.get("title") or "")
        source_ids, source_names = _audio_artist_keys(original.get("artists"))
        artists = original.get("artists") or []
        first_artist = next(
            (
                artist.get("name") or artist.get("artist")
                for artist in artists
                if isinstance(artist, dict)
                and (artist.get("name") or artist.get("artist"))
            ),
            "",
        )
        if not title or not first_artist or not source_names:
            return None, not had_error

        try:
            candidates = await self._search_songs_for_audio(f"{first_artist} {title}")
        except Exception as err:  # noqa: BLE001 - affects only this item
            self.logger.debug("ATV search failed for %s: %s", original_id, err)
            return None, False

        eligible: list[dict[str, Any]] = []
        guests = _audio_guest_keys(title)
        title_key = _audio_title_key(title)
        for candidate in (candidates or [])[:AUDIO_REPLACEMENT_SEARCH_LIMIT]:
            if not isinstance(candidate, dict):
                continue
            candidate_id = str(candidate.get("videoId") or "")
            candidate_title = _audio_song_title(candidate.get("title") or "")
            if (
                not candidate_id
                or candidate_id == original_id
                or candidate.get("isAvailable") is False
                or _audio_title_key(candidate_title) != title_key
            ):
                continue
            # A missing credit is only less detail, but two different ones are
            # two different recordings.
            candidate_guests = _audio_guest_keys(candidate_title)
            if guests and candidate_guests and guests != candidate_guests:
                continue
            candidate_ids, candidate_names = _audio_artist_keys(
                candidate.get("artists")
            )
            if not (
                source_ids.intersection(candidate_ids)
                or source_names.intersection(candidate_names)
            ):
                continue
            eligible.append(candidate)
            if len(eligible) >= AUDIO_REPLACEMENT_VERIFY_LIMIT:
                break
        # The version with a guest can be a separate release, so one that
        # credits the same guests goes first. The sort is stable, so search
        # order still decides between equals.
        eligible.sort(
            key=lambda item: _audio_guest_keys(item.get("title") or "") != guests
        )

        # Each verification costs at most one watch-queue read and the
        # candidates are independent, so they run concurrently. gather
        # preserves the order above, so the first verified candidate in
        # that order still wins, exactly as the serial early-exit did.
        for verified, error in await asyncio.gather(
            *(self._verified_atv_candidate(candidate) for candidate in eligible)
        ):
            had_error |= error
            if verified is not None:
                return verified, True
        return None, not had_error

    async def _resolve_preferred_audio_persisted(
        self, video_id: str, track_obj: dict[str, Any], *, raw_title: bool = False
    ) -> tuple[dict[str, Any] | None, bool]:
        """Consult Music Assistant's cache before resolving, and fill both after.

        A miss on a raw title says nothing about the video, so it is not
        remembered: the same id with its catalog title may well match.
        """
        hit, resolved = await self._read_persisted_atv(video_id)
        cacheable = True
        if not hit:
            resolved, cacheable = await self._resolve_preferred_audio_uncached(track_obj)
            if resolved is None and raw_title:
                cacheable = False
            if cacheable:
                await self._persist_atv(video_id, resolved)
        if cacheable:
            self._cache_audio_replacement(video_id, resolved)
        return resolved, cacheable

    async def _recheck_no_match(
        self, video_id: str, track_obj: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Try an item's own type and counterpart before accepting "no match".

        Results are remembered by video id alone, but the same video can carry
        its official audio in one list and not in another: a mix names the
        counterpart, a long editorial playlist only does for its first tracks.
        Usually free, since a complete typed counterpart needs no request.
        """
        if track_obj.get("videoType") == VIDEO_TYPE_ATV:
            verified, _ = await self._verified_atv_candidate(
                track_obj, allow_unavailable=True
            )
        elif isinstance(counterpart := track_obj.get("counterpart"), dict):
            verified, _ = await self._verified_atv_candidate(counterpart)
        else:
            return None
        if verified is not None:
            self._cache_audio_replacement(video_id, verified)
            await self._persist_atv(video_id, verified)
        return verified

    def _forget_inflight_audio(
        self,
        key: tuple[str, bool],
        task: asyncio.Task[tuple[dict[str, Any] | None, bool]],
    ) -> None:
        """Retire a finished lookup, whether or not anyone still waits for it."""
        if self._audio_replacement_inflight.get(key) is task:
            self._audio_replacement_inflight.pop(key, None)
        if not task.cancelled():
            task.exception()  # mark it retrieved; a waiter has already logged it

    async def _resolve_preferred_audio(
        self, track_obj: dict[str, Any], *, raw_title: bool = False
    ) -> dict[str, Any]:
        """Resolve one item with caching and duplicate in-flight coalescing.

        An item without a confident match, or whose lookup failed, comes back
        unchanged: the option prefers official audio, and a video is better than
        a missing song. ``raw_title`` marks a title as the uploader wrote it
        (yt-dlp), which often names the artist too and so never matches.
        """
        # Podcasts are a separate media domain, and the user's own uploads are not
        # music videos. If one turns up in a watch queue, leave it as it is rather
        # than treating it as a failed music replacement.
        if (
            track_obj.get("videoType") in (VIDEO_TYPE_PODCAST_EPISODE, VIDEO_TYPE_UPLOAD)
            or track_obj.get("resultType") == "podcast"
        ):
            return dict(track_obj)
        # Already official audio, so there is nothing to look up. A remembered copy could
        # be another list's entry, and the one in a mix carries no explicit badge.
        if track_obj.get("videoType") == VIDEO_TYPE_ATV and _usable_audio_metadata(track_obj):
            return dict(track_obj)
        video_id = str(track_obj.get("videoId") or "")
        if not video_id:
            return dict(track_obj)

        self._ensure_audio_replacement_state()
        hit, cached = self._get_cached_audio_replacement(video_id)
        if hit and cached is not None:
            return cached

        try:
            resolved, known = None, True
            if not hit:
                # Kept apart by title kind, so a catalog title never inherits
                # the miss of a raw one.
                key = (video_id, raw_title)
                task = self._audio_replacement_inflight.get(key)
                if task is None:
                    task = asyncio.create_task(
                        self._resolve_preferred_audio_persisted(
                            video_id, dict(track_obj), raw_title=raw_title
                        )
                    )
                    self._audio_replacement_inflight[key] = task
                    task.add_done_callback(partial(self._forget_inflight_audio, key))
                # Shielded: another list may be waiting on the same lookup, and
                # cancelling this one must not cancel it for both.
                resolved, known = await asyncio.shield(task)
            if resolved is None and known:
                resolved = await self._recheck_no_match(video_id, track_obj)
        except Exception as err:  # noqa: BLE001 - never fail the whole result set
            self.logger.debug("ATV resolution failed for %s: %s", video_id, err)
            return dict(track_obj)
        return dict(track_obj if resolved is None else resolved)

    async def _resolve_preferred_audio_batch(
        self, items: list[dict[str, Any]], *, raw_titles: bool = False
    ) -> list[dict[str, Any]]:
        """Swap raw tracks for their official audio, in order and without repeats.

        Tracks without one are kept as they are. Deduplicated after the swap,
        because a song and its music video commonly converge on one id.
        """
        items = [item for item in items or [] if isinstance(item, dict)]
        if not items:
            return []
        started = time.monotonic()
        resolved = await asyncio.gather(
            *(self._resolve_preferred_audio(item, raw_title=raw_titles) for item in items)
        )
        output: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for candidate in resolved:
            video_id = str(candidate.get("videoId") or "")
            if not video_id or video_id in seen_ids:
                continue
            seen_ids.add(video_id)
            output.append(candidate)
        self.logger.debug(
            "official audio: swapped %d of %d tracks in %.2fs",
            sum(
                item.get("videoId") != candidate.get("videoId")
                for item, candidate in zip(items, resolved, strict=True)
            ),
            len(items),
            time.monotonic() - started,
        )
        return output

    async def search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 5,
    ) -> SearchResults:
        """Perform search on YouTube Music."""
        # If the query is a YouTube/YTM URL, resolve it to the exact item rather
        # than doing a plain text search. For a track we also run a normal text
        # search using the resolved video's title, so the other results are
        # related songs/albums/artists by name — not garbage matches on the raw
        # URL string. An explicit link bypasses the media_types filter for the
        # resolved item itself: a deliberate paste should always resolve.
        if url_match := self._parse_youtube_url(search_query):
            kind, item_id = url_match
            return await self._search_by_url(kind, item_id, media_types, limit)

        return await self._text_search(search_query, media_types, limit)

    async def _text_search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 5,
    ) -> SearchResults:
        """Run a plain YTM text search and parse it into ``SearchResults``."""
        parsed_results = SearchResults()

        async def _search_type(ytm_filter: str | None) -> list[dict]:
            results = await asyncio.to_thread(
                self._ytmusic.search,
                query=search_query,
                filter=ytm_filter,
                limit=limit,
            )
            if results or not ytm_filter or self._language == DEFAULT_LANGUAGE:
                return results
            # ytmusicapi 1.12.2 and 1.12.3, which Music Assistant ships, drop every
            # filtered shelf whose localized title lacks the English type name, so a
            # localized client finds nothing at all; 1.12.4 still misses Japanese
            # playlist shelves. An English client answers, with English names
            # (issue #111).
            return await asyncio.to_thread(self._english_search, search_query, ytm_filter, limit)

        # YTM has no multi-type search, and an unfiltered search skews heavily
        # to songs and videos so artists and playlists rarely surface
        # (issue #18). Run one filtered call per requested type and merge.
        filters = [
            SEARCH_FILTER_BY_TYPE[mt] for mt in media_types if mt in SEARCH_FILTER_BY_TYPE
        ]
        if not filters:
            return parsed_results
        # A track search gets a second pass over the "videos" tab, appended
        # last so catalog songs come back first and videos rank below them in
        # the merged results (issue #77).
        if MediaType.TRACK in media_types:
            filters.append(SEARCH_FILTER_VIDEOS)

        # Each filter is a full YTM round trip, so they run concurrently;
        # gather keeps the results in filter order, which the songs-before-
        # videos ranking below relies on. return_exceptions keeps categories
        # independent: one failing filter must not sink the others.
        outcomes = await asyncio.gather(
            *(_search_type(ytm_filter) for ytm_filter in filters),
            return_exceptions=True,
        )
        results: list[tuple[str, dict]] = []
        for ytm_filter, outcome in zip(filters, outcomes):
            if isinstance(outcome, Exception):
                self.logger.debug("search filter %s failed: %s", ytm_filter, outcome)
                continue
            if isinstance(outcome, BaseException):  # cancellation is not a failed filter
                raise outcome
            results.extend((ytm_filter, item) for item in outcome)

        # Tracks are collected per pass instead of straight into the result.
        # Music Assistant truncates the merged track list to `limit` before it
        # re-ranks, and ytmusicapi treats `limit` as a floor, so the songs tab
        # alone already fills that window; videos appended unbounded behind it
        # would be cut off before anyone saw them, quietly re-losing the
        # content issue #77 is about. Composing under `limit` here, with a
        # slice reserved for videos, is the only place that can be done.
        song_tracks: list[Track] = []
        video_tracks: list[Track] = []
        # YTM keeps a song and its music video as distinct ids, so this set
        # should never fire across the songs/videos passes; it guards against
        # the backend handing out a counterpart id twice, which it has done
        # elsewhere (ytmusicapi #739).
        seen_track_ids: set[str] = set()
        for ytm_filter, result in results:
            try:
                result_type = result.get("resultType")
                if result_type == "artist" and MediaType.ARTIST in media_types:
                    parsed_results.artists.append(self._parse_artist(result))
                elif result_type == "album" and MediaType.ALBUM in media_types:
                    parsed_results.albums.append(self._parse_album(result))
                elif result_type == "playlist" and MediaType.PLAYLIST in media_types:
                    parsed_results.playlists.append(self._parse_playlist(result))
                elif result_type == "podcast" and MediaType.PODCAST in media_types:
                    # A show arrives as "MPSP<playlistId>" here and as the bare
                    # playlist id everywhere else; _parse_podcast strips it so
                    # one id shape reaches Music Assistant.
                    parsed_results.podcasts.append(self._parse_podcast(result))
                elif (
                    result_type in ("song", "video")
                    and MediaType.TRACK in media_types
                    # The videos filter forces resultType "video" even on the
                    # podcast episodes it returns; those belong to the podcast
                    # domain, not in track results.
                    and result.get("videoType") != VIDEO_TYPE_PODCAST_EPISODE
                    and (track := self._parse_track(result))
                    and track.item_id not in seen_track_ids
                ):
                    seen_track_ids.add(track.item_id)
                    if ytm_filter == SEARCH_FILTER_VIDEOS:
                        video_tracks.append(track)
                    else:
                        song_tracks.append(track)
            except (InvalidDataError, KeyError, TypeError):
                pass  # skip invalid items

        # Catalog songs first, videos below them, together at most `limit`.
        # The reservation shrinks to what the videos pass actually returned,
        # so songs only give up window space when there is a video to show.
        reserve = min(len(video_tracks), max(1, limit // 4))
        songs_shown = song_tracks[: max(0, limit - reserve)]
        promoted, weaker = self._split_promoted_videos(search_query, song_tracks, video_tracks)
        # Promoted videos go in front of the songs, but must not evict them:
        # only the slots the songs were not going to use are theirs. Anything
        # over that stays ahead of the weaker videos and behind the songs,
        # which is where it would have ranked before.
        front_slots = max(0, limit - len(songs_shown))
        parsed_results.tracks = (
            promoted[:front_slots] + songs_shown + promoted[front_slots:] + weaker
        )[:limit]

        await self._attach_album_years(parsed_results.tracks)
        return parsed_results

    @staticmethod
    def _split_promoted_videos(
        search_query: str,
        song_tracks: list[Track],
        video_tracks: list[Track],
    ) -> tuple[list[Track], list[Track]]:
        """Split the videos pass into the ones that outrank the songs and the rest.

        Videos belong below catalog songs: for most queries the catalog holds
        the recording the user meant, and the videos tab offers a live cover of
        it. The exception is a query the catalog simply does not have, where the
        video is the answer and ranking it last hides it (issue #77) — Music
        Assistant slices the merged per-provider results to one shared window,
        so with a second provider enabled only the head of this list is seen.

        A video is promoted when it covers the query at least
        ``VIDEO_PROMOTION_MARGIN`` better than *every* song did, which is the
        strict reading of "clearly better" on purpose: a catalog song that
        matches the query as well as the video keeps its place in front.

        Order within each group is left as YouTube Music returned it, and no
        split is made when there are no songs to outrank, so a crude token
        score never gets to re-order results that YTM already ranked.
        """
        if not song_tracks or not video_tracks:
            return [], video_tracks
        query_tokens = _search_tokens(search_query)
        if not query_tokens:
            return [], video_tracks
        threshold = (
            max(_query_match_score(query_tokens, song) for song in song_tracks)
            + VIDEO_PROMOTION_MARGIN
        )
        promoted: list[Track] = []
        weaker: list[Track] = []
        for video in video_tracks:
            target = promoted if _query_match_score(query_tokens, video) >= threshold else weaker
            target.append(video)
        return promoted, weaker

    @classmethod
    def _parse_youtube_url(cls, query: str) -> tuple[str, str] | None:
        """Resolve a YouTube/YTM URL to ``(kind, id)`` or ``None``.

        ``kind`` is ``"track"`` (for a ``videoId``) or ``"playlist"`` (for a
        ``list`` id). Returns ``None`` when ``query`` is not a recognized URL,
        so the caller can fall through to a normal text search.

        Disambiguation: a watch URL that also carries a ``list`` param (a video
        opened inside a playlist) resolves to the track — pasting a song link
        should add the song, not the surrounding playlist.

        Tries a strict ``urlparse`` first (handles well-formed URLs and bare
        host-prefixed strings), then a mangle-tolerant regex fallback for the
        form MA's search controller produces after stripping "/" and "'".

        A trailing ``@start-end`` trim spec (see :func:`_split_trim_spec`) is
        peeled off first and, for a resolved track, encoded into the returned id
        as ``VIDEOID@start-end`` so the trim persists through playback and into
        the library. The spec is ignored for playlists.
        """
        if not isinstance(query, str):
            return None
        candidate, start, end = _split_trim_spec(query.strip())
        candidate = candidate.strip()
        if not candidate:
            return None
        resolved = cls._parse_youtube_url_strict(candidate)
        if resolved is None:
            resolved = cls._parse_youtube_url_mangled(candidate)
        if resolved is None:
            return None
        kind, item_id = resolved
        if kind == "track" and (start is not None or end is not None):
            item_id = _encode_track_id(item_id, start, end)
        return (kind, item_id)

    @staticmethod
    def _parse_youtube_url_strict(candidate: str) -> tuple[str, str] | None:
        """Parse a well-formed YouTube URL via ``urlparse``."""
        # Be lenient about a missing scheme (e.g. "youtu.be/ID" pasted bare).
        if "://" not in candidate:
            if candidate.lower().startswith(("youtu.be/", "www.", "music.", "m.", "youtube.com/")):
                candidate = f"https://{candidate}"
            else:
                return None

        parsed = urlparse(candidate)
        host = parsed.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        youtube_hosts = {
            "youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "youtu.be",
        }
        if host not in youtube_hosts:
            return None

        # Short youtu.be links carry the video id in the path.
        if host == "youtu.be":
            video_id = parsed.path.lstrip("/").split("/")[0]
            return ("track", unquote(video_id)) if video_id else None

        query_params = parse_qs(parsed.query)
        path = parsed.path.rstrip("/")

        if video_ids := query_params.get("v"):
            if video_ids[0]:
                return ("track", video_ids[0])

        if path.endswith("/playlist") or path == "/playlist":
            if list_ids := query_params.get("list"):
                if list_ids[0]:
                    return ("playlist", list_ids[0])

        # A bare ?list= on a watch/other path with no ?v= still means a playlist.
        if list_ids := query_params.get("list"):
            if list_ids[0]:
                return ("playlist", list_ids[0])

        return None

    @staticmethod
    def _parse_youtube_url_mangled(candidate: str) -> tuple[str, str] | None:
        """Recover a YouTube id from MA's sanitized (de-slashed) query string.

        MA replaces "/" with " " and strips "'" before calling the provider, so
        ``https://www.youtube.com/watch?v=ID`` arrives as
        ``https:  www.youtube.com watch?v=ID``. Require a recognizable youtube
        host token plus a valid id so ordinary text searches aren't hijacked.
        """
        is_short = _YT_SHORT_TOKEN.search(candidate)
        if not is_short and not _YT_HOST_TOKEN.search(candidate):
            return None

        if is_short:
            return ("track", is_short.group(1))

        # A ?v= id always means the track, even when a list= is also present.
        if video_match := _YT_VIDEO_ID.search(candidate):
            return ("track", video_match.group(1))

        if list_match := _YT_LIST_ID.search(candidate):
            return ("playlist", list_match.group(1))

        return None

    def _english_search(self, query: str, ytm_filter: str, limit: int) -> list[dict]:
        """Run one filtered search on an anonymous English client (see _text_search).

        Anonymous because a catalog search needs no account, so the cookie stays
        on the one client. The configured location still applies.
        """
        if self._ytmusic_english is None:
            ytmusicapi = importlib.import_module("ytmusicapi")
            location = {"location": self._location} if self._location else {}
            self._ytmusic_english = ytmusicapi.YTMusic(**location)
        return self._ytmusic_english.search(query=query, filter=ytm_filter, limit=limit)

    async def _search_by_url(
        self,
        kind: str,
        item_id: str,
        media_types: list[MediaType],
        limit: int = 5,
    ) -> SearchResults:
        """Resolve a pasted URL id into ``SearchResults``.

        For a playlist this is just the single resolved playlist. For a track,
        the resolved video is placed first, then a normal text search on the
        video's title fills in related tracks/albums/artists/playlists (deduped
        against the raw video). Failures degrade to whatever resolved so far
        rather than raising, mirroring the per-item resilience of text search.
        """
        results = SearchResults()
        if kind == "playlist":
            try:
                results.playlists.append(await self.get_playlist(item_id))
            except Exception as err:  # noqa: BLE001
                self.logger.debug("search by url failed for playlist %s: %s", item_id, err)
            return results

        # kind == "track"
        raw_track = None
        try:
            raw_track = await self.get_track(item_id)
        except Exception as err:  # noqa: BLE001
            self.logger.debug("search by url failed for track %s: %s", item_id, err)

        # The explicitly pasted video always resolves, even if TRACK isn't in the
        # requested media_types — a deliberate paste should always return it.
        if raw_track is not None:
            results.tracks.append(raw_track)

        # Run a name search using the resolved title so the rest of the results
        # are related items, not matches on the raw URL string. Skip it when the
        # title couldn't be resolved (falls back to the bare id) to avoid noise.
        video_id, _, _ = _split_track_id(item_id)
        title = raw_track.name if raw_track is not None else None
        if title and title not in (video_id, item_id):
            try:
                named = await self._text_search(title, media_types, limit)
            except Exception as err:  # noqa: BLE001
                self.logger.debug("name search failed for %r: %s", title, err)
            else:
                results.artists.extend(named.artists)
                results.albums.extend(named.albums)
                results.playlists.extend(named.playlists)
                # Don't list the pasted video twice.
                results.tracks.extend(
                    t for t in named.tracks if _split_track_id(t.item_id)[0] != video_id
                )
        return results

    @_cache_answers(
        CATALOG_CACHE_TTL, allow_expired_cache=True, cache_checksum=TRACK_CACHE_VERSION
    )
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id.

        ``prov_track_id`` may carry a trim window (``VIDEOID@start-end``). The
        YTM API is queried with the bare video id, but the returned Track keeps
        the encoded id so the trim persists, and its duration reflects the
        trimmed window.
        """
        video_id, start, end = _split_track_id(prov_track_id)
        # An upload's get_song answer credits the uploading account rather than
        # the artist tagged in the file, so the uploads listing is the better
        # source whenever it holds the id.
        if upload := self._uploads_by_video.get(video_id):
            with suppress(InvalidDataError, KeyError, TypeError):
                return self._apply_trim(
                    self._parse_upload_track(upload), prov_track_id, start, end
                )
        track = self._minimal_track(prov_track_id)
        failure: Exception | None = None
        try:
            track_obj = await asyncio.to_thread(self._ytmusic.get_song, video_id)
            video_details = track_obj.get("videoDetails", {}) if track_obj else {}
            if video_details:
                artists, failure = await self._song_artists(video_id, video_details)
                normalized = {
                    "videoId": video_details.get("videoId", video_id),
                    "title": video_details.get("title", video_id),
                    "duration_seconds": video_details.get("lengthSeconds"),
                    "artists": artists,
                    "thumbnails": video_details.get("thumbnail", {}).get("thumbnails", []),
                    "isAvailable": True,
                }
                track = self._apply_trim(
                    self._parse_track(normalized), prov_track_id, start, end
                )
                if failure is None:
                    return track
        except Exception as err:
            self.logger.debug("get_song failed for %s: %s", video_id, err)
            failure = err
        raise _LookupFailed(track) from failure

    async def _song_artists(
        self, video_id: str, video_details: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], Exception | None]:
        """Return a song's artists, with an id only for those that have an artist page.

        Comes with the error when a request failed. The artists are a stand-in then.

        Music Assistant drops an artist that ``get_artist`` cannot resolve, and it refuses
        to add a track without artists to the library. The channel of a user's upload has
        no artist page, so its name stays a placeholder, as every artist here was before
        issue #135.

        ``get_song`` names one channel and joins several artists into one name. That
        settles it when the channel's page has the same name. Otherwise the watch queue is
        asked: it lists the artists one by one, and names the artist where a label uploaded
        the video. It takes three times as long, and Music Assistant waits for this method
        before it plays a song, so not every song pays for it.
        """
        author = video_details.get("author") or "Unknown"
        channel = {"name": author, "id": video_details.get("channelId")}
        page: Artist | None = None
        failure: Exception | None = None
        try:
            page = await self._artist_page(channel["id"])
            if page and page.name.casefold() == author.casefold():
                return [channel], None
            if video_details.get("musicVideoType") not in (None, VIDEO_TYPE_UGC):
                watch_playlist = await asyncio.to_thread(
                    self._ytmusic.get_watch_playlist, videoId=video_id, limit=1
                )
                artists = next(
                    (
                        entry["artists"]
                        for entry in watch_playlist["tracks"]
                        if entry.get("videoId") == video_id
                    ),
                    [],
                )
                pages = await asyncio.gather(
                    *(self._artist_page(artist.get("id")) for artist in artists)
                )
                if any(pages):
                    return [
                        artist if linked else {**artist, "id": f"unknown_{artist['name']}"}
                        for artist, linked in zip(artists, pages, strict=True)
                    ], None
        except Exception as err:  # noqa: BLE001 - the name alone still makes a track
            self.logger.debug("could not look up the artists of %s: %s", video_id, err)
            failure = err
        return [channel if page else {"name": author, "id": None}], failure

    async def _artist_page(self, artist_id: str | None) -> Artist | None:
        """Return the artist behind an id, or None when it has no artist page."""
        if not artist_id:
            return None
        try:
            return await self.get_artist(artist_id)
        except MediaNotFoundError as err:
            # ytmusicapi raises a KeyError for a channel without an artist page. Any other
            # error, such as a timeout, leaves open whether there is one.
            if err.__cause__ is not None and not isinstance(err.__cause__, KeyError):
                raise
            return None

    def _apply_trim(
        self, track: Track, encoded_id: str, start: int | None, end: int | None
    ) -> Track:
        """Re-key a parsed track to its encoded (trimmed) id and fix duration.

        ``_parse_track`` keys the track off the bare video id; when a trim window
        is present we swap in the encoded id (on both the track and its provider
        mapping) and adjust the reported duration to the trimmed length so the
        UI shows the right time and progress bar.
        """
        if start is None and end is None:
            return track
        full_duration = track.duration or 0
        upper = end if end is not None else full_duration
        lower = start or 0
        if upper and upper > lower:
            track.duration = upper - lower
        track.item_id = encoded_id
        for mapping in track.provider_mappings:
            mapping.item_id = encoded_id
        # Flag the trim in the version so trimmed entries are distinguishable in
        # the library/playlists without changing the song name itself.
        trim_label = _format_trim_label(start, end)
        track.version = f"{track.version} [{trim_label}]".strip() if track.version else f"[{trim_label}]"
        return track

    @use_cache(CATALOG_CACHE_TTL, allow_expired_cache=True)
    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        album_obj = await self._fetch_album_obj(prov_album_id)
        if not album_obj:
            raise MediaNotFoundError(f"Album {prov_album_id} not found")
        return self._parse_album(album_obj, prov_album_id)

    @use_cache(CATALOG_CACHE_TTL, allow_expired_cache=True, cache_checksum=TRACK_CACHE_VERSION)
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get album tracks for given album id."""
        album_obj = await self._fetch_album_obj(prov_album_id)
        if not album_obj or not album_obj.get("tracks"):
            return []
        album = self._parse_album(album_obj, prov_album_id)
        is_upload = prov_album_id.startswith(UPLOAD_ALBUM_ID_PREFIX)
        parse = self._parse_upload_track if is_upload else self._parse_track
        tracks = []
        for track_number, track_obj in enumerate(album_obj["tracks"], 1):
            with suppress(InvalidDataError, KeyError, TypeError):
                track = parse(track_obj, track_number=track_number)
                # Free here: the album this track came from is already in hand,
                # year and all, so there is nothing to look up.
                track.album = self._get_item_mapping(
                    MediaType.ALBUM, album.item_id, album.name, album.year
                )
                tracks.append(track)
        return tracks

    async def _fetch_album_obj(self, prov_album_id: str) -> dict | None:
        """Fetch a catalog album, or an upload album through the uploads endpoint.

        An upload album's tracks come back with ``artists: None`` (the credit
        sits on the album header), and a track without artists does not parse,
        so the album's artists are copied onto them.
        """
        if not prov_album_id.startswith(UPLOAD_ALBUM_ID_PREFIX):
            return await asyncio.to_thread(self._ytmusic.get_album, prov_album_id)
        if not self._authenticated:
            raise MediaNotFoundError(f"Album {prov_album_id} not found")
        try:
            album_obj = await asyncio.to_thread(
                self._ytmusic.get_library_upload_album, prov_album_id
            )
        except Exception as err:
            raise MediaNotFoundError(f"Album {prov_album_id} not found") from err
        if not album_obj:
            return None
        album_artists = album_obj.get("artists") or (
            [album_obj["artist"]] if isinstance(album_obj.get("artist"), dict) else []
        )
        album_obj["artists"] = album_artists
        for track_obj in album_obj.get("tracks") or []:
            if not track_obj.get("artists"):
                track_obj["artists"] = album_artists or [{"name": "Unknown Artist"}]
        return album_obj

    @staticmethod
    def _looks_like_channel_id(prov_artist_id: str) -> bool:
        """Whether an id has the YTM channel-id shape (``UC...``).

        Artist links embedded in track metadata sometimes carry an id that is
        not a real channel id. Passing one to YTM's ``get_artist`` (a browse
        call) returns HTTP 400 "invalid argument", which previously surfaced
        raw to the user (issue #18). Gating on the shape avoids the doomed call.
        """
        return isinstance(prov_artist_id, str) and prov_artist_id.startswith("UC")

    async def _fetch_artist_obj(self, prov_artist_id: str) -> dict | None:
        """Fetch the raw YTM artist object, or None if the id has no artist page.

        Any other error (a timeout, or the HTTP 400 a malformed id triggers) is raised as
        a failed lookup, so callers degrade to an empty result instead of raising a raw
        HTTP error.
        """
        if not self._looks_like_channel_id(prov_artist_id):
            return None
        try:
            return await asyncio.to_thread(self._ytmusic.get_artist, prov_artist_id)
        except Exception as err:  # noqa: BLE001
            self.logger.debug("get_artist failed for %s: %s", prov_artist_id, err)
            if isinstance(err, KeyError):  # no artist page, see _artist_page
                return None
            raise _LookupFailed([]) from err

    @use_cache(ARTIST_CACHE_TTL, allow_expired_cache=True)
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        # Fake IDs created when artist channel ID is unknown — return a stub.
        # "unknown_<name>" carries a display name; bare "unknown" is the
        # artist-less placeholder from _minimal_track and the videos-tab search
        # fallback (issue #77). Music Assistant resolves a track's artist
        # mappings through this method when the artist page opens and when a
        # track is added to the library, and it treats MediaNotFoundError as
        # "drop the artist" — which errors the artist page and, for a track
        # whose only artist is the placeholder, fails the library add with
        # "Track is missing artist(s)". So the placeholder must resolve.
        if prov_artist_id == "unknown" or prov_artist_id.startswith("unknown_"):
            name = prov_artist_id[8:] or "Unknown Artist"
            return Artist(
                item_id=prov_artist_id,
                name=name,
                provider=self.instance_id,
                provider_mappings={
                    ProviderMapping(
                        item_id=prov_artist_id,
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                    )
                },
            )
        if prov_artist_id.startswith(UPLOAD_ARTIST_ID_PREFIX):
            return await self._get_upload_artist(prov_artist_id)
        # A non-channel id can only yield a 400 from YTM; treat it as not found
        # rather than handing YTM an argument it will reject (issue #18).
        if not self._looks_like_channel_id(prov_artist_id):
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found")
        try:
            artist_obj = await asyncio.to_thread(self._ytmusic.get_artist, prov_artist_id)
            if not artist_obj:
                raise MediaNotFoundError(f"Artist {prov_artist_id} not found")
            artist_obj.setdefault("channelId", prov_artist_id)
            return self._parse_artist(artist_obj)
        except MediaNotFoundError:
            raise
        except Exception as e:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found") from e

    async def _get_upload_artist(self, prov_artist_id: str) -> Artist:
        """Resolve an upload artist, which YouTube keeps as a library browse id.

        There is no artist page to fetch, so the name comes from the credit on
        that artist's first uploaded song, as in the official provider. Must
        resolve rather than raise: Music Assistant drops an artist it cannot
        resolve, and an upload whose only artist is dropped cannot be added to
        the library ("Track is missing artist(s)").
        """
        if not self._authenticated:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found")
        try:
            songs = await asyncio.to_thread(
                self._ytmusic.get_library_upload_artist, prov_artist_id, 1
            )
        except Exception as err:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found") from err
        name = next(
            (
                artist.get("name")
                for song in songs or []
                for artist in song.get("artists") or []
                if artist.get("id") == prov_artist_id and artist.get("name")
            ),
            "Unknown Artist",
        )
        mapping = ProviderMapping(
            item_id=prov_artist_id,
            provider_domain=self.domain,
            provider_instance=self.instance_id,
            url=f"{YTM_DOMAIN}/browse/{prov_artist_id}",
        )
        # Set after construction, as in _parse_upload_track: is_unique is not a
        # constructor argument on every Music Assistant version this supports.
        mapping.is_unique = True
        return Artist(
            item_id=prov_artist_id,
            name=name,
            provider=self.instance_id,
            provider_mappings={mapping},
        )

    @_cache_answers(
        ARTIST_CACHE_TTL,
        allow_expired_cache=True,
        cache_checksum=ARTIST_ALBUMS_CACHE_VERSION,
    )
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get an artist's albums, singles and EPs.

        The artist page used to list only the preview that get_artist embeds:
        about ten albums and no singles at all (issue #109). Each release shelf
        with more now links to its full list, which is fetched here.
        """
        artist_obj = await self._fetch_artist_obj(prov_artist_id)
        if not artist_obj:
            return []
        artist_name = artist_obj.get("name") or prov_artist_id
        shelves = [
            (shelf, artist_obj[shelf])
            for shelf in ARTIST_RELEASE_SHELVES
            if isinstance(artist_obj.get(shelf), dict)
        ]
        # One round trip per shelf, so they run at once. Each falls back to its
        # own preview on failure, so nothing here raises.
        shelf_releases = await asyncio.gather(
            *(self._artist_shelf_releases(artist_name, shelf, data) for shelf, data in shelves)
        )
        # Releases on an artist page name no artist (preview albums carry an
        # empty list, the other entries no list at all), so each is credited
        # to the page's artist under the id get_artist reports for it.
        page_artist = {
            "id": artist_obj.get("channelId") or prov_artist_id,
            "name": artist_obj.get("name"),
        }
        albums: list[Album] = []
        seen: set[str] = set()
        for (shelf, _data), releases in zip(shelves, shelf_releases):
            for album_obj in releases:
                browse_id = album_obj.get("browseId")
                if not browse_id or browse_id in seen:
                    continue
                seen.add(browse_id)
                if not album_obj.get("artists"):
                    album_obj["artists"] = [dict(page_artist)]
                if shelf == "albums" and not album_obj.get("type"):
                    # The full list types every release on this shelf "Album";
                    # its preview entries mostly carry no type.
                    album_obj["type"] = "Album"
                if not album_obj.get("audioPlaylistId") and album_obj.get("playlistId"):
                    album_obj["audioPlaylistId"] = album_obj["playlistId"]
                with suppress(InvalidDataError, KeyError, TypeError):
                    albums.append(self._parse_album(album_obj, browse_id))
        return albums

    async def _artist_shelf_releases(
        self, artist_name: str, shelf: str, data: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Return every release on one shelf of an artist page.

        A shelf without browseId and params has no "more" link, so its preview
        is the whole shelf. If fetching the full list fails, the preview is
        returned and the page lists what it listed before: artist pages degrade
        instead of raising (issue #18). That does happen: YouTube Music answers
        the album list of some very large catalogues with "Something went
        wrong", which ytmusicapi 1.12.3 raises as a KeyError (Johann Sebastian
        Bach, every attempt on 2026-12-18).
        """
        preview = [item for item in data.get("results") or [] if isinstance(item, dict)]
        browse_id, params = data.get("browseId"), data.get("params")
        if not (browse_id and params):
            return [dict(item) for item in preview]
        try:
            full = await asyncio.to_thread(
                self._ytmusic.get_artist_albums,
                browse_id,
                params,
                limit=ARTIST_RELEASES_LIMIT,
            )
        except Exception as err:  # noqa: BLE001
            # ytmusicapi's parse errors quote the whole response, so the
            # warning names the error type and the message goes to debug.
            self.logger.warning(
                "Could not fetch all %s of %s (%s), listing the %d from the artist page",
                shelf,
                artist_name,
                type(err).__name__,
                len(preview),
            )
            self.logger.debug("get_artist_albums failed for %s of %s: %s", shelf, artist_name, err)
            return [dict(item) for item in preview]
        return _merge_artist_shelf(full or [], preview)

    @_cache_answers(
        ARTIST_CACHE_TTL, allow_expired_cache=True, cache_checksum=TRACK_CACHE_VERSION
    )
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get a list of most popular tracks for the given artist."""
        if prov_artist_id.startswith(UPLOAD_ARTIST_ID_PREFIX):
            # An upload artist's "top tracks" are simply their uploaded songs.
            if not self._authenticated:
                return []
            try:
                songs = await asyncio.to_thread(
                    self._ytmusic.get_library_upload_artist, prov_artist_id, 25
                )
            except Exception as err:  # noqa: BLE001 - degrade to an empty page
                self.logger.debug("get_library_upload_artist failed for %s: %s", prov_artist_id, err)
                raise _LookupFailed([]) from err
            tracks = []
            for song in songs or []:
                with suppress(InvalidDataError, KeyError, TypeError):
                    tracks.append(self._parse_upload_track(song))
            return tracks
        artist_obj = await self._fetch_artist_obj(prov_artist_id)
        if not artist_obj:
            return []
        songs = artist_obj.get("songs", {})
        if songs.get("browseId"):
            playlist_tracks = await self.get_playlist_tracks(songs["browseId"])
            if not playlist_tracks:
                # The artist page lists songs, so this stands in for a failed lookup.
                raise _LookupFailed([])
            return playlist_tracks[:25]
        return []

    # ------------------------------------------------------------------
    # Podcasts (issue #52)
    #
    # Works without an account: search, show detail and episode detail all
    # answer anonymously, and an episode is an ordinary YouTube video id, so the
    # existing stream path carries the audio with no new code.
    #
    # Library sync is deliberately absent. get_library_podcasts and
    # get_saved_episodes need auth, and declaring LIBRARY_PODCASTS without them
    # would have Music Assistant sync a library we cannot read, which is exactly
    # how issue #55 emptied people's libraries.
    # ------------------------------------------------------------------

    async def _fetch_podcast_obj(self, prov_podcast_id: str) -> dict[str, Any]:
        """Fetch a show, accepting either the bare or MPSP-prefixed id."""
        podcast_id = _strip_podcast_browse_prefix(prov_podcast_id)
        try:
            podcast_obj = await asyncio.to_thread(
                self._ytmusic.get_podcast, podcast_id, limit=PODCAST_EPISODE_LIMIT
            )
        except Exception as err:
            raise MediaNotFoundError(f"Podcast {prov_podcast_id} not found") from err
        if not podcast_obj:
            raise MediaNotFoundError(f"Podcast {prov_podcast_id} not found")
        return podcast_obj

    @use_cache(PODCAST_CACHE_TTL, allow_expired_cache=True)
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id."""
        podcast_id = _strip_podcast_browse_prefix(prov_podcast_id)
        podcast_obj = await self._fetch_podcast_obj(podcast_id)
        return self._parse_podcast(podcast_obj, podcast_id)

    async def get_podcast_episodes(
        self, prov_podcast_id: str
    ) -> AsyncGenerator[PodcastEpisode, None]:
        """Get the episodes of a podcast."""
        podcast_id = _strip_podcast_browse_prefix(prov_podcast_id)
        podcast_obj = await self._fetch_podcast_obj(podcast_id)
        podcast = self._parse_podcast(podcast_obj, podcast_id)
        for index, episode_obj in enumerate(podcast_obj.get("episodes") or [], start=1):
            with suppress(InvalidDataError, KeyError, TypeError):
                # "index" is None on every anonymous response measured, so the
                # enumeration order is the only ordering available. Episodes
                # come back newest first, which is the order a listener expects.
                position = episode_obj.get("index") or index
                yield self._parse_podcast_episode(episode_obj, podcast, position)

    @use_cache(PODCAST_CACHE_TTL, allow_expired_cache=True)
    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get a single podcast episode by its composite id."""
        podcast_id, video_id = _split_episode_id(prov_episode_id)
        if not video_id:
            raise MediaNotFoundError(f"Episode {prov_episode_id} not found")
        try:
            episode_obj = await asyncio.to_thread(self._ytmusic.get_episode, video_id)
        except Exception as err:
            raise MediaNotFoundError(f"Episode {prov_episode_id} not found") from err
        if not episode_obj:
            raise MediaNotFoundError(f"Episode {prov_episode_id} not found")
        # get_episode does not echo the video id back, and PodcastEpisode needs
        # it to build its own item_id, so put it back from what we were asked.
        episode_obj.setdefault("videoId", video_id)

        # A PodcastEpisode must carry a Podcast. The id we were given holds the
        # show, and the response names it too, so fall back to the response when
        # a caller hands us a bare video id.
        if not podcast_id:
            author = episode_obj.get("author")
            if isinstance(author, dict):
                podcast_id = _strip_podcast_browse_prefix(author.get("id") or "")
            podcast_id = podcast_id or _strip_podcast_browse_prefix(
                episode_obj.get("playlistId") or ""
            )
        podcast = await self._podcast_for_episode(podcast_id, episode_obj)
        return self._parse_podcast_episode(episode_obj, podcast)

    async def _podcast_for_episode(self, podcast_id: str, episode_obj: dict) -> Podcast:
        """Resolve the show an episode belongs to, degrading to a stub.

        A failed show lookup must not make the episode unplayable, so fall back
        to a minimal Podcast built from what the episode response already names.
        """
        if podcast_id:
            try:
                return await self.get_podcast(podcast_id)
            except Exception as err:  # noqa: BLE001 - a stub podcast still plays
                self.logger.debug(
                    "could not resolve podcast %s for episode: %s", podcast_id, err
                )
        author = episode_obj.get("author")
        name = author.get("name") if isinstance(author, dict) else None
        return self._parse_podcast(
            {"title": name or "Unknown Podcast"},
            podcast_id or episode_obj.get("playlistId") or "unknown",
        )

    @use_cache(
        PLAYLIST_TRACKS_CACHE_TTL,
        allow_expired_cache=True,
        cache_checksum=PLAYLIST_CACHE_VERSION,
    )
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        if prov_playlist_id == UPLOADS_PLAYLIST_ID:
            if not self._uploads_enabled:
                raise MediaNotFoundError(f"Playlist {prov_playlist_id} not found")
            return self._uploads_playlist()
        try:
            playlist_obj = await asyncio.to_thread(
                self._ytmusic.get_playlist, prov_playlist_id, limit=1
            )
            if not playlist_obj:
                raise MediaNotFoundError(f"Playlist {prov_playlist_id} not found")
            # Search rows hand us the browse form ("VLPL..."), while payloads
            # that do carry an id, the home feed and the library listing all
            # use the bare one. Strip it so a playlist keeps one id whichever
            # shape YouTube served; a "VL" id would never match the bare id
            # the library sync reports.
            return self._parse_playlist(
                playlist_obj, fallback_id=_strip_browse_prefix(prov_playlist_id)
            )
        except MediaNotFoundError:
            raise
        except Exception as err:  # noqa: BLE001 - degrade to the yt-dlp fallback
            if _is_private_playlist_id(prov_playlist_id):
                # No fallback exists for a private playlist, so this is the
                # only place the real error can surface. At debug level all a
                # user ever saw was yt-dlp's misleading "playlist does not
                # exist" (issue #82).
                self.logger.warning(
                    "could not read private playlist %s with the authenticated "
                    "session (%s: %s)",
                    prov_playlist_id,
                    type(err).__name__,
                    err,
                )
                raise MediaNotFoundError(
                    f"Playlist {prov_playlist_id} not found"
                ) from err
            # ytmusicapi requires auth for some playlist types, and raises a
            # KeyError outright on song radio, so fall back to yt-dlp.
            self.logger.debug(
                "ytmusicapi get_playlist failed for %s (%s: %s), using yt-dlp fallback",
                prov_playlist_id,
                type(err).__name__,
                err,
            )
            # Without a seed this builds the playlist?list=RD... URL YouTube
            # refuses, so a personal mix resolved to "not found" here even after
            # its tracks became reachable. Song radio survived only because its
            # seed is embedded in the id. Issue #47 follow-up.
            seed = await self._resolve_radio_seed(prov_playlist_id)
            return await self._get_playlist_via_ytdlp(prov_playlist_id, seed)

    async def _resolve_radio_seed(self, playlist_id: str) -> str | None:
        """Return a video id able to seed the watch URL for a radio id.

        Anything without the "RD" prefix returns None without a request. Song
        radio carries its seed in the id itself ("RD<videoId>"), so that costs
        nothing either. Everything else RD-prefixed carries no seed, and a watch
        URL cannot be built without one, so the seed has to come from the first
        track: one extra call to the endpoint that is willing to answer for
        these ids at all.

        Returns None on three paths besides the non-radio one: the request
        failed, the response held no track with a video id, or the response was
        not shaped as expected. Each is logged; the caller degrades to the plain
        URL form.
        """
        if not _is_radio_playlist_id(playlist_id):
            return None
        if seed := _radio_seed_video_id(playlist_id):
            return seed
        try:
            watch_playlist = await asyncio.to_thread(
                self._ytmusic.get_watch_playlist,
                playlistId=_strip_browse_prefix(playlist_id),
                # One track is all a seed needs; anything more is wasted work.
                limit=1,
            )
            # Inside the try on purpose. This runs from inside get_playlist's
            # own except block, so anything raised here would replace the error
            # being handled and skip the fallback entirely.
            for track_obj in (watch_playlist or {}).get("tracks") or []:
                if isinstance(track_obj, dict) and (video_id := track_obj.get("videoId")):
                    return video_id
        except Exception as err:  # noqa: BLE001 - no seed, caller degrades
            self.logger.warning(
                "could not read a seed track for mix %s: %s", playlist_id, err
            )
            return None
        self.logger.warning(
            "mix %s returned no seed track, so its details cannot be fetched",
            playlist_id,
        )
        return None

    async def _get_radio_playlist_tracks(self, playlist_id: str) -> list[Track] | None:
        """Return the tracks of a personal mix or song radio.

        The watch/radio endpoint is what YouTube Music itself uses for these,
        and for song radio it is the only thing that answers at all:
        ``get_playlist`` raises a KeyError on the response shape and the yt-dlp
        fallback behind it cannot open them either, so before this existed they
        resolved to zero tracks and playback had nothing to start (issue #47).

        Not for editorial ``RDCLAK5uy_`` playlists. This endpoint will answer
        for those too, but only with a queue's worth, so they keep the ordinary
        path and its full track list. See ``_is_watch_only_playlist_id``.

        ``None`` means there is nothing to show, so the caller may try its
        ordinary playlist fallback.
        """
        bare_id = _strip_browse_prefix(playlist_id)
        try:
            watch_playlist = await asyncio.to_thread(
                self._ytmusic.get_watch_playlist,
                playlistId=bare_id,
                limit=RADIO_PLAYLIST_LIMIT,
            )
        except Exception as err:  # noqa: BLE001 - any failure means "no tracks"
            self.logger.warning(
                "get_watch_playlist failed for mix %s: %s", playlist_id, err
            )
            return None

        tracks_raw = (watch_playlist or {}).get("tracks") or []
        if not tracks_raw:
            self.logger.warning(
                "mix %s returned no usable tracks (0 raw entries)", playlist_id
            )
            return None
        parse_items = tracks_raw
        if self._prefer_official_audio:
            parse_items = await self._resolve_preferred_audio_batch(tracks_raw)
        result = []
        for index, track_obj in enumerate(parse_items, 1):
            with suppress(InvalidDataError, KeyError, TypeError):
                track = self._parse_track(_normalize_watch_track(track_obj))
                if track:
                    track.position = index
                    result.append(track)
        if not result:
            self.logger.warning(
                "mix %s returned no usable tracks (%d raw entries)",
                playlist_id,
                len(tracks_raw),
            )
        result = self._drop_ai_tracks(result, f"mix {playlist_id}")
        return result or None

    @_cache_answers(
        PLAYLIST_TRACKS_CACHE_TTL,
        allow_expired_cache=True,
        cache_checksum=PLAYLIST_CACHE_VERSION,
    )
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return playlist tracks for the given playlist id.

        Cached, and the reason is the opposite of what it looks like. Nothing
        here was ever cached, so every browse of a mix re-rolled it: the watch
        endpoint hands back a freshly generated list on each call, measured at
        147 tracks with no overlap between two consecutive requests. A list
        that changes every time you look at it is not a playlist, and it also
        meant a request to YouTube for every render.

        The three-hour window makes a mix stable enough to read, and Music
        Assistant bypasses it where freshness actually matters: playback and
        refill pass ``force_refresh``, which sets the bypass context variable
        ``use_cache`` honours, so a dynamic playlist still yields new tracks
        when it is played rather than browsed. ``allow_expired_cache`` serves
        the stale list immediately and refreshes behind it, so an expiry never
        shows up as a spinner. Matches the official ytmusic provider. See
        issue #56.
        """
        if page > 0:
            return []
        if prov_playlist_id == UPLOADS_PLAYLIST_ID:
            return await self._get_uploads_playlist_tracks()
        # Only ids that nothing else will answer for go to the radio endpoint
        # first. Editorial RDCLAK5uy_ playlists are deliberately excluded: the
        # watch endpoint does answer for them, so routing them here looked
        # right, but it stops at a queue's length and silently drops the rest
        # of the playlist ("'80s Pop": 200 tracks the ordinary way, 101 this
        # way). Falling through on an empty result keeps the old behaviour
        # available for anything RD-prefixed that reads as an ordinary
        # playlist after all.
        watch_first = _is_watch_only_playlist_id(prov_playlist_id)
        # A mix is normally swapped on the radio endpoint, so for one this only
        # matters when that endpoint failed and the fallbacks below answer.
        prefer_atv = self._prefer_official_audio and (
            watch_first or _is_editorial_playlist_id(prov_playlist_id)
        )
        if watch_first:
            radio_tracks = await self._get_radio_playlist_tracks(prov_playlist_id)
            if radio_tracks is not None:
                return radio_tracks
        try:
            watch_hints: dict[str, dict[str, Any]] = {}
            # No hints for a mix: they come from the endpoint that just failed.
            if prefer_atv and not watch_first:
                playlist_obj, watch_hints = await asyncio.gather(
                    asyncio.to_thread(
                        self._ytmusic.get_playlist, prov_playlist_id, limit=None
                    ),
                    self._editorial_watch_hints(prov_playlist_id),
                )
            else:
                playlist_obj = await asyncio.to_thread(
                    self._ytmusic.get_playlist, prov_playlist_id, limit=None
                )
            if not playlist_obj or "tracks" not in playlist_obj:
                raise ValueError("No tracks in playlist response")
            tracks_raw = playlist_obj["tracks"] or []
            parse_items = tracks_raw
            if prefer_atv:
                parse_items = await self._resolve_preferred_audio_batch(
                    [
                        _apply_watch_hint(track_obj, watch_hints)
                        for track_obj in tracks_raw
                        if isinstance(track_obj, dict)
                    ]
                )
            # One place per listed entry, None where YouTube Music cannot play it.
            listed: list[Track | None] = [None] * len(parse_items)
            for index, track_obj in enumerate(parse_items):
                if not track_obj.get("isAvailable", True):
                    continue
                with suppress(InvalidDataError, KeyError, TypeError):
                    parse_obj = (
                        _normalize_watch_track(track_obj)
                        if prefer_atv
                        else track_obj
                    )
                    listed[index] = self._parse_track(parse_obj)
            result = [track for track in listed if track]
            expected_count = self._parse_playlist_track_count(playlist_obj)
            # Private playlists never take the fill-the-gap fallback: yt-dlp
            # cannot see them, and the undercount test is chronically true for
            # "LM" because YouTube's reported count includes unavailable
            # entries, so every liked-songs fetch warned about a "missing"
            # playlist that was read just fine (issue #82).
            #
            # "Nothing parsed" counts as empty, whatever the raw list holds.
            # YouTube Music can list every entry of a playlist greyed out
            # (videoId None, isAvailable False) while youtube.com plays the
            # same videos: all 42 episodes of the playlist in issue #103. The
            # raw count then matches trackCount, so the undercount test alone
            # never fired and the playlist stayed empty.
            if not _is_private_playlist_id(prov_playlist_id) and (
                not result
                or (expected_count is not None and len(tracks_raw) < expected_count)
            ):
                # A radio id cannot be opened without a seed video. When we
                # already parsed a track, hand its id over so the fallback has
                # a usable URL instead of a guaranteed failure.
                seed = _split_track_id(result[0].item_id)[0] if result else None
                if prefer_atv:
                    ytdlp_result = await self._get_playlist_tracks_via_ytdlp(
                        prov_playlist_id, seed, prefer_atv=True
                    )
                else:
                    ytdlp_result = await self._get_playlist_tracks_via_ytdlp(
                        prov_playlist_id, seed
                    )
                if not _is_radio_playlist_id(prov_playlist_id):
                    listed = self._resolve_greyed_out(parse_items, listed, ytdlp_result)
                    result = self._merge_playlist_track_results(listed, ytdlp_result)
                # yt-dlp opens a radio id as a queue in an order of its own, so that one is
                # only used when it has more.
                elif len(ytdlp_result) > len(result):
                    result = self._merge_playlist_track_results(listed, ytdlp_result)
            # yt-dlp cannot read a private playlist, nor open a radio id as a playlist page.
            elif not (
                _is_private_playlist_id(prov_playlist_id)
                or _is_radio_playlist_id(prov_playlist_id)
                or playlist_obj.get("privacy") == "PRIVATE"
            ) and any(map(_greyed_out_video_id, parse_items)):
                shown = await self._get_playlist_tracks_via_ytdlp(prov_playlist_id)
                listed = self._resolve_greyed_out(parse_items, listed, shown)
                result = [track for track in listed if track]
            # Music Assistant 2.11 sorts a playlist by position.
            for index, track in enumerate(result, 1):
                track.position = index
            await self._attach_album_years(result)
            return result
        except (MediaNotFoundError, UnplayableMediaError):
            raise
        except Exception as err:  # noqa: BLE001 - degrade to the yt-dlp fallback
            if _is_private_playlist_id(prov_playlist_id):
                # yt-dlp cannot read a private playlist, so degrading would
                # return an empty list, and the cache decorator would then
                # store that emptiness over the last good listing. Re-raise
                # instead: nothing is cached on an exception, so the
                # stale-while-revalidate cache keeps serving the previous
                # listing, and the real error reaches the log at a level the
                # user can see (issue #82).
                self.logger.warning(
                    "could not read private playlist %s with the authenticated "
                    "session (%s: %s)",
                    prov_playlist_id,
                    type(err).__name__,
                    err,
                )
                raise
            # ytmusicapi requires auth for some playlist types, and raises a
            # KeyError outright on song radio, so a fallback here is expected.
            # Include the error: without it this line cannot tell an
            # auth problem apart from an unparseable response.
            self.logger.debug(
                "ytmusicapi get_playlist_tracks failed for %s (%s: %s), using yt-dlp fallback",
                prov_playlist_id,
                type(err).__name__,
                err,
            )
            # An RD id that is not watch-only got here without trying the radio
            # endpoint, and an editorial playlist the ordinary path could not
            # read may still answer there. Watch-only ids already tried it
            # above, so this never repeats that call.
            if not watch_first and _is_radio_playlist_id(prov_playlist_id):
                radio_tracks = await self._get_radio_playlist_tracks(prov_playlist_id)
                if radio_tracks is not None:
                    return radio_tracks
            if prefer_atv:
                tracks = await self._get_playlist_tracks_via_ytdlp(
                    prov_playlist_id, prefer_atv=True
                )
            else:
                tracks = await self._get_playlist_tracks_via_ytdlp(prov_playlist_id)
            if not tracks:
                raise _LookupFailed([]) from err
            return tracks

    async def _editorial_watch_hints(self, playlist_id: str) -> dict[str, dict[str, Any]]:
        """Map video id to its watch-queue entry for an editorial playlist.

        ``get_playlist`` items carry no counterpart, so every music video would
        otherwise need its own Songs search and verification. The watch queue
        for the same playlist does carry them, for up to a queue's worth of
        tracks, in a handful of requests. Any failure just means no hints.
        """
        try:
            watch_playlist = await asyncio.to_thread(
                self._ytmusic.get_watch_playlist,
                playlistId=_strip_browse_prefix(playlist_id),
                limit=RADIO_PLAYLIST_LIMIT,
            )
            hints: dict[str, dict[str, Any]] = {}
            for item in (watch_playlist or {}).get("tracks") or []:
                if isinstance(item, dict) and (video_id := item.get("videoId")):
                    hints.setdefault(str(video_id), item)
            return hints
        except Exception as err:  # noqa: BLE001 - hints are only a shortcut
            self.logger.debug("no watch hints for playlist %s: %s", playlist_id, err)
            return {}

    @staticmethod
    def _parse_playlist_track_count(playlist_obj: dict) -> int | None:
        """Return the playlist's reported track count when ytmusicapi exposes it."""
        raw_count = playlist_obj.get("trackCount") or playlist_obj.get("count")
        if raw_count is None:
            return None
        if isinstance(raw_count, int):
            return raw_count
        if isinstance(raw_count, str):
            if match := re.search(r"\d+", raw_count.replace(",", "")):
                return int(match.group(0))
        return None

    def _resolve_greyed_out(
        self,
        entries: list[dict[str, Any]],
        listed: list[Track | None],
        shown: list[Track],
    ) -> list[Track | None]:
        """Fill in or drop the entries YouTube Music greys out, by whether they can be played.

        ``listed`` holds None in their places. ``shown`` is yt-dlp's list of the same
        playlist, without the videos that cannot be played from here.
        """
        playable = {track.item_id for track in shown}
        resolved: list[Track | None] = []
        for entry, track in zip(entries, listed, strict=True):
            if video_id := _greyed_out_video_id(entry):
                if video_id not in playable:
                    continue
                with suppress(InvalidDataError, KeyError, TypeError):
                    track = self._parse_track(
                        {**entry, "videoId": video_id, "isAvailable": True}
                    )
            resolved.append(track)
        return resolved

    @staticmethod
    def _merge_playlist_track_results(
        listed: list[Track | None], fallback: list[Track]
    ) -> list[Track]:
        """Fill the gaps in YouTube Music's list of a playlist from yt-dlp's list.

        ``listed`` has None for each entry YouTube Music cannot play. Both lists keep
        the playlist's order, so this works like a diff. Going by video id alone listed
        a song twice whenever YouTube Music plays it under another id than the playlist
        holds. Where both lists have equally many entries between two shared videos,
        those count as the same songs.
        """
        # YouTube Music also swaps in videos that are elsewhere in the playlist, so only
        # a video that each list has once shows where the two line up.
        count = Counter(track.item_id for track in (*listed, *fallback) if track)
        shared = [
            track.item_id if track and count[track.item_id] == 2 else None
            for track in listed
        ]
        diff = SequenceMatcher(None, shared, [track.item_id for track in fallback])
        merged: list[Track] = []
        for _, start, end, fallback_start, fallback_end in diff.get_opcodes():
            ours = listed[start:end]
            theirs = fallback[fallback_start:fallback_end]
            if len(ours) == len(theirs):
                merged.extend(
                    track or filler for track, filler in zip(ours, theirs, strict=True)
                )
            else:
                # YouTube Music leaves out shorts, and yt-dlp the blocked videos YouTube
                # Music plays under another id. Nothing shows which of these entries is
                # the extra one, so use the list with more to play.
                merged.extend(max([track for track in ours if track], theirs, key=len))
        return merged

    @staticmethod
    def _yt_playlist_url(playlist_id: str, seed_video_id: str | None = None) -> str:
        """Build the youtube.com URL yt-dlp needs for this playlist id.

        Radio ids need the watch form. ``playlist?list=RD...`` is rejected by
        YouTube with "This playlist type is unviewable", so a mix requested that
        way yields nothing at all (issue #47). The watch form needs a seed video
        id: song radio embeds one, and for a curated mix the caller passes the
        first track it already knows about.

        A radio id with no seed still falls through to the plain form. It will
        fail, but the caller now logs that failure rather than discarding it.
        """
        bare_id = _strip_browse_prefix(playlist_id)
        if bare_id.startswith(_YT_RADIO_PREFIX):
            seed = seed_video_id or _radio_seed_video_id(playlist_id)
            if seed:
                return f"https://www.youtube.com/watch?v={seed}&list={bare_id}"
        return f"https://www.youtube.com/playlist?list={bare_id}"

    async def _get_playlist_via_ytdlp(
        self, playlist_id: str, seed_video_id: str | None = None
    ) -> Playlist:
        """Get playlist metadata via yt-dlp flat extraction (no auth required).

        ``seed_video_id`` mirrors ``_get_playlist_tracks_via_ytdlp``: a radio id
        can only be opened through a watch URL, and a curated mix carries no
        seed of its own, so the caller supplies one. See ``_yt_playlist_url``.
        """

        def _extract() -> dict | None:
            if self._yt_dlp_module is None:
                self._yt_dlp_module = importlib.import_module("yt_dlp")
            yt_dlp = self._yt_dlp_module
            url = self._yt_playlist_url(playlist_id, seed_video_id)
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": "in_playlist",
                "playlistend": 1,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                try:
                    return ydl.extract_info(url, download=False)
                except Exception as err:  # noqa: BLE001 - reported, then degraded
                    # Never swallow this silently. yt-dlp is built quiet, its
                    # logger is pinned to WARNING, and this used to discard the
                    # error too, so a failure here produced no log line
                    # anywhere. That is why issue #47 was unreportable: the
                    # user saw a stall with an empty log.
                    self.logger.warning(
                        "yt-dlp could not read playlist %s (%s): %s",
                        playlist_id,
                        url,
                        err,
                    )
                    return None

        info = await asyncio.to_thread(_extract)
        if not info:
            raise MediaNotFoundError(f"Playlist {playlist_id} not found")

        playlist = Playlist(
            item_id=playlist_id,
            provider=self.instance_id,
            name=info.get("title") or info.get("playlist_title") or playlist_id,
            provider_mappings={
                ProviderMapping(
                    item_id=playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/playlist?list={playlist_id}",
                )
            },
            is_editable=False,
        )
        playlist.owner = info.get("uploader") or info.get("channel") or self.name
        if thumbnails := info.get("thumbnails"):
            playlist.metadata.images = self._parse_thumbnails(thumbnails)
        return playlist

    async def _get_playlist_tracks_via_ytdlp(
        self,
        playlist_id: str,
        seed_video_id: str | None = None,
        *,
        prefer_atv: bool = False,
    ) -> list[Track]:
        """Get playlist tracks via yt-dlp flat extraction (no auth required).

        ``seed_video_id`` is only meaningful for radio ids, which cannot be
        opened without one. Callers that already hold a track from the mix
        should pass it; see ``_yt_playlist_url``.

        Leaves out the videos that cannot be played from here, as youtube.com does by
        default. yt-dlp asks for them too unless told not to.
        """

        def _extract() -> dict | None:
            if self._yt_dlp_module is None:
                self._yt_dlp_module = importlib.import_module("yt_dlp")
            yt_dlp = self._yt_dlp_module
            url = self._yt_playlist_url(playlist_id, seed_video_id)
            ydl_opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "compat_opts": {"no-youtube-unavailable-videos"},
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                try:
                    return ydl.extract_info(url, download=False)
                except Exception as err:  # noqa: BLE001 - reported, then degraded
                    # See the note in _get_playlist_via_ytdlp: this swallow is
                    # the reason a broken mix produced an empty log (issue #47).
                    self.logger.warning(
                        "yt-dlp could not read tracks for playlist %s (%s): %s",
                        playlist_id,
                        url,
                        err,
                    )
                    return None

        info = await asyncio.to_thread(_extract)
        if not info or not info.get("entries"):
            return []

        # yt-dlp also lists deleted and private videos, and they showed up as tracks
        # that can never play. So did members-only videos: catalog playback is
        # anonymous, which shuts out paying members too.
        entries = [
            entry
            for entry in info["entries"]
            if entry
            and entry.get("id")
            and entry.get("title") not in _YTDLP_DEAD_VIDEO_TITLES
            and entry.get("availability") != "subscriber_only"
        ]
        raw_tracks: list[tuple[int, dict[str, Any]]] = []
        for index, entry in enumerate(entries, 1):
            duration_val = entry.get("duration")
            track_obj = {
                "videoId": entry["id"],
                "title": entry["title"],
                "duration": int(duration_val) if duration_val is not None else None,
                "artists": [
                    {
                        "name": entry.get("uploader") or entry.get("channel") or "Unknown",
                        "id": None,
                    }
                ],
                "thumbnails": entry.get("thumbnails") or [],
                "isAvailable": True,
            }
            # Remove None duration so _parse_track doesn't choke on it.
            if track_obj["duration"] is None:
                del track_obj["duration"]
            raw_tracks.append((index, track_obj))

        if prefer_atv:
            resolved = await self._resolve_preferred_audio_batch(
                [track_obj for _, track_obj in raw_tracks], raw_titles=True
            )
            raw_tracks = [
                (index, _normalize_watch_track(track_obj))
                for index, track_obj in enumerate(resolved, 1)
            ]

        result = []
        for index, track_obj in raw_tracks:
            try:
                track = self._parse_track(track_obj)
                if track:
                    track.position = index
                    result.append(track)
            except (InvalidDataError, KeyError, TypeError):
                pass
        return result

    @_cache_answers(SIMILAR_TRACKS_CACHE_TTL, allow_expired_cache=True)
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Return a dynamic list of tracks based on the provided track (song radio).

        ``prov_track_id`` may carry a trim window (``VIDEOID@start-end``); only
        the bare video id is meaningful to YTM, so strip it before the call.
        """
        video_id, _, _ = _split_track_id(prov_track_id)
        try:
            watch_playlist = await asyncio.to_thread(
                self._ytmusic.get_watch_playlist,
                videoId=video_id,
                limit=limit,
            )
        except Exception as err:  # noqa: BLE001
            # ytmusicapi can raise (e.g. KeyError 'endpoint') when the watch-playlist
            # response lacks the expected navigation structure. Degrade to an empty
            # radio list rather than failing the whole play_media command.
            #
            # Warning, not debug: this is the same endpoint and the same failure
            # the mix path reports, and radio mode going quiet with nothing in
            # the log at default level is exactly what made issue #47 take
            # months to pin down.
            self.logger.warning("get_watch_playlist failed for %s: %s", video_id, err)
            raise _LookupFailed([]) from err
        if not watch_playlist or "tracks" not in watch_playlist:
            return []
        tracks_raw = watch_playlist["tracks"]
        if self._prefer_official_audio:
            tracks_raw = await self._resolve_preferred_audio_batch(tracks_raw)
        tracks = []
        for track_obj in tracks_raw:
            with suppress(InvalidDataError, KeyError, TypeError):
                # Same reshaping as the mix path: this endpoint reports duration
                # as a clock string and artwork under a differently named key.
                track = self._parse_track(_normalize_watch_track(track_obj))
                if track:
                    tracks.append(track)
        return self._drop_ai_tracks(tracks, f"song radio for {video_id}")

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return stream details for the given track or podcast episode.

        ``item_id`` may carry a trim window (``VIDEOID@start-end``): the bare
        video id is used to resolve the stream, and ffmpeg input args trim the
        audio to that window so unwanted intros/outros (e.g. end-card audio)
        don't play.

        A podcast episode is addressed as ``PODCASTID|VIDEOID`` (issue #52).
        Once the show is stripped off, an episode is an ordinary YouTube video
        and resolves down exactly the same path as a track.
        """
        # Strip into a separate name, never over item_id: Music Assistant
        # correlates the returned StreamDetails back to the queue item by the id
        # it asked for, so handing back the bare video id would break that link.
        stream_id = item_id
        if media_type == MediaType.PODCAST_EPISODE or PODCAST_EPISODE_SPLITTER in item_id:
            _, stream_id = _split_episode_id(item_id)
        video_id, start, end = _split_track_id(stream_id)
        if (
            self._fast_song_start
            and media_type == MediaType.TRACK
            and start is None
            and end is None
            and video_id not in self._uploads_by_video
            and time.monotonic() >= self._cookie_playback_until
        ):
            if fast_details := await self._try_fast_stream_details(item_id, video_id):
                if self._report_history:
                    # Same marking as the usual path below.
                    self._history_streamed[video_id] = time.monotonic()
                return fast_details
        stream_format = await self._get_stream_format(video_id)
        self.logger.debug(
            "Resolved stream format '%s' for track %s", stream_format.get("format"), video_id
        )
        if self._report_history:
            # on_played starts a history playback only for a track streamed here.
            self._history_streamed[video_id] = time.monotonic()

        # Sit out any pre-roll ad window first (issue #51). Ahead of the
        # expiration maths below, so the TTL we report is measured from the
        # moment Music Assistant actually receives the URL rather than from
        # before the wait.
        await self._sit_out_preroll(stream_format, video_id)

        url = stream_format["url"]
        expiration = DEFAULT_STREAM_URL_EXPIRATION
        if parsed := parse_qs(urlparse(url).query):
            if expire_ts := parsed.get("expire", [None])[0]:
                expiration = int(expire_ts) - int(time.time())

        audio_ext = stream_format.get("audio_ext") or stream_format.get("ext", "m4a")
        content_type = ContentType.try_parse(audio_ext)
        if content_type == ContentType.UNKNOWN:
            # Music Assistant's ContentType knows codecs but not every container:
            # it has no WEBM member, so an Opus stream reports as "?" if we hand it
            # the container. Fall back to the codec, which it does understand. Only
            # on the unknown path, so m4a keeps reporting as M4A rather than MP4A.
            if acodec := stream_format.get("acodec"):
                content_type = ContentType.try_parse(acodec)
        stream_details = StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=content_type,
            ),
            # CUSTOM rather than HTTP: googlevideo now refuses unbounded
            # fetches (see STREAM_CHUNK_SIZE), so ffmpeg cannot open this URL
            # itself. Music Assistant instead pulls the bytes through
            # get_audio_stream below.
            stream_type=StreamType.CUSTOM,
            # Unused for CUSTOM playback, but Music Assistant's logging and the
            # live canary both read the resolved URL from here.
            path=url,
            # False on purpose: with can_seek=False Music Assistant hands the
            # seek offset to ffmpeg, which decodes and discards up to it. Seeking
            # at this layer would mean starting the fetch at a byte offset, and a
            # WebM/MP4 stream without its byte-0 headers is unparseable.
            can_seek=False,
            allow_seek=True,
            expiration=expiration,
            data={
                "url": url,
                # yt-dlp's per-format headers (User-Agent etc.), sent on every
                # chunk so the fetch looks like the client that minted the URL.
                "headers": dict(stream_format.get("http_headers") or {}),
                # The bare id, so get_audio_stream can resolve a fresh URL when
                # this one stops serving partway (MAX_STREAM_URL_REFRESHES).
                "video_id": video_id,
            },
        )
        if channels := stream_format.get("audio_channels"):
            with suppress(ValueError, TypeError):
                stream_details.audio_format.channels = int(channels)
        if sample_rate := stream_format.get("asr"):
            with suppress(ValueError, TypeError):
                stream_details.audio_format.sample_rate = int(sample_rate)
        # Report the bitrate yt-dlp already told us. Without this the provider
        # never sets one, ffmpeg cannot recover it from a WebM/Opus stream, and
        # the UI shows nothing — which is why issue #41 went unnoticed for so
        # long: the number that would have exposed it was never displayed.
        if (abr := stream_format.get("abr")) is not None:
            with suppress(ValueError, TypeError):
                stream_details.audio_format.bit_rate = int(float(abr))

        # Apply the trim window via ffmpeg input args. -ss as an *input* option
        # seeks before decoding (fast & accurate enough for audio); -t bounds the
        # output duration relative to that seek, so it's computed as end-start.
        if start is not None or end is not None:
            trim_args: list[str] = []
            if start:
                trim_args += ["-ss", str(start)]
            if end is not None:
                duration = end - (start or 0)
                if duration > 0:
                    trim_args += ["-t", str(duration)]
            if trim_args:
                stream_details.extra_input_args = [
                    *getattr(stream_details, "extra_input_args", []),
                    *trim_args,
                ]
                # Report the trimmed length so the progress bar is correct.
                if end is not None:
                    stream_details.duration = end - (start or 0)
        return stream_details

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes, None]:
        """Stream the resolved audio in bounded-range chunks.

        googlevideo enforces *bounded* Range requests on these URLs: no Range
        header or an open-ended ``bytes=0-`` answers 403, ``bytes=0-N`` answers
        206 from the same URL (see STREAM_CHUNK_SIZE). ffmpeg only opens URLs
        the unbounded way, so the provider fetches the bytes itself, the same
        way YouTube's own clients and yt-dlp do, and hands them down the pipe.

        ``seek_position`` is part of the MusicProvider signature but always
        arrives as 0 here: ``can_seek`` is False, so Music Assistant seeks by
        decoding and discarding on its side of the pipe. That is deliberate; a
        byte-offset start would drop the container headers that live at byte 0
        and hand ffmpeg an unparseable stream.

        The end of the file is detected two ways: the total from the first
        response's ``Content-Range``, and a chunk answering with fewer bytes
        than asked for. The second also covers a server that ignores the range
        and answers 200 with the whole body.

        A URL that stops serving partway, refusing even a range at
        STREAM_CHUNK_FLOOR, is swapped for a freshly resolved URL to the same
        file, and the stream carries on from the same byte. See
        MAX_STREAM_URL_REFRESHES.
        """
        del seek_position  # always 0, see docstring
        data = streamdetails.data if isinstance(streamdetails.data, dict) else {}
        url = data.get("url") or streamdetails.path
        base_headers: dict[str, str] = dict(data.get("headers") or {})
        chunk_size = STREAM_CHUNK_SIZE
        pos = 0
        total: int | None = None
        # Fresh URLs resolved since the stream last moved forward.
        refreshes = 0
        while total is None or pos < total:
            end = pos + chunk_size - 1
            if total is not None:
                end = min(end, total - 1)
            headers = {**base_headers, "Range": f"bytes={pos}-{end}"}
            received = 0
            async with self.mass.http_session.get(url, headers=headers) as response:
                refused = response.status == 403
                # googlevideo caps the range size and the cap has already
                # moved once (10 MiB worked, then didn't). Nothing has been
                # yielded for this request, so retrying the same position with
                # a smaller ask is safe; only when the floor still 403s is the
                # URL itself the problem.
                if refused and chunk_size > STREAM_CHUNK_FLOOR:
                    chunk_size = max(chunk_size // 2, STREAM_CHUNK_FLOOR)
                    self.logger.debug(
                        "403 for a %d-byte range on %s; retrying bytes %d- "
                        "with %d-byte chunks",
                        end - pos + 1,
                        streamdetails.item_id,
                        pos,
                        chunk_size,
                    )
                    continue
                if response.status == 416:
                    # Asked past the end of the file: a Content-Range total
                    # that overstated the size. Everything real was streamed.
                    return
                if not refused:
                    response.raise_for_status()
                    if total is None and response.status == 206:
                        total = _content_range_total(response.headers.get("Content-Range"))
                    async for part in response.content.iter_chunked(STREAM_YIELD_SIZE):
                        received += len(part)
                        yield part
            if refused:
                # The URL itself has stopped serving, most likely the partway
                # cap described at MAX_STREAM_URL_REFRESHES. Handled outside
                # the response block so the connection is released before the
                # extraction, which takes seconds.
                if refreshes >= MAX_STREAM_URL_REFRESHES or not data.get("video_id"):
                    # Name the position: a 403 at byte 0 and a 403 mid-track
                    # are different bugs.
                    in_a_row = f", on {refreshes + 1} urls in a row" if refreshes else ""
                    raise UnplayableMediaError(
                        f"googlevideo answered 403 at bytes {pos}-{end} for "
                        f"{streamdetails.item_id} even at the "
                        f"{STREAM_CHUNK_FLOOR}-byte floor{in_a_row}"
                    )
                refreshes += 1
                url, base_headers = await self._fresh_stream_url(
                    streamdetails, url, pos, refreshes
                )
                chunk_size = STREAM_CHUNK_SIZE
                continue
            if received:
                refreshes = 0
            if response.status == 200:
                # The server ignored the Range header and the whole body just
                # streamed out in one response. Asking again would replay it.
                return
            if received < (end - pos + 1):
                # Short answer: either the file ended inside this chunk, or
                # the connection dropped mid-chunk. Content-Range tells the
                # two apart; without one, short can only be treated as done.
                if total is None or pos + received >= total:
                    return
                # Truncated read. Resume from what actually arrived rather
                # than skipping the gap.
                pos += received
                continue
            pos = end + 1

    async def _fresh_stream_url(
        self, streamdetails: StreamDetails, stale_url: str, pos: int, attempt: int
    ) -> tuple[str, dict[str, str]]:
        """Resolve a new URL for a stream whose URL stopped serving at ``pos``.

        get_audio_stream carries on at ``pos`` on the new URL. That is only
        sound when both URLs serve the very same file, so the encode has to
        match (_stream_encode); a mismatch raises instead, because splicing two
        different files would decode as noise from that byte on.

        The new URL is also written back onto ``streamdetails``. Music
        Assistant serves a seek by streaming the same StreamDetails again from
        byte 0, and that restart should begin on the URL that works.
        """
        data = streamdetails.data
        video_id = data["video_id"]
        self.logger.debug(
            "Stream url for %s stopped serving at byte %d; resolving a fresh one "
            "(attempt %d of %d)",
            streamdetails.item_id,
            pos,
            attempt,
            MAX_STREAM_URL_REFRESHES,
        )
        stream_format = await self._get_stream_format(video_id)
        url = stream_format["url"]
        stale_encode = _stream_encode(stale_url)
        fresh_encode = _stream_encode(url)
        if stale_encode is None or fresh_encode != stale_encode:
            raise UnplayableMediaError(
                f"the stream url for {streamdetails.item_id} stopped serving at "
                f"byte {pos}, and the fresh one serves a different file "
                f"(itag, clen, lmt: {fresh_encode} instead of {stale_encode}), "
                "so playback cannot resume on it"
            )
        await self._sit_out_preroll(stream_format, video_id)
        headers = dict(stream_format.get("http_headers") or {})
        data["url"] = url
        data["headers"] = headers
        return url, headers

    async def _sit_out_preroll(self, stream_format: dict[str, Any], video_id: str) -> None:
        """Hold a freshly resolved URL back until its pre-roll ad window is over.

        Fetching inside the window returns 403 (issue #51), so this runs for
        the URL a track starts on and for every replacement get_audio_stream
        resolves while it plays.
        """
        if not self._preroll_supported:
            return
        wait = _preroll_wait_seconds(stream_format)
        if not wait:
            return
        if wait > MAX_PREROLL_WAIT:
            self.logger.warning(
                "Track %s reports a %.0fs pre-roll window, beyond the %.0fs "
                "we are willing to hold playback for. Handing the url over "
                "now; it will most likely be refused with a 403 and the "
                "track skipped.",
                video_id,
                wait,
                MAX_PREROLL_WAIT,
            )
            return
        self.logger.debug(
            "Waiting %.1fs for the pre-roll ad window on track %s before "
            "handing over the stream url",
            wait,
            video_id,
        )
        await asyncio.sleep(wait)

    # ------------------------------------------------------------------
    # Library methods (require authentication)
    # ------------------------------------------------------------------

    def _is_auth_lapse(self, err: Exception) -> bool:
        """Return True if the error looks like an expired or invalid cookie."""
        return bool(AUTH_LAPSE_ERROR_PATTERN.search(str(err)))

    def _probe_session_alive(self) -> bool | None:
        """Best-effort check that the ytmusicapi session is still authenticated.

        Returns True if the probe succeeded with account data, False if it
        responded in a logged-out shape or raised an auth-lapse error, and
        None if the probe is undetermined (method missing, transient error).
        See issue #10 — used to detect partial-auth HTTP 200 responses that
        ytmusicapi unwraps to [] for library calls.
        """
        if not self._ytmusic:
            return None
        probe = getattr(self._ytmusic, "get_account_info", None)
        if probe is None:
            return None
        try:
            info = probe()
        except Exception as err:
            return False if self._is_auth_lapse(err) else None
        if isinstance(info, dict) and not info.get("accountName"):
            return False
        return True

    def _record_library_count(self, category: str, count: int) -> bool:
        """Track per-category populated state; return True if previously populated."""
        # handle_async_init seeds this, but guard anyway: the attribute is
        # deliberately not a class-level default (that would share one dict
        # across instances), so any path reaching a library call without a
        # full init would otherwise hit AttributeError.
        if not hasattr(self, "_library_seen_nonempty"):
            self._library_seen_nonempty = {}
        prev = self._library_seen_nonempty.get(category, False)
        if count > 0:
            self._library_seen_nonempty[category] = True
        return prev

    async def _require_library_auth(self, category: str) -> None:
        """Fail a library sync we cannot vouch for, rather than reporting it empty.

        Music Assistant treats a completed sync as authoritative. Anything it
        previously held for this provider and did not see this round is dropped
        from the library, and any item left with no provider claiming it is
        unfavourited (``sync_library`` in its ``MusicProvider`` base). So
        yielding nothing is not a neutral "no data": it is an instruction to
        delete.

        The provider declares the library features unconditionally at setup, so
        a failed or lapsed cookie does not stop Music Assistant asking. Before
        this guard the library methods answered that question with a silent
        early return, which is why a cookie going stale emptied someone's
        favourites rather than just failing to refresh them. Issue #55.

        Genuinely anonymous instances are exempt: they have no library, never
        had one, and nothing of theirs is waiting to be deleted.
        """
        if self._authenticated:
            return
        auth_type = (self.config.get_value(CONF_AUTH_TYPE) if self.config else None) or (
            AUTH_TYPE_NONE
        )
        if auth_type != AUTH_TYPE_COOKIE:
            return
        err = RuntimeError(
            "Cookie authentication is configured but not active, so the library "
            "cannot be read. Failing this sync on purpose: reporting an empty "
            "library would make Music Assistant delete the items it already has "
            "(issue #55). Refresh the cookie on the provider config page."
        )
        self._warn_library_error(f"get_library_{category}", err)
        raise err

    async def _guard_partial_auth_empty(self, category: str, count: int) -> None:
        """Raise on a suspected partial-auth empty sync to preserve MA's library.

        Fires whenever a sync comes back empty and a side-channel probe confirms
        the session is no longer authenticated.

        It used to also require the category to have been seen populated earlier
        in this process. That state lives in ``_library_seen_nonempty``, which is
        in memory and reset by ``handle_async_init``, so after any restart every
        category read as "never populated" and the guard returned before probing
        anything. A lapsed cookie plus a restart therefore looked exactly like a
        genuinely empty library, which is the shape of issue #55. The probe is
        one request and only runs when a sync returned nothing, which is rare
        enough that its cost is irrelevant next to wiping someone's library.
        """
        self._record_library_count(category, count)
        if count > 0:
            # A populated answer is proof the session works, so a lapse notice
            # raised by an earlier one-off error has outlived its cause.
            if self._authenticated:
                self._clear_auth_notice()
            return
        alive = await asyncio.to_thread(self._probe_session_alive)
        if alive is None:
            # Undetermined. Accept the empty result rather than failing every
            # genuinely empty library whenever the probe is unavailable, but say
            # so, because this is the one path that can still lose items.
            self.logger.warning(
                "get_library_%s returned nothing and the session probe was "
                "inconclusive. Treating the empty library as genuine. If items "
                "disappear from Music Assistant after this, the cookie has "
                "most likely lapsed and needs refreshing.",
                category,
            )
            return
        if alive:
            if self._authenticated:
                self._clear_auth_notice()
            return
        err = RuntimeError(
            "Library returned empty but the session probe reports the account "
            "is not signed in (suspected cookie lapse, issues #10 and #55)"
        )
        self._warn_library_error(f"get_library_{category}", err)
        # The lapse pattern does not match this wording, so _warn_library_error
        # leaves the notice alone. The probe is the stronger evidence of the two.
        if self._authenticated:
            self._raise_auth_notice(err)
        raise err

    def _warn_library_error(self, context: str, err: Exception) -> None:
        """Log a library-call failure, upgrading the message on suspected auth lapse."""
        if self._is_auth_lapse(err):
            # Only for a cookie that worked at startup. One that never did
            # already has its notice from handle_async_init.
            if self._authenticated:
                self._raise_auth_notice(err)
            if not self._auth_lapse_warned:
                self._auth_lapse_warned = True
                self.logger.warning(
                    "%s failed with an auth error (%s). Your YouTube cookie has "
                    "likely expired. Refresh it on the provider config page by "
                    "capturing the Cookie header from a `youtubei/v1/...` request "
                    "on music.youtube.com.",
                    context,
                    err,
                )
            else:
                self.logger.debug("%s failed (auth lapse, already warned): %s", context, err)
        else:
            self.logger.warning("%s failed: %s", context, err)

    async def _fetch_library(self, method: str, **kwargs: Any) -> list[dict]:
        """Run one ytmusicapi library call, failing the sync if it cannot answer.

        Music Assistant treats a completed sync as authoritative: anything it
        held for this provider and did not see this round is dropped from the
        library, and whatever is then left with no provider claiming it is
        unfavourited. So the "log it and return nothing" this replaces was not
        a neutral "no data". It was an instruction to delete, issued on the
        strength of a rate limit, a timeout or a stray parse error. Issue #64,
        the same thesis as #55.

        One helper rather than five copies. The swallow it replaces was written
        once and then copied into each library method as it was added, most
        recently into ``get_library_podcasts``. There is now one place to get
        this wrong instead of five.

        The original exception is re-raised unchanged rather than wrapped. Its
        type and message are what a bug report needs, and ``_warn_library_error``
        has already logged the explanation next to it.

        ``except Exception`` is deliberate and must not be widened to
        ``BaseException``: Music Assistant cancels the sync task on shutdown,
        and a ``CancelledError`` is not a library failure to be logged as one.
        """
        try:
            if self._ytmusic is None:
                raise RuntimeError(
                    "the ytmusicapi client is not initialised, so the library "
                    "cannot be read"
                )
            call = getattr(self._ytmusic, method, None)
            if call is None:
                raise RuntimeError(
                    f"the installed ytmusicapi has no {method}(). Upgrade it "
                    "inside the Music Assistant container with "
                    "`pip install --upgrade ytmusicapi`, then restart Music "
                    "Assistant: the old module is already loaded in the "
                    "running process, so the upgrade on its own changes "
                    "nothing"
                )
            results = await asyncio.to_thread(call, **kwargs)
            if results is None:
                return []
            if not isinstance(results, (list, tuple)):
                # A shape we cannot count is a shape we cannot vouch for. len()
                # of a dict counts its keys, so a changed response would sail
                # past the empty-library guard on a non-zero count and then
                # yield nothing, which is the deletion this helper exists to
                # prevent.
                raise TypeError(f"{method} returned {type(results).__name__}, expected a list")
        except Exception as err:
            # Warned here rather than at the call sites so the message still
            # names the ytmusicapi method that actually failed.
            self._warn_library_error(method, err)
            raise
        return list(results)

    async def get_library_artists(self) -> AsyncGenerator[Artist, None]:
        """Get artists from the user's library (subscriptions + library artists).

        Two independent fetches, and a failure in either fails the whole method.
        Each used to be swallowed on its own, after which the empty-library
        guard ran on ``len(subs) + len(lib_artists)``: a failed subscriptions
        call next to five library artists produced a non-zero count, a clean
        sync, and the deletion of every subscribed artist. That sum only means
        something when both halves actually answered. Issue #64.

        The second fetch is skipped once the first has failed. Whatever took out
        one call (a lapsed cookie, a rate limit, YouTube being down) is about to
        take out the other, its result would be discarded by the raise anyway,
        and retrying into a rate limit is how a short one becomes a long one.
        """

        if not self._authenticated:
            await self._require_library_auth("artists")
            return
        subs = await self._fetch_library("get_library_subscriptions", limit=9999)
        lib_artists = await self._fetch_library("get_library_artists", limit=9999)
        # Reached only when both fetches answered, which is the only reading of
        # this sum that means anything.
        await self._guard_partial_auth_empty("artists", len(subs) + len(lib_artists))
        seen_ids: set[str] = set()
        for item in subs:
            with suppress(InvalidDataError, KeyError, TypeError):
                # _parse_artist reads browseId/artist directly, so the
                # search-result keys do not need pre-mapping here.
                artist = self._parse_artist(item)
                if artist.item_id not in seen_ids:
                    seen_ids.add(artist.item_id)
                    yield artist
        for item in lib_artists:
            with suppress(InvalidDataError, KeyError, TypeError):
                # _parse_artist reads browseId/artist directly, so the
                # search-result keys do not need pre-mapping here.
                artist = self._parse_artist(item)
                if artist.item_id not in seen_ids:
                    seen_ids.add(artist.item_id)
                    yield artist

    async def get_library_albums(self) -> AsyncGenerator[Album, None]:
        """Get albums from the user's library."""

        if not self._authenticated:
            await self._require_library_auth("albums")
            return
        results = await self._fetch_library("get_library_albums", limit=9999)
        await self._guard_partial_auth_empty("albums", len(results))
        for item in results:
            with suppress(InvalidDataError, KeyError, TypeError):
                yield self._parse_album(item, item.get("browseId"))

    async def get_library_tracks(self) -> AsyncGenerator[Track, None]:
        """Get tracks from the user's library."""

        if not self._authenticated:
            await self._require_library_auth("tracks")
            return
        results = await self._fetch_library("get_library_songs", limit=9999)
        # Uploads are a separate YouTube Music list that get_library_songs never
        # includes. Fetched through _fetch_library like the songs, so a failed
        # uploads call fails the sync instead of telling Music Assistant to
        # drop every upload; and counted into the guard together with the
        # songs, since an account may hold only one of the two.
        uploads = await self._fetch_uploads() if self._uploads_enabled else []
        await self._guard_partial_auth_empty("tracks", len(results) + len(uploads))
        for item in results:
            with suppress(InvalidDataError, KeyError, TypeError):
                track = self._parse_track(item)
                if track:
                    yield track
        for item in uploads:
            with suppress(InvalidDataError, KeyError, TypeError):
                yield self._parse_upload_track(item)

    async def _ensure_uploads_known(self, media_type: MediaType) -> None:
        """Load the uploads list once if a track edit arrives before any sync.

        An upload track is recognised only through ``_uploads_by_video``, which
        is empty between a restart and the next library sync; without this, an
        edit in that window would reach YouTube as a rate_song call.
        """
        if media_type != MediaType.TRACK or self._uploads_by_video or not self._uploads_enabled:
            return
        try:
            await self._fetch_uploads()
        except Exception as err:  # noqa: BLE001 - fall back to treating it as catalog
            self.logger.debug("Could not load uploads before a library edit: %s", err)

    def _is_upload_item(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Whether a library id names an upload rather than a catalog item."""
        if media_type == MediaType.PLAYLIST:
            return prov_item_id == UPLOADS_PLAYLIST_ID
        if media_type == MediaType.ARTIST:
            return prov_item_id.startswith(UPLOAD_ARTIST_ID_PREFIX)
        if media_type == MediaType.ALBUM:
            return prov_item_id.startswith(UPLOAD_ALBUM_ID_PREFIX)
        if media_type == MediaType.TRACK:
            video_id, _, _ = _split_track_id(prov_item_id)
            return video_id in self._uploads_by_video
        return False

    @property
    def _uploads_enabled(self) -> bool:
        """Uploads need both the opt-in and a working cookie session."""
        return self._sync_uploads and self._authenticated

    async def _fetch_uploads(self) -> list[dict]:
        """List the user's uploaded songs and remember them by videoId."""
        uploads = await self._fetch_library("get_library_upload_songs", limit=None)
        self._uploads_by_video = {
            str(item["videoId"]): item for item in uploads if item.get("videoId")
        }
        return uploads

    def _parse_upload_track(self, track_obj: dict, track_number: int = 0) -> Track:
        """Parse an uploaded song.

        Same shape as a library song, plus an ``entityId`` that only uploads
        carry. The differences from a catalog track: the stream is the M4A
        YouTube made from the uploaded file, and the item exists on this account
        only, which the mapping says with ``is_unique`` so Music Assistant never
        merges it with a catalog track of the same name (as the official
        provider does).

        A file uploaded without an artist tag is listed with ``artists: []``.
        For a catalog song that would be malformed data, but here it is just an
        untagged file, so it gets the "Unknown Artist" placeholder rather than
        being dropped from the library and the uploads playlist.
        """
        if not track_obj.get("artists"):
            track_obj = {**track_obj, "artists": [{"name": "Unknown Artist"}]}
        track = self._parse_track(track_obj, track_number=track_number)
        for mapping in track.provider_mappings:
            mapping.audio_format = AudioFormat(content_type=ContentType.M4A)
            mapping.is_unique = True
        return track

    def _uploads_playlist(self) -> Playlist:
        """The provider-local playlist that lists every upload."""
        return Playlist(
            item_id=UPLOADS_PLAYLIST_ID,
            provider=self.instance_id,
            name=UPLOADS_PLAYLIST_NAME,
            owner=self.name,
            provider_mappings={
                ProviderMapping(
                    item_id=UPLOADS_PLAYLIST_ID,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/library/uploaded_songs",
                )
            },
            is_editable=False,
        )

    async def _get_uploads_playlist_tracks(self) -> list[Track]:
        """Tracks of the uploads playlist, newest upload first as YouTube lists them."""
        if not self._uploads_enabled:
            return []
        tracks: list[Track] = []
        for position, item in enumerate(await self._fetch_uploads(), 1):
            with suppress(InvalidDataError, KeyError, TypeError):
                track = self._parse_upload_track(item)
                track.position = position
                tracks.append(track)
        return tracks

    async def get_library_playlists(self) -> AsyncGenerator[Playlist, None]:
        """Get playlists from the user's library, plus the uploads playlist."""

        if not self._authenticated:
            await self._require_library_auth("playlists")
            return
        results = await self._fetch_library("get_library_playlists", limit=9999)
        await self._guard_partial_auth_empty("playlists", len(results))
        for item in results:
            with suppress(InvalidDataError, KeyError, TypeError):
                item.setdefault("id", item.get("playlistId"))
                yield self._parse_playlist(item)
        # Offered only when there is something in it, so accounts without uploads
        # do not get an empty playlist in their library.
        if self._uploads_enabled and (self._uploads_by_video or await self._fetch_uploads()):
            yield self._uploads_playlist()

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast, None]:
        """Get the shows the user subscribes to.

        Same guard order as every other library method, and for the same reason:
        Music Assistant deletes anything a completed sync did not return, so an
        unauthenticated run has to fail rather than answer "no subscriptions",
        and so does a run whose fetch failed. See issues #55 and #64.
        """
        if not self._authenticated:
            await self._require_library_auth("podcasts")
            return
        results = await self._fetch_library("get_library_podcasts", limit=LIBRARY_PODCAST_LIMIT)
        shows = [
            obj
            for obj in results
            if str(obj.get("podcastId") or "") not in PERSONAL_PODCAST_PLAYLIST_IDS
        ]
        # Counted after the auto-playlists are dropped. Counting before would
        # make a lapsed session look populated on the strength of two entries
        # YouTube returns whether or not you subscribe to anything.
        await self._guard_partial_auth_empty("podcasts", len(shows))
        for obj in shows:
            with suppress(InvalidDataError, KeyError, TypeError):
                yield self._parse_podcast(obj)

    async def library_add(self, item: MediaItemType) -> bool:
        """Add an item to the user's library."""
        if not self._authenticated:
            return False
        prov_mapping = next(
            (m for m in item.provider_mappings if m.provider_instance == self.instance_id),
            None,
        )
        if not prov_mapping:
            return False
        item_id = prov_mapping.item_id
        await self._ensure_uploads_known(item.media_type)
        if self._is_upload_item(item_id, item.media_type):
            # Uploads are in the library by being uploaded; YouTube has no like
            # or subscription for these ids, so there is nothing to send.
            return True
        try:
            if item.media_type == MediaType.ARTIST:
                await asyncio.to_thread(self._ytmusic.subscribe_artists, [item_id])
            elif item.media_type in (MediaType.ALBUM, MediaType.PLAYLIST):
                await asyncio.to_thread(self._ytmusic.rate_playlist, item_id, "LIKE")
            elif item.media_type == MediaType.TRACK:
                # A library track is a liked song. The id may carry a trim
                # window ("VIDEOID@start-end"); only the bare video id rates.
                video_id, _, _ = _split_track_id(item_id)
                await asyncio.to_thread(self._ytmusic.rate_song, video_id, "LIKE")
            else:
                return False
            return True
        except Exception as err:
            # HTTP 403 typically means the item is already in the user's library
            # (e.g. a playlist they own — YouTube refuses to "like" your own playlist).
            # Treat this as a benign no-op so MA's library cache stays consistent.
            if "403" in str(err) and item.media_type in (MediaType.ALBUM, MediaType.PLAYLIST):
                self.logger.debug(
                    "library_add for %s returned 403 (likely user-owned, already in library)",
                    item_id,
                )
                return True
            self._warn_library_error(f"library_add for {item_id}", err)
            return False

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove an item from the user's library."""
        if not self._authenticated:
            return False
        await self._ensure_uploads_known(media_type)
        if self._is_upload_item(prov_item_id, media_type):
            # An upload leaves the library only when it is deleted on YouTube
            # Music. Un-rating it would not remove it, and the next sync would
            # bring it back, so nothing is sent; deleting the file is left to
            # the user rather than done from a library click.
            self.logger.info(
                "%s is one of your uploads; it stays in the YouTube Music library "
                "until you delete it there (Library → Uploads), and returns on the "
                "next sync until then",
                prov_item_id,
            )
            return False
        try:
            if media_type == MediaType.ARTIST:
                await asyncio.to_thread(self._ytmusic.unsubscribe_artists, [prov_item_id])
            elif media_type in (MediaType.ALBUM, MediaType.PLAYLIST):
                await asyncio.to_thread(
                    self._ytmusic.rate_playlist, prov_item_id, "INDIFFERENT"
                )
            elif media_type == MediaType.TRACK:
                # Un-rate the song so the delete also removes the like on
                # YouTube; otherwise the next sync re-imports it (issue #82).
                video_id, _, _ = _split_track_id(prov_item_id)
                await asyncio.to_thread(
                    self._ytmusic.rate_song, video_id, "INDIFFERENT"
                )
            else:
                return False
            return True
        except Exception as err:
            # HTTP 403 typically means the item is user-owned and cannot be
            # un-rated — for MA's purposes the "not in library" state is satisfied.
            if "403" in str(err) and media_type in (MediaType.ALBUM, MediaType.PLAYLIST):
                self.logger.debug(
                    "library_remove for %s returned 403 (likely user-owned)",
                    prov_item_id,
                )
                return True
            self._warn_library_error(f"library_remove for {prov_item_id}", err)
            return False

    async def set_favorite(
        self, prov_item_id: str, media_type: MediaType, favorite: bool | None
    ) -> None:
        """Sync a track favourite (like / dislike) to YouTube Music.

        Clearing a favourite sends nothing: on this provider a liked song is a
        library song, so un-rating it would also drop it from the library at the
        next sync. Unliking stays the job of removing the track from the library.
        """
        if media_type != MediaType.TRACK:
            return
        if not self._authenticated:
            self.logger.debug(
                "Ignoring set_favorite for %s: not authenticated", prov_item_id
            )
            return
        await self._ensure_uploads_known(media_type)
        if self._is_upload_item(prov_item_id, media_type):
            return
        if favorite is True:
            rating = "LIKE"
        elif favorite is False:
            # MA 2.11+ has tri-state favourites and passes False for dislike.
            # Older releases pass False for "remove from favourites", which is
            # a clear, not a dislike; they have no favourites controller.
            music = getattr(self.mass, "music", None)
            if getattr(music, "favorites", None) is None:
                return
            rating = "DISLIKE"
        else:
            return
        # The id may carry a trim window ("VIDEOID@start-end"); only the bare
        # video id rates.
        video_id, _, _ = _split_track_id(prov_item_id)
        try:
            await asyncio.to_thread(self._ytmusic.rate_song, video_id, rating)
        except Exception as err:
            # MA dispatches this fire-and-forget; do not raise.
            self._warn_library_error(f"set_favorite for {video_id}", err)

    # ------------------------------------------------------------------
    # Recommendations (home feed)
    #
    # Music Assistant 2.9.x and 2.10.0b0 to b7 call only recommendations(),
    # which returns rows with their items. 2.10.0b8 and later call only
    # get_recommendations() for the rows and get_recommendation_items() per
    # row, and their base versions raise NotImplementedError once
    # RECOMMENDATIONS is declared. No server calls both, so no version check
    # is needed; same arrangement as get_config_entries. Both hook families
    # share one parse. Issue #96.
    # ------------------------------------------------------------------

    async def recommendations(self) -> list[RecommendationFolder]:
        """Home feed rows with their items, for Music Assistant 2.9.x."""
        return await self._home_feed_rows()

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Home feed rows without their items, for Music Assistant 2.10 and later.

        2.10 wants this call fast and runs it under a 5 s timeout. The rows
        come from the same cached payload the items do, so once the cache is
        warm, fresh or stale, nothing here goes to YouTube. A row the AI filter
        empties is left out, so the listing never shows a shelf that opens
        empty.
        """
        # Only these four keywords. Music Assistant 2.9's models (1.1.129.post1)
        # raise TypeError on the ones 2.10 added (type, enabled_by_default,
        # supports_provider_filter), so none of those may be passed.
        return [
            RecommendationFolder(
                item_id=row.item_id, provider=row.provider, name=row.name, items=UniqueList()
            )
            for row in await self._home_feed_rows()
        ]

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping]:
        """The items of one home feed row, for Music Assistant 2.10 and later.

        An unknown id answers empty rather than raising. Row titles are
        personalised, so a payload refreshed between the rows call and this
        one can legitimately no longer carry the row.
        """
        # Only the asked-for row is parsed. 2.10 sends one of these calls per
        # row on every Discover load, and parsing the whole feed each time
        # repeated every row's AI filter and skip debug lines once per row.
        for section, title, row_id in await self._home_feed_sections():
            if row_id == item_id:
                row = self._home_feed_row(section, title, row_id)
                return row.items if row is not None else UniqueList()
        return UniqueList()

    # The checksum is the row limit the payload was fetched with. Music
    # Assistant treats an entry with a different checksum as a miss, fresh or
    # stale, so changing the limit retires the old feed on its next read
    # instead of serving it until its hour runs out. Entries written by 1.2.2
    # carry no checksum at all and are retired the same way.
    @use_cache(
        HOME_FEED_CACHE_TTL,
        allow_expired_cache=True,
        cache_checksum=str(HOME_FEED_ROW_LIMIT),
    )
    async def _get_home_feed(self, account: str) -> list[dict[str, Any]]:  # noqa: ARG002
        """The raw get_home payload, cached per account (see _home_feed_account).

        ``account`` is unused in the body on purpose: it exists to be part of
        the cache key. A failure re-raises rather than returning an empty list,
        because every Music Assistant release caches any result that is not
        None, an empty list included, and that would blank the rows for an
        hour after one network hiccup. The 2.10 escape hatch for that
        (``cache_none``) does not exist on 2.9, where passing it would stop the
        provider importing.
        """
        try:
            return await asyncio.to_thread(self._ytmusic.get_home, limit=HOME_FEED_ROW_LIMIT)
        except Exception as err:
            # Reported here, inside the cached call, so the cookie hint and the
            # auth notice fire for a background refresh as well as a cold fetch.
            self._warn_library_error("get_home", err)
            raise

    async def _home_feed_rows(self) -> list[RecommendationFolder]:
        """Parse the cached home feed into rows, AI filter applied, empty rows left out.

        Never raises: a raise on the 2.10 browse path reaches the user as error
        999. The parse runs on the event loop because the AI filter may
        schedule a blocklist refresh, which needs the running loop; it is a
        few dozen small dicts.
        """
        rows: list[RecommendationFolder] = []
        for section, title, row_id in await self._home_feed_sections():
            row = self._home_feed_row(section, title, row_id)
            if row is not None:
                rows.append(row)
        return rows

    async def _home_feed_sections(self) -> list[tuple[dict[str, Any], str, str]]:
        """The cached home feed's sections with their titles and row ids, unparsed.

        Row ids are assigned over every title before any filtering, so a row
        keeps its id whether or not the AI filter empties a row before it.
        Never raises, for the same reason as _home_feed_rows.
        """
        if not self._authenticated or self._ytmusic is None:
            return []
        try:
            home = await self._get_home_feed(self._home_feed_account)
        except Exception:  # noqa: BLE001 - already reported inside _get_home_feed
            return []
        # A description shelf carries its text as a string in "contents"; it
        # is not a row of items and used to abort the whole parse.
        sections = [
            section
            for section in home or []
            if isinstance(section, dict) and isinstance(section.get("contents"), list)
        ]
        titles = [str(section.get("title") or "Recommendations") for section in sections]
        return list(zip(sections, titles, _home_row_ids(titles), strict=True))

    def _home_feed_row(
        self, section: dict[str, Any], title: str, row_id: str
    ) -> RecommendationFolder | None:
        """One home feed section as a row, AI filter applied, or None if that empties it."""
        items: list[Any] = []
        credited_to: list[list[ItemMapping] | None] = []
        for content in section["contents"]:
            item = self._parse_home_item(content)
            if item is None:
                continue
            items.append(item)
            credited_to.append(
                self._home_playlist_credits(content) if isinstance(item, Playlist) else None
            )
        # One filter call per row, so the debug log says how much of each
        # shelf went rather than one line per item.
        items = self._drop_ai_items(items, f"home feed '{title}'", credited_to)
        if not items:
            return None
        return RecommendationFolder(
            item_id=row_id,
            provider=self.instance_id,
            name=title,
            items=UniqueList(items),
        )

    def _parse_home_item(
        self, content: Any
    ) -> Track | Album | Artist | Playlist | Podcast | None:
        """Turn one home feed card into a media item, or None to skip it.

        Full items rather than ItemMappings, so the cards carry artwork, album
        type and artists. Music Assistant fetches a fresh copy before a library
        add or playback, so the partial data here only ever feeds the card.

        The order matters. Songs carry a playlistId too, so the videoId test
        comes first. Playlists and mixes carry a playlistId and no browseId,
        which is why 1.2.1 dropped every one of them: its playlist test sat
        under the browseId check. Albums are told apart by their MPRE browse id
        because their "type" is display text ("Album", "Single", an artist
        name) rather than a fixed value.
        """
        if not isinstance(content, dict):
            return None
        if content.get("videoType") == VIDEO_TYPE_PODCAST_EPISODE:
            # An episode needs its show to be built, and the card does not say
            # which show it belongs to.
            return None
        # ytmusicapi 1.12.2 and later can send thumbnails as None, which
        # _parse_album would choke on.
        content = {**content, "thumbnails": content.get("thumbnails") or []}
        browse_id = str(content.get("browseId") or "")
        try:
            if content.get("videoId"):
                return self._parse_track(content)
            if content.get("podcastId") or browse_id.startswith(PODCAST_BROWSE_PREFIX):
                return self._parse_podcast(content)
            if content.get("playlistId"):
                # Editorial lists (RDCLAK5uy_), community playlists, personal
                # mixes (RDTMAK5uy_) and radio (RDAMVM) all land here, and the
                # playlist routing already resolves every one of them.
                return self._parse_playlist(content, keep_small_frame=True)
            if browse_id.startswith("MPRE"):
                return self._parse_album(content)
            if browse_id.startswith("UC") and "subscribers" in content:
                # Artist cards name the artist in "title", which _parse_artist
                # does not read.
                return self._parse_artist({**content, "name": content.get("title")})
        except (InvalidDataError, KeyError, TypeError, ValueError, AttributeError) as err:
            self.logger.debug("skipping home feed item %r: %s", content.get("title"), err)
            return None
        self.logger.debug(
            "skipping home feed item %r of unknown shape (keys: %s)",
            content.get("title"),
            ", ".join(sorted(content)),
        )
        return None

    def _home_playlist_credits(self, content: dict[str, Any]) -> list[ItemMapping]:
        """A home feed playlist's authors as artist mappings, for the AI filter.

        The Playlist model keeps only the owner's name, while the card can
        also carry the author's channel id, which is the reliable thing to
        match a blocklist on. Editorial lists, mixes and radio carry no author
        at all and get an empty list, so the filter never drops them.
        """
        authors = content.get("author")
        if isinstance(authors, (dict, str)):
            authors = [authors]
        if not isinstance(authors, list):
            return []
        mappings: list[ItemMapping] = []
        for author in authors:
            if isinstance(author, str):
                author = {"name": author}
            if not isinstance(author, dict):
                continue
            author_id = str(author.get("id") or author.get("channelId") or "")
            name = str(author.get("name") or "")
            if author_id or name:
                mappings.append(self._get_item_mapping(MediaType.ARTIST, author_id, name))
        return mappings

    # ------------------------------------------------------------------
    # YouTube Music history (opt-in)
    # ------------------------------------------------------------------

    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType | None = None,  # noqa: ARG002
        is_playing: bool = False,
    ) -> None:
        """Report a played track to the account's YouTube Music history, if enabled.

        Music Assistant calls this every 30 seconds while an item plays and when
        it is paused, skipped or ends. Once a track has played HISTORY_MIN_SECONDS
        (or to its end) a playback is started on YouTube, which adds it to the
        history; later calls report the time listened since the previous one, as
        YouTube's own player does. Only a track this provider streamed lately can
        start a playback: a track marked played through the API also arrives here
        as played to its end, without any playback. A step back to within
        HISTORY_REPLAY_WITHIN of the start means the track is playing again; any
        other step back continues the playback. Failures only log.
        """
        if not self._report_history or media_type != MediaType.TRACK:
            return
        played = max(int(position or 0), 0)
        if not fully_played and not played and not is_playing:
            # Marked unplayed in the UI, which is no playback.
            return
        video_id, trim_start, _ = _split_track_id(prov_item_id)
        offset = trim_start or 0
        media_time = offset + played
        async with self._history_lock:
            now = time.monotonic()
            self._history_playbacks = {
                key: playback
                for key, playback in self._history_playbacks.items()
                if now - playback.reported_at < HISTORY_PLAYBACK_STALE_AFTER
            }
            self._history_streamed = {
                key: streamed_at
                for key, streamed_at in self._history_streamed.items()
                if now - streamed_at < HISTORY_PLAYBACK_STALE_AFTER
            }
            playback = self._history_playbacks.get(video_id)
            if (
                playback is not None
                and media_time < playback.position
                and played < HISTORY_REPLAY_WITHIN
            ):
                del self._history_playbacks[video_id]
                playback = None
            if playback is None:
                if played < HISTORY_MIN_SECONDS and not fully_played:
                    return
                if video_id not in self._history_streamed:
                    return
                playback = await self._start_history_playback(video_id, offset)
                if playback is None:
                    return
                self._history_playbacks[video_id] = playback
            await self._report_watchtime(playback, media_time)
            playback.reported_at = time.monotonic()
            # Keeps the track current here, so a repeat that reuses its stream counts.
            self._history_streamed[video_id] = playback.reported_at
            if fully_played and not is_playing:
                self._history_playbacks.pop(video_id, None)

    async def _start_history_playback(
        self, video_id: str, media_time: int
    ) -> _HistoryPlayback | None:
        """Announce a playback to YouTube, which adds the track to the history."""
        client = self._ytmusic
        if client is None:
            return None
        try:
            song = await asyncio.to_thread(client.get_song, video_id)
        except Exception as err:  # noqa: BLE001 - reporting must never disturb playback
            self._warn_history_failure(f"the playback tracking of {video_id}", err)
            return None
        tracking = song.get("playbackTracking") if isinstance(song, dict) else None
        if not isinstance(tracking, dict):
            tracking = {}
        playback_url = (tracking.get("videostatsPlaybackUrl") or {}).get("baseUrl")
        if not playback_url:
            reason = RuntimeError("YouTube returned no playback tracking")
            self._warn_history_failure(f"the playback of {video_id}", reason)
            return None
        cpn = "".join(secrets.choice(CPN_ALPHABET) for _ in range(16))
        if not await self._send_stats_ping(playback_url, {"cpn": cpn, "cmt": str(media_time)}):
            return None
        self.logger.debug("Added %s to the YouTube Music history", video_id)
        return _HistoryPlayback(
            cpn=cpn,
            watchtime_url=(tracking.get("videostatsWatchtimeUrl") or {}).get("baseUrl"),
            position=media_time,
            reported_at=time.monotonic(),
        )

    async def _report_watchtime(self, playback: _HistoryPlayback, media_time: int) -> None:
        """Report the time listened since the previous report of a playback."""
        if media_time <= playback.position:
            return
        params = {
            "cpn": playback.cpn,
            "cmt": str(media_time),
            "st": str(playback.position),
            "et": str(media_time),
        }
        if playback.watchtime_url and not await self._send_stats_ping(
            playback.watchtime_url, params
        ):
            return
        playback.position = media_time

    async def _send_stats_ping(self, url: str, params: dict[str, str]) -> bool:
        """Send one playback report to a tracking address YouTube handed out."""
        client = self._ytmusic
        if client is None:
            return False
        parsed = urlparse(url)
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".youtube.com"):
            # The request carries the account cookie, so it only ever goes to YouTube.
            reason = ValueError(f"not a YouTube address: {parsed.hostname}")
            self._warn_history_failure("a playback report", reason)
            return False
        present = parse_qs(parsed.query, keep_blank_values=True)
        # YouTube checks the values it put in the address, so only missing ones are added.
        missing = {
            key: value
            for key, value in {"ver": "2", "c": "WEB_REMIX", **params}.items()
            if key not in present
        }
        query = "&".join(part for part in (parsed.query, urlencode(missing)) if part)
        try:
            response = await asyncio.to_thread(
                client._send_get_request, parsed._replace(query=query).geturl()
            )
        except Exception as err:  # noqa: BLE001 - reporting must never disturb playback
            self._warn_history_failure("a playback report", err)
            return False
        status = getattr(response, "status_code", None)
        if not isinstance(status, int) or not 200 <= status < 300:
            self._warn_history_failure("a playback report", RuntimeError(f"HTTP {status}"))
            return False
        return True

    def _warn_history_failure(self, what: str, err: Exception) -> None:
        """Log a failed history report, as a warning only the first time per load."""
        reason = _redact_cookie_values(str(err)) or type(err).__name__
        if self._history_warned:
            self.logger.debug("Could not report %s to YouTube: %s", what, reason)
            return
        self._history_warned = True
        self.logger.warning(
            "Could not report %s to the YouTube Music history (%s). Playback is not "
            "affected; further failures are logged at debug level.",
            what,
            reason,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # AI-music filter (issue #53)
    # ------------------------------------------------------------------

    def _load_ai_filter_config(self) -> None:
        """Read the filter settings into the sets the hot path consults."""
        self._ai_filter_enabled = bool(self.config.get_value(CONF_FILTER_AI_MUSIC))
        self._ai_blocklist_url = str(self.config.get_value(CONF_AI_BLOCKLIST_URL) or "").strip()
        raw = str(self.config.get_value(CONF_AI_BLOCKLIST) or "")
        # Semicolons, not commas. A single-line config box needs some in-line
        # separator, and commas are far too common inside real artist names:
        # splitting on them turns "Earth, Wind & Fire" into a rule that blocks
        # every artist called "Earth". Semicolons effectively never appear in
        # a name, so they separate unambiguously.
        self._ai_local_channel_ids, self._ai_local_names = _parse_blocklist(
            raw.replace(";", "\n")
        )
        self._ai_blocked_channel_ids = self._ai_local_channel_ids
        self._ai_blocked_names = self._ai_local_names
        self._ai_blocklist_fetched_at = 0.0
        if self._ai_filter_enabled:
            self.logger.debug(
                "AI filter enabled with %d local channel ids and %d local names",
                len(self._ai_local_channel_ids),
                len(self._ai_local_names),
            )

    async def _refresh_remote_blocklist(self) -> None:
        """Fetch the remote list and merge it over the local entries.

        Never raises. A failure leaves whatever is already loaded in place,
        because the alternative is a filter that quietly empties itself when a
        community list goes offline, which would look identical to the filter
        being switched off.
        """
        url = self._ai_blocklist_url
        if not url or self._ai_blocklist_refreshing:
            return
        self._ai_blocklist_refreshing = True
        # Stamped before the attempt, not after it, so the backoff applies to a
        # failure too. Only advancing this on success is what let a dead URL
        # re-fire on every single filtered call.
        self._ai_blocklist_attempted_at = time.time()
        try:
            # Imported here rather than at module scope: aiohttp is guaranteed
            # inside Music Assistant but is not a declared test dependency, and
            # a module-level import would make the offline suite unrunnable
            # without it.
            aiohttp = importlib.import_module("aiohttp")
            async with self.mass.http_session.get(
                url, timeout=aiohttp.ClientTimeout(total=AI_BLOCKLIST_TIMEOUT)
            ) as response:
                response.raise_for_status()
                body = await response.text()
        except Exception as err:  # noqa: BLE001 - any failure means "keep the old list"
            self.logger.warning(
                "could not refresh the AI blocklist from %s: %s. Keeping the "
                "previous list of %d channel ids and %d names.",
                url,
                err,
                len(self._ai_blocked_channel_ids),
                len(self._ai_blocked_names),
            )
            return
        finally:
            self._ai_blocklist_refreshing = False

        remote_ids, remote_names = _parse_blocklist(body)
        if not remote_ids and not remote_names:
            self.logger.warning(
                "the AI blocklist at %s parsed to nothing. Either it is empty "
                "or its format is not one this provider understands; only your "
                "own entries are in effect.",
                url,
            )
        self._ai_blocked_channel_ids = self._ai_local_channel_ids | remote_ids
        self._ai_blocked_names = self._ai_local_names | remote_names
        self._ai_blocklist_fetched_at = time.time()
        self.logger.debug(
            "AI blocklist refreshed from %s: %d channel ids, %d names in total",
            url,
            len(self._ai_blocked_channel_ids),
            len(self._ai_blocked_names),
        )

    def _schedule_blocklist_refresh_if_stale(self) -> None:
        """Kick off a background refresh when the fetched list has aged out.

        Fire and forget. The caller is on the path that builds a queue, so it
        uses the list it already has and picks up the new one next time round.
        """
        if not self._ai_filter_enabled or not self._ai_blocklist_url:
            return
        if self._ai_blocklist_refreshing:
            return
        now = time.time()
        if self._ai_blocklist_fetched_at and now - self._ai_blocklist_fetched_at < AI_BLOCKLIST_TTL:
            return
        if now - self._ai_blocklist_attempted_at < AI_BLOCKLIST_RETRY_AFTER:
            return
        with suppress(RuntimeError):
            # RuntimeError when there is no running loop, which only happens in
            # tests driving these helpers synchronously.
            task = asyncio.get_running_loop().create_task(self._refresh_remote_blocklist())
            # Keep a reference so the task is not garbage collected mid-flight.
            self._ai_blocklist_task = task

    def _is_blocked_artist(self, artist: Any) -> bool:
        """Whether one artist (an ItemMapping or an Artist) is on the blocklist."""
        artist_id = getattr(artist, "item_id", None)
        if artist_id and artist_id in self._ai_blocked_channel_ids:
            return True
        name = getattr(artist, "name", None)
        return bool(name) and _normalize_artist_name(name) in self._ai_blocked_names

    def _is_ai_blocked(self, item: Any, credited_to: list[Any] | None = None) -> bool:
        """Whether ``item`` is credited to an artist on the blocklist.

        A track or an album matches when any of its artists does, an artist
        card when the artist itself does. A playlist matches on its author, but
        the Playlist model keeps only the owner's name and falls back to the
        provider's own name when there is none, so the caller passes the
        authors it read from the payload as ``credited_to``. Without them a
        playlist is never dropped: editorial lists, mixes and radio have no
        author to blame. Anything else (podcasts) is never dropped either.
        """
        if credited_to is None:
            # Read off the attribute rather than by type, which keeps tracks
            # matched exactly as before albums joined in. Playlists and
            # podcasts have no artists attribute.
            credited_to = (
                [item] if isinstance(item, Artist) else list(getattr(item, "artists", None) or ())
            )
        return any(self._is_blocked_artist(artist) for artist in credited_to)

    def _drop_ai_items(
        self, items: list[Any], source: str, credited_to: list[list[Any] | None] | None = None
    ) -> list[Any]:
        """Remove blocklisted tracks, albums, artists and playlists from an auto-generated list.

        Applied only to lists YouTube generated for us: radio, mixes, similar
        tracks and the home feed. Search, library, artist pages and hand-picked
        playlists are left alone: filtering those would make a deliberate
        lookup fail to find something the user explicitly asked for.

        Every list but the home feed holds tracks only. The home feed also
        holds albums, artist cards and playlists, and from 1.2.2 those go too
        when they belong to a blocked artist, since a shelf offering a blocked
        artist's album is the same unrequested music one click further away.
        See _is_ai_blocked for what counts as belonging. ``credited_to``, when
        given, runs parallel to ``items`` and overrides who each item is
        credited to (None keeps the item's own artists).
        """
        if not self._ai_filter_enabled:
            return items
        # Ahead of the empty-list exit, not after it. A config with only a
        # remote URL starts with both sets empty, so gating the refresh on
        # having entries meant that if the one fetch at startup failed, nothing
        # ever retried and the filter stayed off for the process lifetime.
        self._schedule_blocklist_refresh_if_stale()
        if not self._ai_blocked_channel_ids and not self._ai_blocked_names:
            return items
        if credited_to is None:
            credited_to = [None] * len(items)
        kept = [
            item
            for item, credits in zip(items, credited_to, strict=True)
            if not self._is_ai_blocked(item, credits)
        ]
        if dropped := len(items) - len(kept):
            self.logger.debug(
                "AI filter removed %d of %d items from %s", dropped, len(items), source
            )
        return kept

    def _drop_ai_tracks(self, tracks: list[Track], source: str) -> list[Track]:
        """Remove blocklisted tracks from an auto-generated track list.

        The track-only callers (radio, mixes, similar tracks) keep this name;
        it is _drop_ai_items with nothing but tracks in it.
        """
        return self._drop_ai_items(tracks, source)

    def _lookup_fast_format(self, video_id: str) -> dict[str, Any] | None:
        """Return the visionos HLS audio format for ``video_id``, or None.

        Runs in a worker thread via ``asyncio.to_thread``. Only format 234
        counts: it is the AAC stream with no pre-roll window; the other
        visionos HLS format is only about 50 kbps.
        """
        if self._yt_dlp_module is None:
            self._yt_dlp_module = importlib.import_module("yt_dlp")
        yt_dlp = self._yt_dlp_module
        with yt_dlp.YoutubeDL(
            {
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": FAST_STREAM_LOOKUP_TIMEOUT,
                "extractor_args": {
                    "youtube": {
                        "player_client": ["visionos"],
                        "skip": ["translated_subs", "dash"],
                    }
                },
            }
        ) as ydl:
            info = ydl.extract_info(f"{YTM_DOMAIN}/watch?v={video_id}", download=False)
        for fmt in (info or {}).get("formats") or []:
            if str(fmt.get("format_id")) == FAST_STREAM_FORMAT_ID and str(
                fmt.get("protocol", "")
            ).startswith("m3u8"):
                return fmt if (fmt.get("available_at") or 0) <= time.time() + 0.5 else None
        return None

    async def _try_fast_stream_details(
        self, item_id: str, video_id: str
    ) -> StreamDetails | None:
        """Stream details via the visionos HLS playlist, or None for the usual path.

        Any failure falls back: a track must never fail because this route
        broke. Repeated failures pause the route so a broken client does not
        slow every song; a video that is simply unavailable says nothing
        about the route, so it does not count.
        """
        if time.monotonic() < self._fast_stream_paused_until:
            return None
        try:
            fmt = await asyncio.wait_for(
                asyncio.to_thread(self._lookup_fast_format, video_id),
                FAST_STREAM_LOOKUP_TIMEOUT,
            )
            if fmt is None:
                raise LookupError("no ungated visionos HLS audio format")
            url = fmt["url"]
            user_agent = (fmt.get("http_headers") or {}).get("User-Agent", "")
            # Imported here rather than at module scope, as in
            # _refresh_remote_blocklist: aiohttp is guaranteed inside Music
            # Assistant but is not a declared test dependency.
            aiohttp = importlib.import_module("aiohttp")
            async with self.mass.http_session.get(
                url,
                headers={"User-Agent": user_agent},
                timeout=aiohttp.ClientTimeout(total=FAST_STREAM_CHECK_TIMEOUT),
            ) as response:
                playlist = await response.text()
                if response.status != 200 or "#EXT-X-ENDLIST" not in playlist:
                    raise ValueError(f"playlist answered {response.status}")
        except Exception as err:  # noqa: BLE001 - the usual path is always there
            if "unavailable" not in str(err).lower():
                self._fast_stream_failures += 1
                if self._fast_stream_failures >= FAST_STREAM_MAX_FAILURES:
                    self._fast_stream_failures = 0
                    self._fast_stream_paused_until = (
                        time.monotonic() + FAST_STREAM_PAUSE_SECONDS
                    )
            self.logger.info(
                "Fast start failed for %s, using the usual stream: %r", video_id, err
            )
            return None
        self._fast_stream_failures = 0
        self._fast_stream_paused_until = 0.0
        audio_format = AudioFormat(
            content_type=ContentType.AAC, sample_rate=44100, channels=2, bit_rate=130
        )
        if (abr := fmt.get("abr")) is not None:
            with suppress(ValueError, TypeError):
                audio_format.bit_rate = int(float(abr))
        if (asr := fmt.get("asr")) is not None:
            with suppress(ValueError, TypeError):
                audio_format.sample_rate = int(asr)
        if (channels := fmt.get("audio_channels")) is not None:
            with suppress(ValueError, TypeError):
                audio_format.channels = int(channels)
        if expire := re.search(r"/expire/(\d+)", url):
            expiration = int(expire[1]) - int(time.time())
        else:
            expiration = DEFAULT_STREAM_URL_EXPIRATION
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=audio_format,
            # HTTP, not CUSTOM: ffmpeg opens the playlist itself, with the
            # User-Agent that minted it, so get_audio_stream is not involved.
            stream_type=StreamType.HTTP,
            path=url,
            can_seek=True,
            allow_seek=True,
            expiration=expiration,
            extra_input_args=["-user_agent", user_agent],
        )

    async def _get_stream_format(self, item_id: str) -> dict[str, Any]:
        """Extract the best audio stream URL via yt-dlp.

        Catalog audio is resolved anonymously. Only an upload, private to the
        account, is resolved with the cookie (held in memory, never on disk), and
        with the opt-in bot-check fallback, catalog audio YouTube refused as a bot.
        """

        prefer_quality = self._prefer_quality
        # Defensive: strip any trim suffix so yt-dlp always sees a bare video id.
        video_id, _, _ = _split_track_id(item_id)

        def _extract() -> dict[str, Any]:
            if self._yt_dlp_module is None:
                self._yt_dlp_module = importlib.import_module("yt_dlp")
            yt_dlp = self._yt_dlp_module

            # Decided here rather than at the call site because this is the only
            # place the module is guaranteed to be imported.
            ytdlp_version = getattr(getattr(yt_dlp, "version", None), "__version__", None)
            self._preroll_supported = _ytdlp_honours_preroll(ytdlp_version)

            # Checked against the *imported* module, not the installed package:
            # setup upgrades the package on disk, but a process that already
            # imported the old yt_dlp keeps it until Music Assistant restarts,
            # and that gap looks exactly like the outage the upgrade fixed.
            if not self._warned_stale_ytdlp and not _ytdlp_can_stream(ytdlp_version):
                self._warned_stale_ytdlp = True
                self.logger.warning(
                    "yt-dlp %s still extracts through the android_vr client, "
                    "which YouTube shut down on 2026-08-17: its URLs stop "
                    "serving after ~1 MiB, so every track dies mid-stream. "
                    "The provider requests %s at startup; restart Music "
                    "Assistant so the upgrade is picked up, or run "
                    "pip install -U --pre 'yt-dlp[default]' in the container.",
                    ytdlp_version,
                    MIN_YTDLP_REQUIREMENT,
                )

            url = f"{YTM_DOMAIN}/watch?v={video_id}"
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "extractor_args": {
                    "youtube": {
                        "skip": ["translated_subs", "dash"]
                    },
                },
            }
            # Anonymous playback deliberately has no "player_client" pin. It is
            # tempting to name the clients that work without an account, but no
            # single list is valid across the yt-dlp range the manifest allows:
            # android_vr does not exist in 2024.01, and android_music was removed
            # by 2026.07, where the remaining android/ios clients are GVS PO-token
            # gated and yield no usable anonymous formats at all. yt-dlp's own
            # defaults track that moving target for us, so let them. See PR #44.
            #
            # Catalog audio stays anonymous: no account is put at risk for what
            # resolves without one. Only an upload, which is private to the
            # account, is resolved with the cookie, either because the uploads
            # listing named it or because the anonymous attempt was refused as
            # private (an upload played before the first library sync). The one
            # opt-in exception is the bot-check fallback: an anonymous attempt
            # refused with "Sign in to confirm you're not a bot" is retried with the
            # cookie, and once that works, catalog audio goes straight to the cookie
            # for COOKIE_PLAYBACK_TTL. self._cookie is only held while uploads or
            # the fallback are on.
            cookie = self._cookie if self._authenticated else ""
            upload = bool(cookie and video_id in self._uploads_by_video)
            bot_fallback = bool(cookie) and self._cookie_playback_fallback
            cookie_window = bot_fallback and time.monotonic() < self._cookie_playback_until
            use_cookie = upload or cookie_window

            def _run(with_cookie: bool) -> dict[str, Any] | None:
                opts = copy.deepcopy(ydl_opts)
                if with_cookie:
                    apply_signed_in_options(opts)
                with yt_dlp.YoutubeDL(opts) as ydl:
                    if with_cookie:
                        try:
                            load_playback_cookies(ydl, cookie)
                        except ValueError as err:
                            raise UnplayableMediaError(str(err)) from None
                    return ydl.extract_info(url, download=False)

            retry_with_cookie = bot_checked = False
            refusal = ""
            try:
                info = _run(use_cookie)
            except yt_dlp.utils.DownloadError as err:
                if cookie_window and not upload:
                    # A cookie that stops working ends the window early: this track
                    # and the ones after it go back to anonymous playback.
                    self._cookie_playback_until = 0.0
                    self.logger.warning("Cookie playback failed; trying anonymous playback")
                    use_cookie = False
                    try:
                        info = _run(False)
                    except yt_dlp.utils.DownloadError as anon_err:
                        raise UnplayableMediaError(str(anon_err)) from anon_err
                else:
                    bot_checked = bot_fallback and _is_bot_check_error(err)
                    if use_cookie or not (
                        cookie and (_is_private_video_error(err) or bot_checked)
                    ):
                        raise UnplayableMediaError(str(err)) from err
                    retry_with_cookie = True
                    refusal = str(err)
            if retry_with_cookie:
                use_cookie = True
                try:
                    info = _run(True)
                except yt_dlp.utils.DownloadError as err:
                    if bot_checked:
                        # The anonymous refusal is the error to act on, and the
                        # cookie attempt's own message stays out of the logs.
                        self.logger.warning("Cookie retry after a bot check failed")
                        raise UnplayableMediaError(refusal) from None
                    raise UnplayableMediaError(str(err)) from err
                if bot_checked:
                    self._cookie_playback_until = time.monotonic() + COOKIE_PLAYBACK_TTL
            if use_cookie and info and "formats" in info:
                info["formats"] = drop_premium_formats(info["formats"])
                if not info["formats"]:
                    raise UnplayableMediaError("No non-Premium audio formats found")

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                if not info or "formats" not in info:
                    raise UnplayableMediaError(f"No formats found for {video_id}")

                # Rank by bitrate, never by container. A bare container name like
                # "m4a" outranks bitrate in a yt-dlp selector, and on a free account
                # the only m4a is itag 139 at 48 kbps, so "m4a/bestaudio/best" picked
                # 48 kbps over the 160 kbps Opus sitting next to it. That was issue
                # #41. The compatibility branch still asks for m4a, but as a filter on
                # bestaudio rather than ahead of it, so it takes the best AAC stream
                # available instead of the worst audio of any kind.
                fmt_selector_str = (
                    "bestaudio/best"
                    if prefer_quality
                    else "bestaudio[ext=m4a]/bestaudio/best"
                )
                try:
                    format_selector = ydl.build_format_selector(fmt_selector_str)
                    stream_format = next(
                        format_selector({"formats": info["formats"]}),
                        None,
                    )
                except Exception:
                    stream_format = None

                if not stream_format:
                    # Last resort: the selector produced nothing, so rank the
                    # audio-only formats ourselves. The previous code took
                    # audio_formats[-1] and relied on yt-dlp listing formats
                    # worst-to-best. That ordering is a convention, not a
                    # contract, and trusting an implicit ordering instead of the
                    # bitrate is the same mistake that produced issue #41 in the
                    # selector. Rank explicitly, mirroring the selector above so
                    # both paths agree on what "best" means.
                    audio_formats = [
                        f for f in info["formats"] if f.get("vcodec") == "none"
                    ]
                    if audio_formats:
                        stream_format = max(
                            audio_formats,
                            key=lambda fmt: _rank_audio_format(fmt, prefer_quality),
                        )
                    else:
                        # No audio-only format at all. Anything here is a video
                        # format and a poor stream, but it is still better than
                        # failing outright, which is what the original code did.
                        stream_format = info["formats"][-1]

                return stream_format

        return await asyncio.to_thread(_extract)

    def _catalog_audio_format(self) -> AudioFormat:
        """Format a catalog entry advertises before any stream is resolved.

        This is necessarily nominal: the real container is only known once
        ``_get_stream_format`` has run. It still has to be broadly right,
        because Music Assistant surfaces it in the UI and uses it to order
        providers when the same track resolves through more than one.

        Every mapping used to claim M4A. Since the issue #41 fix the quality
        branch selects ``bestaudio``, which on a free account is Opus, so the
        advertised format contradicted every stream the provider actually
        handed back. Follow the configured preference instead: Opus when
        ranking by bitrate, M4A when the compatibility toggle pins us to AAC.
        """
        return AudioFormat(
            content_type=ContentType.OPUS if self._prefer_quality else ContentType.M4A,
        )

    def _minimal_track(self, track_id: str) -> Track:
        """Return a bare-minimum Track so playback can still proceed.

        ``track_id`` may be a trimmed (``VIDEOID@start-end``) id: the watch URL
        uses the bare video id while the track keeps the encoded id so the trim
        survives even when metadata lookup failed.
        """
        video_id, _, _ = _split_track_id(track_id)
        return Track(
            item_id=track_id,
            provider=self.instance_id,
            name=video_id,
            provider_mappings={
                ProviderMapping(
                    item_id=track_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/watch?v={video_id}",
                    audio_format=self._catalog_audio_format(),
                )
            },
            artists=[
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id="unknown",
                    provider=self.instance_id,
                    name="Unknown Artist",
                )
            ],
        )

    def _parse_track(self, track_obj: dict, track_number: int = 0) -> Track:
        """Parse a YTM track dict into a Track model object."""
        track_id = track_obj.get("videoId")
        if not track_id:
            raise InvalidDataError("Track is missing videoId")
        track_id = str(track_id)
        name, version = parse_title_and_version(track_obj.get("title", "Unknown"))
        track = Track(
            item_id=track_id,
            provider=self.instance_id,
            name=name,
            version=version,
            provider_mappings={
                ProviderMapping(
                    item_id=track_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    available=track_obj.get("isAvailable", True),
                    url=f"{YTM_DOMAIN}/watch?v={track_id}",
                    audio_format=self._catalog_audio_format(),
                )
            },
            disc_number=0,
            track_number=track_obj.get("trackNumber") or track_number or 0,
        )

        artists_raw = track_obj.get("artists", [])
        if artists_raw:
            track.artists = [
                self._get_artist_item_mapping(a)
                for a in artists_raw
                if (
                    a.get("id")
                    or a.get("channelId")
                    or a.get("browseId")
                    or a.get("name") == "Various Artists"
                    or a.get("artist") == "Various Artists"
                )
            ]
        # Fall back: build a minimal artist mapping from whatever name is available
        if not track.artists and artists_raw:
            first = artists_raw[0]
            name_only = first.get("name", "Unknown Artist")
            track.artists = [
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id=f"unknown_{name_only}",
                    provider=self.instance_id,
                    name=name_only,
                )
            ]
        # A videos-tab search result sometimes carries no artists at all: the
        # plain-YouTube uploads issue #77 exists to surface are exactly the
        # ones whose subtitle has no linked channel. Dropping them would
        # re-lose that content, so they get the same placeholder _minimal_track
        # uses. Everything else keeps the raise: a catalog song without artists
        # is malformed data, not a known shape.
        if not track.artists and track_obj.get("resultType") == "video":
            track.artists = [
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id="unknown",
                    provider=self.instance_id,
                    name="Unknown Artist",
                )
            ]
        if not track.artists:
            raise InvalidDataError("Track is missing artists")

        if track_obj.get("thumbnails"):
            track.metadata.images = self._parse_thumbnails(
                track_obj["thumbnails"], keep_small_frame=True
            )
        album = track_obj.get("album")
        if isinstance(album, dict) and album.get("id"):
            track.album = self._get_item_mapping(MediaType.ALBUM, album["id"], album.get("name", ""))
        if "isExplicit" in track_obj:
            track.metadata.explicit = track_obj["isExplicit"]
        if "duration" in track_obj and str(track_obj["duration"]).isdigit():
            track.duration = int(track_obj["duration"])
        elif "duration_seconds" in track_obj and str(track_obj.get("duration_seconds", "")).isdigit():
            track.duration = int(track_obj["duration_seconds"])
        return track

    def _parse_album(self, album_obj: dict, album_id: str | None = None) -> Album:
        """Parse a YTM album dict into an Album model object."""
        album_id = album_id or album_obj.get("id") or album_obj.get("browseId")
        if not album_id:
            raise InvalidDataError("Album is missing an ID")

        title_raw = album_obj.get("title") or album_obj.get("name") or ""
        name, version = parse_title_and_version(title_raw)
        album = Album(
            item_id=album_id,
            name=name,
            version=version,
            provider=self.instance_id,
            provider_mappings={
                ProviderMapping(
                    item_id=str(album_id),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/playlist?list={album_obj.get('audioPlaylistId', album_id)}",
                )
            },
        )
        if str(album_id).startswith(UPLOAD_ALBUM_ID_PREFIX):
            # Set after construction, as in _parse_upload_track: is_unique is not
            # a constructor argument on every Music Assistant version this
            # supports. An upload album exists on this account only.
            for mapping in album.provider_mappings:
                mapping.is_unique = True
        if album_obj.get("year") and str(album_obj["year"]).isdigit():
            album.year = int(album_obj["year"])
        if "thumbnails" in album_obj:
            album.metadata.images = UniqueList(self._parse_thumbnails(album_obj["thumbnails"]))
        if description := album_obj.get("description"):
            album.metadata.description = unquote(description)
        if "isExplicit" in album_obj:
            album.metadata.explicit = album_obj["isExplicit"]
        if "artists" in album_obj:
            album.artists = UniqueList(
                [
                    self._get_artist_item_mapping(a)
                    for a in album_obj["artists"]
                    if (
                        a.get("id")
                        or a.get("channelId")
                        or a.get("browseId")
                        or a.get("name") == "Various Artists"
                        or a.get("artist") == "Various Artists"
                    )
                ]
            )
        album_type_raw = album_obj.get("type", "")
        if album_type_raw == "Single":
            album.album_type = AlbumType.SINGLE
        elif album_type_raw == "EP":
            album.album_type = AlbumType.EP
        elif album_type_raw == "Album":
            album.album_type = AlbumType.ALBUM
        else:
            album.album_type = AlbumType.UNKNOWN
        inferred = infer_album_type(name, version)
        if inferred in (AlbumType.SOUNDTRACK, AlbumType.LIVE):
            album.album_type = inferred
        return album

    def _parse_artist(self, artist_obj: dict) -> Artist:
        """Parse a YTM artist dict into an Artist model object."""
        artist_id = (
            artist_obj.get("channelId")
            or artist_obj.get("browseId")  # search results (filter="artists") use browseId
            or artist_obj.get("id")
        )
        if not artist_id and (
            artist_obj.get("name") == "Various Artists"
            or artist_obj.get("artist") == "Various Artists"
        ):
            artist_id = VARIOUS_ARTISTS_YTM_ID
        if not artist_id:
            raise InvalidDataError("Artist is missing an ID")
        artist = Artist(
            item_id=artist_id,
            # search results (filter="artists") use the "artist" key for the
            # display name instead of "name". Final fallback is unconditional so
            # a present-but-empty value cannot leak through as the name.
            name=artist_obj.get("name") or artist_obj.get("artist") or "Unknown Artist",
            provider=self.instance_id,
            provider_mappings={
                ProviderMapping(
                    item_id=str(artist_id),
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/channel/{artist_id}",
                )
            },
        )
        if "description" in artist_obj:
            artist.metadata.description = artist_obj["description"]
        if artist_obj.get("thumbnails"):
            artist.metadata.images = self._parse_thumbnails(artist_obj["thumbnails"])
        return artist

    def _parse_playlist(
        self,
        playlist_obj: dict,
        *,
        keep_small_frame: bool = False,
        fallback_id: str | None = None,
    ) -> Playlist:
        """Parse a YTM playlist dict into a Playlist model object.

        ``keep_small_frame`` is for home feed cards (issue #96). Elsewhere a
        playlist whose only cover is a video frame gets Music Assistant's
        generated collage instead, but a recommendation card gets no collage,
        so there the frame beats no artwork at all.

        ``fallback_id`` supplies the id when the payload carries none.
        ``get_playlist()`` returns detail objects with ``"id": None`` and no
        ``playlistId`` or ``browseId`` whenever the header's play button
        carries no ``watchEndpoint``, which is the only place ytmusicapi reads
        the id from. Measured in November 2026 on two header shapes: a
        ``watchPlaylistEndpoint`` button, served when no entry on the first
        page is playable (issue #103), and a play-first header without a
        ``playNavigationEndpoint``, served to some visitor sessions for
        ordinary playlists. The resulting empty item id made the item
        unplayable: Music Assistant resolved the URI to ``<provider>://playlist/``
        and then raised "No playable items found", and importing it into the
        library failed on an ``assert item_id``.
        """
        # ytmusicapi uses different key names depending on context:
        #   get_playlist()  → "id"
        #   search results  → "browseId"  (e.g. "VLPLxxx")
        #   some contexts   → "playlistId"
        playlist_id = (
            playlist_obj.get("id")
            or playlist_obj.get("playlistId")
            or playlist_obj.get("browseId")
            or fallback_id
            or ""
        )
        # ytmusicapi sends the title as None when a home feed card has none.
        playlist_name = playlist_obj.get("title") or "Unknown Playlist"
        playlist = Playlist(
            item_id=playlist_id,
            provider=self.instance_id,
            name=playlist_name,
            provider_mappings={
                ProviderMapping(
                    item_id=playlist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/playlist?list={playlist_id}",
                )
            },
            is_editable=False,
        )
        if "description" in playlist_obj:
            playlist.metadata.description = playlist_obj["description"]
        if playlist_obj.get("thumbnails"):
            playlist.metadata.images = self._parse_thumbnails(
                playlist_obj["thumbnails"], keep_small_frame=keep_small_frame
            )
        authors = playlist_obj.get("author")
        if isinstance(authors, str):
            playlist.owner = authors
        elif isinstance(authors, list) and authors:
            playlist.owner = authors[0].get("name", self.name)
        elif isinstance(authors, dict):
            playlist.owner = authors.get("name", self.name)
        else:
            playlist.owner = self.name
        return playlist

    def _parse_podcast(self, podcast_obj: dict, podcast_id: str | None = None) -> Podcast:
        """Parse a YTM podcast dict into a Podcast model object.

        ``podcast_id`` overrides whatever the payload carries, because the show
        detail response does not repeat its own id and the search result spells
        it as an ``MPSP``-prefixed browse id.
        """
        resolved_id = podcast_id or _strip_podcast_browse_prefix(
            podcast_obj.get("podcastId") or podcast_obj.get("browseId") or ""
        )
        if not resolved_id:
            raise InvalidDataError("Podcast is missing an ID")
        podcast = Podcast(
            item_id=resolved_id,
            provider=self.instance_id,
            name=podcast_obj.get("title") or "Unknown Podcast",
            provider_mappings={
                ProviderMapping(
                    item_id=resolved_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/playlist?list={resolved_id}",
                )
            },
        )
        if description := _description_text(podcast_obj.get("description")):
            podcast.metadata.description = description
        author = podcast_obj.get("author") or podcast_obj.get("channel")
        if isinstance(author, dict):
            podcast.publisher = author.get("name")
        elif isinstance(author, str):
            podcast.publisher = author
        if podcast_obj.get("thumbnails"):
            podcast.metadata.images = self._parse_thumbnails(podcast_obj["thumbnails"])
        if isinstance(episodes := podcast_obj.get("episodes"), list):
            podcast.total_episodes = len(episodes)
        return podcast

    def _parse_podcast_episode(
        self, episode_obj: dict, podcast: Podcast, position: int = 0
    ) -> PodcastEpisode:
        """Parse a YTM episode dict into a PodcastEpisode model object."""
        video_id = episode_obj.get("videoId")
        if not video_id:
            raise InvalidDataError("Podcast episode is missing videoId")
        item_id = _episode_item_id(podcast.item_id, video_id)
        episode = PodcastEpisode(
            item_id=item_id,
            provider=self.instance_id,
            name=episode_obj.get("title") or "Unknown Episode",
            position=position,
            podcast=podcast,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=f"{YTM_DOMAIN}/watch?v={video_id}",
                    audio_format=self._catalog_audio_format(),
                )
            },
        )
        if (duration := _parse_duration_words(episode_obj.get("duration"))) is not None:
            episode.duration = duration
        if description := _description_text(episode_obj.get("description")):
            episode.metadata.description = description
        if episode_obj.get("thumbnails"):
            episode.metadata.images = self._parse_thumbnails(episode_obj["thumbnails"])
        # Deliberately no release_date. The "date" key on an anonymous response
        # holds a view count ("591K views"), not a date, on every episode of
        # every show checked. Parsing it would either raise or, worse, land a
        # nonsense date on the item.
        #
        # fully_played and resume_position_ms are also left unset: None tells
        # Music Assistant to use its own resume point, which is better than us
        # inventing one from a field YouTube does not give us anonymously.
        return episode

    def _parse_thumbnails(
        self, thumbnails_obj: list[dict], *, keep_small_frame: bool = False
    ) -> list[MediaItemImage]:
        """Convert YTM thumbnail list to MediaItemImage list.

        ``keep_small_frame`` is for tracks and home feed cards only: a playlist
        without a THUMB gets a generated collage from Music Assistant, which
        beats a 400 px frame, but a recommendation card gets no collage.
        """
        result: list[MediaItemImage] = []
        processed = set()
        # Widest video frame the size filter below drops (sorted widest first).
        small_frame: str | None = None
        for img in sorted(thumbnails_obj, key=lambda w: w.get("width", 0), reverse=True):
            url: str = img.get("url", "")
            if not url:
                continue
            url_base = url.split("=w")[0]
            width: int = img.get("width", 0)
            height: int = img.get("height", 1)
            ratio: float = width / height if height else 1.0
            image_type = (
                ImageType.LANDSCAPE
                if "maxresdefault" in url or ratio > 2.0
                else ImageType.THUMB
            )
            if "=w" not in url and width < 500:
                if small_frame is None and width and "ytimg.com/vi" in url:
                    small_frame = url
                continue
            if "=w" in url and width < 600:
                url = f"{url_base}=w600-h600-p"
                image_type = ImageType.THUMB
            if (url_base, image_type) in processed:
                continue
            processed.add((url_base, image_type))
            result.append(
                MediaItemImage(
                    type=image_type,
                    path=url,
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
            )
        # Music Assistant only takes THUMB images for queue items and player
        # artwork, and sends its logo to Cast and every other player without
        # one. Video uploads can end up with none: a 16:9 maxresdefault is typed
        # LANDSCAPE, and search and playlist rows carry a single 400x225 frame
        # the filter above drops. Fall back to the widest kept image, or for a
        # track to the widest dropped video frame (issue #90).
        if not any(img.type == ImageType.THUMB for img in result):
            fallback = result[0].path if result else None
            if fallback is None and keep_small_frame:
                fallback = small_frame
            if fallback and "=w" in fallback:
                # Size-param URLs crop to a square server-side, as above.
                fallback = f"{fallback.split('=w')[0]}=w600-h600-p"
            if fallback:
                result.append(
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=fallback,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                )
        return result

    def _get_item_mapping(
        self, media_type: MediaType, key: str, name: str, year: int | None = None
    ) -> ItemMapping:
        mapping = ItemMapping(
            media_type=media_type,
            item_id=key,
            provider=self.instance_id,
            name=name,
        )
        if year is not None:
            # Upstream ItemMapping carries a year; this provider never set one,
            # so an album reached through a track had no release year at all.
            # Issue #53.
            mapping.year = year
        return mapping

    async def _attach_album_years(self, tracks: list[Track]) -> None:
        """Fill in the release year on each track's album, in place.

        A track parsed from a playlist or a search result carries only
        ``{"id", "name"}`` for its album, so the year has to come from an album
        lookup. That is only affordable because ``get_album`` is cached for a
        month: in steady state this costs nothing, and a cold cache costs one
        request per distinct album rather than one per track.

        Bounded on both axes. Concurrency is capped so a cold cache does not
        arrive as a burst, and the number of distinct albums is capped so one
        pathological playlist cannot become hundreds of requests. Past the cap
        the remaining tracks simply keep a year of None, which is what they had
        before this existed.

        Never raises: a year is a nice-to-have, and failing a playlist load over
        one is a bad trade. Requested in issue #53.
        """
        wanted: dict[str, list[ItemMapping]] = {}
        for track in tracks:
            album = getattr(track, "album", None)
            album_id = getattr(album, "item_id", None)
            if album_id and getattr(album, "year", None) is None:
                wanted.setdefault(album_id, []).append(album)
        if not wanted:
            return

        album_ids = list(wanted)[:ALBUM_YEAR_LOOKUP_LIMIT]
        if len(wanted) > ALBUM_YEAR_LOOKUP_LIMIT:
            self.logger.debug(
                "album-year lookup capped at %d of %d distinct albums",
                ALBUM_YEAR_LOOKUP_LIMIT,
                len(wanted),
            )
        semaphore = asyncio.Semaphore(ALBUM_YEAR_LOOKUP_CONCURRENCY)

        async def _fill(album_id: str) -> None:
            async with semaphore:
                try:
                    album = await self.get_album(album_id)
                except Exception as err:  # noqa: BLE001 - a missing year is not an error
                    self.logger.debug("album-year lookup failed for %s: %s", album_id, err)
                    return
            if album.year:
                for mapping in wanted[album_id]:
                    mapping.year = album.year

        await asyncio.gather(*(_fill(album_id) for album_id in album_ids))

    def _get_artist_item_mapping(self, artist_obj: dict) -> ItemMapping:
        # search results (filter="artists") key the id as "browseId" and the
        # display name as "artist" instead of "channelId"/"name".
        artist_id = (
            artist_obj.get("id")
            or artist_obj.get("channelId")
            or artist_obj.get("browseId")
        )
        if not artist_id and (
            artist_obj.get("name") == "Various Artists"
            or artist_obj.get("artist") == "Various Artists"
        ):
            artist_id = VARIOUS_ARTISTS_YTM_ID
        return self._get_item_mapping(
            MediaType.ARTIST,
            artist_id or "",
            # Unconditional final fallback: a present-but-empty "artist" value
            # must not leak through (dict.get default only fires when absent).
            artist_obj.get("name") or artist_obj.get("artist") or "Unknown",
        )

    async def _install_packages(self) -> None:
        """Install required packages, upgrading yt-dlp past the android_vr cutoff.

        The yt-dlp requirement carries the MIN_YTDLP_REQUIREMENT floor rather
        than a bare name, and that difference is what actually delivers the
        2026-08 fix to existing installs: Music Assistant skips manifest
        requirements without ``==``, and pip never touches an
        already-satisfied bare requirement, so a floor here at setup is the
        only hook that runs on every provider load.

        An install failure degrades to a warning while something importable
        exists: a stale yt-dlp plays nothing but browses fine, and the stream
        path warns about staleness itself, whereas refusing to load would
        take browsing down with it (and the import checks below still stop a
        genuinely absent package).
        """
        for pkg in (MIN_YTDLP_REQUIREMENT, "ytmusicapi"):
            try:
                await install_package(pkg)
            except Exception as err:  # noqa: BLE001 - degrade to what's installed
                self.logger.warning(
                    "could not install or upgrade %s: %s. Continuing with "
                    "whatever is already installed.",
                    pkg,
                    err,
                )
        try:
            await asyncio.to_thread(importlib.import_module, "yt_dlp")
        except ImportError as err:
            raise SetupFailedError("yt-dlp failed to install") from err
        try:
            await asyncio.to_thread(importlib.import_module, "ytmusicapi")
        except ImportError as err:
            raise SetupFailedError("ytmusicapi failed to install") from err
