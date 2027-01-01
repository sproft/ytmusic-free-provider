"""Assert the provider still loads against the real Music Assistant server package.

Run inside the image built by ``Dockerfile``, which is
``FROM ghcr.io/music-assistant/server:<MA_VERSION>`` with the provider copied into
site-packages, so the interpreter there has the genuine server package::

    docker run --rm -i --entrypoint /app/venv/bin/python \\
        local-test-image:latest - < tests/verify_server_contract.py

Nothing else in CI executes these imports. ``tests/python`` replaces
``music_assistant`` with a stub in ``conftest.py``, and the models-contract job
installs only ``music_assistant_models``. The server package is not published on
PyPI at all (upstream ships it as a GitHub release asset), so this image is the
only cheap place a real import can happen. Issue #66.

Deliberately not folded into ``tests/ma_contract.py``. That table describes
``music_assistant_models`` and is imported by two pytest suites; this runs inside
the container, where the tests directory is not mounted. Staying self-contained
is what lets it be piped in on stdin.

Not named ``test_*.py`` on purpose: ``pytest.ini`` sets ``testpaths = tests/python``
and ``python_files = test_*.py``, and this must not be collected by a suite whose
whole premise is that the server package is stubbed out.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import typing
from types import SimpleNamespace

# Parameters of ``music_assistant.controllers.cache.use_cache`` that the provider
# passes. It decorates twelve methods, five of them through ``_cache_answers``,
# every one of them as ``@use_cache(<int>, allow_expired_cache=True)``. Six also pass
# ``cache_checksum``: the three long-lived lookups that return tracks, so a
# parser change can retire their 30-day entries (issue #90), the home feed, so
# a change of its row limit retires the shorter feed (issue #96), and the two
# playlist lookups, so a playlist parsing fix retires their entries (issue
# #103). Losing any of these names is a TypeError raised while the class body
# executes.
REQUIRED_USE_CACHE_PARAMS = ("expiration", "allow_expired_cache", "cache_checksum")

# Not passed by the provider, and that is exactly why it needs asserting here.
# ``get_playlist_tracks`` is only correct because Music Assistant bypasses the
# cache for playback and refill: browsing a mix gets the stable cached list while
# playing it gets a freshly rolled one. That behaviour is ``allow_bypass``
# defaulting to on, plus the ``BYPASS_CACHE`` context variable. If it went away,
# dynamic playlists would quietly freeze for three hours at a time, which is
# issue #56 reopened, and every other check here would stay green.
REQUIRED_BYPASS_NAMES = ("allow_bypass",)

# Server hooks the provider must override, with sample positional arguments to
# bind against both signatures. Music Assistant 2.10 replaced recommendations()
# with these two and left no shim: their base versions raise NotImplementedError
# once RECOMMENDATIONS is declared, so a provider that misses them imports and
# loads fine and simply shows no rows (issue #96). An import cannot catch that,
# hence the explicit check, plus the generic sweep in check_provider_hooks for
# the next hook upstream gates the same way.
REQUIRED_PROVIDER_HOOKS = {
    "get_recommendations": (),
    "get_recommendation_items": ("row_id",),
}

# Passed by name to on_played, which drives the history option; a rename would fail
# every report inside a background task without a trace in the UI.
ON_PLAYED_KWARGS = (
    "media_type",
    "prov_item_id",
    "fully_played",
    "position",
    "media_item",
    "is_playing",
)

# The base-class pattern that turns a declared feature into a hard failure:
# ``if ProviderFeature.X in self.supported_features: raise NotImplementedError``.
# Only the positive form. ``browse`` uses ``not in`` and falls back instead.
_FEATURE_GATE = re.compile(
    r"if\s+ProviderFeature\.(\w+)\s+in\s+self\.supported_features\s*:\s*"
    r"raise\s+NotImplementedError"
)


def main() -> None:
    """Import the provider for real, then check what the import cannot prove."""
    import music_assistant.providers.ytmusic_free as provider

    # That import is most of the contract on its own, and it is worth being
    # explicit about how much it covers. Both feature sets are built at module
    # scope from ``ProviderFeature`` attribute access, and the ``@use_cache(...)``
    # decorators are evaluated while the class body executes, so a dropped enum
    # member or a changed decorator signature fails on this line rather than in
    # front of a user. It also covers the other four server symbols the provider
    # imports: infer_album_type, install_package, parse_title_and_version and
    # MusicProvider.
    print(f"provider imported from {provider.__file__}")

    from music_assistant.controllers.cache import BYPASS_CACHE, use_cache

    params = inspect.signature(use_cache).parameters
    missing = [
        name for name in (*REQUIRED_USE_CACHE_PARAMS, *REQUIRED_BYPASS_NAMES) if name not in params
    ]
    if missing:
        raise SystemExit(
            f"use_cache lost parameters the provider relies on: {missing}. "
            "See tests/verify_server_contract.py for why each one matters, and "
            "issue #66."
        )

    print(f"use_cache signature ok: {', '.join(params)}")
    print(f"BYPASS_CACHE ok: {BYPASS_CACHE!r}")

    check_provider_hooks(provider)
    check_on_played_contract(provider)
    check_ytmusicapi_contract()
    check_auth_notice_contract()
    check_cache_contract()
    check_failed_lookups_stay_uncached(provider)
    check_metadata_languages(provider)
    print("server contract ok")


def check_provider_hooks(provider) -> None:
    """Fail when a feature we declare lands on a base hook that raises (issue #96).

    Every hook is looked up through the MRO, never by reading
    music_provider.py: on 2.11 the recommendation hooks live in a mixin, and
    there ``MusicProvider.browse`` shadows a mixin ``browse`` whose source
    carries a positive gate that never runs.
    """
    from music_assistant.models.music_provider import MusicProvider

    ours = provider.YoutubeMusicFreeProvider
    for name, args in REQUIRED_PROVIDER_HOOKS.items():
        base = getattr(MusicProvider, name, None)
        if base is None:
            raise SystemExit(
                f"MusicProvider has no {name}() any more; upstream renamed the "
                "recommendation hooks again. See issue #96."
            )
        mine = getattr(ours, name)
        if mine is base:
            raise SystemExit(f"the provider does not override {name}(); see issue #96.")
        for label, fn in (("base", base), ("provider", mine)):
            try:
                inspect.signature(fn).bind(None, *args)
            except TypeError as err:
                raise SystemExit(f"{label} {name}() no longer takes {args}: {err}") from err

    declared = {
        feature.name for feature in provider.BASE_FEATURES | provider.AUTHENTICATED_FEATURES
    }
    unhandled = []
    for name, fn in inspect.getmembers(MusicProvider, inspect.iscoroutinefunction):
        try:
            source = inspect.getsource(fn)
        except (OSError, TypeError):
            continue
        for feature in _FEATURE_GATE.findall(source):
            if feature in declared and getattr(ours, name) is fn:
                unhandled.append(f"{name}() (ProviderFeature.{feature})")
    if unhandled:
        raise SystemExit(
            "the provider declares features whose base hooks raise NotImplementedError "
            f"and does not override them: {', '.join(sorted(unhandled))}. See issue #96."
        )
    print(f"provider hooks ok: {', '.join(REQUIRED_PROVIDER_HOOKS)}")


def check_on_played_contract(provider) -> None:
    """Fail when on_played no longer takes the arguments the server passes by name."""
    from music_assistant.models.music_provider import MusicProvider

    kwargs = dict.fromkeys(ON_PLAYED_KWARGS)
    for label, fn in (
        ("base", MusicProvider.on_played),
        ("provider", provider.YoutubeMusicFreeProvider.on_played),
    ):
        try:
            inspect.signature(fn).bind(None, **kwargs)
        except TypeError as err:
            raise SystemExit(
                f"{label} on_played() no longer takes {ON_PLAYED_KWARGS}: {err}"
            ) from err
    print("on_played signature ok")


def check_ytmusicapi_contract() -> None:
    """Fail when YTMusic._send_get_request no longer takes a URL as its only required argument.

    The history pings call this private method; a change would fail them all with one warning.
    """
    import ytmusicapi

    version = getattr(ytmusicapi, "__version__", "(unknown version)")
    # The mixins' typing.Protocol declares an empty stub of it, which is not the method.
    owner = next((c for c in ytmusicapi.YTMusic.__mro__ if "_send_get_request" in vars(c)), None)
    if owner is None or typing.is_protocol(owner):
        raise SystemExit(f"ytmusicapi {version} has no YTMusic._send_get_request() any more.")
    send = vars(owner)["_send_get_request"]
    try:
        inspect.signature(send).bind(None, "https://s.youtube.com/api/stats/playback")
    except TypeError as err:
        raise SystemExit(
            f"ytmusicapi {version}: YTMusic._send_get_request() no longer takes a URL "
            f"as its only required argument: {err}"
        ) from err
    print(f"ytmusicapi {version} _send_get_request signature ok")


def check_auth_notice_contract() -> None:
    """Check the server pieces the cookie auth notice stands on (issue #92).

    The provider guards every one of these with getattr, so losing one does not
    break loading. It silently brings back the failure the notice exists to
    end: cookie auth falls over and nothing in the UI says so. Hence a check
    here rather than a crash there.
    """
    from music_assistant_models.config_entries import ProviderConfig, ProviderError
    from music_assistant_models.enums import ProviderStatus, ProviderType
    from music_assistant_models.errors import LoginFailed, SetupFailedError

    from music_assistant.controllers.config import ConfigController
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.provider import Provider

    update = getattr(ConfigController, "update_provider_last_error", None)
    if not callable(update):
        raise SystemExit(
            "ConfigController.update_provider_last_error is gone; the cookie auth "
            "notice can no longer be shown. See issue #92."
        )
    # The provider calls it as update(instance_id, error); a TypeError there is
    # swallowed into a debug log.
    try:
        inspect.signature(update).bind(None, "instance_id", None)
    except TypeError as err:
        raise SystemExit(
            f"update_provider_last_error no longer takes (instance_id, error): {err}"
        ) from err
    # _sync_auth_notice checks the instance is still registered through this
    # property and skips the write without it.
    if not isinstance(inspect.getattr_static(MusicAssistant, "providers", None), property):
        raise SystemExit("MusicAssistant.providers is gone; the auth notice is never written.")
    if "data" not in inspect.signature(MusicAssistant.signal_event).parameters:
        raise SystemExit("MusicAssistant.signal_event lost its data parameter.")
    for hook in ("loaded_in_mass", "unload"):
        if not callable(getattr(Provider, hook, None)):
            raise SystemExit(f"Provider base lost {hook}(); the auth notice relies on it.")
    if "is_removed" not in inspect.signature(Provider.unload).parameters:
        raise SystemExit("Provider.unload lost its is_removed parameter.")
    # ``initialized`` is assigned in __init__, so it is checked in the source
    # rather than on the class.
    if "self.initialized" not in inspect.getsource(Provider.__init__):
        raise SystemExit("Provider base no longer sets self.initialized.")

    # The badge the notice is meant to carry. _provider_status is private, so a
    # rename only skips this part; a changed mapping fails it.
    try:
        from music_assistant.controllers.config.helpers import _provider_status
    except ImportError:
        print("auth notice: _provider_status not found, status mapping not checked")
    else:
        expected = {
            LoginFailed.error_code: ProviderStatus.AUTH_REQUIRED,
            # The startup notice that does not blame the cookie. ERROR is the
            # status the provider settings page offers its Reload button on.
            SetupFailedError.error_code: ProviderStatus.ERROR,
        }
        for code, wanted in expected.items():
            conf = ProviderConfig(
                values={},
                type=ProviderType.MUSIC,
                domain="ytmusic_free",
                instance_id="ytmusic_free--contract",
                last_error=ProviderError(error_code=code, message="notice"),
            )
            status = _provider_status(conf, True)
            if status != wanted:
                raise SystemExit(
                    f"a loaded provider with last_error code {code} now reads {status}, "
                    f"not {wanted}; revisit the error codes in _sync_auth_notice."
                )
    print("auth notice contract ok")


def check_cache_contract() -> None:
    """Fail when the cache calls behind the metadata locale stop binding (issue #111).

    _apply_metadata_locale swallows every failure so a cache problem never stops
    a load, which also means a renamed parameter would quietly stop it clearing
    the cache after a settings change. These are the exact calls it makes.
    """
    from music_assistant.controllers.cache import CacheController

    calls = {
        "get": (("metadata_locale",), {"provider": "ytmusic_free--contract"}),
        "set": (
            ("metadata_locale", "ja:JP"),
            {"expiration": 1, "provider": "ytmusic_free--contract", "persistent": True},
        ),
        "delete": ((None,), {"provider": "ytmusic_free--contract"}),
        "clear": ((), {"provider_filter": "ytmusic_free--contract://"}),
    }
    for name, (args, kwargs) in calls.items():
        try:
            inspect.signature(getattr(CacheController, name)).bind(None, *args, **kwargs)
        except (AttributeError, TypeError) as err:
            raise SystemExit(
                f"CacheController.{name} no longer takes the provider's call: {err}"
            ) from err
    print("cache contract ok")


def check_failed_lookups_stay_uncached(provider) -> None:
    """Fail when use_cache starts to store something for a method that raises.

    _cache_answers relies on it to keep the stand-in for a missing answer out of the
    cache, where it would stay for up to 30 days. The unit suite cannot tell, because its
    use_cache is a stand-in too.
    """
    stored: list[object] = []
    tasks: list[asyncio.Task] = []

    class Cache:
        async def get(self, *args, **kwargs):  # noqa: ARG002 - Music Assistant 2.9
            return None

        async def get_with_freshness(self, *args, **kwargs):  # noqa: ARG002
            return None, False, False

        async def set(self, key, data, **kwargs):  # noqa: ARG002
            stored.append(data)

    def create_task(coroutine, **kwargs):  # noqa: ARG001
        tasks.append(asyncio.ensure_future(coroutine))
        return tasks[-1]

    class Lookups:
        domain = instance_id = "ytmusic_free--contract"
        mass = SimpleNamespace(cache=Cache(), create_task=create_task)

        @provider._cache_answers(60, allow_expired_cache=True, cache_checksum="1")
        async def look_up(self, item_id: str) -> list[str]:
            if item_id == "unanswered":
                raise provider._LookupFailed(["stand-in"])
            return ["answer"]

    async def look_up_both() -> list[list[str]]:
        results = [await Lookups().look_up(item_id) for item_id in ("unanswered", "answered")]
        while tasks:
            await tasks.pop()
        return results

    results = asyncio.run(look_up_both())
    if results != [["stand-in"], ["answer"]] or stored != [["answer"]]:
        raise SystemExit(
            f"failed lookups no longer stay out of the cache: got {results}, stored {stored}"
        )
    print("failed lookups stay uncached ok")


def check_metadata_languages(provider) -> None:
    """Fail when the language dropdown offers one the image's ytmusicapi refuses.

    The provider runs on the ytmusicapi this image ships. A language it does not
    know would only log a warning and fall back to English at load, so nothing
    else in CI would notice (issue #111).
    """
    from ytmusicapi.constants import SUPPORTED_LANGUAGES

    unknown = sorted(set(provider.METADATA_LANGUAGES) - set(SUPPORTED_LANGUAGES))
    if unknown:
        raise SystemExit(f"ytmusicapi in this image does not support languages {unknown}")
    print(f"metadata languages ok: {len(provider.METADATA_LANGUAGES)} offered")


if __name__ == "__main__":
    main()
