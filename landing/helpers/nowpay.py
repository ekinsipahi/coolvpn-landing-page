import hmac, hashlib, json, re
from decimal import Decimal
from typing import Tuple, Dict, Any
import requests
from django.conf import settings
from django.utils import timezone
from landing.templatetags.pricing import PRICING_BY_COUNTRY
from .money import to_decimal
from .plans import plan_price_for_key

SUCCESS_STATES = {"finished", "confirmed"}
FAIL_STATES    = {"failed", "expired", "refunded"}

def pick_supported_fiat(user_price_ccy: str) -> str:
    supported = set(getattr(settings, "NOWPAYMENTS_SUPPORTED_PRICE_FIATS", ["USD", "EUR", "GBP", "TRY"]))
    return user_price_ccy.upper() if user_price_ccy and user_price_ccy.upper() in supported else "USD"

def effective_amount(plan_key: str, region: Dict, user_price_ccy: str) -> Tuple[Decimal, str]:
    # Kullanıcı para birimi desteklenmiyorsa USD bölgesine fallback et
    ccy = pick_supported_fiat(user_price_ccy)
    if ccy == (user_price_ccy or "").upper():
        return plan_price_for_key(plan_key, region, to_decimal), ccy
    us_region = PRICING_BY_COUNTRY.get("US", {})
    return plan_price_for_key(plan_key, us_region, to_decimal), "USD"

def create_invoice(payload: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    base = getattr(settings, "NOWPAYMENTS_BASE_URL", "https://api.nowpayments.io/v1")
    key  = getattr(settings, "NOWPAYMENTS_API_KEY", "")
    if not key:
        return {"error": "server_misconfigured: missing NOWPAYMENTS_API_KEY"}, 500
    r = requests.post(f"{base}/invoice",
                      headers={"x-api-key": key, "Content-Type": "application/json"},
                      json=payload, timeout=20)
    try:
        return r.json(), r.status_code
    except Exception:
        return {"error": f"nowpayments_bad_response: {r.text[:300]}", "status_code": r.status_code}, 502

def _js_number(v: float) -> str:
    """JSON.stringify'ın sayı biçimi. Python 5e-05 yazar, JS 0.00005 yazar;
    küçük kripto tutarları (pay_amount) tam bu aralıkta, bir hane farkı
    imzayı bozar."""
    if v != v or v in (float("inf"), float("-inf")):
        return "null"
    if v == int(v) and abs(v) < 1e21:
        return str(int(v))
    if 1e-7 <= abs(v) < 1e21:
        return format(Decimal(repr(v)), "f")
    return re.sub(r"e([+-])0*(\d)", r"e\1\2", repr(v))


def _js_canonical(v) -> str:
    """NOWPayments'ın imzaladığı biçim: anahtarlar özyinelemeli sıralı,
    boşluksuz JSON.stringify çıktısı."""
    if isinstance(v, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + _js_canonical(v[k])
                              for k in sorted(v)) + "}"
    if isinstance(v, list):
        return "[" + ",".join(_js_canonical(x) for x in v) + "]"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "null"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return _js_number(v)
    return json.dumps(v, ensure_ascii=False)


def verify_ipn_signature(raw_body: bytes, recv_sig: str) -> bool:
    """x-nowpayments-sig doğrulaması.

    NOWPayments imzayı ham gövdeye değil, anahtarları SIRALANMIŞ JSON'a atar
    (dokümandaki örnek: JSON.stringify(sortObject(params))). Gövde tam o
    biçimde gelmezse yalnız ham gövdeyi imzalamak her IPN'i "bad_signature"
    ile reddeder: müşteri öder, premium açılmaz. Üç aday da gizli anahtarla
    HMAC'lendiği için hangisinin eşleştiği güvenliği değiştirmez.
    """
    secret = (getattr(settings, "NOWPAYMENTS_IPN_SECRET", "") or "").strip()
    sig = (recv_sig or "").strip().lower()
    if not secret or not sig:
        return False

    candidates = [raw_body]
    try:
        data = json.loads(raw_body.decode("utf-8"))
        candidates.append(_js_canonical(data).encode("utf-8"))
        candidates.append(json.dumps(data, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        pass

    key = secret.encode("utf-8")
    return any(hmac.compare_digest(hmac.new(key, c, hashlib.sha512).hexdigest(), sig)
               for c in candidates)


def apply_np_status(order_pk, status: str, raw, invoice_id: str = "",
                    payment_id: str = "") -> str:
    """NOWPayments durumunu siparişe uygular: 'paid' | 'failed' | 'noop'.

    IPN, /api/payment/nowpay/reconcile/ ve cron AYNI siparişe aynı anda
    dokunabilir; durum makinesinin tek kopyası burası.

    Tek transaction: "paid" işareti ile abonelik ya birlikte yazılır ya hiç.
    Önceden sipariş önce "paid" kaydediliyor, abonelik ayrı adımda veriliyordu.
    Abonelik adımı düşerse sipariş "paid" kalıyordu; IPN tekrarı "zaten
    ödenmiş" deyip atlıyor, cron da yalnız "pending"e baktığı için müşteri
    parayı ödeyip premium'u HİÇ alamıyordu. Şimdi hata her şeyi geri alır,
    istek 500 döner ve NOWPayments tekrar dener.

    Satır kilidi, IPN ile cron yarışında aynı siparişe iki abonelik
    yazılmasını da önler.
    """
    from django.db import transaction
    from landing.helpers.subscription import grant_subscription
    from landing.models import Order

    status = (status or "").lower()
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_pk)
        fields = ["np_raw"]
        order.np_raw = raw
        if invoice_id and not order.np_invoice_id:
            order.np_invoice_id = str(invoice_id)[:64]
            fields.append("np_invoice_id")
        if payment_id and not order.np_payment_id:
            order.np_payment_id = str(payment_id)[:64]
            fields.append("np_payment_id")

        outcome = "noop"
        if order.status != "paid":  # ödenmiş sipariş asla geri düşmez
            if status in SUCCESS_STATES:
                order.status, order.paid_at = "paid", timezone.now()
                fields += ["status", "paid_at"]
                outcome = "paid"
            elif status in FAIL_STATES:
                order.status = "failed" if status == "failed" else status
                fields.append("status")
                outcome = "failed"
        order.save(update_fields=fields)

        if outcome == "paid":
            grant_subscription(order.user, order.plan_key, order=order)
    return outcome

def timestamp_now():
    return timezone.now()
