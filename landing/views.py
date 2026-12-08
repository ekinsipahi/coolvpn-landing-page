# stdlib
import hashlib
import hmac
import json
import logging
import random
import secrets
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

# third-party
import requests
from google.oauth2 import id_token
from google.auth.transport import requests as g_requests

# django
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login as auth_login
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.db.models import DateTimeField
from django.utils import timezone
from django.utils.timezone import now
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_GET, require_POST

# local (helpers & models)
from landing.helpers.auth import pick_backend
from landing.helpers.nowpay import effective_amount
from landing.helpers.plans import normalize_plan_slug, plan_price_for_key
from landing.helpers.ui import build_ui_context, build_plan_map
from landing.helpers.features_content import FEATURES
from landing.helpers.subscription import grant_subscription, plan_device_limit
from landing.templatetags.faq_questions import FAQ_QUESTIONS
from landing.templatetags.pricing import (
    PRICING_BY_COUNTRY,
    build_all_offers_json,
    detect_country,
    get_pricing_for_request
)
from .models import Device, ExtensionAd, ExtensionLink, Order, Subscription


# -----------------------------
# Public pages
# -----------------------------
def home(request):
    ctx_ui, region = build_ui_context(request)
    faq_sorted = sorted(FAQ_QUESTIONS, key=lambda x: x.get("priority", 999))
    faq_teaser = [q for q in faq_sorted if q.get("teaser", False)][:6]

    # pricing + offers
    offers_json = build_all_offers_json(PRICING_BY_COUNTRY, request)  # string JSON list
    # mutlak logo url (image)
    logo_url = request.build_absolute_uri(static('img/VPNSTERR-LOGO.png'))
    
    # audience object (PeopleAudience) — burada önerdiğin suggested age aralığını koy
    audience_obj = {
        "@type": "PeopleAudience",
        "audienceType": "Consumers",
        "suggestedMinAge": 18,
        "suggestedMaxAge": 60,
        "suggestedGender": "Unisex"
    }
    
    # temel ctx
    ctx = {
        "seo_title": _("VPNsterr — Free Unlimited No-Logs & Anonymous VPN"),
        "seo_description": _(
            "Browse with zero logs and full anonymity. VPNsterr's free VPN extension is truly unlimited — upgrade to Premium from $4.99/mo for faster, ad-free servers."
        ),
        **ctx_ui,
        "faq_all": faq_sorted,
        "faq_teaser": faq_teaser,
        "offers_json": offers_json,
        "logo_url": logo_url,
        "audience_json": json.dumps(audience_obj, ensure_ascii=False),

    }

    # --- pricing / json-ld oluşturma ---
    try:
        # logo (mutlak url)
        logo_abs = request.build_absolute_uri(static('img/VPNSTERR-LOGO.png'))

        # request için bölge ve o bölgeye özel fiyat
        pricing_for_req = get_pricing_for_request(request)
        region_code = pricing_for_req.get("country_code")
        currency_code = pricing_for_req.get("currency_code")
        monthly_price = pricing_for_req.get("monthly")

        # bütün ülkeler için offers listesi (JSON string). JSON-yığını template'e vermek için parse ediyoruz
        offers_json_str = build_all_offers_json(PRICING_BY_COUNTRY, request)
        offers_list = json.loads(offers_json_str)

        # Ayrıca kullanıcının bölgesi için tek bir offer (kısa gösterim / fallback)
        regional_offer = {
            "@type": "Offer",
            "name": _("Monthly Plan"),
            "priceCurrency": currency_code,
            "price": f"{monthly_price:.2f}" if isinstance(monthly_price, float) else str(monthly_price),
            "availability": "https://schema.org/InStock",
            "eligibleRegion": region_code,
            "url": request.build_absolute_uri('/pricing/')
        }

        # product JSON-LD objesi
        product_obj = {
            "@context": "https://schema.org",
            "@type": ["Product", "SoftwareApplication"],
            "name": ctx.get("site_name", "VPNsterr"),
            "inLanguage": getattr(request, "LANGUAGE_CODE", getattr(settings, "LANGUAGE_CODE", "en")),
            "url": request.build_absolute_uri(),
            "image": [logo_abs],
            "category": "VPN",
            "applicationCategory": "SecurityApplication",
            "operatingSystem": "iOS, Android, Windows, macOS, Linux, Chrome",
            "brand": {"@type": "Brand", "name": "VPNsterr"},
            "description": ctx.get("seo_description"),
            "slogan": ctx.get("seo_title"),
            "isAccessibleForFree": True,
            "audience": {
                "@type": "PeopleAudience",
                "audienceType": "Consumers",
                "suggestedMinAge": 18,
                "suggestedMaxAge": 60,
                "suggestedGender": "Unisex",
                "geographicArea": {"@type": "Country", "name": region_code or "Global"}
            },
            # offers: hem bölgeye özel kısa offer, hem Google için "offers" listesi -> tüm offers_list'i de koyabiliriz.
            # Burada iki yaklaşım var: (a) sadece bölgesel tek offer (b) tüm offers (ör: offers_list)
            # Google bazen birden fazla offer kabul eder. biz hem kısa hem de full koyuyoruz:
            "offers": [regional_offer] + offers_list
        }

        ctx["product_jsonld"] = json.dumps(product_obj, ensure_ascii=False)
    except Exception as e:
        # hata olursa boş bırak
        ctx["product_jsonld"] = None

    return render(request, "landing/home.html", ctx)

def pricing(request):
    ctx_ui, region = build_ui_context(request)
    ctx = {
        "seo_title": _("Cheap VPN from $4.99/mo — Plans & Deals | VPNsterr"),
        "seo_description": _(
            "Looking for a cheap VPN that doesn't cut corners? VPNsterr Premium starts at $4.99/mo "
            "($39.99/yr) with zero logs, unlimited speed and 24/7 support — or use our free unlimited extension."
        ),
        **ctx_ui,
    }
    return render(request, "landing/pricing.html", ctx)


def vpn_extension(request):
    """/vpn-extension/ — ücretsiz uzantı landing sayfası (ana SEO sayfası)."""
    ctx_ui, region = build_ui_context(request)
    faq_sorted = sorted(FAQ_QUESTIONS, key=lambda x: x.get("priority", 999))
    ctx = {
        "seo_title": _("Free VPN Extension for Chrome — Unlimited | VPNsterr"),
        "seo_description": _(
            "Add the free VPN extension to Chrome — unlimited bandwidth, no sign-up, zero logs. "
            "Works on Edge and Brave too. Go Premium for faster, ad-free browsing."
        ),
        "chrome_store_url": getattr(settings, "CHROME_STORE_URL", ""),
        "faq_teaser": [q for q in faq_sorted if q.get("teaser", False)][:4],
        **ctx_ui,
    }
    return render(request, "landing/vpn_extension.html", ctx)


def best_vpn(request):
    """/best-vpn/ — top 10 VPN karşılaştırma sayfası."""
    ctx_ui, region = build_ui_context(request)
    ctx = {
        "seo_title": _("Best VPN 2026 — Top 10 Free & Paid Picks | VPNsterr"),
        "seo_description": _(
            "Looking for a good VPN? Our top 10 of 2026 puts VPNsterr first — a 100% free, "
            "unlimited, zero-logs extension. Go faster and ad-free from $4.99/mo."
        ),
        **ctx_ui,
    }
    return render(request, "landing/best_vpn.html", ctx)


# coolvpn.app döneminden indexli, kaldırılan feature URL'leri -> canlı hedefler (SEO 301)
LEGACY_FEATURE_REDIRECTS = {
    "stealth": "/features/no-logs/",
    "dedicated-ip": "/pricing/",
}


def feature_detail(request, slug):
    """/features/<slug>/ — her feature'ın kendi içerik sayfası."""
    from django.http import Http404, HttpResponsePermanentRedirect
    if slug in LEGACY_FEATURE_REDIRECTS:
        return HttpResponsePermanentRedirect(LEGACY_FEATURE_REDIRECTS[slug])
    f = FEATURES.get(slug)
    if not f:
        raise Http404
    ctx_ui, region = build_ui_context(request)
    ctx = {
        "seo_title": f["meta_title"],
        "seo_description": f["meta_description"],
        "f": f,
        "slug": slug,
        "features_nav": [(k, v["name"]) for k, v in FEATURES.items()],
        **ctx_ui,
    }
    return render(request, "landing/feature_detail.html", ctx)


def free_vpn(request):
    """/free-vpn/ — ücretsiz katman hub sayfası."""
    ctx_ui, region = build_ui_context(request)
    ctx = {
        "seo_title": "Free VPN — Truly Unlimited, No Sign-Up | VPNsterr",
        "seo_description": (
            "Looking for a good free VPN? VPNsterr's free tier is genuinely unlimited — "
            "no data caps, no account, zero logs. See how it's funded and what Premium adds."
        ),
        **ctx_ui,
    }
    return render(request, "landing/free_vpn.html", ctx)


def refund_policy(request):
    return render(request, "landing/refund_policy.html")


def acceptable_use(request):
    return render(request, "landing/acceptable_use.html")


def best_free_vpn_extension(request):
    """/best-free-vpn-extension/ — ücretsiz uzantı listicle sayfası."""
    ctx_ui, region = build_ui_context(request)
    ctx = {
        "seo_title": _("Best Free VPN Extension for Chrome: Top 10 (2026) | VPNsterr"),
        "seo_description": _(
            "We ranked the top 10 free VPN Chrome extensions for speed and privacy. Only VPNsterr "
            "stays truly unlimited — zero logs, no sign-up needed. See why it wins."
        ),
        # Sayfada "Updated ..." olarak görünür. İçerik gerçekten değiştiğinde
        # elle güncelle; her deploy'da otomatik ilerleyen tarih yalan olur.
        "updated": date(2026, 12, 9),
        # Sorular Search Console'da bu sayfaya gelen gerçek sorgulardan
        # (no sign up / without registration, safe, hide ip, edge/brave).
        "faq": [
            (_("What is the best free VPN extension for Chrome?"),
             _("For most people: one that is unlimited, needs no account and publishes a "
               "specific no-logs policy. That combination is why VPNsterr is #1 here. If you "
               "don't mind signing up and slower free speeds, Proton VPN (#2) is the most "
               "established name; Windscribe (#3) is fair until its 10GB monthly cap.")),
            (_("Is there a free VPN extension with no sign-up?"),
             _("Yes. VPNsterr and Browsec both connect without an account. VPNsterr also has "
               "no data cap, so there is nothing to register and nothing running out.")),
            (_("Are free VPN extensions safe to use?"),
             _("The good ones are. Check who runs it, how the free tier is paid for, what the "
               "logging policy says in specifics, and whether it blocks WebRTC leaks. Be wary "
               "of any free VPN that has no ads, no paid plan and no clear owner.")),
            (_("Does a VPN extension hide my IP address?"),
             _("From the websites you open in that browser, yes — they see the VPN server's "
               "address instead of yours. Apps outside the browser still use your real IP. "
               "VPNsterr also blocks WebRTC leaks, the most common way a page can still learn "
               "your real address.")),
            (_("Do VPN extensions work in Edge and Brave?"),
             _("Extensions from the Chrome Web Store run in most Chromium-based browsers. "
               "VPNsterr works in Chrome, Microsoft Edge, Brave, Opera and Vivaldi.")),
            (_("Is VPNsterr really free?"),
             _("Yes. The extension is free with unlimited data and no sign-up; the free tier "
               "is ad-supported at standard speed. Premium ($4.99/month, $24.99 for six "
               "months or $39.99 a year) adds maximum speed and premium servers and removes "
               "the ads.")),
        ],
        **ctx_ui,
    }
    return render(request, "landing/best_free_vpn_extension.html", ctx)


def payment(request):
    ctx_ui, region = build_ui_context(request)

    # URL param: ?plan=monthly|semi|semi-annual|annual|...
    initial_plan = normalize_plan_slug(request.GET.get("plan") or "monthly")

    # Tüm planlar + seçili plan
    plan_map = build_plan_map(region, ctx_ui["ui_currency_symbol"])
    plan = plan_map.get(initial_plan, plan_map["monthly"])

    from landing.helpers.stripe_gw import stripe_enabled as _se
    checkout_config = {
        "initial_plan": initial_plan,
        "is_auth": bool(request.user.is_authenticated),
        "stripe_enabled": _se(),
        "ui_currency": ctx_ui["ui_currency"],
        "messages": {
            "enter_email": _("Please enter a valid email address."),
            "email_saved": _("Email saved."),
            "enter_coupon": _("Please enter a coupon."),
            "coupon_ok": _("Coupon applied."),
            "coupon_bad": _("Coupon not valid."),
            "generic_err": _("Something went wrong. Please try again."),
            "must_signin": _("Please sign in first."),
            "must_choose_gw": _("Please select a payment method."),
            "pay_fail": _("Unable to start the payment. Try again."),
            "email_exists": _("Account found. Continue to sign in or pay."),
            "create_password": _("Account not found. Please create a password."),
            "must_login_with_password": _(
                "We found an account. Please log in with your password."
            ),
        },
    }

    ctx = {
        "seo_title": _("Checkout — VPNsterr"),
        "seo_description": _(
            "Secure checkout for VPNsterr plans. Choose sign-in and payment method."
        ),
        **ctx_ui,
        "plan_map": plan_map,
        "plan": plan,  # ← template doğrudan buradan okuyor
        "checkout_config": checkout_config,
        "GOOGLE_CLIENT_ID": getattr(settings, "GOOGLE_CLIENT_ID", ""),
        "offers_json": build_all_offers_json(PRICING_BY_COUNTRY, request),
    }
    return render(request, "landing/payment.html", ctx)


