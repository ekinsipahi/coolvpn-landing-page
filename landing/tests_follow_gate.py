"""Extension follow gate: Linksterr promoted campaigns before a free connect.

What these pin down (owner 2026-12-09):
  * the order is Linksterr's: priority countries first (RUSSIAN -> RU/UA/KZ...),
    country targeting is strict, only the top priority tier until it is done,
    priority x heat weights inside a tier;
  * a followed campaign is never asked again, the rest keep coming;
  * the requests we sign are exactly what Linksterr's verify() accepts;
  * like Linksterr's /r/ gate, events carry the user's IP + user agent from
    BEFORE the VPN connects (never our exit server's) and the typed username;
  * every failure answers "no gate" so the VPN still connects.
"""
import hashlib
import hmac
import json
import random
from collections import Counter
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from landing.helpers import follow_gate as gate
from landing.helpers import linksterr_partner as partner
from landing.helpers.geo_regions import matches_country
from landing.models import GateEventOutbox

SECRET = "s" * 40


def camp(cid, platform="instagram", *, countries="", priority_countries="", priority=1, heat="normal",
         live=True, url=None):
    handle = f"acct{cid}"
    url = url or {"instagram": f"https://www.instagram.com/{handle}/",
                  "tiktok": f"https://www.tiktok.com/@{handle}",
                  "youtube": f"https://www.youtube.com/@{handle}"}[platform]
    return {"id": cid, "name": f"secret advertiser {cid}", "status": "active", "live": live,
            "platform": platform, "cta_url": url, "video_url": "", "headline": f"Follow {handle}",
            "body": "Daily tips", "cta_text": "Follow", "image_url": "",
            "countries": countries, "priority_countries": priority_countries,
            "priority": priority, "heat": heat, "period_start": None, "period_end": None}


def cleaned(*raws):
    return [partner.clean_campaign(r) for r in raws]


def linksterr_accepts(headers, method, path, body, secret=SECRET):
    """Linksterr user_api/partner_views.verify(), minus the nonce cache."""
    ts, nonce = headers["X-Sterr-Timestamp"], headers["X-Sterr-Nonce"]
    canon = "\n".join([ts, nonce, method, path, hashlib.sha256(body).hexdigest()]).encode()
    expected = hmac.new(secret.encode(), canon, hashlib.sha256).hexdigest()
    return (headers["X-Sterr-Partner"] == "vpnsterr" and len(nonce) == 32
            and headers["X-Sterr-Signature"] == f"v1={expected}")


class RegionMirrorTests(TestCase):
    def test_same_answers_as_linksterr(self):
        self.assertTrue(matches_country("RUSSIAN", "KZ"))
        self.assertTrue(matches_country("RUSSIAN", "UA"))
        self.assertFalse(matches_country("RUSSIAN", "TR"))
        self.assertFalse(matches_country("EUROPE,-RU", "RU"))
        self.assertTrue(matches_country("EUROPE,-RU", "DE"))
        self.assertTrue(matches_country("-SPANISH", "US"))
        self.assertFalse(matches_country("-SPANISH", "MX"))
        self.assertTrue(matches_country("", "BR"))          # empty = worldwide
        self.assertTrue(matches_country("asia, us", "TR"))   # case/space tolerant, TR is in ASIA


class SigningTests(TestCase):
    @override_settings(LINKSTERR_PARTNER_SECRET=SECRET)
    def test_linksterr_verifies_our_signature(self):
        body = b'{"events":[]}'
        h = partner.signed_headers("POST", partner.EVENTS_PATH, body)
        self.assertTrue(linksterr_accepts(h, "POST", partner.EVENTS_PATH, body))
        # signed for one endpoint, useless on the other
        self.assertFalse(linksterr_accepts(h, "POST", partner.CAMPAIGNS_PATH, body))
        self.assertFalse(linksterr_accepts(h, "POST", partner.EVENTS_PATH, body + b" "))

    @override_settings(LINKSTERR_PARTNER_SECRET="short")
    def test_short_secret_means_off(self):
        self.assertFalse(partner.enabled())
        self.assertFalse(gate.gate_on())


