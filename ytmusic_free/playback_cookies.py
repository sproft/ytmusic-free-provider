"""Load one selected YouTube session without writing credentials to disk."""

from http.cookiejar import Cookie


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