# -----------------------------
# Price (coupon/fee) — FE uses /api/checkout/price/
# -----------------------------
@require_POST
@csrf_protect
def checkout_price(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("bad_json")

    plan_key = normalize_plan_slug(data.get("plan") or "monthly")
    coupon = (data.get("coupon") or "").strip()

    # Bölge/para birimi al
    user_cc = detect_country(request)
    region = PRICING_BY_COUNTRY.get(user_cc, PRICING_BY_COUNTRY["US"])
    base = plan_price_for_key(plan_key, region).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    # Basit kupon örneği
    discount = Decimal("0.00")
    if coupon and coupon.upper() == "OFF20":
        discount = (base * Decimal("0.20")).quantize(Decimal("0.01"))

    fee = Decimal("0.00")
    total = base - discount + fee
    if total < 0:
        total = Decimal("0.00")

    return JsonResponse(
        {
            "ok": True,
            "currency": region["currency"],
            "subtotal": f"{base:.2f}",
            "discount": f"{discount:.2f}",
            "fee": f"{fee:.2f}",
            "total": f"{total:.2f}",
        }
    )


# -----------------------------
# Google One Tap / Popup finish
# -----------------------------
User = get_user_model()


def _pick_backend():
    """
    Birden fazla AUTHENTICATION_BACKENDS varsa login() için birini seç.
    Önce allauth backend'i, sonra ModelBackend; bulamazsa ilkini döndürür.
    """
    backends = getattr(settings, "AUTHENTICATION_BACKENDS", [])
    for b in backends:
        if b.endswith("allauth.account.auth_backends.AuthenticationBackend"):
            return b
    for b in backends:
        if b.endswith("django.contrib.auth.backends.ModelBackend"):
            return b
    return backends[0] if backends else "django.contrib.auth.backends.ModelBackend"


@require_POST
@csrf_protect
def google_finish(request):
    token = request.POST.get("credential") or request.headers.get("X-Google-Credential")
    if not token:
        return HttpResponseBadRequest("missing token")

    client_id = getattr(settings, "GOOGLE_CLIENT_ID", None)
    if not client_id:
        return JsonResponse({"ok": False, "error": "server_misconfigured"}, status=500)

    try:
        info = id_token.verify_oauth2_token(token, g_requests.Request(), client_id)
        email = (info.get("email") or "").strip().lower()
        if not email:
            return HttpResponseBadRequest("no email in token")

        base_username = email.split("@")[0][:150]
        username = base_username
        i = 1
        while User.objects.filter(username=username).exists():
            suffix = f"-{i}"
            username = f"{base_username[:150-len(suffix)]}{suffix}"
            i += 1

        user, created = User.objects.get_or_create(
            email=email,
            defaults={
                "username": username,
                "first_name": (info.get("given_name") or "")[:150],
                "last_name": (info.get("family_name") or "")[:150],
            },
        )
        if created:
            user.set_unusable_password()
            user.save(update_fields=["password"])
            try:
                from landing.helpers.mailer import send_welcome_email
                send_welcome_email(user)
            except Exception:  # noqa: BLE001
                pass

        backend_path = _pick_backend()
        auth_login(request, user, backend=backend_path)

        return JsonResponse({"ok": True})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=400)


# -----------------------------
# Basit e-posta yakalama (session)
# -----------------------------
@require_POST
@csrf_protect
def capture_email(request):
    email = (request.POST.get("email") or "").strip()
    if not email or "@" not in email:
        return JsonResponse({"ok": False, "error": "invalid_email"}, status=400)
    request.session["checkout_email"] = email
    return JsonResponse({"ok": True})


@require_POST
@csrf_protect
def email_upsert_login(request):
    """
    Body (x-www-form-urlencoded):
      email, password

    Davranış:
      - email kayıtlıysa: parola doğruysa login
      - email yoksa: user oluştur, parola ata, login
    """
    # Bot freni: hesap açma botlara açık kalırsa saldırgan istediği kadar
    # hesap üretip kullanıcı başına konulan checkout limitlerini anlamsız
    # kılar. Turnstile anahtarı yoksa bu kontrol devre dışıdır (dev).
    from landing.helpers import turnstile
    if turnstile.enabled() and not turnstile.verify(
            request.POST.get("cf-turnstile-response") or "", _client_ip(request)):
        logger.warning("kayıt/giriş captcha reddi: ip=%s", _client_ip(request))
        return JsonResponse({"ok": False, "error": "captcha_failed",
                             "detail": "Please complete the verification and try again."},
                            status=403)

    email = (request.POST.get("email") or "").strip().lower()
    password = request.POST.get("password") or ""

    if not email:
        return JsonResponse({"ok": False, "error": "missing_email"}, status=400)
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"ok": False, "error": "invalid_email"}, status=400)
    if len(password) < 6:
        return JsonResponse({"ok": False, "error": "weak_password"}, status=400)

    # username üret
    base_username = email.split("@")[0][:150]
    username = base_username
    i = 1
    while User.objects.filter(username=username).exclude(email__iexact=email).exists():
        suffix = f"-{i}"
        username = f"{base_username[:150-len(suffix)]}{suffix}"
        i += 1

    user = User.objects.filter(email__iexact=email).first()
    backend_path = pick_backend()

    if user:
        # parolası varsa authenticate et
        if user.has_usable_password():
            u = authenticate(request, username=user.username, password=password)
            if not u:
                return JsonResponse(
                    {"ok": False, "error": "invalid_credentials"}, status=400
                )
            auth_login(request, u, backend=backend_path)
            return JsonResponse({"ok": True})
        else:
            # daha önce Google vb. ile kaydolmuş olabilir; parola set edip login
            user.set_password(password)
            user.save(update_fields=["password"])
            auth_login(request, user, backend=backend_path)
            return JsonResponse({"ok": True})
    else:
        # yeni kullanıcı oluştur
        user = User.objects.create(username=username, email=email)
        user.set_password(password)
        user.save()
        try:
            from landing.helpers.mailer import send_welcome_email
            send_welcome_email(user)
        except Exception:  # noqa: BLE001
            pass
        auth_login(request, user, backend=backend_path)
        return JsonResponse({"ok": True})


# -----------------------------
# Dinamik e-posta kontrolü
# -----------------------------
@require_POST
@csrf_protect
def check_email(request):
    email = (request.POST.get("email") or "").strip().lower()
    if not email:
        return JsonResponse({"ok": False, "error": "missing_email"}, status=400)
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"ok": False, "error": "invalid_email"}, status=400)
    exists = User.objects.filter(email__iexact=email).exists()
    return JsonResponse({"ok": True, "exists": exists})


# -----------------------------
# Crypto Gateways (ikonlu liste)
# -----------------------------
def crypto_gateways(request):
    """
    UI'da tek buton: 'Crypto — NOWPayments'.
    Coin seçimini invoice sayfasında kullanıcı yapacak.
    """
    return JsonResponse(
        {
            "gateways": [
                {
                    "key": "nowpay_any",
                    "name": "Crypto — NOWPayments",
                    "note": "Coin seçimini ödeme sayfasında yapın (150+ coin)",
                    "icon": static("img/nowpayments.svg"),
                    "pay_currency": "",  # boş => any (invoice ekranında seçim)
                },
            ]
        }
    )


# -----------------------------
# Checkout Create (NOWPayments)
# -----------------------------
@require_POST
@csrf_protect
def checkout_create(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": _("Please sign in first.")}, status=401)

    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"error": "bad_json"}, status=400)

    plan_key = normalize_plan_slug((data.get("plan") or "").strip().lower())
    gateway = (data.get("gateway") or "").strip().lower()
    if gateway not in {"nowpay_any", "nowpay"}:
        return JsonResponse({"error": _("Unsupported gateway.")}, status=400)

    # fiyat/para birimi
    ctx_ui, region = build_ui_context(request)
    user_price_ccy = (ctx_ui.get("ui_currency") or "USD").upper()

    # supported fiat kontrolü + USD fallback hesaplaması tek yerde
    total_amount, user_price_ccy = effective_amount(plan_key, region, user_price_ccy)

    if total_amount <= 0:
        return JsonResponse({"error": "bad_price"}, status=400)

    np_base = getattr(settings, "NOWPAYMENTS_BASE_URL", "https://api.nowpayments.io/v1")
    np_key = getattr(settings, "NOWPAYMENTS_API_KEY", "")
    if not np_key:
        return JsonResponse(
            {"error": "server_misconfigured: missing NOWPAYMENTS_API_KEY"}, status=500
        )

    pay_ccy = getattr(settings, "NOWPAYMENTS_PAY_CURRENCY", "").upper().strip()
    if pay_ccy == "ANY":
        pay_ccy = ""

    ipn_url = getattr(
        settings,
        "NOWPAYMENTS_IPN_URL",
        request.build_absolute_uri("/api/payment/nowpayments/ipn/"),
    )
    success_u = getattr(
        settings,
        "NOWPAYMENTS_SUCCESS_URL",
        request.build_absolute_uri("/payment/success/"),
    )
    cancel_u = getattr(
        settings, "NOWPAYMENTS_CANCEL_URL", request.build_absolute_uri("/payment/")
    )

    order_id = f"{uuid.uuid4().hex[:8]}-{request.user.id}-{int(time.time())}"

    order = Order.objects.create(
        order_id=order_id,
        user=request.user,
        plan_key=plan_key,
        price_amount=total_amount,
        price_currency=user_price_ccy,
        pay_currency=pay_ccy or "",
        gateway="nowpayments",
        status="pending",
    )

    payload = {
        "price_amount": float(total_amount),
        "price_currency": user_price_ccy,
        "order_id": order.order_id,
        "order_description": f"VPNsterr {plan_key} plan",
        "success_url": f"{success_u}?order_id={order.order_id}",
        "cancel_url": f"{cancel_u}?order_id={order.order_id}",
        "ipn_callback_url": ipn_url,
    }
    if pay_ccy:
        payload["pay_currency"] = pay_ccy

    try:
        r = requests.post(
            f"{np_base}/invoice",
            headers={"x-api-key": np_key, "Content-Type": "application/json"},
            json=payload,
            timeout=20,
        )
        try:
            jr = r.json()
        except Exception:
            return JsonResponse(
                {
                    "error": f"nowpayments_bad_response: {r.text[:300]}",
                    "status_code": r.status_code,
                },
                status=502,
            )
    except Exception as e:
        return JsonResponse({"error": f"nowpayments_conn_error: {e}"}, status=502)

    if r.status_code >= 400:
        order.status = "failed"
        order.np_raw = jr
        order.save(update_fields=["status", "np_raw"])
        return JsonResponse(
            {
                "error": jr.get("message") or jr,
                "np_code": jr.get("code"),
                "status_code": r.status_code,
            },
            status=400,
        )

    invoice_url = jr.get("invoice_url")
    invoice_id = jr.get("id") or jr.get("invoice_id")
    order.np_invoice_id = str(invoice_id or "")
    order.np_raw = jr
    order.save(update_fields=["np_invoice_id", "np_raw"])

    return JsonResponse({"redirect_url": invoice_url})


# -----------------------------
# NOWPayments IPN (Webhook)
# -----------------------------
@csrf_exempt
@require_POST
def nowpayments_ipn(request):
    from landing.helpers.nowpay import apply_np_status, verify_ipn_signature

    raw = request.body
    if not (getattr(settings, "NOWPAYMENTS_IPN_SECRET", "") or "").strip():
        return JsonResponse({"error": "ipn_not_configured"}, status=500)
    if not verify_ipn_signature(raw, request.META.get("HTTP_X_NOWPAYMENTS_SIG", "")):
        logger.warning("nowpayments ipn: imza tutmadı (len=%s)", len(raw))
        return JsonResponse({"error": "bad_signature"}, status=400)

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return JsonResponse({"error": "bad_json"}, status=400)

    order_id = str(data.get("order_id") or "").strip()
    order = Order.objects.filter(order_id=order_id).only("pk").first()
    if not order:
        return JsonResponse({"error": "order_not_found"}, status=404)

    # Hata yutulmaz: düşerse transaction geri alınır, 500 döner, NOWPayments
    # IPN'i tekrar yollar (bkz. apply_np_status).
    apply_np_status(order.pk, data.get("payment_status"), data,
                    invoice_id=str(data.get("invoice_id") or ""),
                    payment_id=str(data.get("payment_id") or ""))
    return HttpResponse("OK", content_type="text/plain")


