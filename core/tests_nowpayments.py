"""Kripto (NOWPayments) ödemesi ve Stripe dönüş sayfası.

NEDEN VAR: IPN ucu Ekim 2025'ten beri hiç test edilmemişti.

1) İmza yalnız HAM gövdeye karşı doğrulanıyordu. NOWPayments ise imzayı
   anahtarları sıralanmış JSON'a atıyor (JSON.stringify(sortObject(params))).
   Gövde o biçimde gelmezse her IPN "bad_signature" alıyor: müşteri ödüyor,
   premium açılmıyor.
2) Sipariş önce "paid" kaydediliyor, abonelik ayrı adımda veriliyordu.
   Abonelik adımı düşerse sipariş "paid" kalıyor, tekrar gelen IPN "zaten
   ödenmiş" deyip atlıyor, cron da yalnız "pending"e bakıyordu.

Beklenen imzalar elle yazılmış dizelere karşı hesaplanıyor, üretim kodundaki
kanonikleştiriciye değil: aynı fonksiyonla hem imzalayıp hem doğrulamak
hiçbir şeyi kanıtlamaz.
"""
import hashlib
import hmac
import json
import time
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from stripe._util import convert_to_stripe_object as to_stripe

from landing.helpers.nowpay import verify_ipn_signature
from landing.models import Order, Subscription

User = get_user_model()
SECRET = "ipn_test_secret"
URL = "/api/payment/nowpayments/ipn/"


def sign(text: str) -> str:
    return hmac.new(SECRET.encode(), text.encode("utf-8"), hashlib.sha512).hexdigest()


@override_settings(NOWPAYMENTS_IPN_SECRET=SECRET)
class IpnSignatureTests(TestCase):
    def test_signature_over_raw_body_is_accepted(self):
        body = '{"order_id":"o1","payment_status":"finished"}'
        self.assertTrue(verify_ipn_signature(body.encode(), sign(body)))

    def test_signature_over_sorted_json_is_accepted_when_body_is_not_sorted(self):
        """Asıl hata: gövde sırasız/boşluklu, imza sıralı biçime atılmış."""
        body = '{"payment_status": "finished", "order_id": "o1", "actually_paid": 5}'
        canonical = '{"actually_paid":5,"order_id":"o1","payment_status":"finished"}'
        self.assertTrue(verify_ipn_signature(body.encode(), sign(canonical)))

    def test_nested_objects_and_small_crypto_amounts_match_js(self):
        """İç içe 'fee' nesnesi de sıralanır; 5e-05 JS'te 0.00005 yazılır."""
        body = ('{"payment_status":"finished","pay_amount":5e-05,'
                '"fee":{"depositFee":0,"currency":"btc"},"order_id":"o1","outcome_amount":4.99}')
        canonical = ('{"fee":{"currency":"btc","depositFee":0},"order_id":"o1",'
                     '"outcome_amount":4.99,"pay_amount":0.00005,"payment_status":"finished"}')
        self.assertTrue(verify_ipn_signature(body.encode(), sign(canonical)))

    def test_uppercase_hex_signature_is_accepted(self):
        body = '{"order_id":"o1"}'
        self.assertTrue(verify_ipn_signature(body.encode(), sign(body).upper()))

    def test_wrong_secret_is_rejected(self):
        body = '{"order_id":"o1"}'
        bad = hmac.new(b"other", body.encode(), hashlib.sha512).hexdigest()
        self.assertFalse(verify_ipn_signature(body.encode(), bad))

    def test_tampered_body_is_rejected(self):
        signed = '{"order_id":"o1","payment_status":"waiting"}'
        sent = '{"order_id":"o1","payment_status":"finished"}'
        self.assertFalse(verify_ipn_signature(sent.encode(), sign(signed)))

    def test_missing_signature_is_rejected(self):
        self.assertFalse(verify_ipn_signature(b'{"order_id":"o1"}', ""))

    @override_settings(NOWPAYMENTS_IPN_SECRET="")
    def test_no_secret_never_verifies(self):
        body = '{"order_id":"o1"}'
        self.assertFalse(verify_ipn_signature(body.encode(), sign(body)))