class CleanCampaignTests(TestCase):
    def test_only_platform_profile_urls_survive(self):
        self.assertIsNotNone(partner.clean_campaign(camp(1, "tiktok")))
        self.assertIsNone(partner.clean_campaign(camp(2, "tiktok", url="https://evil.example/@x")))
        self.assertIsNone(partner.clean_campaign(camp(3, "instagram", url="http://www.instagram.com/x/")))
        self.assertIsNone(partner.clean_campaign(camp(4, "instagram", url="https://instagram.com.evil.io/x")))
        self.assertIsNone(partner.clean_campaign(camp(5, "tiktok", url="javascript:alert(1)")))
        self.assertIsNone(partner.clean_campaign({**camp(6), "platform": "snapchat"}))
        self.assertIsNone(partner.clean_campaign({**camp(7), "id": True}))

    def test_public_card_hides_advertiser_and_targeting(self):
        c = partner.clean_campaign(camp(9, "tiktok", countries="RUSSIAN", priority=4, heat="hot"))
        card = gate.public(c)
        self.assertEqual(card["handle"], "acct9")
        for leak in ("name", "countries", "priority_countries", "priority", "heat", "live"):
            self.assertNotIn(leak, card)


class OrderingTests(TestCase):
    def test_priority_country_goes_first(self):
        ru = camp(1, priority_countries="RUSSIAN", priority=1)
        big_global = camp(2, priority=5, heat="hot")
        pool = cleaned(ru, big_global)
        self.assertEqual([c["id"] for c in gate.eligible(pool, "KZ", set())], [1])
        self.assertEqual([c["id"] for c in gate.eligible(pool, "US", set())], [2])
        # once the Russian visitor followed it, the global one comes
        self.assertEqual([c["id"] for c in gate.eligible(pool, "RU", {1})], [2])

    def test_country_targeting_is_strict(self):
        pool = cleaned(camp(1, countries="US"), camp(2))
        self.assertEqual([c["id"] for c in gate.eligible(pool, "RU", set())], [2])
        self.assertEqual([c["id"] for c in gate.eligible(pool, "US", set())], [1])
        self.assertEqual(gate.eligible(pool, "RU", {2}), [])   # never the US-only one

    def test_lower_tier_waits_for_the_top_one(self):
        pool = cleaned(camp(1, priority=3), camp(2, priority=1), camp(3, priority=3))
        self.assertEqual({c["id"] for c in gate.eligible(pool, "", set())}, {1, 3})
        self.assertEqual({c["id"] for c in gate.eligible(pool, "", {1, 3})}, {2})

    def test_followed_and_not_live_are_never_asked(self):
        pool = cleaned(camp(1), camp(2, live=False), camp(3))
        self.assertEqual({c["id"] for c in gate.eligible(pool, "DE", {3})}, {1})
        self.assertEqual(gate.eligible(pool, "DE", {1, 3}), [])

    def test_spanish_tiktok_is_the_last_resort(self):
        pool = cleaned(camp(1), camp(2, "tiktok", countries="SPANISH"))
        self.assertEqual([c["id"] for c in gate.eligible(pool, "RU", set())], [1])
        self.assertEqual([c["id"] for c in gate.eligible(pool, "RU", {1})], [2])

    def test_heat_weights_like_linksterr(self):
        hot, normal = cleaned(camp(1, heat="hot"), camp(2))
        self.assertEqual(gate.weight(hot), 10.0)
        self.assertEqual(gate.weight(normal), 1.0)
        rng = random.Random(7)
        counts = Counter(gate.pick([hot, normal], rng)["id"] for _ in range(2000))
        self.assertGreater(counts[1] / 2000, 0.85)          # expected 10/11 = 90.9 %

    def test_platform_choice_needs_both_platforms(self):
        pool = cleaned(camp(1, "instagram"), camp(2, "tiktok"))
        self.assertEqual(set(gate.platform_options(pool, "", set())), {"instagram", "tiktok"})
        self.assertEqual(gate.platform_options(pool, "", {2}), {})

    def test_platform_choice_keeps_geo_priority_per_platform(self):
        pool = cleaned(camp(1, "tiktok", priority_countries="RUSSIAN"), camp(2, "tiktok", heat="hot"),
                       camp(3, "instagram"))
        for _ in range(20):
            self.assertEqual(gate.platform_options(pool, "RU", set())["tiktok"]["id"], 1)


