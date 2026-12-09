"""
landing/helpers/follow_gate.py — which Linksterr campaign the extension's
free-plan follow gate shows, and the events it reports back.

Owner 2026-12-09: before a free user connects, the extension asks "TikTok or
Instagram?" and shows one sponsored account to follow. Every campaign is asked
once per person: a campaign they confirmed is never shown again, the ones they
have not followed keep coming. While connected nothing is asked.

The ORDER is Linksterr's, copied rule for rule so an advertiser gets the same
treatment here as on Linksterr's own gate (linksterr gateway/promoted.py:
eligible_promoted, promoted_platform_options, tier_first; models.weight):
  1. a campaign whose priority_countries match the visitor's country goes first
     (e.g. priority RUSSIAN -> Russian, Ukrainian, Kazakh ... visitors);
  2. otherwise campaigns targeting the visitor's country, else global ones;
     campaigns targeting other countries are never shown;
  3. of the rest only the highest `priority` tier is shown; a lower tier comes
     once the device has followed the top ones;
  4. inside a tier the pick is weighted: priority x heat (hot 10, high 3,
     normal 1, low 0.5, cold 0.25).

Privacy: the country is Cloudflare's CF-IPCountry header for this request. It
is used for this choice, travels inside the signed ctx token so events are
reported with the country the user really came from, and is never stored with
anything that identifies the user. No IP address is stored anywhere.
"""
from __future__ import annotations

import hashlib
import random
import re

from django.conf import settings
from django.core import signing
from django.utils.crypto import get_random_string

from .geo_regions import country_filters, matches_country
from .linksterr_partner import HEAT_WEIGHT

CTX_SALT = "vpnsterr.follow-gate.ctx.v1"
CTX_MAX_AGE = 2 * 24 * 60 * 60
PLACEMENT = "extension_connect"
EVENT_TYPES = ("impression", "click", "confirm", "back", "premium")
MAX_DONE_IDS = 300
MAX_EVENT_AGE_SECONDS = 7 * 24 * 60 * 60

