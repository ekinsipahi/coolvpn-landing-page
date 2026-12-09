# landing/helpers/reconcile.py
# Ödeme mutabakatının TEK kaynağı — hem `manage.py reconcile_payments`
# hem de /api/cron/reconcile/ (cron-job.org) bunu çağırır.

import logging
from datetime import timedelta

import requests
from django.conf import settings
from django.utils import timezone

log = logging.getLogger(__name__)

from landing.helpers.nowpay import apply_np_status
from landing.models import ExtensionLink, Order, Subscription


def _bot_shield_state() -> str:
    """Turnstile ve kayıt yüzeyinin tek kelimelik durumu.

    Ağ çağrısı yapmaz: yalnız yapılandırmaya bakar, o yüzden 5 dakikada bir
    çalışması bedava. Yarım yapılandırma ikisinden de kötü olabildiği için
    ayrı ayrı raporlanıyor — yalnız site anahtarı varsa koruma YOK, yalnız
    gizli anahtar varsa HİÇ KİMSE kaydolamaz.
    """
    from django.conf import settings as dj

    site = bool(getattr(dj, "TURNSTILE_SITE_KEY", ""))
    secret = bool(getattr(dj, "TURNSTILE_SECRET_KEY", ""))
    if site and not secret:
        return "half_open_no_secret"     # widget var, doğrulama yok
    if secret and not site:
        return "half_locked_no_sitekey"  # doğrulama var, widget yok -> kimse geçemez
    if not (site or secret):
        return "disabled"
    if "ClosedSignupAdapter" not in (getattr(dj, "ACCOUNT_ADAPTER", "") or ""):
        return "allauth_signup_open"     # captcha'sız yan kapı
    return "ok"