@override_settings(LINKSTERR_PARTNER_SECRET=SECRET, EXTENSION_FOLLOW_GATE=True, EXTENSION_FOLLOW_GATE_GEO=True)
class GateEndpointTests(TestCase):
    def setUp(self):
        cache.clear()

    def serve(self, *raws):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"campaigns": list(raws)}
        return mock.patch.object(partner.requests, "get", return_value=resp)

    def get(self, done="", cc="RU"):
        return self.client.get(reverse("extension_gate"), {"done": done}, HTTP_CF_IPCOUNTRY=cc)

    def test_russian_user_gets_the_russian_campaign(self):
        with self.serve(camp(1, "tiktok", priority_countries="RUSSIAN"), camp(2, "tiktok", priority=5, heat="hot")):
            data = self.get(cc="RU").json()
        self.assertTrue(data["gate"])
        self.assertEqual(data["campaign"]["id"], 1)
        self.assertEqual(data["campaign"]["handle"], "acct1")
        self.assertIn("ctx", data)
        self.assertNotIn("countries", json.dumps(data))

    def test_not_skippable_unless_the_server_says_so(self):
        with self.serve(camp(1)):
            self.assertFalse(self.get().json()["skippable"])
            with override_settings(EXTENSION_FOLLOW_GATE_SKIPPABLE=True):
                self.assertTrue(self.get().json()["skippable"])

    def test_never_cached_or_indexed(self):
        with self.serve(camp(1)):
            r = self.get()
        self.assertEqual(r["Cache-Control"], "no-store")
        self.assertEqual(r["X-Robots-Tag"], "noindex, nofollow")

    def test_both_platforms_ask_which_app(self):
        with self.serve(camp(1, "instagram"), camp(2, "tiktok")):
            data = self.get().json()
        self.assertEqual(set(data["options"]), {"instagram", "tiktok"})
        self.assertNotIn("campaign", data)

    def test_campaign_list_is_fetched_once_for_everyone(self):
        with self.serve(camp(1)) as fetch:
            for _ in range(5):
                self.get()
        self.assertEqual(fetch.call_count, 1)
        _args, kwargs = fetch.call_args
        self.assertTrue(linksterr_accepts(kwargs["headers"], "GET", partner.CAMPAIGNS_PATH, b""))

    def test_all_followed_means_no_gate(self):
        with self.serve(camp(1), camp(2)):
            self.assertFalse(self.get(done="1,2").json()["gate"])

    def test_geo_off_uses_the_global_order(self):
        with override_settings(EXTENSION_FOLLOW_GATE_GEO=False), \
                self.serve(camp(1, priority_countries="RUSSIAN"), camp(2, priority=5)):
            self.assertEqual(self.get(cc="RU").json()["campaign"]["id"], 2)

    def test_fails_open(self):
        with override_settings(LINKSTERR_PARTNER_SECRET=""):
            self.assertFalse(self.get().json()["gate"])
        with override_settings(EXTENSION_FOLLOW_GATE=False):
            self.assertFalse(self.get().json()["gate"])
        with mock.patch.object(partner.requests, "get", side_effect=partner.requests.ConnectionError):
            self.assertFalse(self.get().json()["gate"])
        with mock.patch.object(partner.requests, "get", return_value=mock.Mock(status_code=403)):
            cache.clear()
            self.assertFalse(self.get().json()["gate"])

    def test_linksterr_down_serves_the_last_good_list(self):
        with self.serve(camp(1)):
            self.get()
        cache.delete(partner.CAMPAIGNS_KEY)
        with mock.patch.object(partner.requests, "get", side_effect=partner.requests.Timeout):
            self.assertEqual(self.get().json()["campaign"]["id"], 1)