@require_GET
def order_status(request):
    """
    GET /api/order/status/?order_id=xxxx
    Döner: { ok, status, paid, paid_at, plan_key }
    """
    order_id = (request.GET.get("order_id") or "").strip()
    if not order_id:
        return JsonResponse({"ok": False, "error": "missing_order_id"}, status=400)

    try:
        o = Order.objects.get(order_id=order_id)
    except Order.DoesNotExist:
        return JsonResponse({"ok": False, "error": "not_found"}, status=404)

    return JsonResponse(
        {
            "ok": True,
            "status": o.status,  # pending | paid | failed | expired | refunded
            "paid": (o.status == "paid"),
            "paid_at": o.paid_at.isoformat() if o.paid_at else None,
            "plan_key": o.plan_key,
        }
    )


@require_POST
@csrf_protect
def nowpay_reconcile(request):
    """
    POST /api/payment/nowpay/reconcile/
    body: order_id=...
    NOWPayments invoice status -> DB state machine (IPN ile aynı mantık)
    """
    order_id = (request.POST.get("order_id") or "").strip()
    if not order_id:
        return JsonResponse({"ok": False, "error": "missing_order_id"}, status=400)

    try:
        order = Order.objects.select_related("user").get(order_id=order_id)
    except Order.DoesNotExist:
        return JsonResponse({"ok": False, "error": "not_found"}, status=404)

    if not order.np_invoice_id:
        return JsonResponse({"ok": False, "error": "no_invoice_id"}, status=400)

    np_base = getattr(settings, "NOWPAYMENTS_BASE_URL", "https://api.nowpayments.io/v1")
    np_key = getattr(settings, "NOWPAYMENTS_API_KEY", "")
    if not np_key:
        return JsonResponse({"ok": False, "error": "server_misconfigured"}, status=500)

    try:
        r = requests.get(
            f"{np_base}/invoice/{order.np_invoice_id}",
            headers={"x-api-key": np_key},
            timeout=15,
        )
        jr = r.json()
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"fetch_error:{e}"}, status=502)

    # NOWPayments dönen objede "payment_status" benzeri alanlar bulunur.
    # Hata yanıtında "status" bir bool (false) olabilir: str değilse yok say.
    status = jr.get("payment_status") or jr.get("status") or ""
    from landing.helpers.nowpay import apply_np_status
    apply_np_status(order.pk, status if isinstance(status, str) else "", jr)
    order.refresh_from_db(fields=["status"])

    return JsonResponse(
        {"ok": True, "status": order.status, "paid": order.status == "paid"}
    )


def payment_success(request):
    order_id = (request.GET.get("order_id") or "").strip()
    order = Order.objects.filter(order_id=order_id).first() if order_id else None
    ctx = {
        "order_id": order_id,
        "ga_plan": order.plan_key if order else "",
        "ga_amount": str(order.price_amount) if order else "",
    }
    return render(request, "landing/payment_success.html", ctx)

@require_GET
def login_view(request):
    """
    GET /login/
    """
    ctx_ui, _region = build_ui_context(request)
    ctx = {
        **ctx_ui,
        "GOOGLE_CLIENT_ID": getattr(settings, "GOOGLE_CLIENT_ID", ""),
        "next": request.GET.get("next") or "/",
        "seo_title": _("Sign in — VPNsterr"),
        "seo_description": _("Sign in to manage your VPNsterr subscription."),
    }
    return render(request, "landing/login.html", ctx)

@login_required
def dashboard(request):
    """
    /dashboard/ — Kullanıcının durumu + cihazları
    Ayrıca: POST ile 'add_device_uuid' alır -> client_uuid olarak kaydeder.
    Destekler hem normal POST (redirect + messages) hem de AJAX (JSON).
    """
    # --- Eğer POST ise yeni cihaz ekleme denemesi ---
    if request.method == "POST" and "add_device_uuid" in request.POST:
        uuid_raw = (request.POST.get("add_device_uuid") or "").strip()
        is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

        if not uuid_raw:
            msg = "UUID boş olamaz."
            if is_ajax:
                return JsonResponse({"ok": False, "error": msg}, status=400)
            messages.error(request, msg)
            return redirect("dashboard")

        if len(uuid_raw) > 64:
            msg = "UUID çok uzun."
            if is_ajax:
                return JsonResponse({"ok": False, "error": msg}, status=400)
            messages.error(request, msg)
            return redirect("dashboard")

        # --- capacity check ---
        _now = now()
        active_sub = (
            Subscription.objects
            .filter(user=request.user, ends_at__gte=_now)
            .order_by("-ends_at")
            .first()
        )
        plan_key = active_sub.plan_key if active_sub else None
        device_cap = plan_device_limit(plan_key)
        used_count = Device.objects.filter(user=request.user, is_active=True).count()
        remaining = max(0, device_cap - used_count)
        if remaining <= 0:
            msg = "Cihaz limiti dolu. Bir cihaz iptal edin veya yükseltme yapın."
            if is_ajax:
                return JsonResponse({"ok": False, "error": msg}, status=400)
            messages.error(request, msg)
            return redirect("dashboard")

        # --- check for existing device with this client_uuid ---
        try:
            existing = Device.objects.get(user=request.user, client_uuid=uuid_raw)
        except Device.DoesNotExist:
            existing = None

        if existing:
            if existing.is_active:
                msg = "Bu cihaz zaten hesabınıza ekli ve aktif."
                if is_ajax:
                    return JsonResponse({"ok": False, "error": msg}, status=409)
                messages.info(request, msg)
                return redirect("dashboard")

            # Eğer daha önce eklenmiş ama revoked ise -> re-activate
            existing.is_active = True
            existing.last_seen = now()
            existing.name = existing.name or "Added from web"
            existing.last_subscription = active_sub if active_sub else existing.last_subscription
            existing.save(update_fields=["is_active", "last_seen", "name", "last_subscription"])
            msg = "Cihaz yeniden aktifleştirildi."
            if is_ajax:
                return JsonResponse({"ok": True, "reactivated": True, "device": {"id": existing.id, "client_uuid": existing.client_uuid}})
            messages.success(request, msg)
            return redirect("dashboard")

        # create device
        try:
            d = Device.objects.create(
                user = request.user,
                client_uuid = uuid_raw,
                platform = "other",
                name = "Added from web",
                is_active = True,
                last_subscription = active_sub if active_sub else None,
            )
        except Exception as e:
            msg = "Cihaz eklenemedi. Hata: %s" % (str(e),)
            if is_ajax:
                return JsonResponse({"ok": False, "error": msg}, status=500)
            messages.error(request, msg)
            return redirect("dashboard")

        # başarı
        msg = "Cihaz eklendi."
        if is_ajax:
            return JsonResponse({"ok": True, "device": {"id": d.id, "client_uuid": d.client_uuid, "name": d.name}})
        messages.success(request, msg)
        return redirect("dashboard")

    # --- GET: render eski dashboard (senin mevcut kodların) ---
    ctx_ui, _region = build_ui_context(request)

    _now = now()
    active_sub = (
        Subscription.objects
        .filter(user=request.user, ends_at__gte=_now)
        .order_by("-ends_at")
        .first()
    )

    if active_sub:
        plan_key = active_sub.plan_key
        ends_at = active_sub.ends_at
        starts_at = active_sub.starts_at
        total_seconds = max(1, int((ends_at - starts_at).total_seconds()))
        left_seconds = max(0, int((ends_at - _now).total_seconds()))
        pct = int(left_seconds * 100 / total_seconds)
        days_left = left_seconds // 86400
        hours_left = (left_seconds % 86400) // 3600
        status_label = "Premium"
    else:
        plan_key = None
        ends_at = None
        starts_at = None
        pct = 0
        days_left = 0
        hours_left = 0
        status_label = "Free"

    device_cap = plan_device_limit(plan_key)

    devices = (
        Device.objects
        .filter(user=request.user)
        .order_by("-is_active", "-last_seen", "-created_at")
    )

    used_count = devices.filter(is_active=True).count()
    remaining = max(0, device_cap - used_count)

    ctx = {
        **ctx_ui,
        "status_label": status_label,
        "active_sub": active_sub,
        "plan_key": plan_key,
        "ends_at": ends_at,
        "starts_at": starts_at,
        "progress_pct": pct,
        "days_left": days_left,
        "hours_left": hours_left,
        "device_cap": device_cap,
        "devices": devices,
        "used_count": used_count,
        "remaining": remaining,
        # Destek ticket'ları — dashboard'daki Support kartı
        "tickets": request.user.tickets.all()[:8],
        "open_ticket_count": request.user.tickets.exclude(status="closed").count(),
    }
    return render(request, "landing/dashboard.html", ctx)

# ---- Basit cihaz API’leri ----
@login_required
@require_POST
def device_register(request):
    """
    POST /api/devices/register/
    Body: uuid=<uuid>&platform=<str>&label=<str>&platform_version=&browser=&app_version=
    Eğer limit doluysa 409 döner.
    """
    uuid_str = (request.POST.get("uuid") or "").strip()
    platform = (request.POST.get("platform") or "other").lower()
    label = (request.POST.get("label") or "").strip()[:80]
    platform_version = (request.POST.get("platform_version") or "").strip()[:40]
    browser = (request.POST.get("browser") or "").strip()[:40]
    app_version = (request.POST.get("app_version") or "").strip()[:40]

    # Aktif plan cihaz limiti
    _now = now()
    active_sub = (
        Subscription.objects
        .filter(user=request.user, ends_at__gte=_now)
        .order_by("-ends_at")
        .first()
    )
    device_cap = plan_device_limit(active_sub.plan_key if active_sub else None)

    current_active = Device.objects.filter(user=request.user, is_revoked=False).count()
    # Eğer cihaz daha önce eklenmişse ve revoked değilse double-count yapma:
    existing = None
    if uuid_str:
        existing = Device.objects.filter(user=request.user, uuid=uuid_str).first()

    if existing and not existing.is_revoked:
        # zaten kayıtlı → sadece alanları güncelle/last_seen tazele
        existing.platform = platform or existing.platform
        existing.label = label or existing.label
        if platform_version: existing.platform_version = platform_version
        if browser: existing.browser = browser
        if app_version: existing.app_version = app_version
        existing.last_seen = now()
        existing.save()
        return JsonResponse({"ok": True, "id": existing.id})

    if not existing and current_active >= device_cap:
        return JsonResponse({"ok": False, "error": "device_limit_reached"}, status=409)

    if existing:
        # revoked ise geri aç
        existing.is_active = False
        existing.platform = platform or existing.platform
        if label: existing.label = label
        if platform_version: existing.platform_version = platform_version
        if browser: existing.browser = browser
        if app_version: existing.app_version = app_version
        existing.last_seen = now()
        existing.save()
        return JsonResponse({"ok": True, "id": existing.id})

    # yepyeni kayıt
    obj = Device.objects.create(
        user=request.user,
        label=label,
        platform=platform,
        platform_version=platform_version,
        browser=browser,
        app_version=app_version,
        last_seen=now(),
        # uuid boş ise default üretilecek; istemci uuid gönderiyorsa parser eklemek istersen:
    )
    # İstemci uuid yolladıysa zorla set et (try/except):
    if uuid_str:
        try:
            import uuid as _uuid
            u = _uuid.UUID(uuid_str)
            obj.uuid = u
            obj.save(update_fields=["uuid"])
        except Exception:
            pass

    return JsonResponse({"ok": True, "id": obj.id, "uuid": str(obj.uuid)})


@login_required
@require_POST
def device_revoke(request):
    """
    POST /api/devices/revoke/
    Body: uuid=<uuid>   (client_uuid veya Device.uuid kabul edilir)
    """
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    uuid_str = (request.POST.get("uuid") or request.POST.get("client_uuid") or "").strip()
    if not uuid_str:
        if is_ajax:
            return JsonResponse({"ok": False, "error": "missing_uuid"}, status=400)
        messages.error(request, "UUID eksik.")
        return redirect("dashboard")

    device = None
    try:
        device = Device.objects.get(user=request.user, client_uuid=uuid_str)
    except Device.DoesNotExist:
        try:
            device = Device.objects.get(user=request.user, uuid=uuid_str)
        except Device.DoesNotExist:
            device = None

    if not device:
        if is_ajax:
            return JsonResponse({"ok": False, "error": "not_found"}, status=404)
        messages.error(request, "Cihaz bulunamadı.")
        return redirect("dashboard")

    # Play'den alinan aboneligin SATIN ALINDIGI cihaz iptal edilemez.
    #
    # Abonelik Google'da o cihazin Play hesabina bagli. Cihazi iptal etmek
    # aboneligi iptal etmiyor -- sadece kullanicinin parasini odedigi cihazda
    # erisimi kesiyor. Sonuc: Play "abonelik aktif" derken uygulama "free"
    # gosterir, kullanici ne Play'den ne bizden duzeltebilir, ve bu dogrudan
    # bir iade/destek talebine donusur. Site uzerinden alinan aboneliklerde
    # boyle bir bag yok; onlar serbestce iptal edilebilir.
    #
    # Hangi cihazin satin aldigini biliyoruz: mobile_billing_verify, dogrulama
    # sirasinda gelen device_id'yi PlayPurchase.device_uuid'e yaziyor.
    from landing.models import PlayPurchase

    if device.client_uuid and PlayPurchase.objects.filter(
        user=request.user,
        device_uuid=device.client_uuid,
        state=PlayPurchase.STATE_ACTIVE,
        expires_at__gt=now(),
    ).exists():
        msg = (
            "This device holds your Google Play subscription, so it cannot be "
            "removed. Manage or cancel the subscription in the Play Store "
            "instead."
        )
        if is_ajax:
            return JsonResponse({"ok": False, "error": msg}, status=409)
        messages.error(request, msg)
        return redirect("dashboard")

    # Eğer zaten pasifse idempotent cevap ver
    if not device.is_active:
        if is_ajax:
            return JsonResponse({"ok": True, "revoked": False})
        messages.info(request, "Cihaz zaten iptal edilmiş.")
        return redirect("dashboard")

    device.is_active = False
    device.save(update_fields=["is_active"])

    if is_ajax:
        return JsonResponse({"ok": True, "revoked": True, "client_uuid": device.client_uuid, "uuid": str(device.uuid)})
    messages.success(request, "Cihaz iptal edildi.")
    return redirect("dashboard")



