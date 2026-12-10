"""
landing/helpers/linksterr_partner.py — signed server-to-server client for
Linksterr's partner API (linksterr repo: docs/PARTNER_API.md).

Why it exists: the extension's free plan asks the user to follow one sponsored
TikTok/Instagram account before connecting (owner 2026-12-09). The campaigns,
and the report of what happened at the gate, live in Linksterr, not here.

Security (owner: "API güvenliği çok önemli"):
  * the secret (LINKSTERR_PARTNER_SECRET, >= 32 chars) lives ONLY on this
    backend. The extension never sees it and never talks to Linksterr;
  * every request is HMAC-SHA256 signed over
        "<ts>\\n<nonce>\\n<METHOD>\\n<path>\\n<sha256(body)>"
    so a captured signature can't be replayed on another endpoint, and
    Linksterr accepts each nonce once within 5 minutes of the timestamp;
  * no secret, short secret or Linksterr down -> the gate is simply off and the
    user connects as before (fails open for the user, closed for the API).

Load on Linksterr: the campaign list is fetched at most once per 5 minutes for
all users together (one shared cache key), and events go in batches from the
cron job, never one request per click.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.cache import cache

log = logging.getLogger(__name__)

PARTNER = "vpnsterr"
CAMPAIGNS_PATH = "/user-api/v1/partner/campaigns/"
EVENTS_PATH = "/user-api/v1/partner/events/"
MIN_SECRET_LEN = 32
TIMEOUT_SECONDS = 6
USER_AGENT = "VPNsterr-Partner/1"

# v2: {"campaigns": [...], "blocked": {platform: [ISO2]} | None} (owner 2026-12-09: Linksterr's audience order)
CAMPAIGNS_KEY = "linksterr:campaigns:v2"
CAMPAIGNS_STALE_KEY = "linksterr:campaigns:stale:v2"
CAMPAIGNS_TTL = 5 * 60          # fresh copy shared by every user
CAMPAIGNS_FAIL_TTL = 60         # Linksterr down: retry once a minute, not per request
CAMPAIGNS_STALE_TTL = 6 * 60 * 60

PLATFORMS = ("instagram", "tiktok", "youtube")
HEAT_WEIGHT = {"cold": 0.25, "low": 0.5, "normal": 1.0, "high": 3.0, "hot": 10.0}

# The gate opens cta_url in a new tab, so only the platform's own profile pages
# are accepted. A campaign pointing anywhere else is dropped, not shown: a
# mistake (or a compromised admin) in Linksterr must not be able to send VPN
# users to an arbitrary site from inside the extension.
_PLATFORM_HOSTS = {
    "instagram": ("instagram.com",),
    "tiktok": ("tiktok.com",),
    "youtube": ("youtube.com",),
}


def _warn(what: str, detail) -> None:
    """WARNING reaches Sentry (LoggingIntegration). Linksterr being down for an
    hour must be one alert, not one per minute, so each kind is said hourly."""
    try:
        if not cache.add(f"linksterr:warned:{what}", 1, 60 * 60):
            return
    except Exception:  # noqa: BLE001 - cache down: still say it
        pass
    log.warning("linksterr %s: %s", what, detail)


def partner_secret() -> str:
    secret = (getattr(settings, "LINKSTERR_PARTNER_SECRET", "") or "").strip()
    return secret if len(secret) >= MIN_SECRET_LEN else ""


def partner_base() -> str:
    base = (getattr(settings, "LINKSTERR_PARTNER_BASE", "") or "https://linksterr.com").strip()
    return base.rstrip("/")


def enabled() -> bool:
    return bool(partner_secret())


def canonical(ts: str, nonce: str, method: str, path: str, body: bytes) -> bytes:
    """Byte-for-byte the string Linksterr's partner_views.canonical() verifies."""
    return "\n".join([ts, nonce, method.upper(), path, hashlib.sha256(body or b"").hexdigest()]).encode()


def signed_headers(method: str, path: str, body: bytes = b"", *, now: float | None = None,
                   nonce: str | None = None) -> dict:
    ts = str(int(time.time() if now is None else now))
    nonce = nonce or secrets.token_hex(16)
    sig = hmac.new(partner_secret().encode(), canonical(ts, nonce, method, path, body),
                   hashlib.sha256).hexdigest()
    return {
        "X-Sterr-Partner": PARTNER,
        "X-Sterr-Timestamp": ts,
        "X-Sterr-Nonce": nonce,
        "X-Sterr-Signature": f"v1={sig}",
        "User-Agent": USER_AGENT,
    }


