"""Tests for the metadata language and location settings (issue #111).

All offline: ytmusicapi is replaced by small stand-ins in ``sys.modules``, so the
tests neither depend on the installed version nor build a real client.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType

import ytmusic_free as ytm

INSTANCE_ID = "ytmusic_free--locale"
COOKIE = "__Secure-3PAPISID=abc; SID=def; HSID=h; SSID=s"


class _Config:
    def __init__(self, values):
        self._values = values

    def get_value(self, key):
        return self._values.get(key)


@pytest.fixture
def constants(monkeypatch):
    """A ytmusicapi.constants with a small, known set of languages and locations."""
    module = types.SimpleNamespace(
        SUPPORTED_LANGUAGES={"en", "ja", "de", "zh_TW"},
        SUPPORTED_LOCATIONS={"JP", "US", "DE"},
    )
    monkeypatch.setitem(sys.modules, "ytmusicapi.constants", module)
    return module


@pytest.fixture
def fake_ytmusicapi(monkeypatch):
    """A ytmusicapi whose YTMusic records the arguments of every client it builds."""
    created: list[dict] = []

    def _ytmusic(**kwargs):
        created.append(kwargs)
        return MagicMock(name="YTMusic")

    module = types.SimpleNamespace(YTMusic=_ytmusic, created=created)
    monkeypatch.setitem(sys.modules, "ytmusicapi", module)
    return module


def _locale(provider, values):
    provider.config = _Config(values)
    return provider._configured_locale()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_language_setting_lists_every_language_and_defaults_to_english():
    entry = next(e for e in ytm._build_config_entries() if e.key == ytm.CONF_LANGUAGE)
    assert entry.default_value == ytm.DEFAULT_LANGUAGE == "en"
    assert [option.value for option in entry.options] == list(ytm.METADATA_LANGUAGES)


def test_location_setting_defaults_to_youtubes_own_choice():
    entry = next(e for e in ytm._build_config_entries() if e.key == ytm.CONF_LOCATION)
    assert entry.default_value == ""


def test_every_offered_language_is_one_ytmusicapi_accepts():
    """No pick from the dropdown may fail. tests/verify_server_contract.py checks the
    same against the ytmusicapi each Music Assistant image ships."""
    constants = pytest.importorskip("ytmusicapi.constants")
    assert set(ytm.METADATA_LANGUAGES) <= set(constants.SUPPORTED_LANGUAGES)


# ---------------------------------------------------------------------------
# Reading the settings
# ---------------------------------------------------------------------------


def test_unset_settings_keep_english_and_no_location(provider, constants):
    assert _locale(provider, {}) == ("en", "")


def test_a_location_is_trimmed_and_upper_cased(provider, constants):
    assert _locale(provider, {ytm.CONF_LANGUAGE: "ja", ytm.CONF_LOCATION: " jp "}) == (
        "ja",
        "JP",
    )


def test_an_unsupported_language_falls_back_to_english(provider, constants, caplog):
    with caplog.at_level(logging.WARNING):
        assert _locale(provider, {ytm.CONF_LANGUAGE: "xx"}) == ("en", "")
    assert "'xx'" in caplog.text


def test_an_unsupported_location_is_left_to_youtube(provider, constants, caplog):
    with caplog.at_level(logging.WARNING):
        assert _locale(provider, {ytm.CONF_LANGUAGE: "de", ytm.CONF_LOCATION: "XX"}) == (
            "de",
            "",
        )
    assert "'XX'" in caplog.text


# ---------------------------------------------------------------------------
# Clients and headers
# ---------------------------------------------------------------------------


def test_default_clients_are_built_exactly_as_before(provider, fake_ytmusicapi):
    provider._create_ytmusic_client()
    provider._create_ytmusic_client(auth={"cookie": "c"}, user="brand")

    assert fake_ytmusicapi.created == [{}, {"auth": {"cookie": "c"}, "user": "brand"}]


def test_clients_carry_the_language_and_location(provider, fake_ytmusicapi):
    provider._language, provider._location = "ja", "JP"

    provider._create_ytmusic_client()
    provider._create_ytmusic_client(auth={"cookie": "c"}, user=None)

    assert fake_ytmusicapi.created == [
        {"language": "ja", "location": "JP"},
        {"auth": {"cookie": "c"}, "user": None, "language": "ja", "location": "JP"},
    ]


@pytest.mark.parametrize(
    ("language", "header"),
    [("en", "en-US,en;q=0.5"), ("ja", "ja,en;q=0.5"), ("zh_TW", "zh-TW,en;q=0.5")],
)
def test_the_cookie_path_asks_for_the_language(provider, language, header):
    provider._language = language
    assert provider._build_auth_headers(COOKIE)["accept-language"] == header


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

SONG = {
    "resultType": "song",
    "videoId": "vid1",
    "title": "Song",
    "artists": [{"id": "UCart", "name": "Artist"}],
}


def _client(by_filter):
    client = MagicMock()
    client.search = MagicMock(
        side_effect=lambda query, filter, limit: list(by_filter.get(filter, []))
    )
    return client


def test_a_localized_search_that_finds_nothing_asks_in_english(provider):
    provider._language = "ja"
    provider._ytmusic = _client({})
    provider._ytmusic_english = _client({"songs": [SONG]})

    results = asyncio.run(provider.search("foo", [MediaType.TRACK]))

    assert [track.item_id for track in results.tracks] == ["vid1"]
    filters = [call.kwargs["filter"] for call in provider._ytmusic_english.search.call_args_list]
    assert sorted(filters) == ["songs", "videos"]


def test_a_localized_search_with_results_stays_localized(provider):
    provider._language = "ja"
    provider._ytmusic = _client({"songs": [SONG]})
    provider._ytmusic_english = _client({})

    results = asyncio.run(provider.search("foo", [MediaType.TRACK]))

    assert len(results.tracks) == 1
    filters = [call.kwargs["filter"] for call in provider._ytmusic_english.search.call_args_list]
    assert filters == ["videos"]


def test_an_english_search_never_asks_twice(provider):
    provider._ytmusic = _client({})
    provider._ytmusic_english = _client({"songs": [SONG]})

    results = asyncio.run(provider.search("foo", [MediaType.TRACK]))

    assert results.tracks == []
    provider._ytmusic_english.search.assert_not_called()


def test_the_english_client_is_anonymous_and_keeps_the_location(provider, fake_ytmusicapi):
    provider._location = "JP"

    provider._english_search("foo", "songs", 5)
    provider._english_search("bar", "albums", 5)

    assert fake_ytmusicapi.created == [{"location": "JP"}]


# ---------------------------------------------------------------------------
# Cached lookups
# ---------------------------------------------------------------------------


def _cache(stored):
    cache = MagicMock()
    cache.get = AsyncMock(return_value=stored)
    cache.set = AsyncMock()
    cache.delete = AsyncMock()
    cache.clear = AsyncMock()
    return cache


def _apply(provider, stored, language="en", location=""):
    provider.instance_id = INSTANCE_ID
    provider.mass = types.SimpleNamespace(cache=_cache(stored))
    provider._language, provider._location = language, location
    asyncio.run(provider._apply_metadata_locale())
    return provider.mass.cache


def test_an_english_cache_from_before_the_setting_is_kept(provider):
    cache = _apply(provider, None)

    cache.delete.assert_not_called()
    cache.set.assert_awaited_once()
    assert cache.set.await_args.args == (ytm.METADATA_LOCALE_CACHE_KEY, "en:")
    assert cache.set.await_args.kwargs["persistent"] is True


@pytest.mark.parametrize(
    ("stored", "language", "location"),
    [(None, "ja", "JP"), ("ja:JP", "en", ""), ("ja:JP", "ja", ""), ("en:", "en", "US")],
    ids=["first-language", "back-to-english", "location-dropped", "location-added"],
)
def test_a_changed_locale_clears_the_instances_cache(provider, stored, language, location):
    cache = _apply(provider, stored, language, location)

    cache.delete.assert_awaited_once_with(None, provider=INSTANCE_ID)
    # Music Assistant 2.11 files assembled listings under "<instance>://...".
    cache.clear.assert_awaited_once_with(provider_filter=f"{INSTANCE_ID}://")
    assert cache.set.await_args.args == (ytm.METADATA_LOCALE_CACHE_KEY, f"{language}:{location}")


def test_an_unchanged_locale_leaves_the_cache_alone(provider):
    cache = _apply(provider, "ja:JP", "ja", "JP")

    cache.delete.assert_not_called()
    cache.clear.assert_not_called()
    cache.set.assert_not_called()


def test_a_failed_listing_clear_is_retried_on_the_next_load(provider):
    """The stored locale must survive, or the next load would see no change."""
    provider.instance_id = INSTANCE_ID
    provider.mass = types.SimpleNamespace(cache=_cache("ja:JP"))
    provider.mass.cache.clear.side_effect = RuntimeError("database locked")

    asyncio.run(provider._apply_metadata_locale())

    provider.mass.cache.delete.assert_not_called()
    provider.mass.cache.set.assert_not_called()


def test_a_failing_cache_never_fails_the_load(provider):
    provider.instance_id = INSTANCE_ID
    provider.mass = types.SimpleNamespace(cache=_cache(None))
    provider.mass.cache.get.side_effect = RuntimeError("database locked")
    provider._language = "ja"

    asyncio.run(provider._apply_metadata_locale())

    provider.mass.cache.delete.assert_not_called()