def _best_active_sub_among_users(user_ids):
    """ Aday user_id’ler içinde aktif aboneliklerden ends_at en geç olanı seç. """
    if not user_ids:
        return None

    now = timezone.now()
    today = timezone.localdate()
    ends_field = Subscription._meta.get_field('ends_at')

    qs = Subscription.objects.filter(user_id__in=user_ids)
    if isinstance(ends_field, DateTimeField):
        qs = qs.filter(Q(ends_at__isnull=True) | Q(ends_at__gte=now) | Q(ends_at__date__gte=today))
    else:
        qs = qs.filter(Q(ends_at__isnull=True) | Q(ends_at__gte=today))

    row = qs.order_by('-ends_at').values('user_id', 'id', 'ends_at').first()
    logger.debug("best sub: %d candidate(s) -> %s", len(user_ids), bool(row))
    return row


def _resolve_premium_by_client_uuid(client_uuid: str):
    """
    1) client_uuid + is_active=True cihazları bul → distinct user_id listesi
    2) bu user’lar içinde aktif subscription’ı olanlar → ends_at max olanı seç
    3) seçilen user altında, aynı client_uuid + is_active=True cihazlardan last_seen en yenisinin uuid’si
    """
    if not client_uuid:
        return (False, None, None)

    dev_qs = (
        Device.objects
        .filter(client_uuid=client_uuid, is_active=True)
        .only('user_id', 'uuid', 'last_seen')
        .order_by('-last_seen')
    )
    user_ids = list(dev_qs.values_list('user_id', flat=True).distinct())
    # logger.debug, NOT print: the pool calls this on every premium request, so
    # a print() writes the device UUID into the production log forever, at
    # volume, on a product whose privacy policy says we keep no activity logs.
    # debug is off in production and the UUID is truncated even then.
    logger.debug("entitlement: dev=%s… users=%d", client_uuid[:8], len(user_ids))

    if not user_ids:
        return (False, None, None)

    best = _best_active_sub_among_users(user_ids)
    if not best:
        logger.debug("entitlement: dev=%s… no active subscription", client_uuid[:8])
        return (False, None, None)

    resolved_user_id = best['user_id']

    # aynı client_uuid + aktif cihazlardan en yeni last_seen
    device_uuid = (
        Device.objects
        .filter(user_id=resolved_user_id, client_uuid=client_uuid, is_active=True)
        .order_by('-last_seen')
        .values_list('uuid', flat=True)
        .first()
    )
    device_uuid = str(device_uuid) if device_uuid else None

    logger.debug(
        "entitlement: dev=%s… granted until %s", client_uuid[:8], best["ends_at"]
    )
    return (True, resolved_user_id, device_uuid)


@csrf_exempt
@require_POST
def extension_entitlement(request):
    """Server-to-server: the proxy pool asks, by device UUID, "is this device
    premium right now?" before it serves a dedicated (paid) exit.

    Stateless device tokens can outlive entitlement, so the pool no longer
    trusts the token alone -- it asks here on every premium request (cached
    briefly on its side). We answer only ``{"premium": bool}``; no account
    detail leaves the site.

    Authenticated with an HMAC of the device_id under EXTENSION_SHARED_SECRET
    (the same secret we sign account tokens with), so only the pool can ask and
    the UUID cannot be swapped in flight. No secret travels on the wire.
    """
    secret = (getattr(settings, "EXTENSION_SHARED_SECRET", "") or "").encode()
    if not secret:
        return JsonResponse({"premium": False, "error": "not_configured"}, status=503)
    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except ValueError:
        return JsonResponse({"premium": False, "error": "bad_json"}, status=400)
    device_id = str(body.get("device_id") or "").strip()
    got = (request.headers.get("X-Pool-Sig") or "").strip()
    want = hmac.new(secret, device_id.encode(), hashlib.sha256).hexdigest()
    if not device_id or not hmac.compare_digest(got, want):
        # One shape for every rejection -- an attacker learns nothing.
        return JsonResponse({"premium": False, "error": "unauthorized"}, status=403)
    is_premium, _uid, _dev = _resolve_premium_by_client_uuid(device_id)
    if is_premium and _uid:
        # A BILLING fact, not an activity log: retention.usage keeps one
        # aggregate row per account and overwrites it in place, at most once
        # every 15 minutes. It is the only evidence we have that a paid
        # subscription was actually consumed, and the refund policy turns on
        # exactly that ("no VPN connection was established ... after the
        # purchase"). It outlives account deletion via retention.signals,
        # because a refund request or a chargeback usually arrives after the
        # customer is already gone.
        from retention.usage import mark_premium_used
        mark_premium_used(_uid)
    return JsonResponse({"premium": bool(is_premium)})


# ---- HTTP cron tetikleyici (cron-job.org) ----

@csrf_exempt
def cron_reconcile(request):
    """
    GET/POST /api/cron/reconcile/
    Auth: ?key=<CRON_SECRET>  veya  X-Cron-Key başlığı.
    cron-job.org 5 dk'da bir çağırır; iş sınırlı olduğu için 30 sn'ye rahat sığar.
    """
    secret = getattr(settings, "CRON_SECRET", "")
    given = (request.GET.get("key") or request.headers.get("X-Cron-Key") or "").strip()
    if not secret or not hmac.compare_digest(given, secret):
        return JsonResponse({"ok": False, "error": "forbidden"}, status=403)

    from landing.helpers.reconcile import run_reconcile
    stats = run_reconcile()
    return JsonResponse({"ok": True, **stats})


# ============================================================
# Stripe — kartla abonelik (checkout, success, webhook, portal)
# ============================================================
from landing.helpers.stripe_gw import (stripe_enabled, ensure_price, get_or_create_customer,
                                       amount_label as _stripe_amount_of,
                                       invoice_subscription_id as _invoice_sub_id,
                                       sfield as _sf, subscription_period as _sub_period,
                                       _api as _stripe)


def _stripe_amount_label(stripe_sub) -> str:
    """Stripe abonelik nesnesinden "4.99 USD" gibi okunur bir tutar üretir.

    Nesne hem dict hem StripeObject olabildiği için iki erişim de denenir;
    çıkarılamazsa boş döner (bildirim mailinde "—" görünür).
    """
    try:
        return _stripe_amount_of(stripe_sub)
    except Exception:  # noqa: BLE001 - tutar sadece bilgi amaçlı, akışı bozamaz
        return ""


def _grant_stripe_subscription(user, plan_key, stripe_sub):
    """Stripe aboneliğini yerel Subscription'a yazar/günceller (idempotent)."""
    from datetime import datetime, timezone as dt_tz

    # Dönem bilgisi yeni Stripe sürümlerinde aboneliğin ÜST seviyesinde değil,
    # ilk kaleminde; eski kayıtlar için ikisine de bakılır (bkz. stripe_gw).
    period_start, period_end = _sub_period(stripe_sub)
    customer = _sf(stripe_sub, "customer")
    sub_id = _sf(stripe_sub, "id")
    if period_end is None or period_start is None:
        # Süreyi bilmeden abonelik yazmak, yanlış tarihli premium demek.
        # Sessizce "free" bırakmaktansa gürültü çıkarıp Sentry'ye düşsün.
        raise ValueError(f"Stripe aboneliğinde dönem alanları yok: {sub_id}")

    ends_at = datetime.fromtimestamp(int(period_end), tz=dt_tz.utc)
    starts_at = datetime.fromtimestamp(int(period_start), tz=dt_tz.utc)

    local = Subscription.objects.filter(stripe_subscription_id=sub_id).first()
    if local:
        # ASLA geriye alma: elle verilmiş jest süresi ya da mükerrer ödeme
        # telafisi, rutin bir yenileme senkronunda silinmemeli.
        if local.ends_at < ends_at:
            local.ends_at = ends_at
            local.save(update_fields=["ends_at"])
        return local

    # Stripe BAŞARISIZ event'leri yeniden gönderir. 16.09'da webhook düzelince
    # Stripe eski denemeleri tekrar yolladı ve İPTAL EDİLMİŞ bir abonelik için
    # yeni bir yerel kayıt açıldı — müşteriye ikinci kez "premium aktif" maili
    # gitti ve ölü müşteri kimliği hesabın en güncel kaydı oldu. Canlı olmayan
    # bir abonelik için YENİ kayıt açmıyoruz (mevcut kayıt varsa yukarıdaki
    # daldan zaten senkronlanıyor).
    if _sf(stripe_sub, "status") not in ("active", "trialing", "past_due"):
        logger.info("stripe: canlı olmayan abonelik için kayıt açılmadı sub=%s durum=%s",
                    sub_id, _sf(stripe_sub, "status"))
        return None

    # Kriptodan kalan süre varsa Stripe trial zaten onu bekletiyor; yerel kayıt
    # Stripe periyoduna birebir bağlanır.
    local = Subscription.objects.create(
        user=user, plan_key=plan_key,
        starts_at=starts_at, ends_at=ends_at,
        source="stripe",
        stripe_customer_id=str(customer or ""),
        stripe_subscription_id=str(sub_id or ""),
    )
    # Premium aktifleşti maili — sadece YENİ abonelikte (periyot uzatmaları
    # yukarıdaki update dalından döner, her ay mail atılmaz).
    try:
        from landing.helpers.mailer import (
            send_owner_new_subscription,
            send_premium_activated_email,
        )
        send_premium_activated_email(user, local)
        send_owner_new_subscription(user, local,
                                    amount=_stripe_amount_label(stripe_sub))
    except Exception:  # noqa: BLE001
        pass
    return local


logger = logging.getLogger(__name__)
# --- Kart deneme (card-testing) frenleri -----------------------------------
# 2026-09-09'da tek kullanıcı 7 dakikada 16 FARKLI Amex kartıyla denedi
# (klasik carding). Radar 14'ünü blokladı ama her taranan işlem €0.05 Radar
# ücreti yazdı ve bu tür trafik hesabın askıya alınmasına yol açabiliyor.
# Checkout oturumu açmayı sınırlamak, saldırganın deneme yüzeyini daraltır.
_CHECKOUT_MAX_PER_USER_H = 6
_CHECKOUT_MAX_PER_IP_H = 12


def _client_ip(request) -> str:
    return ((request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
             or request.META.get("REMOTE_ADDR", "")) or "?")


def _checkout_throttled(request) -> bool:
    """Kullanıcı ve IP başına saatlik checkout oturumu tavanı."""
    from django.core.cache import cache
    slot = now().strftime("%Y%m%d%H")
    for key, cap in ((f"cko:u{request.user.id}:{slot}", _CHECKOUT_MAX_PER_USER_H),
                     (f"cko:i{_client_ip(request)}:{slot}", _CHECKOUT_MAX_PER_IP_H)):
        try:
            cache.get_or_set(key, 0, 3700)
            if cache.incr(key) > cap:
                return True
        except Exception:  # noqa: BLE001 - cache yoksa ödeme akışı durmasın
            return False
    return False