_CC_RE = re.compile(r"^[A-Z]{2}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
_HANDLE_PATTERNS = {
    "tiktok": re.compile(r"tiktok\.com/@([A-Za-z0-9._]{2,24})", re.I),
    "instagram": re.compile(r"instagram\.com/([A-Za-z0-9._]{1,30})/?(?:[?#].*)?$", re.I),
    "youtube": re.compile(r"youtube\.com/@([A-Za-z0-9._-]{3,30})", re.I),
}
_NOT_PROFILES = {"p", "reel", "reels", "explore", "stories", "tv", "accounts"}


# ---- settings ---------------------------------------------------------------

def gate_on() -> bool:
    from .linksterr_partner import enabled
    return bool(getattr(settings, "EXTENSION_FOLLOW_GATE", True)) and enabled()


def cooldown_minutes() -> int:
    try:
        return max(0, int(getattr(settings, "EXTENSION_FOLLOW_GATE_COOLDOWN_MIN", 30)))
    except (TypeError, ValueError):
        return 30


def visitor_country(request) -> str:
    """ISO2 from Cloudflare, or "" when geo use is off or the header is absent/odd."""
    if not getattr(settings, "EXTENSION_FOLLOW_GATE_GEO", True):
        return ""
    cc = (request.META.get("HTTP_CF_IPCOUNTRY") or "").strip().upper()
    if not _CC_RE.match(cc) or cc in ("XX", "T1"):
        return ""
    return cc


def parse_done(raw: str) -> set[int]:
    done: set[int] = set()
    for part in (raw or "").split(",")[:MAX_DONE_IDS]:
        part = part.strip()
        if part.isdigit() and len(part) <= 10:
            done.add(int(part))
    return done


# ---- Linksterr's ordering ---------------------------------------------------

def weight(c: dict) -> float:
    return max(0.01, float(max(1, int(c.get("priority") or 1))) * HEAT_WEIGHT.get(c.get("heat"), 1.0))


def has_targeting(c: dict) -> bool:
    include, exclude = country_filters(c.get("countries") or "")
    return bool(include or exclude)


def is_priority_for(c: dict, cc: str) -> bool:
    spec = (c.get("priority_countries") or "").strip()
    return bool(spec and cc) and matches_country(spec, cc)


def tier_first(pool: list[dict], cc: str) -> list[dict]:
    if not pool:
        return pool
    mine = [c for c in pool if is_priority_for(c, cc) or (has_targeting(c) and matches_country(c["countries"], cc))]
    rest = [c for c in pool if c not in mine]
    if not rest:
        return mine
    top = max(int(c.get("priority") or 1) for c in rest)
    return mine + [c for c in rest if int(c.get("priority") or 1) == top]


def _live(campaigns: list[dict], exclude: set[int]) -> list[dict]:
    return [c for c in campaigns if c.get("live") and c["id"] not in exclude]


def eligible(campaigns: list[dict], cc: str, exclude: set[int]) -> list[dict]:
    """Linksterr eligible_promoted() (the geo-merge trial ended 2026-11-30)."""
    cc = (cc or "").upper()
    live = _live(campaigns, exclude)
    specific = [c for c in live if has_targeting(c) and matches_country(c["countries"], cc)]
    global_pool = [c for c in live if not has_targeting(c)]
    fallback = [c for c in live if c["platform"] == "tiktok"
                and (c.get("countries") or "").strip().upper() == "SPANISH"]
    first = [c for c in specific + global_pool if is_priority_for(c, cc)]
    if first:
        return first
    return tier_first(specific or global_pool or fallback, cc)


def pick(pool: list[dict], rng=random) -> dict | None:
    if not pool:
        return None
    return rng.choices(pool, weights=[weight(c) for c in pool], k=1)[0]


def platform_options(campaigns: list[dict], cc: str, exclude: set[int], rng=random) -> dict:
    """Linksterr promoted_platform_options(): one campaign per platform when BOTH
    Instagram and TikTok have one for this visitor, else {}."""
    cc = (cc or "").upper()
    live = _live(campaigns, exclude)
    specific = [c for c in live if has_targeting(c) and matches_country(c["countries"], cc)]
    pool = tier_first(specific + [c for c in live if not has_targeting(c)], cc)
    options = {}
    for platform in ("instagram", "tiktok"):
        same = [c for c in pool if c["platform"] == platform]
        same = [c for c in same if is_priority_for(c, cc)] or [c for c in same if has_targeting(c)] or same
        chosen = pick(same, rng)
        if chosen is not None:
            options[platform] = chosen
    return options if len(options) == 2 else {}


# ---- what the extension gets ------------------------------------------------

def handle_of(c: dict) -> str:
    rx = _HANDLE_PATTERNS.get(c["platform"])
    m = rx.search(c["url"]) if rx else None
    if not m or m.group(1).lower() in _NOT_PROFILES:
        return ""
    return m.group(1)


def public(c: dict) -> dict:
    """Only what the popup draws. No advertiser name, targeting or weights."""
    return {"id": c["id"], "platform": c["platform"], "url": c["url"], "handle": handle_of(c),
            "headline": c.get("headline", ""), "body": c.get("body", ""), "cta_text": c.get("cta_text", "")}


def make_ctx(cc: str) -> tuple[str, str]:
    """(token, nonce). The token is signed by us; the extension only echoes it."""
    nonce = get_random_string(20)
    return signing.dumps({"c": cc, "n": nonce}, salt=CTX_SALT, compress=False), nonce


def read_ctx(token: str) -> dict | None:
    try:
        data = signing.loads(str(token or ""), salt=CTX_SALT, max_age=CTX_MAX_AGE)
    except (signing.BadSignature, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("n"), str):
        return None
    cc = data.get("c") if isinstance(data.get("c"), str) else ""
    return {"country": cc if _CC_RE.match(cc) else "", "nonce": data["n"]}


def event_id(nonce: str, client_id: str) -> str:
    """Stable per (gate session, client event): a retry of the same event is the
    same id, so Linksterr counts it once; one client can't collide with another."""
    return "vx." + hashlib.sha256(f"{nonce}:{client_id}".encode()).hexdigest()[:40]


def clean_event(e, ctx: dict, known: set[int] | None, now) -> dict | None:
    """One event from the extension -> a Linksterr partner event, or None."""
    from datetime import timedelta
    if not isinstance(e, dict):
        return None
    kind = e.get("type")
    client_id = e.get("id")
    campaign = e.get("campaign")
    if kind not in EVENT_TYPES or not isinstance(client_id, str) or not _CLIENT_ID_RE.match(client_id):
        return None
    if not isinstance(campaign, int) or isinstance(campaign, bool) or campaign <= 0:
        return None
    if known is not None and campaign not in known:
        return None
    age = e.get("age", 0)
    if not isinstance(age, (int, float)) or isinstance(age, bool):
        age = 0
    age = min(max(0, int(age)), MAX_EVENT_AGE_SECONDS)     # client clock never trusted
    out = {
        "id": event_id(ctx["nonce"], client_id),
        "type": kind,
        "campaign": campaign,
        "at": (now - timedelta(seconds=age)).isoformat(),
        "placement": PLACEMENT,
        "country": ctx["country"],
        # Sent from the user's own connection before the VPN is on; we run no
        # bot/proxy scoring of our own, Linksterr's "clean" means "not flagged".
        "clean": True,
    }
    if kind == "back":
        seconds = e.get("seconds", 0)
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
            seconds = 0
        out["seconds"] = min(max(0, int(seconds)), 120)
    if kind == "confirm":
        out["turnstile"] = "skip"
    return out


# ---- delivery to Linksterr --------------------------------------------------

OUTBOX_MAX_AGE_DAYS = 40         # Linksterr refuses events older than 45 days
FLUSH_BATCH = 1000               # Linksterr's per-call maximum


def flush_outbox(max_batches: int = 5) -> dict:
    """Send queued gate events to Linksterr and delete what it took.

    Run by the 5-minute cron (run_reconcile) and `manage.py flush_gate_events`.
    Linksterr dedups on event id, so a batch that was delivered but whose
    answer got lost is simply resent: it is counted once.
    """
    from datetime import timedelta

    from django.db.models import F
    from django.utils import timezone

    from landing.models import GateEventOutbox

    from .linksterr_partner import enabled, post_events

    out = {"gate_sent": 0, "gate_dupes": 0, "gate_rejected": 0, "gate_pending": 0, "gate_expired": 0}
    cutoff = timezone.now() - timedelta(days=OUTBOX_MAX_AGE_DAYS)
    out["gate_expired"], _ = GateEventOutbox.objects.filter(created_at__lt=cutoff).delete()
    if not enabled():
        out["gate_pending"] = GateEventOutbox.objects.count()
        return out
    for _ in range(max_batches):
        rows = list(GateEventOutbox.objects.order_by("id").values_list("id", "payload")[:FLUSH_BATCH])
        if not rows:
            break
        ids = [pk for pk, _payload in rows]
        answer = post_events([payload for _pk, payload in rows])
        if answer is None:
            GateEventOutbox.objects.filter(pk__in=ids).update(attempts=F("attempts") + 1)
            break
        GateEventOutbox.objects.filter(pk__in=ids).delete()
        out["gate_sent"] += int(answer.get("accepted") or 0)
        out["gate_dupes"] += int(answer.get("duplicates") or 0)
        out["gate_rejected"] += len(answer.get("rejected") or [])
        if len(rows) < FLUSH_BATCH:
            break
    out["gate_pending"] = GateEventOutbox.objects.count()
    return out
