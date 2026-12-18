"""Load one selected YouTube session without writing credentials to disk."""

from http.cookiejar import Cookie
from typing import Any

# yt-dlp's itag for YouTube Music Premium AAC. A signed-in free account can be
# offered it and then refused the bytes, so the cookie path never selects it.
PREMIUM_AAC_FORMAT_ID = "141"


def parse_cookie_header(cookie_header: str) -> dict[str, str]:
    """Parse browser header pairs without rejecting values containing spaces."""
    if "\r" in cookie_header or "\n" in cookie_header:
        raise ValueError("YouTube Cookie header must be a single line")
    header = cookie_header.strip()
    if header.lower().startswith("cookie:"):
        header = header.split(":", 1)[1].strip()
    cookies = {}
    for part in header.split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name.strip():
            cookies[name.strip()] = value.strip()
    if not cookies.get("__Secure-3PAPISID"):
        raise ValueError("Cookie must contain __Secure-3PAPISID")
    return cookies


def load_playback_cookies(ydl, cookie_header: str) -> None:
    """Scope the extractor's session to YouTube over HTTPS, never its media CDN."""
    if not cookie_header:
        return
    cookies = parse_cookie_header(cookie_header)
    for name, value in cookies.items():
        ydl.cookiejar.set_cookie(
            Cookie(
                version=0, name=name, value=value,
                port=None, port_specified=False,
                domain=".youtube.com", domain_specified=True, domain_initial_dot=True,
                path="/", path_specified=True, secure=True,
                expires=None, discard=True, comment=None, comment_url=None, rest={},
            )
        )


def apply_signed_in_options(ydl_opts: dict[str, Any]) -> None:
    """Adjust yt-dlp options, in place, for an extraction that carries cookies.

    With account cookies yt-dlp switches to its authenticated client list, which
    before nightly 2026.11.14.232655 leads with web_embedded; its signed-in URLs
    can stop after about 1 MiB with HTTP 403 (yt-dlp #17989). Keep yt-dlp's
    evolving defaults minus that client, and skip HLS. Every cookie path uses
    this so they stay in sync.
    """
    youtube = ydl_opts.setdefault("extractor_args", {}).setdefault("youtube", {})
    youtube["player_client"] = ["default", "-web_embedded"]
    skip = youtube.setdefault("skip", [])
    if "hls" not in skip:
        skip.append("hls")


def drop_premium_formats(formats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The formats a signed-in extraction may pick: everything but Premium AAC.

    Compares the base itag: yt-dlp suffixes some format ids (``251-drc``), so
    a variant of 141 is dropped too.
    """
    return [
        fmt for fmt in formats
        if str(fmt.get("format_id", "")).split("-")[0] != PREMIUM_AAC_FORMAT_ID
    ]