def run_reconcile(np_limit: int = 25, stripe_limit: int = 50) -> dict:
    """
    Sınırlı iş yapar ki HTTP çağrısı 30 sn timeout'a sığsın; birikmiş kuyruk
    varsa sonraki turlarda erir (5 dk kadansta hızla biter). Idempotent:
    aynı anda iki kez koşsa da çift abonelik doğmaz (grant order-bazlı kilitli).
    """
    out = {"np_checked": 0, "np_paid": 0, "np_failed": 0,
           "stripe_synced": 0, "stripe_extended": 0, "stripe_revoked": 0,
           "links_purged": 0,
           "errors": []}

    # ---- NOWPayments: bekleyenleri sorgula ----
    np_key = getattr(settings, "NOWPAYMENTS_API_KEY", "")
    np_base = getattr(settings, "NOWPAYMENTS_BASE_URL", "https://api.nowpayments.io/v1")
    if np_key:
        cutoff = timezone.now() - timedelta(hours=48)
        pending = (
            Order.objects
            .filter(status="pending", gateway="nowpayments", created_at__gte=cutoff)
            .exclude(np_invoice_id="")
            .select_related("user")
            .order_by("created_at")[:np_limit]
        )
        for order in pending:
            out["np_checked"] += 1
            try:
                r = requests.get(
                    f"{np_base}/invoice/{order.np_invoice_id}",
                    headers={"x-api-key": np_key},
                    timeout=10,
                )
                jr = r.json()
            except Exception as e:
                out["errors"].append(f"np:{order.order_id}:{e}")
                continue

            # Hata yanıtında "status" bir bool (false) olabilir: str değilse yok say.
            status = jr.get("payment_status") or jr.get("status") or ""
            try:
                # Tek sipariş düşerse tüm tur düşmesin; geri alınır, sonraki
                # turda (hâlâ "pending" olduğu için) yeniden denenir.
                outcome = apply_np_status(order.pk, status if isinstance(status, str) else "", jr)
            except Exception as e:  # noqa: BLE001
                log.exception("reconcile: sipariş uygulanamadı %s", order.order_id)
                out["errors"].append(f"np:{order.order_id}:apply:{e}")
                continue
            if outcome == "paid":
                out["np_paid"] += 1
            elif outcome == "failed":
                out["np_failed"] += 1

    # ---- Stripe: dönem sonu senkronu ----
    from landing.helpers.stripe_gw import (stripe_enabled, sfield,
                                            subscription_period, _api)
    if stripe_enabled():
        from datetime import datetime, timezone as dt_tz
        api = _api()
        window_lo = timezone.now() - timedelta(days=10)
        subs = (
            Subscription.objects
            .filter(source="stripe", ends_at__gte=window_lo)
            .exclude(stripe_subscription_id="")
            .order_by("ends_at")[:stripe_limit]
        )
        for local in subs:
            try:
                remote = api.Subscription.retrieve(local.stripe_subscription_id)
            except Exception as e:
                out["errors"].append(f"stripe:{local.stripe_subscription_id}:{e}")
                continue
            out["stripe_synced"] += 1
            # remote bir StripeObject: .get() YOK ve dönem alanı artık
            # aboneliğin kaleminde. Bu satır cron'u her turda düşürüyordu,
            # yani hiçbir abonelik senkronlanmıyordu (bkz. stripe_gw).
            period_end = subscription_period(remote)[1]
            if period_end:
                new_end = datetime.fromtimestamp(int(period_end), tz=dt_tz.utc)
                if new_end > local.ends_at:
                    local.ends_at = new_end
                    local.save(update_fields=["ends_at"])
                    out["stripe_extended"] += 1

            # ---- İPTAL / ÖDENMEMİŞ: premium'u düşür ----
            # Aboneliği Stripe'ta biten birine premium açık kalmamalı. Ama bu
            # ÖDENMİŞ erişimi elinden almak demek, o yüzden üç şart birden:
            #   * Stripe kesin olarak ölü diyor,
            #   * abonelik GERÇEKTEN bitmiş (ended_at geçmişte) — "dönem
            #     sonunda iptal" işaretlemesi tek başına yetmez, o tarihe
            #     kadar hakkı var,
            #   * ve yerel bitiş, Stripe'ın dönem sonuyla UYUMLU. Elle
            #     verilmiş bir telafi süresi (Stripe'ın çok ötesinde) varsa
            #     ona dokunmuyoruz; sessizce geri almak en kötüsü olurdu.
            status = sfield(remote, "status")
            ended_at = sfield(remote, "ended_at")
            if status in ("canceled", "incomplete_expired", "unpaid") and ended_at:
                ends = datetime.fromtimestamp(int(ended_at), tz=dt_tz.utc)
                if ends < timezone.now() < local.ends_at:
                    drift = abs((local.ends_at - ends).total_seconds())
                    if drift <= 2 * 86400:
                        local.ends_at = ends
                        local.save(update_fields=["ends_at"])
                        out["stripe_revoked"] += 1
                    else:
                        out["errors"].append(
                            f"stripe:{local.stripe_subscription_id}:iptal ama yerel "
                            f"bitiş {local.ends_at:%Y-%m-%d} çok ileride, elle bakılmalı")

    # ---- BOT KALKANI NÖBETİ ----
    # Sunucuda zamanlayıcı yok; tek düzenli tetikleyici bu cron. Kalkanın
    # kapanması sessiz bir olaydır: bir deploy env değişkenini düşürse ya da
    # biri silse, kayıt formu korumasız kalır ve bunu ancak Radar faturası
    # geldiğinde fark ederdik. WARNING olarak logluyoruz — LoggingIntegration
    # WARNING'i Sentry olayına çeviriyor, yani haber anında geliyor.
    out["bot_shield"] = _bot_shield_state()
    if out["bot_shield"] != "ok":
        log.warning("BOT KALKANI SORUNLU: %s — kayıt/checkout korumasız olabilir",
                    out["bot_shield"])

    # ---- Bayat bağlama nonce'ları ----
    cutoff = timezone.now() - timedelta(hours=24)
    n, _ = ExtensionLink.objects.filter(claimed=False, created_at__lt=cutoff).delete()
    out["links_purged"] = n

    # ---- Bayat ANONİM asistan konuşmaları (kayıtsız ziyaretçi; 7 günden
    # eski olanlar silinir ki spam/bot açtığı satırlar süresiz birikmesin.
    # Girişli kullanıcının konuşmaları kalır — dashboard/admin geçmişi.) ----
    try:
        from landing.models import AssistantConversation
        conv_cutoff = timezone.now() - timedelta(days=7)
        n, _ = AssistantConversation.objects.filter(
            user__isnull=True, updated_at__lt=conv_cutoff).delete()
        out["anon_convs_purged"] = n
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"conv purge: {exc}")

    # ---- Extension follow gate: queued events -> Linksterr (batched) ----
    try:
        from landing.helpers.follow_gate import flush_outbox
        out.update(flush_outbox())
    except Exception as exc:  # noqa: BLE001 - reporting must never break payments
        out["errors"].append(f"gate flush: {type(exc).__name__}")
    return out