def _text(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _safe_profile_url(url: str, platform: str) -> str:
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return ""
    allowed = _PLATFORM_HOSTS.get(platform, ())
    if not any(host == h or host.endswith("." + h) for h in allowed):
        return ""
    return parts.geturl()


def clean_campaign(raw) -> dict | None:
    """One campaign from Linksterr -> the fields the gate needs, or None."""
    if not isinstance(raw, dict):
        return None
    cid = raw.get("id")
    if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
        return None
    platform = str(raw.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        return None
    url = _safe_profile_url(raw.get("cta_url"), platform)
    if not url:
        return None
    try:
        priority = max(1, int(raw.get("priority") or 1))
    except (TypeError, ValueError):
        priority = 1
    heat = str(raw.get("heat") or "normal").strip().lower()
    return {
        "id": cid,
        "live": raw.get("live") is True,
        "platform": platform,
        "url": url,
        "headline": _text(raw.get("headline"), 120),
        "body": _text(raw.get("body"), 280),
        "cta_text": _text(raw.get("cta_text"), 40),
        "countries": _text(raw.get("countries"), 500),
        "priority_countries": _text(raw.get("priority_countries"), 500),
        "priority_languages": _text(raw.get("priority_languages"), 120),
        "priority": priority,
        "heat": heat if heat in HEAT_WEIGHT else "normal",
    }


_ISO2_RE = re.compile(r"^[A-Z]{2}$")


def clean_blocked(raw) -> dict | None:
    """Linksterr's blocked_platforms ({"instagram": ["RU", ...], ...}) -> {platform: set}, or None if absent/odd
    (then gateway/audience.BLOCKED_DEFAULT applies). An empty list is kept: Linksterr unblocked that platform."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for platform in PLATFORMS:
        codes = raw.get(platform)
        if isinstance(codes, list):
            out[platform] = {c.strip().upper() for c in codes[:300]
                             if isinstance(c, str) and _ISO2_RE.match(c.strip().upper())}
    return out or None


def _fetch_feed() -> dict | None:
    try:
        resp = requests.get(partner_base() + CAMPAIGNS_PATH,
                            headers=signed_headers("GET", CAMPAIGNS_PATH),
                            timeout=TIMEOUT_SECONDS, allow_redirects=False)
    except requests.RequestException as exc:
        _warn("campaigns", type(exc).__name__)
        return None
    if resp.status_code != 200:
        _warn("campaigns", f"HTTP {resp.status_code}")
        return None
    try:
        data = resp.json()
        rows = data.get("campaigns")
    except (ValueError, AttributeError):
        _warn("campaigns", "bad json")
        return None
    if not isinstance(rows, list):
        return None
    return {"campaigns": [c for c in (clean_campaign(r) for r in rows) if c],
            "blocked": clean_blocked(data.get("blocked_platforms"))}


_EMPTY_FEED = {"campaigns": [], "blocked": None}


def feed() -> dict:
    """{"campaigns": every campaign Linksterr lets us show (live or recently ended), "blocked": its
    blocked-platform lists or None}. One shared cache for all users."""
    if not enabled():
        return _EMPTY_FEED
    hit = cache.get(CAMPAIGNS_KEY)
    if isinstance(hit, dict):
        return hit
    fresh = _fetch_feed()
    if fresh is None:
        stale = cache.get(CAMPAIGNS_STALE_KEY)
        result = stale if isinstance(stale, dict) else _EMPTY_FEED
        cache.set(CAMPAIGNS_KEY, result, CAMPAIGNS_FAIL_TTL)
        return result
    cache.set(CAMPAIGNS_KEY, fresh, CAMPAIGNS_TTL)
    cache.set(CAMPAIGNS_STALE_KEY, fresh, CAMPAIGNS_STALE_TTL)
    return fresh


def campaigns() -> list[dict]:
    return feed()["campaigns"]


def blocked_platforms() -> dict | None:
    return feed()["blocked"]


def post_events(events: list[dict]) -> dict | None:
    """Send up to 1000 gate events. Linksterr's answer, or None on any failure."""
    if not enabled() or not events:
        return None
    body = json.dumps({"events": events}, separators=(",", ":")).encode()
    headers = signed_headers("POST", EVENTS_PATH, body)
    headers["Content-Type"] = "application/json"
    try:
        resp = requests.post(partner_base() + EVENTS_PATH, data=body, headers=headers,
                             timeout=TIMEOUT_SECONDS + 2, allow_redirects=False)
    except requests.RequestException as exc:
        _warn("events", type(exc).__name__)
        return None
    if resp.status_code != 200:
        _warn("events", f"HTTP {resp.status_code}")
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