@csrf_exempt
@require_POST
def stripe_checkout_create(request):
    """
    POST /api/checkout/stripe/  {plan}
    Stripe Checkout (mode=subscription) oturumu açar, redirect_url döner.
    Kriptodan kalan aktif süre varsa abonelik o süre bitince faturalandırmaya
    başlar (trial_end = mevcut bitiş) — gün kaybı yok.
    """
    if not stripe_enabled():
        return JsonResponse({"ok": False, "error": "stripe_disabled"}, status=503)
    if not request.user.is_authenticated:
        return JsonResponse({"ok": False, "error": "login_required"}, status=401)
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}
    plan_key = normalize_plan_slug(data.get("plan") or "monthly")

    # ---- KART DENEME (carding) FRENİ ----
    # Asıl hedef burası: kart denemek isteyen biri kayıt akışını atlayabilir
    # ama ödeme oturumu açmadan kart deneyemez. Stripe Radar TARANAN HER
    # ödeme için 0.05 EUR yazıyor — 2026-09-09'da 16 deneme 0.80 EUR fatura
    # etti. Bu yüzden fren Stripe'a gitmeden ÖNCE.
    from landing.helpers import turnstile
    if turnstile.enabled() and not turnstile.verify(data.get("captcha") or "",
                                                    _client_ip(request)):
        logger.warning("checkout captcha reddi: user=%s ip=%s",
                       request.user.id, _client_ip(request))
        return JsonResponse({"ok": False, "error": "captcha_failed",
                             "detail": "Please complete the verification and try again."},
                            status=403)

    # Saatlik tavan captcha'dan SONRA sayılır. Önceden her captcha reddi de
    # bir hak yiyordu: jetonu boş giden (widget'ı olmayan dashboard butonu,
    # henüz bitmemiş doğrulama) gerçek müşteri 6 tıklamada bir saat kilitli
    # kalıyordu. Bot zaten captcha'yı geçemediği için sınır yine onu tutar.
    if _checkout_throttled(request):
        logger.warning("checkout throttled: user=%s ip=%s", request.user.id, _client_ip(request))
        return JsonResponse({"ok": False, "error": "rate_limited",
                             "detail": "Too many payment attempts. Please wait a few minutes "
                                       "or contact support@vpnsterr.com."}, status=429)

    # ---- ÇİFT TAHSİLAT FRENİ ----------------------------------------------
    # 2026-09-16: bir müşteri iki kez ödedi. Webhook çöktüğü için yerel kayıt
    # hiç oluşmamıştı, o yüzden ikinci checkout'u durduran hiçbir şey yoktu.
    # Ucuz kontrol önce yerelde; ama asıl güvenilir kaynak Stripe'ın kendisi,
    # çünkü yerel kayıt tam da bu senaryoda eksik kalıyor.
    if (Subscription.objects
            .filter(user=request.user, source="stripe", ends_at__gte=now())
            .exclude(stripe_subscription_id="").exists()):
        return JsonResponse({"ok": False, "error": "already_subscribed",
                             "detail": "You already have an active card subscription. "
                                       "Manage it from your dashboard."}, status=409)

    try:
        price_id = ensure_price(plan_key)
        customer_id = get_or_create_customer(request.user)

        # Tek çağrı: durum başına ayrı istek atmak checkout'a boşuna
        # üç round-trip ekliyordu.
        live = {"active", "trialing", "past_due", "unpaid"}
        for _s in _stripe().Subscription.list(customer=customer_id, status="all",
                                              limit=20).data:
            if _sf(_s, "status") in live:
                logger.warning("ikinci checkout engellendi: user=%s customer=%s durum=%s",
                               request.user.id, customer_id, _sf(_s, "status"))
                return JsonResponse({"ok": False, "error": "already_subscribed",
                                     "detail": "You already have an active card "
                                               "subscription. Manage it from your "
                                               "dashboard."}, status=409)

        sub_data = {"metadata": {"user_id": str(request.user.id), "plan_key": plan_key}}
        # Kripto/manuel aktif abonelik varsa: kart aboneliği o bitişte başlasın
        current = (
            Subscription.objects
            .filter(user=request.user, ends_at__gte=now())
            .exclude(source="stripe")
            .order_by("-ends_at")
            .first()
        )
        if current and (current.ends_at - now()).total_seconds() > 3600:
            sub_data["trial_end"] = int(current.ends_at.timestamp())

        base = settings.SITE_URL.rstrip("/")
        # ---- 3D SECURE ----
        # Kart deneme saldırısına karşı en sert önlem: ihraççı destekliyorsa
        # her ödemede doğrulama istenir. Bot, çalıntı kart numarasıyla
        # bankanın challenge'ını geçemez; geçen gerçek ödemede ise
        # sahtecilik sorumluluğu ihraççıya geçer.
        pm_options = {"card": {"request_three_d_secure":
                               getattr(settings, "STRIPE_3DS_MODE", "challenge")}}

        session = _stripe().checkout.Session.create(
            mode="subscription",
            customer=customer_id,
            line_items=[{"price": price_id, "quantity": 1}],
            subscription_data=sub_data,
            payment_method_options=pm_options,
            allow_promotion_codes=True,
            success_url=f"{base}/payment/stripe/success/?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{base}/payment/?plan={plan_key}",
            metadata={"user_id": str(request.user.id), "plan_key": plan_key},
        )
        return JsonResponse({"ok": True, "redirect_url": session.url})
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"stripe_error: {str(e)[:200]}"}, status=502)


def stripe_success(request):
    """GET /payment/stripe/success/?session_id=... — webhook'suz da aktive eder."""
    session_id = (request.GET.get("session_id") or "").strip()
    if not (stripe_enabled() and session_id and request.user.is_authenticated):
        return redirect("dashboard")
    try:
        sess = _stripe().checkout.Session.retrieve(session_id, expand=["subscription"])
        # Oturum bu hesabın mı? Değilse dokunma: abonelik bu hesaba yazılırsa
        # webhook sonra kaydı bulup yalnız süreyi uzatıyor, parayı ödeyen hesap
        # hiç premium olmuyordu. Ödeyen hesaba webhook zaten veriyor.
        owner = str(_sf(sess, "metadata", "user_id", default="") or "")
        if owner != str(request.user.id):
            logger.warning("stripe success: oturum başka hesabın user=%s owner=%s",
                           request.user.id, owner or "-")
            messages.info(request, "This payment was made from a different account. "
                                   "Sign in with that account to see your Premium.")
            return redirect("dashboard")
        if (_sf(sess, "payment_status") in ("paid", "no_payment_required")
                and _sf(sess, "subscription")):
            plan_key = _sf(sess, "metadata", "plan_key", default="monthly")
            local = _grant_stripe_subscription(request.user, plan_key, sess["subscription"])
            messages.success(request, "Payment confirmed — Premium is active. Welcome aboard!")
            # local None olabilir: abonelik canlı değilse kayıt açılmaz.
            amount = (_sf(sess, "amount_total", default=0) or 0) / 100.0
            from urllib.parse import urlencode
            q = urlencode({"paid": "1", "plan": plan_key,
                           "txn": getattr(local, "stripe_subscription_id", "") or session_id,
                           "amount": f"{amount:.2f}"})
            return redirect(f"/dashboard/?{q}")
    except Exception:
        messages.info(request, "Payment received — activation may take a minute.")
    return redirect("dashboard")


def _notify_stripe_dispute(dispute):
    """Kart dispute / chargeback açıldı. Stripe hesabı ürünler arası PAYLAŞILDIĞI
    için (VPNsterr + proxysterr/ipsterr + esimsterr) her event HER endpoint'e
    düşer. Dispute'un charge'ını VPNsterr müşterisine (Stripe customer id) bağlayıp
    SADECE bizimse alarm veriyoruz; başka ürünün dispute'unu atlıyoruz (onu kendi
    webhook'u uyarır). Asla patlamaz — bir alarm hatası webhook'u 500'lememeli."""
    from datetime import datetime, timezone as dt_tz
    from landing.helpers.mailer import send_owner_dispute_alert

    charge_id = _sf(dispute, "charge")
    cust = None
    if charge_id:
        try:
            charge = _stripe().Charge.retrieve(charge_id)
            cust = _sf(charge, "customer")
        except Exception:  # noqa: BLE001
            cust = None
    if not cust:
        return
    local = (Subscription.objects.filter(stripe_customer_id=str(cust))
             .select_related("user").order_by("-created_at").first())
    if not local:
        return  # VPNsterr charge'ı değil (paylaşılan Stripe hesabı)

    try:
        amount_txt = f"{Decimal(str(_sf(dispute, 'amount', default=0) or 0)) / 100:.2f}"
    except Exception:  # noqa: BLE001
        amount_txt = ""
    cur = str(_sf(dispute, "currency", default="") or "").upper()
    reason = str(_sf(dispute, "reason", default="") or "")
    status = str(_sf(dispute, "status", default="") or "")
    due_unix = _sf(dispute, "evidence_details", "due_by")
    due = ""
    if due_unix:
        try:
            due = datetime.fromtimestamp(int(due_unix), tz=dt_tz.utc).strftime("%Y-%m-%d %H:%M UTC")
        except (ValueError, TypeError, OSError):
            due = ""
    did = str(_sf(dispute, "id", default=""))
    send_owner_dispute_alert(
        local.user, amount=amount_txt, currency=cur, reason=reason,
        status=status, respond_by=due,
        dispute_url=f"https://dashboard.stripe.com/disputes/{did}",
    )


@csrf_exempt
@require_POST
def stripe_webhook(request):
    """
    POST /api/payment/stripe/webhook/
    STRIPE_WEBHOOK_SECRET .env'de tanımlıysa imza doğrulanır. (Secret,
    Stripe Dashboard > Developers > Webhooks'ta endpoint eklenince verilir.)
    """
    if not stripe_enabled():
        return HttpResponse(status=503)
    secret = getattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    payload = request.body
    try:
        if secret:
            event = _stripe().Webhook.construct_event(
                payload, request.headers.get("Stripe-Signature", ""), secret
            )
        else:
            # Secret yokken imzasız event'e GÜVENME: id'yi Stripe'tan geri oku.
            raw = json.loads(payload.decode("utf-8") or "{}")
            event = _stripe().Event.retrieve(raw.get("id"))
    except Exception:
        return HttpResponse(status=400)

    etype = event["type"]
    obj = event["data"]["object"]

    # obj bir StripeObject: .get() YOK (stripe-python 15). _sf ile okunur.
    if etype == "checkout.session.completed" and _sf(obj, "subscription"):
        user = User.objects.filter(id=_sf(obj, "metadata", "user_id")).first()
        if user:
            sub = _stripe().Subscription.retrieve(_sf(obj, "subscription"))
            _grant_stripe_subscription(
                user, _sf(obj, "metadata", "plan_key", default="monthly"), sub)

    elif etype in ("invoice.paid", "invoice.payment_succeeded"):
        # Yeni sürümde fatura üzerinde subscription alanı yok; parent'ta.
        sub_id = _invoice_sub_id(obj)
        if sub_id:
            local = Subscription.objects.filter(stripe_subscription_id=sub_id).select_related("user").first()
            if local:
                sub = _stripe().Subscription.retrieve(sub_id)
                _grant_stripe_subscription(local.user, local.plan_key, sub)

    elif etype == "customer.subscription.deleted":
        # İptal: dönem sonuna kadar erişim kalır; ends_at zaten period_end.
        pass

    elif etype == "charge.dispute.created":
        try:
            _notify_stripe_dispute(obj)
        except Exception:  # noqa: BLE001
            logger.exception("stripe dispute alert failed")

    return HttpResponse(status=200)


def _live_stripe_subscription(user):
    """Kullanıcının canlı Stripe aboneliği: (yerel kayıt, Stripe nesnesi)."""
    local = (Subscription.objects
             .filter(user=user, source="stripe", ends_at__gte=now())
             .exclude(stripe_subscription_id="")
             .order_by("-ends_at").first())
    if not local:
        return None, None
    try:
        remote = _stripe().Subscription.retrieve(local.stripe_subscription_id)
    except Exception:  # noqa: BLE001
        return local, None
    return local, remote


@login_required
def stripe_billing_status(request):
    """GET /api/billing/status/ — kart aboneliğinin güncel durumu.

    Dashboard'ı render ederken Stripe'a gitmiyoruz: sayfa her açılışta bir
    ağ çağrısı kadar yavaşlardı ve Stripe yavaşsa panel de yavaşlardı.
    Sayfa açıldıktan sonra JS bunu bir kez çağırır.
    """
    if not stripe_enabled():
        return JsonResponse({"ok": True, "has_subscription": False})
    local, remote = _live_stripe_subscription(request.user)
    if not local:
        return JsonResponse({"ok": True, "has_subscription": False})
    return JsonResponse({
        "ok": True, "has_subscription": True,
        "cancel_at_period_end": bool(_sf(remote, "cancel_at_period_end")),
        "status": _sf(remote, "status", default="unknown"),
        "access_until": local.ends_at.isoformat(),
    })


