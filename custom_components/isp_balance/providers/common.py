"""HTTP and parsing helpers shared by all provider implementations."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit

import aiohttp
from bs4 import Tag

_LOGGER = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)


def new_session() -> aiohttp.ClientSession:
    """Create a private session with DummyCookieJar.

    HA's shared session uses a real CookieJar that intercepts Set-Cookie
    headers, causing resp.cookies to be empty. We need our own session
    to reliably extract cookies from responses.
    """
    return aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())


_USERINFO_RE = re.compile(r"^((?:[A-Za-z][A-Za-z0-9+.-]*:)?//)[^/]*@")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _fallback_location(location: str) -> str:
    """Best-effort sanitized location when urlsplit rejects the input."""
    text = _CONTROL_RE.sub("", location.strip())
    for sep in ("?", "#"):
        idx = text.find(sep)
        if idx != -1:
            text = text[:idx]
    text = _USERINFO_RE.sub(r"\1", text)
    return text or "/"


def sanitize_location(location: str) -> str:
    """Strip userinfo, query and fragment from a redirect target before logging."""
    if not location:
        return "<none>"
    try:
        parts = urlsplit(location)
        hostname = parts.hostname
        if hostname:
            host = hostname
            if ":" in host:
                host = f"[{host}]"
            try:
                port = parts.port
            except ValueError:
                port = None
            netloc = f"{host}:{port}" if port is not None else host
            prefix = f"{parts.scheme}:" if parts.scheme else ""
            return f"{prefix}//{netloc}{parts.path}"
        return parts.path or "/"
    except ValueError:
        return _fallback_location(location)


@dataclass(slots=True)
class PortalResponse:
    """Captured result of a single portal HTTP request."""

    status: int
    headers: Mapping[str, str]
    cookies: dict[str, str]
    text: str

    @property
    def location(self) -> str:
        """Return the Location header, matched case-insensitively."""
        for key, value in self.headers.items():
            if key.lower() == "location":
                return value if isinstance(value, str) else ""
        return ""


async def request_page(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    data: dict[str, str] | None = None,
) -> PortalResponse:
    """Perform one portal request without following redirects.

    Cookies are captured from the response before the response context is
    closed, and the body is read eagerly. Transport failures are translated
    into a builtin ConnectionError whose message carries only the exception
    type name — never the URL, headers, form data, cookies or exception text.
    Provider-level exceptions are raised outside this helper.
    """
    method_upper = method.upper()
    try:
        if method_upper == "GET":
            ctx = session.get(
                url, headers=headers, data=data, allow_redirects=False
            )
        elif method_upper == "POST":
            ctx = session.post(
                url, headers=headers, data=data, allow_redirects=False
            )
        else:
            ctx = session.request(
                method,
                url,
                headers=headers,
                data=data,
                allow_redirects=False,
            )

        async with ctx as resp:
            cookies = {c.key: c.value for c in resp.cookies.values()}
            text = await resp.text()
            return PortalResponse(
                status=resp.status,
                headers=dict(resp.headers),
                cookies=cookies,
                text=text,
            )
    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        TimeoutError,
        OSError,
        UnicodeDecodeError,
        LookupError,
    ) as err:
        _LOGGER.warning("ISP portal request failed: %s", type(err).__name__)
        raise ConnectionError(
            f"ISP portal request failed: {type(err).__name__}"
        ) from err


def build_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def clean_text(el: Tag) -> str:
    """Extract text from a BS4 element, normalizing whitespace."""
    return el.get_text().replace("\xa0", " ").replace("  ", " ").strip()


def extract_direct_text(el: Tag) -> str | None:
    """Extract only direct text nodes from an element (skip child tags)."""
    parts = [
        part.strip()
        for part in el.find_all(string=True, recursive=False)
        if part.strip()
    ]
    return " ".join(parts) if parts else None


# A monetary amount: optional sign, digits that may be grouped with plain,
# non-breaking or narrow no-break spaces, and an optional decimal part behind
# either a comma or a dot. Deliberately excludes newlines so a match cannot
# run across two cells.
MONEY_RE = re.compile("-?\\d[\\d \u00a0\u202f]*(?:[.,]\\d+)?")

_GROUPING_RE = re.compile("[ \u00a0\u202f]")


def parse_balance(raw: str) -> float:
    """Parse a locale-formatted balance string into a float.

    Handles formats like '1 234.56 руб.', '810,00 р.', '1234,56', '-100.00'.

    The amount is *extracted* rather than filtered out of the string: currency
    suffixes such as 'р.' and 'руб.' end in a period that would otherwise be
    mistaken for part of the number.
    """
    match = MONEY_RE.search(raw)
    if match is None:
        raise ValueError(f"No monetary amount found in {raw!r}")

    cleaned = _GROUPING_RE.sub("", match.group())
    # Normalize comma-as-decimal-separator (European/Russian locale)
    return float(cleaned.replace(",", "."))