@override_settings(NOWPAYMENTS_IPN_SECRET=SECRET)
class IpnFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="kripto", email="k@t.test", password="x")
        self.order = Order.objects.create(
            order_id="ab12-1-1700000000", user=self.user, plan_key="monthly",
            price_amount=Decimal("4.99"), price_currency="USD", status="pending")
        self.mail = mock.patch("landing.helpers.mailer.send_premium_activated_email")
        self.owner_mail = mock.patch("landing.helpers.mailer.send_owner_new_subscription")
        self.mail.start(); self.owner_mail.start()
        self.addCleanup(self.mail.stop); self.addCleanup(self.owner_mail.stop)

    def _ipn(self, status, client=None, **extra):
        payload = {"payment_status": status, "order_id": self.order.order_id,
                   "payment_id": 5077125051, "invoice_id": 4522625843, **extra}
        # Gövde boşluklu ve sırasız; imza sıralı biçime atılmış (NOWPayments gibi).
        body = json.dumps(payload)
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return (client or self.client).post(URL, data=body, content_type="application/json",
                                            HTTP_X_NOWPAYMENTS_SIG=sign(canonical))

    def test_finished_marks_paid_and_grants_premium(self):
        r = self._ipn("finished")
        self.assertEqual(r.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid")
        self.assertEqual(self.order.np_payment_id, "5077125051")
        self.assertEqual(self.order.np_invoice_id, "4522625843")
        sub = Subscription.objects.get(user=self.user)
        self.assertEqual(sub.order_id, self.order.pk)

    def test_repeated_ipn_grants_only_once(self):
        self._ipn("confirmed")
        self._ipn("finished")
        self._ipn("finished")
        self.assertEqual(Subscription.objects.filter(user=self.user).count(), 1)

    def test_intermediate_status_keeps_order_pending(self):
        self.assertEqual(self._ipn("partially_paid").status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")
        self.assertFalse(Subscription.objects.exists())

    def test_paid_order_is_never_downgraded(self):
        self._ipn("finished")
        self._ipn("expired")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid")

    def test_expired_marks_order_expired(self):
        self._ipn("expired")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "expired")

    def test_bad_signature_changes_nothing(self):
        r = self.client.post(URL, data=json.dumps({"payment_status": "finished",
                                                   "order_id": self.order.order_id}),
                             content_type="application/json", HTTP_X_NOWPAYMENTS_SIG="00")
        self.assertEqual(r.status_code, 400)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending")

    def test_unknown_order_is_404(self):
        body = json.dumps({"payment_status": "finished", "order_id": "nope"})
        r = self.client.post(URL, data=body, content_type="application/json",
                             HTTP_X_NOWPAYMENTS_SIG=sign(body))
        self.assertEqual(r.status_code, 404)

    def test_grant_failure_rolls_back_so_the_retry_still_grants(self):
        """Eski kod siparişi 'paid' bırakıyordu; tekrar gelen IPN atlıyordu."""
        loose = Client(raise_request_exception=False)
        with mock.patch("landing.helpers.subscription.grant_subscription",
                        side_effect=RuntimeError("db hiccup")):
            r = self._ipn("finished", client=loose)
        self.assertEqual(r.status_code, 500, "NOWPayments tekrar denesin diye 500 dönmeli")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "pending", "yarım kalan ödeme 'paid' kalmamalı")

        self.assertEqual(self._ipn("finished").status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid")
        self.assertTrue(Subscription.objects.filter(user=self.user).exists())


@override_settings(NOWPAYMENTS_API_KEY="np_test")
class CronReconcileTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="cron", email="c@t.test", password="x")
        self.orders = [Order.objects.create(
            order_id=f"o{i}-1-1700000000", user=self.user, plan_key="monthly",
            price_amount=Decimal("4.99"), price_currency="USD", status="pending",
            np_invoice_id=f"inv{i}") for i in range(2)]
        p = mock.patch("landing.helpers.mailer.send_premium_activated_email")
        q = mock.patch("landing.helpers.mailer.send_owner_new_subscription")
        p.start(); q.start(); self.addCleanup(p.stop); self.addCleanup(q.stop)

    def _run(self, responses):
        from landing.helpers.reconcile import run_reconcile
        resp = [mock.Mock(json=mock.Mock(return_value=r)) for r in responses]
        with mock.patch("landing.helpers.reconcile.requests.get", side_effect=resp), \
             mock.patch("landing.helpers.stripe_gw.stripe_enabled", return_value=False):
            return run_reconcile()

    def test_paid_invoice_is_granted(self):
        out = self._run([{"payment_status": "finished"}, {"payment_status": "waiting"}])
        self.assertEqual(out["np_paid"], 1)
        self.assertEqual(Subscription.objects.filter(user=self.user).count(), 1)

    def test_api_error_payload_with_boolean_status_is_ignored(self):
        out = self._run([{"status": False, "message": "not found"}] * 2)
        self.assertEqual(out["np_paid"], 0)
        self.assertFalse(out["errors"])

    def test_one_failing_order_does_not_stop_the_rest(self):
        real = __import__("landing.helpers.subscription", fromlist=["x"]).grant_subscription
        calls = {"n": 0}

        def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return real(*a, **kw)

        with mock.patch("landing.helpers.subscription.grant_subscription", side_effect=flaky):
            out = self._run([{"payment_status": "finished"}] * 2)
        self.assertEqual(out["np_paid"], 1)
        self.assertEqual(len(out["errors"]), 1)
        statuses = sorted(Order.objects.values_list("status", flat=True))
        self.assertEqual(statuses, ["paid", "pending"], "düşen sipariş sonraki tura kalmalı")