@login_required
@require_POST
def stripe_cancel_subscription(request):
    """POST /api/billing/cancel/ — tek tıkla iptal (dönem sonunda).

    DÖNEM SONUNDA iptal ediyoruz, hemen değil: kullanıcı o dönemin parasını
    zaten ödedi. Anında kesmek, satın aldığı günleri elinden almak olurdu ve
    iade talebi olarak geri gelirdi. {"resume": true} ile iptal geri alınır —
    yanlışlıkla basan biri destek yazmak zorunda kalmasın.
    """
    if not stripe_enabled():
        return JsonResponse({"ok": False, "error": "stripe_disabled"}, status=503)
    local, remote = _live_stripe_subscription(request.user)
    if not local:
        return JsonResponse({"ok": False, "error": "no_subscription",
                             "detail": "No active card subscription on this account."},
                            status=404)
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001
        data = {}
    resume = bool(data.get("resume"))
    try:
        sub = _stripe().Subscription.modify(local.stripe_subscription_id,
                                            cancel_at_period_end=not resume)
    except Exception as e:  # noqa: BLE001
        logger.warning("stripe iptal basarisiz: user=%s sub=%s hata=%s",
                       request.user.id, local.stripe_subscription_id, str(e)[:200])
        return JsonResponse({"ok": False, "error": "stripe_error",
                             "detail": "Could not reach Stripe. Please try again."},
                            status=502)
    return JsonResponse({
        "ok": True,
        "cancel_at_period_end": bool(_sf(sub, "cancel_at_period_end")),
        # Erişim bitiş tarihi yerel kayıttan: elle verilmiş ek süre varsa
        # Stripe'ın dönem sonundan ileride olabilir.
        "access_until": local.ends_at.isoformat(),
    })


@login_required
@require_POST
def stripe_billing_portal(request):
    """POST /api/billing/portal/ — Stripe portalına yönlendirir (iptal/kart/fatura)."""
    if not stripe_enabled():
        messages.error(request, "Card billing is not available right now.")
        return redirect("dashboard")
    cust_id = (
        Subscription.objects
        .filter(user=request.user)
        .exclude(stripe_customer_id="")
        .order_by("-created_at")
        .values_list("stripe_customer_id", flat=True)
        .first()
    )
    if not cust_id:
        messages.info(request, "No card subscription found on this account.")
        return redirect("dashboard")
    api = _stripe()
    base = settings.SITE_URL.rstrip("/")
    try:
        portal = api.billing_portal.Session.create(customer=cust_id, return_url=f"{base}/dashboard/")
    except Exception:
        # Portal konfigürasyonu hiç yoksa varsayılanı oluştur ve tekrar dene
        try:
            api.billing_portal.Configuration.create(
                features={
                    "subscription_cancel": {"enabled": True, "mode": "at_period_end"},
                    "payment_method_update": {"enabled": True},
                    "invoice_history": {"enabled": True},
                },
                business_profile={"headline": "VPNsterr subscription"},
            )
            portal = api.billing_portal.Session.create(customer=cust_id, return_url=f"{base}/dashboard/")
        except Exception as e:
            messages.error(request, f"Could not open billing portal: {str(e)[:120]}")
            return redirect("dashboard")
    return redirect(portal.url)


# ---- Eklenti: nonce ile cihaz bağlama (account.js sözleşmesi) ----

#: Hesap token'inin azami omru (saniye).
#
# NEDEN SINIR VAR: havuz (pool.vpnsterr.com) bu token'i STATELESS dogruluyor --
# imza ve exp disinda hicbir seye bakmiyor, veritabanina gitmiyor. exp'i
# aboneligin bitisine esitlersek yillik bir abone icin token BIR YIL gecerli
# olur; abonelik iade/chargeback ile erken iptal edilse ya da kullanici
# yenileme istegini engellese bile havuz o token'i aylarca kabul eder.
#
# Omru kisa tutunca havuz token'i kendiliginden reddediyor ve istemci yeniden
# yenilemek ZORUNDA kaliyor; yenileme ise veritabanini kontrol ediyor. Boylece
# iptal, istemci dusmanca davransa bile en fazla bu sure kadar gecikiyor.
EXTENSION_TOKEN_MAX_AGE = 3600  # 1 saat


def _mint_account_token(user, device_id: str, tier: str, exp_ts: int):
    """İmzalı hesap token'ı: base64url(payload).base64url(HMAC_SHA256(secret, payload_b64))"""
    import base64

    secret = (getattr(settings, "EXTENSION_SHARED_SECRET", "") or "").encode()
    issued = int(time.time())
    # Yetkinin bitisi ile azami omurden HANGISI ONCEyse o. Abonelik 1 saatten
    # once bitiyorsa token da onunla birlikte biter.
    expires = min(int(exp_ts), issued + EXTENSION_TOKEN_MAX_AGE)
    payload = {
        "v": 1,
        "user_id": user.id,
        "device_id": device_id or "",
        "tier": tier,
        "iat": issued,
        "exp": expires,
        "iss": "vpnsterr.com",
    }
    payload_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).rstrip(b"=")
    sig = base64.urlsafe_b64encode(
        hmac.new(secret, payload_b64, hashlib.sha256).digest()
    ).rstrip(b"=")
    return (payload_b64 + b"." + sig).decode()


def _verify_account_token(token: str):
    """Payload dict döner; imza/format bozuksa None. exp kontrolü çağırana ait."""
    import base64

    try:
        secret = (getattr(settings, "EXTENSION_SHARED_SECRET", "") or "").encode()
        payload_b64, sig_b64 = token.encode().split(b".", 1)
        want = base64.urlsafe_b64encode(
            hmac.new(secret, payload_b64, hashlib.sha256).digest()
        ).rstrip(b"=")
        if not hmac.compare_digest(want, sig_b64.rstrip(b"=")):
            return None
        pad = b"=" * (-len(payload_b64) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_b64 + pad))
    except Exception:
        return None


def _user_tier_and_exp(user):
    """(tier, exp_ts): premium ise exp = abonelik bitişi; free ise 365 gün."""
    sub = (
        Subscription.objects
        .filter(user=user, ends_at__gte=now())
        .order_by("-ends_at")
        .first()
    )
    if sub:
        return "premium", int(sub.ends_at.timestamp()), sub
    return "free", int(time.time()) + 365 * 86400, None


def _subscription_fields(sub):
    """
    Abonelik bilgisinin istemciye gonderilen hali.

    NEDEN AYRI ALAN: hesap token'inin `exp` alani premium'da zaten abonelik
    bitisine esit, ama free'de "simdi + 365 gun". Istemci token'i cozup gun
    saymaya kalkarsa free kullaniciya "365 gun premium" gosterir. Bu alanlar
    tek anlamli: premium degilse expires_at = None.

    Alanlar EK'tir; eski istemciler (eklenti) bilmedigi anahtarlari yok sayar.
    """
    if not sub:
        return {"expires_at": None, "plan_key": "", "source": ""}
    return {
        "expires_at": sub.ends_at.isoformat(),
        "plan_key": sub.plan_key or "",
        # google_play | stripe | crypto | manual - uygulama "aboneligini nereden
        # yonetmelisin" mesajini buna gore secer.
        "source": sub.source or "",
    }


@login_required
def extension_link(request):
    """
    GET  /extension/link?nonce=..&device_id=..  -> onay sayfası (login zorunlu)
    POST                                        -> nonce'u hesaba bağlar
    """
    nonce = (request.GET.get("nonce") or request.POST.get("nonce") or "").strip()
    device_id = (request.GET.get("device_id") or request.POST.get("device_id") or "").strip()[:64]
    # Bu sayfayi HEM eklenti HEM mobil uygulama kullaniyor; ikisi de ayni nonce
    # akisindan geciyor. Platformu buradan tahmin etmek mumkun degil -- sayfayi
    # acan sey her iki durumda da bir TARAYICI, User-Agent mobil olsa bile.
    # O yuzden istemci kendini soyluyor; bilinmeyen degeri kabul etmiyoruz ki
    # cihaz listesine serbest metin yazilamasin.
    platform_hint = (request.GET.get("platform") or request.POST.get("platform") or "").strip().lower()

    if not (16 <= len(nonce) <= 64):
        return render(request, "landing/extension_link.html", {"error": "bad_nonce"})

    if request.method == "POST":
        link, _created = ExtensionLink.objects.get_or_create(nonce=nonce)
        if link.claimed:
            return render(request, "landing/extension_link.html", {"error": "already_used"})
        link.user = request.user
        link.device_id = device_id or link.device_id
        link.linked_at = now()
        link.save(update_fields=["user", "device_id", "linked_at"])

        # Cihazı hesapta göster (kapasite dolgunsa cihaz kaydını atla; token yine verilir)
        dev_id = link.device_id
        if dev_id:
            device = Device.objects.filter(user=request.user, client_uuid=dev_id).first()
            tier, _exp, sub = _user_tier_and_exp(request.user)
            if device is None:
                cap = plan_device_limit(sub.plan_key if sub else None)
                used = Device.objects.filter(user=request.user, is_active=True).count()
                if used < cap:
                    plat, plat_name = _platform_from_hint(platform_hint)
                    Device.objects.create(
                        user=request.user, client_uuid=dev_id, platform=plat,
                        name=plat_name, is_active=True, last_subscription=sub,
                    )
            else:
                device.is_active = True
                device.last_seen = now()
                device.last_subscription = sub or device.last_subscription
                device.save(update_fields=["is_active", "last_seen", "last_subscription"])

        return render(request, "landing/extension_link.html", {"linked": True})

    return render(request, "landing/extension_link.html", {
        "nonce": nonce, "device_id": device_id, "platform": platform_hint,
    })


PLATFORM_LABELS = {
    "android": ("android", "Android app"),
    "ios": ("ios", "iPhone / iPad"),
    "browser": ("browser", "Browser extension"),
}


def _platform_from_hint(hint: str):
    """(platform, gorunen ad). Bilinmeyen ipucu tarayiciya duser.

    Eskiden bu akis her cihazi "Browser extension" diye kaydediyordu, cunku
    yalnizca eklenti kullanir sanilmisti. Android uygulamasinin tarayici ile
    baglanan kullanicilari dashboard'da eklenti gibi gorunuyordu -- kendi
    telefonunu listede bulamayan biri yanlis satiri iptal eder.
    """
    return PLATFORM_LABELS.get(hint, PLATFORM_LABELS["browser"])


@csrf_exempt
@require_POST
def extension_link_claim(request):
    """
    POST /api/extension/link/claim  {nonce}
      - bağlanmadıysa 425 (eklenti yoklamaya devam eder)
      - bağlandıysa TEK SEFERLİK imzalı hesap token'ı: {token, email, plan}
    """
    if not getattr(settings, "EXTENSION_SHARED_SECRET", ""):
        return JsonResponse({"ok": False, "error": "server_not_configured"}, status=500)
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}
    nonce = (data.get("nonce") or "").strip()
    link = ExtensionLink.objects.filter(nonce=nonce).select_related("user").first()
    if not link or not link.user_id:
        return JsonResponse({"ok": False, "error": "pending"}, status=425)
    if link.claimed:
        return JsonResponse({"ok": False, "error": "already_claimed"}, status=409)

    tier, exp_ts, sub = _user_tier_and_exp(link.user)
    token = _mint_account_token(link.user, link.device_id, tier, exp_ts)
    link.claimed = True
    link.save(update_fields=["claimed"])
    return JsonResponse({
        "ok": True,
        "token": token,
        "email": link.user.email or "",
        "plan": tier,
        **_subscription_fields(sub),
    })


@csrf_exempt
@require_POST
def extension_link_refresh(request):
    """
    POST /api/extension/link/refresh   (Authorization: Bearer <eski token>)
    Süresi geçmiş olsa bile imzası geçerli token'ı alır, tier'ı DB'den yeniden
    çözer ve TAZE token döner. Abonelik yenilenince premium'a dönüş yolu budur.
    """
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    payload = _verify_account_token(token)
    if not payload:
        return JsonResponse({"ok": False, "error": "invalid_token"}, status=401)
    user = User.objects.filter(id=payload.get("user_id")).first()
    if not user:
        return JsonResponse({"ok": False, "error": "no_user"}, status=401)

    # Cihaz hala bagli mi?
    #
    # Bu kontrol olmadan "revoke" hicbir sey yapmiyordu: revoke yalnizca
    # Device.is_active'i False yapiyor, ama burasi cihaz tablosuna hic
    # bakmadigi icin revoke edilmis cihaz her yenilemede taze bir premium
    # token aliyordu. Yenileme kullanicinin bir eylemi degil, arka planda
    # otomatik calisan bir istek -- dolayisiyla iptali burada uygulamak
    # zorundayiz.
    #
    # device_id bos olan token'lar da reddediliyor: bir cihaza baglanmamis
    # token zaten iptal EDILEMEZ, kapatmaya calistigimiz acigin ta kendisi.
    # Kullanici icin cikis yolu basit: yeniden giris yapip cihazi baglamak.
    device_id = (payload.get("device_id") or "").strip()
    if not device_id:
        return JsonResponse({"ok": False, "error": "device_unbound"}, status=401)
    # KAYDI OLMAYAN cihaz iptal edilmis sayilmaz. Baglama akislari, plan cihaz
    # limiti doluyken Device satirini bilerek atliyor ama token'i yine veriyor
    # (extension_link ve _mobile_link_response). "satir yoksa 401" demek, limiti
    # dolu olan herkesi kapanmayan bir donguye sokardi: baglan -> token gelir ->
    # ilk yenilemede 401 -> uygulama hesabi siler -> tekrar baglan -> satir yine
    # olusmaz. Sadece VAR OLAN ve pasiflestirilmis satir bir iptaldir.
    device = (
        Device.objects.filter(user=user, client_uuid=device_id)
        .only("is_active")
        .first()
    )
    if device is not None and not device.is_active:
        return JsonResponse({"ok": False, "error": "device_revoked"}, status=401)

    tier, exp_ts, sub = _user_tier_and_exp(user)
    fresh = _mint_account_token(user, device_id, tier, exp_ts)
    return JsonResponse({
        "ok": True,
        "token": fresh,
        "email": user.email or "",
        "plan": tier,
        **_subscription_fields(sub),
    })


