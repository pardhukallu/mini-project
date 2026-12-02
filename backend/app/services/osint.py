"""
OSINT username presence scanner — Phase 3
Checks public username presence across major platforms.

Each platform is queried through the most reliable endpoint available:
public APIs where they exist (Hacker News, Dev.to, Keybase, GitLab, Twitter/X),
and profile pages with explicit 200/404 handling elsewhere. A result is only
reported as found/not-found when the platform gave a definitive answer; bot
protection, rate limits and soft-404 pages are reported as unverified instead
of being guessed.
"""
from __future__ import annotations
import asyncio
import logging
import re

import httpx

from app.schemas.footprint import PlatformPresence

logger = logging.getLogger(__name__)

# Request timeout per platform
_TIMEOUT_S = 8.0

# Headers to mimic a real browser (avoid bot blocks on some platforms)
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/json,*/*;q=0.8",
}

_TITLE_RE = re.compile(r"<title[^>]*>([\s\S]{0,200}?)</title>", re.IGNORECASE)


def _result(
    platform: str,
    url: str,
    present: bool,
    verified: bool,
    status_code: int | None = None,
    note: str = "",
) -> PlatformPresence:
    return PlatformPresence(
        platform=platform,
        url=url,
        present=present,
        verified=verified,
        status_code=status_code,
        note=note or None,
    )


def _unverified(platform: str, url: str, status_code: int | None, reason: str) -> PlatformPresence:
    return _result(platform, url, False, False, status_code, reason)


def _title(html: str) -> str:
    match = _TITLE_RE.search(html)
    return match.group(1).strip() if match else ""


# ---------------------------------------------------------------------------
# Platform checks
# ---------------------------------------------------------------------------

async def _check_github(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://github.com/{username}"
    resp = await client.get(url)
    if resp.status_code == 200:
        return _result("GitHub", url, True, True, 200, "Public profile page returned HTTP 200 — confirm it belongs to you")
    if resp.status_code == 404:
        return _result("GitHub", url, False, True, 404, "No public profile page found (HTTP 404)")
    return _unverified("GitHub", url, resp.status_code, f"GitHub returned HTTP {resp.status_code}; result unverified")


async def _check_reddit(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://www.reddit.com/user/{username}"
    resp = await client.get(f"{url}/about.json", headers={"Accept": "application/json"})
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("kind") == "t2":
            return _result("Reddit", url, True, True, 200, "Reddit account confirmed via public JSON endpoint")
        if isinstance(payload, dict) and payload.get("error") == 404:
            return _result("Reddit", url, False, True, 200, "Reddit reports that this account does not exist")
    if resp.status_code == 404:
        return _result("Reddit", url, False, True, 404, "No public Reddit account found (HTTP 404)")
    return _unverified(
        "Reddit", url, resp.status_code,
        "Reddit blocks automated checks from server networks — open the link to verify manually",
    )


async def _check_twitter(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://x.com/{username}"
    resp = await client.get(f"https://api.fxtwitter.com/{username}")
    content_type = resp.headers.get("content-type", "")
    if "json" in content_type:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            if payload.get("code") == 200 and payload.get("user"):
                return _result("Twitter / X", url, True, True, 200, "X account confirmed via the public FxTwitter API")
            if payload.get("code") == 404:
                return _result("Twitter / X", url, False, True, 404, "No public X account found (HTTP 404)")
    return _unverified(
        "Twitter / X", url, resp.status_code,
        "X blocks direct automated checks — the public mirror did not return a definitive answer",
    )


async def _check_instagram(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://www.instagram.com/{username}/"
    resp = await client.get(
        "https://www.instagram.com/api/v1/users/web_profile_info/",
        params={"username": username},
        headers={"x-ig-app-id": "936619743392459", "Accept": "*/*"},
    )
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        user = payload.get("data", {}).get("user") if isinstance(payload, dict) else None
        if isinstance(user, dict) and user.get("username"):
            return _result("Instagram", url, True, True, 200, "Instagram profile confirmed via the public web API")
    if resp.status_code == 404:
        return _result("Instagram", url, False, True, 404, "No public Instagram profile found (HTTP 404)")
    return _unverified(
        "Instagram", url, resp.status_code,
        "Instagram requires a login or blocks automated checks — open the link to verify manually",
    )