@override_settings(LINKSTERR_PARTNER_SECRET=SECRET, EXTENSION_FOLLOW_GATE=True, EXTENSION_FOLLOW_GATE_GEO=True)
class GateEventTests(TestCase):
    def setUp(self):
        cache.clear()
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"campaigns": [camp(1, "tiktok", priority_countries="RUSSIAN"), camp(2)]}
        with mock.patch.object(partner.requests, "get", return_value=resp):
            self.ctx = self.client.get(reverse("extension_gate"), HTTP_CF_IPCOUNTRY="RU",
                                       HTTP_CF_CONNECTING_IP="198.51.100.7",
                                       HTTP_USER_AGENT="Mozilla/5.0 (X11; Linux) Chrome/131").json()["ctx"]

    def post(self, events, ctx=None, cc="NL"):
        return self.client.post(reverse("extension_gate_events"),
                                json.dumps({"ctx": self.ctx if ctx is None else ctx, "events": events}),
                                content_type="application/json", HTTP_CF_IPCOUNTRY=cc,
                                REMOTE_ADDR="203.0.113.9")

    def test_events_are_queued_with_the_gate_country(self):
        r = self.post([{"id": "a1b2c3d4-0001", "type": "impression", "campaign": 1, "age": 3},
                       {"id": "a1b2c3d4-0002", "type": "click", "campaign": 1},
                       {"id": "a1b2c3d4-0003", "type": "confirm", "campaign": 1}])
        self.assertEqual(r.status_code, 202)
        rows = list(GateEventOutbox.objects.values_list("payload", flat=True))
        self.assertEqual([p["type"] for p in rows], ["impression", "click", "confirm"])
        for p in rows:
            # sent later through the VPN (NL exit 203.0.113.9): still the user's own RU IP from before connecting
            self.assertEqual(p["country"], "RU")
            self.assertEqual(p["ip"], "198.51.100.7")
            self.assertEqual(p["ua"], "Mozilla/5.0 (X11; Linux) Chrome/131")
            self.assertEqual(p["placement"], "extension_connect")
            self.assertNotIn("203.0.113.9", json.dumps(p))
        self.assertEqual(rows[2]["turnstile"], "skip")

    def test_confirm_carries_the_typed_username(self):
        self.post([{"id": "a1b2c3d4-0001", "type": "confirm", "campaign": 1, "username": "@ivan.petrov_99"},
                   {"id": "a1b2c3d4-0002", "type": "confirm", "campaign": 2, "username": "иван"},
                   {"id": "a1b2c3d4-0003", "type": "click", "campaign": 1, "username": "ivan"}])
        rows = {p["campaign"]: p for p in GateEventOutbox.objects.filter(payload__type="confirm")
                .values_list("payload", flat=True)}
        self.assertEqual(rows[1]["username"], "ivan.petrov_99")
        self.assertNotIn("username", rows[2])                  # not a valid handle: dropped, event kept
        click = GateEventOutbox.objects.get(payload__type="click").payload
        self.assertNotIn("username", click)

    def test_retry_is_counted_once(self):
        ev = [{"id": "a1b2c3d4-0001", "type": "click", "campaign": 1}]
        self.post(ev)
        self.post(ev)
        self.assertEqual(GateEventOutbox.objects.count(), 1)

    def test_bad_input(self):
        self.assertEqual(self.post([{"id": "x1x2x3x4", "type": "click", "campaign": 1}], ctx="forged").status_code, 400)
        r = self.post([{"id": "a1b2c3d4-0009", "type": "click", "campaign": 999},      # not a Linksterr campaign
                       {"id": "a1b2c3d4-0010", "type": "purchase", "campaign": 1},     # unknown type
                       {"id": "<script>", "type": "click", "campaign": 1}])
        self.assertEqual(r.json()["queued"], 0)
        self.assertEqual(self.post([{"id": "a1b2c3d4-0011", "type": "back", "campaign": 2, "seconds": 900}])
                         .json()["queued"], 1)
        self.assertEqual(GateEventOutbox.objects.get().payload["seconds"], 120)

    def test_one_gate_session_cannot_flood(self):
        for i in range(2):
            self.post([{"id": f"a1b2c3d4-{i}{j:03d}", "type": "click", "campaign": 1} for j in range(20)])
        self.assertEqual(self.post([{"id": "a1b2c3d4-9999", "type": "click", "campaign": 1}]).status_code, 429)

    def test_flush_sends_signed_and_empties_the_queue(self):
        self.post([{"id": "a1b2c3d4-0001", "type": "impression", "campaign": 1},
                   {"id": "a1b2c3d4-0002", "type": "confirm", "campaign": 1}])
        ok = mock.Mock(status_code=200)
        ok.json.return_value = {"accepted": 2, "duplicates": 0, "rejected": []}
        with mock.patch.object(partner.requests, "post", return_value=ok) as send:
            stats = gate.flush_outbox()
        _args, kwargs = send.call_args
        self.assertTrue(linksterr_accepts(kwargs["headers"], "POST", partner.EVENTS_PATH, kwargs["data"]))
        self.assertEqual(len(json.loads(kwargs["data"])["events"]), 2)
        self.assertEqual(stats["gate_sent"], 2)
        self.assertEqual(GateEventOutbox.objects.count(), 0)

    def test_flush_keeps_events_while_linksterr_is_down(self):
        self.post([{"id": "a1b2c3d4-0001", "type": "click", "campaign": 1}])
        with mock.patch.object(partner.requests, "post", return_value=mock.Mock(status_code=502)):
            stats = gate.flush_outbox()
        self.assertEqual(stats["gate_pending"], 1)
        self.assertEqual(GateEventOutbox.objects.get().attempts, 1)