@csrf_exempt
@require_POST
def extension_link_revoke(request):
    """POST /api/extension/link/revoke (Bearer token) — cihazı pasifleştirir."""
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    payload = _verify_account_token(token)
    if not payload:
        return JsonResponse({"ok": True})  # best-effort: eklenti zaten yerelde sildi
    Device.objects.filter(
        user_id=payload.get("user_id"),
        client_uuid=payload.get("device_id") or "__none__",
    ).update(is_active=False)
    return JsonResponse({"ok": True})


# ---- Eklenti: JSON login/logout (CSRF-muaf; popup'taki Login/Register ekranı için) ----

@csrf_exempt
@require_POST
def extension_login(request):
    """
    POST /api/extension/login/   Body (JSON): {email, password, mode?}
      mode: "login"    -> hesap yoksa hata (no_account)
            "register" -> hesap varsa ve parola yanlışsa hata; yoksa oluştur
            "auto"     -> (varsayılan) varsa giriş, yoksa kayıt (upsert)
    Başarıda Django session cookie set edilir; eklenti sonrasında
    /api/extension/auth-token/ çağırarak imzalı premium token'ını alır.
    """
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}

    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    mode = (data.get("mode") or "auto").strip().lower()

    if not email:
        return JsonResponse({"ok": False, "error": "missing_email"}, status=400)
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"ok": False, "error": "invalid_email"}, status=400)
    if len(password) < 6:
        return JsonResponse({"ok": False, "error": "weak_password"}, status=400)

    user = User.objects.filter(email__iexact=email).first()
    backend_path = pick_backend()

    if user:
        if user.has_usable_password():
            u = authenticate(request, username=user.username, password=password)
            if not u:
                return JsonResponse({"ok": False, "error": "invalid_credentials"}, status=400)
            auth_login(request, u, backend=backend_path)
            return JsonResponse({"ok": True, "email": email, "created": False})
        # Google ile açılmış hesap: parola belirle + login
        user.set_password(password)
        user.save(update_fields=["password"])
        auth_login(request, user, backend=backend_path)
        return JsonResponse({"ok": True, "email": email, "created": False})

    if mode == "login":
        return JsonResponse({"ok": False, "error": "no_account"}, status=404)

    base_username = email.split("@")[0][:150]
    username = base_username
    i = 1
    while User.objects.filter(username=username).exclude(email__iexact=email).exists():
        suffix = f"-{i}"
        username = f"{base_username[:150-len(suffix)]}{suffix}"
        i += 1
    user = User.objects.create(username=username, email=email)
    user.set_password(password)
    user.save()
    try:
        from landing.helpers.mailer import send_welcome_email
        send_welcome_email(user)
    except Exception:  # noqa: BLE001
        pass
    auth_login(request, user, backend=backend_path)
    return JsonResponse({"ok": True, "email": email, "created": True})


@csrf_exempt
@require_POST
def extension_logout(request):
    from django.contrib.auth import logout as _logout
    _logout(request)
    return JsonResponse({"ok": True})


# ---- Eklenti: imzalı yetki token'ı (site = imza otoritesi, havuz = doğrulayıcı) ----

def _mint_extension_token(device_id: str, tier: str, user_id):
    """
    Kompakt HMAC token: base64url(payload_json) + "." + base64url(HMAC_SHA256(secret, payload_b64))
    Havuz aynı EXTENSION_SHARED_SECRET ile doğrular; payload.tier'a güvenir.
    """
    import base64

    secret = (getattr(settings, "EXTENSION_SHARED_SECRET", "") or "").encode()
    ttl = int(getattr(settings, "EXTENSION_TOKEN_TTL_SECONDS", 3600))
    iat = int(time.time())
    payload = {
        "device_id": device_id,
        "tier": tier,
        "user_id": user_id,
        "iat": iat,
        "exp": iat + ttl,
        "iss": "vpnsterr.com",
    }
    payload_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).rstrip(b"=")
    sig = hmac.new(secret, payload_b64, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=")
    return (payload_b64 + b"." + sig_b64).decode(), ttl


@csrf_exempt
def extension_auth_token(request):
    """
    POST /api/extension/auth-token/   (eklenti, credentials: 'include' ile çağırır)
    Body: {"device_id": "<uuid>", "device_name": "...", "platform": "..."}

    Kullanıcı bu tarayıcıda vpnsterr.com'a giriş yaptıysa session cookie gelir:
      - cihaz hesaba bağlanır/aktifleştirilir (kapasite kontrollü)
      - aktif abonelik varsa tier=premium, yoksa free
      - siteden İMZALI token döner; eklenti bunu havuzun session ucuna verir.
    Giriş yoksa 401 {error:"login_required"} → eklenti Login/Register ekranını gösterir.
    """
    if request.method != "POST":
        return HttpResponseBadRequest("POST only")

    if not request.user.is_authenticated:
        return JsonResponse({"ok": False, "error": "login_required"}, status=401)

    if not getattr(settings, "EXTENSION_SHARED_SECRET", ""):
        return JsonResponse({"ok": False, "error": "server_not_configured"}, status=500)

    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}

    device_id = (data.get("device_id") or "").strip()
    if not (8 <= len(device_id) <= 64):
        return JsonResponse({"ok": False, "error": "bad_device_id"}, status=400)

    device_name = (data.get("device_name") or "").strip()[:80] or "Browser extension"
    platform = (data.get("platform") or "browser").strip()[:24] or "browser"

    _now = now()
    active_sub = (
        Subscription.objects
        .filter(user=request.user, ends_at__gte=_now)
        .order_by("-ends_at")
        .first()
    )

    # Cihazı bağla / aktifleştir (kapasite kontrolü yeni cihaz için)
    device = Device.objects.filter(user=request.user, client_uuid=device_id).first()
    if device is None:
        cap = plan_device_limit(active_sub.plan_key if active_sub else None)
        used = Device.objects.filter(user=request.user, is_active=True).count()
        if used >= cap:
            return JsonResponse({"ok": False, "error": "device_limit",
                                 "used": used, "cap": cap}, status=409)
        device = Device.objects.create(
            user=request.user, client_uuid=device_id,
            platform=platform, name=device_name,
            is_active=True, last_subscription=active_sub,
        )
    else:
        device.is_active = True
        device.last_seen = _now
        device.name = device_name or device.name
        device.platform = platform or device.platform
        device.last_subscription = active_sub or device.last_subscription
        device.save(update_fields=["is_active", "last_seen", "name", "platform", "last_subscription"])

    tier = "premium" if active_sub else "free"
    token, ttl = _mint_extension_token(device_id, tier, request.user.id)

    return JsonResponse({
        "ok": True,
        "token": token,
        "tier": tier,
        "premium": tier == "premium",
        "expires_in": ttl,
        "device_uuid": str(device.uuid),
        "email": request.user.email or "",
    })


def _cancel_stripe_subscriptions(user) -> int:
    """Hesap silinmeden ÖNCE Stripe aboneliklerini iptal et.

    Yerel kaydı silmek Stripe'ta hiçbir şeyi durdurmaz: hesabını silen
    kullanıcıdan kart çekilmeye devam eder ve artık iptal edebileceği bir
    panel de kalmaz. Bu, doğrudan chargeback demek. Silmeden önce iptal
    etmek tek dürüst davranış.

    Ağ hatası silmeyi engellememeli — kullanıcının silme hakkı, bizim
    Stripe'a ulaşabilmemize bağlı olamaz; başarısızlık loglanır.
    """
    ids = list(
        Subscription.objects
        .filter(user=user, source="stripe")
        .exclude(stripe_subscription_id="")
        .values_list("stripe_subscription_id", flat=True)
    )
    if not ids or not stripe_enabled():
        return 0
    cancelled = 0
    api = _stripe()
    for sub_id in set(ids):
        try:
            try:
                api.Subscription.cancel(sub_id)
            except AttributeError:  # eski stripe-python
                api.Subscription.delete(sub_id)
            cancelled += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("account delete: stripe cancel failed sub=%s: %s", sub_id, exc)
    return cancelled


def account_delete(request):
    """
    GET  /account/delete/  -> herkese açık açıklama sayfası
    POST                   -> hesabı kalıcı siler (giriş + onay şart)

    GET NEDEN HERKESE AÇIK: Google Play'in Data safety formu, veri silme
    talebi için giriş yapmadan ve uygulamayı kurmadan açılabilen bir URL
    istiyor. Silme işlemi yine kimlik doğrulamalı; herkese açık olan sadece
    açıklama.
    """
    if request.method == "POST":
        if not request.user.is_authenticated:
            # Giriş yoksa SİLME YOK: kimin hesabı olduğunu bilmeden silemeyiz.
            return redirect(f"{reverse('login')}?next={reverse('account_delete')}")
        if request.POST.get("confirm") != "yes":
            messages.error(request, _("Please confirm that you want to delete your account."))
            return redirect("account_delete")

        user = request.user
        email = user.email or user.get_username()
        cancelled = _cancel_stripe_subscriptions(user)

        from django.contrib.auth import logout as auth_logout
        auth_logout(request)
        user.delete()
        logger.info("account deleted: %s (stripe subs cancelled: %d)", email, cancelled)

        if cancelled:
            messages.success(request, _(
                "Your account has been deleted along with your devices, support tickets "
                "and sign-in details, and your card subscription has been cancelled — you "
                "will not be charged again."))
        else:
            messages.success(request, _(
                "Your account has been deleted along with your devices, support "
                "tickets and sign-in details."))
        return redirect("home")

    # --- GET: sayfa. Girişliyse ne silineceğini somut olarak göster. ---
    ctx = {}
    if request.user.is_authenticated:
        _now = now()
        active = (Subscription.objects
                  .filter(user=request.user, ends_at__gte=_now)
                  .order_by("-ends_at").first())
        ctx = {
            "active_sub": active,
            "device_count": request.user.devices.filter(is_active=True).count(),
            "ticket_count": request.user.tickets.count(),
        }
    return render(request, "landing/account_delete.html", ctx)


@csrf_exempt
def extension_handshake(request):
    """
    POST JSON: {"client_uuid": "<required>"}
    Response:
      {
        "premium": bool,              # client_uuid tarafında aktif abonelik varsa True
        "device_uuid": "<uuid>|null", # resolved user altında aynı client_uuid’ye sahip aktif cihazın uuid’si
        "existing": bool              # bu client_uuid ile aktif cihaz var mı (global)
      }
    NOT: request.user KULLANILMAZ. Login gerekmez.
    """
    if request.method != "POST":
        return HttpResponseBadRequest("POST only")

    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}

    client_uuid = (data.get("client_uuid") or "").strip()
    logger.debug("handshake: dev=%s…", str(client_uuid)[:8])

    if not client_uuid:
        return JsonResponse({"premium": False, "device_uuid": None, "existing": False}, status=200)

    premium, resolved_user_id, device_uuid = _resolve_premium_by_client_uuid(client_uuid)

    # global existing: bu client_uuid’ye sahip aktif cihaz var mı (herhangi bir user’da)
    existing = Device.objects.filter(client_uuid=client_uuid, is_active=True).exists()

    resp = {
        "premium": bool(premium),
        "device_uuid": device_uuid,
        "existing": bool(existing),
    }
    logger.debug("handshake: replying premium=%s", resp["premium"])
    return JsonResponse(resp)

    """
    POST JSON: {"client_uuid": "<optional>"}
    Response:
      {
        "premium": bool,                # client_uuid tarafında aktif abonelik varsa True
        "device_uuid": "<uuid>|null",   # resolved user altındaki aynı client_uuid’ye sahip aktif device’ın uuid’si
        "existing": bool,               # (sadece login ise) current user altında bu client_uuid’ye ait aktif device var mı?
        "linked_client_uuids": [..]     # (debug/ops amaçlı) resolved user’ın aktif cihazlarındaki tüm client_uuid’ler
      }

    Notlar:
    - Yeni Device OLUŞTURMAZ.
    - Login gerekmez. Anonymous istekler çalışır.
    - Bir client_uuid birden fazla hesaba bağlıysa, **aktif aboneliği olan** ve **ends_at en geç olan**
      kullanıcı seçilir. “En doğru olanı” = “subscription’ı kesin ve en uzun kalan”.
    """
    if request.method != "POST":
        return HttpResponseBadRequest("POST only")

    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        data = {}

    client_uuid = (data.get("client_uuid") or "").strip()
    logger.debug("handshake: dev=%s…", str(client_uuid)[:8])

    premium = False
    device_uuid = None
    linked_client_uuids = []

    if client_uuid:
        premium_by_uuid, resolved_user_id, resolved_device_uuid, user_client_uuids = _resolve_premium_by_client_uuid(client_uuid)
        premium = premium_by_uuid
        device_uuid = resolved_device_uuid
        linked_client_uuids = user_client_uuids
    else:
        # UUID gelmediyse premium = False kabul ediyoruz (isteğine göre 400 da yapabilirsin)
        premium = False
        device_uuid = None

    # existing: sadece login ise kontrol et (Anonymous ise False)
    existing = False
    if client_uuid and getattr(request.user, 'is_authenticated', False):
        existing = Device.objects.filter(
            user_id=getattr(request.user, 'id', None),
            client_uuid=client_uuid,
            is_active=True
        ).exists()

    resp = {
        "premium": bool(premium),
        "device_uuid": device_uuid,
        "existing": bool(existing),
        # ops/debug için faydalı; UI’da göstermek zorunda değilsin.
        "linked_client_uuids": linked_client_uuids,
    }
    logger.debug("handshake: replying premium=%s", resp["premium"])
    return JsonResponse(resp)