async def _check_linkedin(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://www.linkedin.com/in/{username}/"
    resp = await client.get(url)
    if resp.status_code == 404:
        return _result("LinkedIn", url, False, True, 404, "No public LinkedIn profile found (HTTP 404)")
    return _unverified(
        "LinkedIn", url, resp.status_code,
        "LinkedIn returns a bot challenge (HTTP 999) to automated checks — open the link to verify manually",
    )


async def _check_hackernews(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://news.ycombinator.com/user?id={username}"
    resp = await client.get(f"https://hacker-news.firebaseio.com/v0/user/{username}.json")
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("id"):
            return _result("HackerNews", url, True, True, 200, "Hacker News account confirmed via the official Firebase API")
        if payload is None:
            return _result("HackerNews", url, False, True, 200, "The Hacker News API reports that this user does not exist")
    return _unverified("HackerNews", url, resp.status_code, f"Hacker News API returned HTTP {resp.status_code}; result unverified")


async def _check_devto(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://dev.to/{username}"
    resp = await client.get("https://dev.to/api/users/by_username", params={"url": username})
    if resp.status_code == 200:
        return _result("Dev.to", url, True, True, 200, "Dev.to account confirmed via the official public API")
    if resp.status_code == 404:
        return _result("Dev.to", url, False, True, 404, "No public Dev.to account found (HTTP 404)")
    return _unverified("Dev.to", url, resp.status_code, f"Dev.to API returned HTTP {resp.status_code}; result unverified")


async def _check_medium(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://medium.com/@{username}"
    resp = await client.get(f"https://medium.com/feed/@{username}")
    if resp.status_code == 200:
        body = resp.text[:4000]
        if "<rss" in body or "<feed" in body:
            return _result("Medium", url, True, True, 200, "Medium account confirmed via the public RSS feed")
    if resp.status_code == 404:
        return _result("Medium", url, False, True, 404, "No public Medium account found (HTTP 404)")
    return _unverified("Medium", url, resp.status_code, f"Medium returned HTTP {resp.status_code}; result unverified")


async def _check_keybase(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://keybase.io/{username}"
    resp = await client.get("https://keybase.io/_/api/1.0/user/lookup.json", params={"username": username})
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        status = payload.get("status", {}) if isinstance(payload, dict) else {}
        code = status.get("code")
        if code == 0 and isinstance(payload.get("them"), dict):
            return _result("Keybase", url, True, True, 200, "Keybase account confirmed via the official lookup API")
        status_name = str(status.get("name", "")).upper()
        status_desc = str(status.get("desc", "")).lower()
        if code in (100, 205) or status_name == "NOT_FOUND":
            note = (
                "Keybase does not allow this username format"
                if "invalid name" in status_desc
                else "Keybase reports that this username does not exist"
            )
            return _result("Keybase", url, False, True, 200, note)
    return _unverified("Keybase", url, resp.status_code, f"Keybase API returned HTTP {resp.status_code}; result unverified")


async def _check_gitlab(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://gitlab.com/{username}"
    resp = await client.get("https://gitlab.com/api/v4/users", params={"username": username})
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, list):
            present = any(
                isinstance(user, dict) and str(user.get("username", "")).lower() == username.lower()
                for user in payload
            )
            return _result(
                "GitLab", url, present, True, 200,
                "GitLab account confirmed via the official public API" if present
                else "No public GitLab account found",
            )
    return _unverified("GitLab", url, resp.status_code, f"GitLab API returned HTTP {resp.status_code}; result unverified")


async def _check_youtube(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://www.youtube.com/@{username}"
    resp = await client.get(url)
    if resp.status_code == 200:
        return _result("YouTube", url, True, True, 200, "YouTube channel page returned HTTP 200 — confirm it belongs to you")
    if resp.status_code == 404:
        return _result("YouTube", url, False, True, 404, "No public YouTube channel found (HTTP 404)")
    return _unverified("YouTube", url, resp.status_code, f"YouTube returned HTTP {resp.status_code}; result unverified")


async def _check_telegram(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://t.me/{username}"
    resp = await client.get(url)
    if resp.status_code == 200:
        body = resp.text
        present = "tgme_page_extra" in body or "tgme_page_title" in body
        return _result(
            "Telegram", url, present, True, 200,
            "Telegram public page confirmed via t.me" if present
            else "Telegram does not show a public account for this username",
        )
    return _unverified("Telegram", url, resp.status_code, f"Telegram returned HTTP {resp.status_code}; result unverified")


async def _check_pinterest(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://www.pinterest.com/{username}/"
    resp = await client.get(url)
    if resp.status_code == 200:
        body = resp.text
        # Pinterest streams the <title> at the end of a large page, so search
        # the whole document rather than the first chunk.
        title = _title(body)
        lowered = title.lower()
        if f"({username.lower()})" in lowered or "- profile" in lowered:
            return _result("Pinterest", url, True, True, 200, "Pinterest profile confirmed via the public profile page")
        if not title.strip() or "not found" in body.lower():
            return _result("Pinterest", url, False, True, 200, "No public Pinterest profile found")
    return _unverified("Pinterest", url, resp.status_code, f"Pinterest returned HTTP {resp.status_code}; result unverified")


async def _check_twitch(client: httpx.AsyncClient, username: str) -> PlatformPresence:
    url = f"https://www.twitch.tv/{username}"
    resp = await client.get(url)
    if resp.status_code == 200:
        title = _title(resp.text)
        lowered = title.strip().lower()
        # Live channels usually render "<display name> - Twitch"; the display
        # name can differ from the handle, so accept any "- Twitch" suffix.
        if lowered.endswith("- twitch") and lowered != "twitch":
            return _result("Twitch", url, True, True, 200, "Twitch channel page confirmed via the public profile page")
        if lowered == "twitch" or not lowered:
            return _result("Twitch", url, False, True, 200, "No public Twitch channel found")
    return _unverified("Twitch", url, resp.status_code, f"Twitch returned HTTP {resp.status_code}; result unverified")


# Platform display name and profile URL for every supported check.
PLATFORM_CHECKS = [
    ("GitHub", _check_github),
    ("Reddit", _check_reddit),
    ("Twitter / X", _check_twitter),
    ("Instagram", _check_instagram),
    ("LinkedIn", _check_linkedin),
    ("HackerNews", _check_hackernews),
    ("Dev.to", _check_devto),
    ("Medium", _check_medium),
    ("Keybase", _check_keybase),
    ("GitLab", _check_gitlab),
    ("YouTube", _check_youtube),
    ("Telegram", _check_telegram),
    ("Pinterest", _check_pinterest),
    ("Twitch", _check_twitch),
]

_PLATFORM_URLS = {
    "GitHub": "https://github.com/{u}",
    "Reddit": "https://www.reddit.com/user/{u}",
    "Twitter / X": "https://x.com/{u}",
    "Instagram": "https://www.instagram.com/{u}/",
    "LinkedIn": "https://www.linkedin.com/in/{u}/",
    "HackerNews": "https://news.ycombinator.com/user?id={u}",
    "Dev.to": "https://dev.to/{u}",
    "Medium": "https://medium.com/@{u}",
    "Keybase": "https://keybase.io/{u}",
    "GitLab": "https://gitlab.com/{u}",
    "YouTube": "https://www.youtube.com/@{u}",
    "Telegram": "https://t.me/{u}",
    "Pinterest": "https://www.pinterest.com/{u}/",
    "Twitch": "https://www.twitch.tv/{u}",
}


async def scan_username(username: str) -> list[PlatformPresence]:
    """
    Concurrently check a username across every supported platform.
    Returns a list of PlatformPresence results (one per platform).
    """
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(_TIMEOUT_S),
        headers=_HEADERS,
        follow_redirects=True,
    ) as client:
        outcomes = await asyncio.gather(
            *[check(client, username) for _, check in PLATFORM_CHECKS],
            return_exceptions=True,
        )

    results: list[PlatformPresence] = []
    for (name, _), outcome in zip(PLATFORM_CHECKS, outcomes):
        if isinstance(outcome, PlatformPresence):
            results.append(outcome)
            continue
        logger.warning("OSINT check failed for %s: %s", name, outcome)
        results.append(
            _unverified(
                name,
                _PLATFORM_URLS.get(name, "").format(u=username),
                None,
                "Network error while checking this platform — unable to verify",
            )
        )
    return results
