"""
landing/views_gate.py — the extension's free-plan follow gate (Linksterr
promoted campaigns). Selection and reporting rules: helpers/follow_gate.py.

  GET  /api/extension/gate?done=3,8          -> which account to ask for, if any
       (X-Vpnsterr-Aud: language/keyboard/time zone, helpers/audience.py)
  POST /api/extension/gate/events            -> what the user did at the gate

No login, no device id. The IP and user agent the gate is requested from
(before the VPN connects) go into the signed ctx and are reported to Linksterr
with every event, as on Linksterr's own /r/ gate (helpers/follow_gate.py).
Both endpoints fail OPEN for the user — any problem answers "no gate" so the
VPN still connects.
"""
from __future__ import annotations

import hashlib
import hmac
import json

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from landing.helpers import follow_gate as gate
from landing.helpers import linksterr_partner as partner

GATE_MAX_PER_IP_H = 120          # a real user opens the gate a handful of times an hour
EVENTS_MAX_PER_CTX = 40          # one gate session: impression, click, confirm ... ×retries
EVENTS_MAX_PER_CALL = 20
EVENTS_MAX_BODY = 16 * 1024


def _api(resp: JsonResponse) -> JsonResponse:
    """Never cached (per user, random pick) and never indexed by search engines."""
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _no_gate() -> JsonResponse:
    return _api(JsonResponse({"gate": False, "cooldown_min": gate.cooldown_minutes()}))


def _ip_bucket(request) -> str:
    """Keyed HMAC of the client IP: a throttle bucket, never stored as an IP."""
    ip = (request.META.get("HTTP_CF_CONNECTING_IP")
          or request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0]
          or request.META.get("REMOTE_ADDR", "") or "?").strip()
    return hmac.new(settings.SECRET_KEY.encode(), ip.encode(), hashlib.sha256).hexdigest()[:24]


def _over(key: str, cap: int, ttl: int) -> bool:
    try:
        cache.get_or_set(key, 0, ttl)
        return cache.incr(key) > cap
    except Exception:  # noqa: BLE001 - cache down: never block the VPN on it
        return False


@csrf_exempt
@require_GET
def extension_gate(request):
    """{gate, ctx, options|campaign, cooldown_min}.

    options  -> both TikTok and Instagram have a campaign for this user: ask
                which one they use, then show that one.
    campaign -> only one platform has something: show it directly.
    gate false -> nothing left to follow (or the gate is off): just connect.
    """
    if not gate.gate_on():
        return _no_gate()
    slot = timezone.now().strftime("%Y%m%d%H")
    if _over(f"gate:g:{_ip_bucket(request)}:{slot}", GATE_MAX_PER_IP_H, 3700):
        return _no_gate()

    feed = partner.feed()
    campaigns = feed["campaigns"]
    if not campaigns:
        return _no_gate()
    aud = gate.audience_for(request, feed["blocked"])
    done = gate.parse_done(request.GET.get("done", ""))

    payload = {"gate": True, "cooldown_min": gate.cooldown_minutes(),
               "skippable": bool(getattr(settings, "EXTENSION_FOLLOW_GATE_SKIPPABLE", False))}
    options = gate.platform_options(campaigns, aud, done)
    if options:
        payload["options"] = {p: gate.public(c) for p, c in options.items()}
    else:
        chosen = gate.pick(gate.eligible(campaigns, aud, done))
        if chosen is None:
            return _no_gate()
        payload["campaign"] = gate.public(chosen)
    payload["ctx"], _nonce = gate.make_ctx(aud.cc, gate.client_ip(request),
                                           request.META.get("HTTP_USER_AGENT", ""))
    return _api(JsonResponse(payload))


@csrf_exempt
@require_POST
def extension_gate_events(request):
    """{"ctx": "<from GET>", "events": [{"id", "type", "campaign", "age", "seconds"?, "username"?}]}

    back = seconds the user spent away on the profile after tapping Follow
    (Linksterr's /r/ meaning); username only on confirm.

    Queued here, sent to Linksterr in batches by the cron. 202 = queued,
    400 = malformed (the extension drops it), 429 = this gate session already
    sent more than any real one could.
    """
    if int(request.META.get("CONTENT_LENGTH") or 0) > EVENTS_MAX_BODY or len(request.body) > EVENTS_MAX_BODY:
        return _api(JsonResponse({"error": "too large"}, status=413))
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return _api(JsonResponse({"error": "bad json"}, status=400))
    if not isinstance(data, dict):
        return _api(JsonResponse({"error": "bad json"}, status=400))
    ctx = gate.read_ctx(data.get("ctx"))
    events = data.get("events")
    if ctx is None or not isinstance(events, list) or not 0 < len(events) <= EVENTS_MAX_PER_CALL:
        return _api(JsonResponse({"error": "bad request"}, status=400))

    used_key = f"gate:e:{ctx['nonce']}"
    try:
        cache.get_or_set(used_key, 0, gate.CTX_MAX_AGE)
        used = cache.incr(used_key, len(events))
    except Exception:  # noqa: BLE001
        used = 0
    if used > EVENTS_MAX_PER_CTX:
        return _api(JsonResponse({"error": "too many"}, status=429))

    from landing.models import GateEventOutbox
    known = {c["id"] for c in partner.campaigns()} or None   # Linksterr unreachable: it validates on arrival
    now = timezone.now()
    rows, seen = [], set()
    for raw in events:
        ev = gate.clean_event(raw, ctx, known, now)
        if ev is None or ev["id"] in seen:
            continue
        seen.add(ev["id"])
        rows.append(GateEventOutbox(event_id=ev["id"], payload=ev))
    if rows:
        GateEventOutbox.objects.bulk_create(rows, ignore_conflicts=True)
    return _api(JsonResponse({"queued": len(rows)}, status=202))