def privacy_policy(request):
    today_iso = timezone.localdate().isoformat()
    return render(request, "landing/privacy_policy.html", {"today_iso": today_iso})

def terms_of_service(request):
    today_iso = timezone.localdate().isoformat()
    return render(request, "landing/terms.html", {"today_iso": today_iso})

# ---- Eklenti: ucretsiz plan reklami ----

@csrf_exempt
def extension_ad(request):
    """
    GET /api/extension/ad  ->  {media_type, image_url, click_url, alt, sponsor}

    Kimlik dogrulamasi YOK ve kullanici verisi ALINMIYOR. Reklam secimi
    tarama gecmisine, konuma veya hesaba bakmadan yapilir: Chrome Web Store
    Limited Use, kullanici verisiyle kisisellestirilmis/yeniden hedeflenmis
    reklami acikca yasakliyor ve bir VPN'de zaten yapilmamali.

    Gosterilecek reklam yoksa 204 doner; eklenti slotu sessizce gizler.
    """
    now = timezone.now()
    qs = ExtensionAd.objects.filter(is_active=True).filter(
        Q(starts_at__isnull=True) | Q(starts_at__lte=now)
    ).filter(
        Q(ends_at__isnull=True) | Q(ends_at__gte=now)
    )
    ads = list(qs)
    if not ads:
        return HttpResponse(status=204)

    # Agirlikli rastgele secim: weight buyuk olan daha sik cikar.
    total = sum(max(1, a.weight) for a in ads)
    pick = random.randint(1, total)
    chosen = ads[-1]
    running = 0
    for a in ads:
        running += max(1, a.weight)
        if pick <= running:
            chosen = a
            break

    # Gosterim sayaci: tek alan, yarisa dayanikli olsun diye F() ile.
    ExtensionAd.objects.filter(pk=chosen.pk).update(impressions=F("impressions") + 1)

    resp = JsonResponse({
        "id": chosen.pk,
        "media_type": chosen.media_type,
        "image_url": chosen.image_url,
        "click_url": chosen.click_url,
        "alt": chosen.alt or chosen.title,
        "sponsor": chosen.sponsor,
    })
    # Eklenti kendi tarafinda da onbellekliyor; burada kisa tutuyoruz ki
    # kampanya kapatildiginda hizla dussun.
    resp["Cache-Control"] = "public, max-age=60"
    return resp


# ---- Mobile: Google Play subscription verification ----

@csrf_exempt
@require_POST
def mobile_billing_verify(request):
    """
    POST /api/mobile/billing/verify
      Authorization: Bearer <account token>   (the app links the device first)
      Body: {platform, purchase_token, product_id, device_id}

    On success it returns a FRESH account token: {ok, token, email, plan}. The
    app adopts it and sends it to the pool, so the tier flips to premium
    immediately.

    WHY AN ACCOUNT TOKEN IS REQUIRED:
    The subscription has to be written against a user; otherwise someone who
    changes phones cannot restore it and it never shows up on the website.
    No account is needed for free use - only for paying.
    """
    from landing.helpers.play_billing import (
        PlayConfigError,
        PlayVerifyError,
        verify_subscription,
    )
    from landing.models import PlayPurchase

    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    payload = _verify_account_token(token)
    if not payload:
        return JsonResponse({"ok": False, "error": "invalid_token"}, status=401)

    user = User.objects.filter(id=payload.get("user_id")).first()
    if not user:
        return JsonResponse({"ok": False, "error": "invalid_token"}, status=401)

    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001
        body = {}

    platform = (body.get("platform") or "").strip()
    if platform != "google_play":
        # App Store verification does not exist yet; rejecting openly beats
        # silently handing out premium.
        return JsonResponse({"ok": False, "error": "unsupported_platform"}, status=400)

    purchase_token = (body.get("purchase_token") or "").strip()
    product_id = (body.get("product_id") or "").strip()
    device_uuid = (body.get("device_id") or "").strip()[:64]

    try:
        result = verify_subscription(purchase_token, expected_product_id=product_id)
    except PlayConfigError:
        # A setup gap is not the user's fault. We do NOT grant premium, but we
        # also do not tell them their purchase is invalid.
        return JsonResponse({"ok": False, "error": "not_configured"}, status=503)
    except PlayVerifyError as exc:
        return JsonResponse({"ok": False, "error": exc.code}, status=400)

    # Replay protection: no other account may submit the same token.
    existing = PlayPurchase.objects.filter(purchase_token=purchase_token).first()
    if existing and existing.user_id != user.id:
        return JsonResponse({"ok": False, "error": "purchase_already_linked"}, status=409)

    if not result["active"]:
        # The record is still kept: if the state changes later (a payment
        # problem gets resolved) we want the history when the same token
        # comes back.
        PlayPurchase.objects.update_or_create(
            purchase_token=purchase_token,
            defaults={
                "user": user,
                "product_id": result["product_id"],
                "plan_key": result["plan_key"],
                "state": result["state"],
                "expires_at": result["expires_at"],
                "device_uuid": device_uuid,
                "raw": result["raw"],
            },
        )
        return JsonResponse({"ok": False, "error": "purchase_not_active"}, status=400)

    # The subscription end date is the one GOOGLE reports. Running our own
    # 30/365-day counter would mean never noticing a cancelled or non-renewed
    # subscription; on renewal Google returns the same token with a new
    # expiryTime and the record is updated.
    expires_at = result["expires_at"]

    with transaction.atomic():
        purchase, _created = PlayPurchase.objects.select_for_update().update_or_create(
            purchase_token=purchase_token,
            defaults={
                "user": user,
                "product_id": result["product_id"],
                "plan_key": result["plan_key"],
                "state": result["state"],
                "expires_at": expires_at,
                "device_uuid": device_uuid,
                "raw": result["raw"],
            },
        )

        sub = purchase.subscription
        if sub is None:
            sub = Subscription.objects.create(
                user=user,
                plan_key=result["plan_key"],
                starts_at=now(),
                ends_at=expires_at,
                source="google_play",
            )
            purchase.subscription = sub
            purchase.save(update_fields=["subscription"])
        else:
            sub.plan_key = result["plan_key"]
            sub.ends_at = expires_at
            sub.source = "google_play"
            sub.save(update_fields=["plan_key", "ends_at", "source"])

        # Show the device the purchase came from on the account.
        if device_uuid:
            Device.objects.update_or_create(
                user=user,
                client_uuid=device_uuid,
                defaults={
                    "platform": "android",
                    "name": "Android app",
                    "is_active": True,
                    "last_subscription": sub,
                },
            )

    tier, exp_ts, fresh_sub = _user_tier_and_exp(user)
    fresh = _mint_account_token(user, device_uuid or payload.get("device_id") or "", tier, exp_ts)
    return JsonResponse({
        "ok": True,
        "token": fresh,
        "email": user.email or "",
        "plan": tier,
        # _subscription_fields kullaniliyor ki bu yanit da digerleriyle ayni
        # sekle sahip olsun. Kaynak DB'deki abonelik: kullanicinin daha uzun
        # suren baska bir aboneligi varsa (ornegin siteden alinmis yillik)
        # dogru olan odur, az once yazilan Play kaydi degil.
        **_subscription_fields(fresh_sub),
    })


# ---- Mobile: in-app Google sign-in ----

def _google_audiences():
    """
    Accepted `aud` values for a mobile ID token.

    Android's Google Sign-In is given a `serverClientId`, so the token it
    returns carries the WEB client id as its audience - the same
    GOOGLE_CLIENT_ID the website already uses. GOOGLE_MOBILE_CLIENT_IDS exists
    only as an escape hatch if a platform-specific client id ever has to be
    accepted as well.
    """
    ids = []
    web = (getattr(settings, "GOOGLE_CLIENT_ID", "") or "").strip()
    if web:
        ids.append(web)
    extra = getattr(settings, "GOOGLE_MOBILE_CLIENT_IDS", "") or ""
    if isinstance(extra, str):
        extra = [x.strip() for x in extra.split(",")]
    ids.extend([x for x in extra if x])
    return ids


def _unique_username_for(email: str) -> str:
    """A free username derived from the address; the local part when it is free."""
    base = email.split("@")[0][:150]
    username = base
    i = 1
    while User.objects.filter(username=username).exclude(email__iexact=email).exists():
        suffix = f"-{i}"
        username = f"{base[:150 - len(suffix)]}{suffix}"
        i += 1
    return username


def _mobile_link_response(user, device_uuid: str) -> JsonResponse:
    """Register the device on the account and mint the signed account token.

    Every mobile sign-in path ends here - Google and the emailed code alike - so
    the app sees one response shape and one place decides what "linked" means.
    The shape matches /api/extension/link/claim on purpose.
    """
    tier, exp_ts, sub = _user_tier_and_exp(user)

    # Show the device on the account, exactly as the nonce flow does.
    if device_uuid:
        device = Device.objects.filter(user=user, client_uuid=device_uuid).first()
        if device is None:
            cap = plan_device_limit(sub.plan_key if sub else None)
            used = Device.objects.filter(user=user, is_active=True).count()
            if used < cap:
                Device.objects.create(
                    user=user, client_uuid=device_uuid, platform="android",
                    name="Android app", is_active=True, last_subscription=sub,
                )
        else:
            device.is_active = True
            device.last_seen = now()
            device.last_subscription = sub or device.last_subscription
            device.save(update_fields=["is_active", "last_seen", "last_subscription"])

    return JsonResponse({
        "ok": True,
        "token": _mint_account_token(user, device_uuid, tier, exp_ts),
        "email": user.email or "",
        "plan": tier,
        **_subscription_fields(sub),
    })


@csrf_exempt
@require_POST
def mobile_auth_google(request):
    """
    POST /api/mobile/auth/google   Body: {id_token, device_id}

    In-app Google sign-in for the mobile app. Returns the same signed account
    token as /api/extension/link/claim, so the app treats both flows
    identically.

    WHY THIS EXISTS ALONGSIDE THE NONCE FLOW:
    Opening a browser to sign in is Google's own recommended pattern and is not
    a Play violation. But our link page lives on a domain whose /pricing page
    sells subscriptions through Stripe, and a reviewer who follows a link out of
    the app can read that as steering to an external payment method. Signing in
    without leaving the app removes that reading entirely.
    Note this endpoint creates NO Django session - the app is stateless and
    carries the account token instead.
    """
    if not getattr(settings, "EXTENSION_SHARED_SECRET", ""):
        return JsonResponse({"ok": False, "error": "server_not_configured"}, status=500)

    audiences = _google_audiences()
    if not audiences:
        return JsonResponse({"ok": False, "error": "server_not_configured"}, status=503)

    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001
        data = {}

    token = (data.get("id_token") or "").strip()
    device_uuid = (data.get("device_id") or "").strip()[:64]
    if not token:
        return JsonResponse({"ok": False, "error": "missing_token"}, status=400)

    # verify_oauth2_token checks one audience at a time, so try each.
    info = None
    for aud in audiences:
        try:
            info = id_token.verify_oauth2_token(token, g_requests.Request(), aud)
            break
        except Exception:  # noqa: BLE001
            continue
    if not info:
        return JsonResponse({"ok": False, "error": "invalid_token"}, status=401)

    # Google verifies the address itself; an unverified one must not be allowed
    # to take over an existing account with the same email.
    if not info.get("email_verified", False):
        return JsonResponse({"ok": False, "error": "email_not_verified"}, status=401)

    email = (info.get("email") or "").strip().lower()
    if not email:
        return JsonResponse({"ok": False, "error": "no_email"}, status=400)

    user, created = User.objects.get_or_create(
        email=email,
        defaults={
            "username": _unique_username_for(email),
            "first_name": (info.get("given_name") or "")[:150],
            "last_name": (info.get("family_name") or "")[:150],
        },
    )
    if created:
        # No password is ever set: this account can only be reached through
        # Google, and an unusable password cannot be guessed.
        user.set_unusable_password()
        user.save(update_fields=["password"])
        try:
            from landing.helpers.mailer import send_welcome_email
            send_welcome_email(user)
        except Exception:  # noqa: BLE001
            pass

    return _mobile_link_response(user, device_uuid)