class StripeSuccessOwnershipTests(TestCase):
    """Dönüş sayfası, oturumu açan hesaptan başkasına abonelik yazmamalı."""

    def setUp(self):
        self.payer = User.objects.create_user(username="payer", email="p@t.test", password="x")
        self.other = User.objects.create_user(username="other", email="o@t.test", password="x")
        now = int(time.time())
        self.sess = to_stripe({
            "object": "checkout.session", "id": "cs_OWN", "payment_status": "paid",
            "amount_total": 499, "metadata": {"user_id": str(self.payer.id), "plan_key": "monthly"},
            "subscription": {
                "object": "subscription", "id": "sub_OWN", "customer": "cus_OWN",
                "status": "active",
                "items": {"object": "list", "data": [{
                    "object": "subscription_item", "id": "si_1",
                    "current_period_start": now, "current_period_end": now + 30 * 86400,
                    "price": {"object": "price", "unit_amount": 499, "currency": "usd"}}]}},
        })
        p = mock.patch("landing.helpers.mailer.send_premium_activated_email")
        q = mock.patch("landing.helpers.mailer.send_owner_new_subscription")
        p.start(); q.start(); self.addCleanup(p.stop); self.addCleanup(q.stop)

    def _visit(self, user):
        api = mock.MagicMock()
        api.checkout.Session.retrieve.return_value = self.sess
        self.client.force_login(user)
        with mock.patch("landing.views._stripe", return_value=api), \
             mock.patch("landing.views.stripe_enabled", return_value=True):
            return self.client.get("/payment/stripe/success/?session_id=cs_OWN")

    def test_payer_gets_premium(self):
        r = self._visit(self.payer)
        self.assertEqual(r.status_code, 302)
        self.assertIn("paid=1", r["Location"])
        self.assertTrue(Subscription.objects.filter(user=self.payer,
                                                    stripe_subscription_id="sub_OWN").exists())

    def test_another_account_cannot_claim_the_session(self):
        r = self._visit(self.other)
        self.assertEqual(r.status_code, 302)
        self.assertNotIn("paid=1", r["Location"])
        self.assertFalse(Subscription.objects.exists(),
                         "başka hesabın oturumu bu hesaba abonelik yazmamalı")
