# core/settings.py
from pathlib import Path
import os
import sys

from core.site_url import resolve_email_base_url, resolve_site_url

BASE_DIR = Path(__file__).resolve().parent.parent


# ---- .env yükleyici (bağımlılıksız): BASE_DIR/.env varsa okur,
#      mevcut ortam değişkenlerini ezmez. Hassas değerlerin TEK kaynağı .env'dir.
def _load_env(path):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_load_env(BASE_DIR / ".env")

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-insecure-change-me")
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "*").split(",") if h.strip()]

# ---- HTTP cron tetikleyici (cron-job.org icin)
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()

# ---- Analytics
GA_MEASUREMENT_ID = os.environ.get("GA_MEASUREMENT_ID", "")

# ---- Site kimliği
SITE_NAME = "VPNsterr"
SUPPORT_EMAIL = "support@vpnsterr.com"

# ---- Tuzel kisilik bilgileri (Eesti ariregister ozeti, 04.09.2026)
# Tek kaynak: footer, Organization JSON-LD ve hukuki sayfalar buradan besleniyor.
# BILEREK BURADA OLMAYANLAR:
#   * juhatuse liikme isikukood (kisisel kimlik no) -- kimlik hirsizligi
#     malzemesi, hicbir yerde yayinlanmaz;
#   * kurucunun sahsi gmail adresi -- yazisma support@ uzerinden yurur.
COMPANY_LEGAL_NAME = "Sterr Technologies OÜ"
COMPANY_LEGAL_FORM = "Private limited company (osaühing)"
COMPANY_REG_CODE = "17591465"
COMPANY_REGISTRY_NAME = "Estonian Business Register"
COMPANY_REGISTRY_URL = "https://ariregister.rik.ee/eng/company/17591465"
COMPANY_REGISTERED_ON = "4 September 2026"
COMPANY_DUNS = "988022933"
COMPANY_ADDRESS_STREET = "Tornimäe tn 5"
COMPANY_ADDRESS_LOCALITY = "Tallinn"
COMPANY_ADDRESS_REGION = "Harju maakond"
COMPANY_ADDRESS_POSTAL = "10145"
COMPANY_ADDRESS_COUNTRY = "Estonia"
COMPANY_ADDRESS_LINE = ("Tornimäe tn 5, Kesklinna linnaosa, "
                        "10145 Tallinn, Estonia")
# Yonetim kurulu uyesi: ariregistrde herkese acik. Kaldirmak istersen bosalt.
COMPANY_DIRECTOR = "Ekin Ahmed Sipahi"
# Chrome Web Store — yayında (2026-09-10). Env ile override edilebilir.
CHROME_STORE_URL = os.environ.get(
    "CHROME_STORE_URL",
    "https://chromewebstore.google.com/detail/free-vpn-for-chrome-vpn-p/llmhkchghidfojlbdelkebgohjfjijmg",
)

# Google Play — "VPNsterr - Fast Secure VPN", yayında (listelemede: 29 Eyl 2026).
# Paket adı play_billing.py'deki GOOGLE_PLAY_PACKAGE_NAME ile AYNI olmalı;
# ayrı tutuluyor çünkü biri abonelik doğrulamasında, bu ise sadece linkte kullanılıyor.
GOOGLE_PLAY_PACKAGE_NAME = os.environ.get("GOOGLE_PLAY_PACKAGE_NAME", "com.vpnsterr.app")
PLAY_STORE_URL = os.environ.get(
    "PLAY_STORE_URL",
    f"https://play.google.com/store/apps/details?id={GOOGLE_PLAY_PACKAGE_NAME}",
)

# iOS uygulaması henüz App Store'a gönderilmedi. Çıktığında burayı doldur:
# /free-vpn-iphone/ sayfası bu değer dolduğunda "coming soon" rozetini
# gerçek bir indirme linkine çevirmek için tek değişiklik noktası.
APP_STORE_URL = os.environ.get("APP_STORE_URL", "")

# ---- Sentry (hata + performans izleme)
# DSN'i .env'e koy: SENTRY_DSN=https://...@...ingest.de.sentry.io/...
# DSN boşsa Sentry hiç başlatılmaz — dev'de gürültü yapmaz, deploy'u bozmaz.
# NOT: Sentry "auth token" ile DSN AYNI ŞEY DEĞİL; auth token release/sourcemap
# yüklemek için sentry-cli'nin kullandığı şey, uygulamanın ihtiyacı olan DSN'dir.
SENTRY_DSN = os.environ.get("SENTRY_DSN", "").strip()
SENTRY_ENVIRONMENT = os.environ.get("SENTRY_ENVIRONMENT", "production" if not DEBUG else "development")
SENTRY_TRACES_SAMPLE_RATE = float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.1"))

if SENTRY_DSN:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration

        from core.sentry_scrub import scrub as _sentry_scrub

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            environment=SENTRY_ENVIRONMENT,
            integrations=[
                DjangoIntegration(),
                # WARNING+ olay olarak gider; INFO'lar breadcrumb kalır.
                LoggingIntegration(level=None, event_level="WARNING"),
            ],
            traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
            # PII gönderme: kullanıcı e-postası/IP'si Sentry'ye taşınmasın.
            # "Zero logs" sözü veren bir üründe bu pazarlama değil, zorunluluk.
            send_default_pii=False,
            max_request_body_size="never",
            # Sentry'nin varsayilan filtresi Authorization/Cookie basliklarini
            # temizler ama QUERY STRING'e dokunmaz; bizde sir orada dolasiyor
            # (/api/cron/reconcile/?key=...). Ayrintili gerekce: core/sentry_scrub.py
            before_send=_sentry_scrub,
            before_send_transaction=_sentry_scrub,
        )
    except Exception:  # noqa: BLE001 - izleme aracı uygulamayı düşüremez
        pass

# ---- 3D Secure zorunluluğu
# "challenge": ihraççı destekliyorsa HER ödemede doğrulama istenir. Kart
# deneyen biri bankanın doğrulamasını geçemez ve sahtecilik sorumluluğu
# ihraççıya geçer. Not: her kart 3DS desteklemez (bazı ABD kartları);
# desteklemeyende Stripe sürtünmesiz akışa düşer — bu bizim elimizde değil.
# Dönüşüm belirgin düşerse "automatic" yaparak geri alabilirsin.
STRIPE_3DS_MODE = os.environ.get("STRIPE_3DS_MODE", "challenge").strip() or "challenge"

# ---- Cloudflare Turnstile (hesap açmada bot freni)
# Anahtarlar: Cloudflare Dashboard > Turnstile > Add site.
# Boşsa doğrulama KAPALI olur (dev'de rahat çalışılsın diye); canlıda
# ikisini de doldur, yoksa kayıt formu korumasız kalır.
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "").strip()

# ---- Site URL — dışarı verilen HER mutlak adresin tek kaynağı
# Buradan beslenenler: e-posta linkleri (landing/helpers/mailer.py), Stripe
# checkout success_url/cancel_url ve billing portal return_url, NOWPayments
# IPN/success/cancel adresleri, blog canonical'ı. Yani bu değer yanlışsa
# müşteri ödemeden sonra ölü sayfaya düşer, kripto IPN'i hiç gelmez ve
# giden mailler tıklanamaz link taşır.
#
# Eskiden env yoksa doğrudan "http://127.0.0.1:8000"e düşüyordu. Render'da
# SITE_URL tanımlı olmadığı için canlı sistem tam da bu değeri kullandı:
# 07.09.2026–23.09.2026 arasında 45 e-posta 127.0.0.1 linkleriyle gitti.
# Artık üretimde loopback'e düşmek mümkün değil — env boş olsa da, dev
# .env'i yanlışlıkla kopyalanmış olsa da canonical host'a sabitlenir.

# Domain taşıma: eski hostlar 301 ile buraya yönlenir
CANONICAL_HOST = os.environ.get("CANONICAL_HOST", "vpnsterr.com").strip()

SITE_URL = resolve_site_url(os.environ.get("SITE_URL", ""), CANONICAL_HOST, debug=DEBUG)

# E-posta linkleri ASLA localhost olamaz: alıcı hiçbir zaman bu makinede
# değil. Üstelik mailer.py Resend'e doğrudan POST attığı için EMAIL_BACKEND'i
# atlar — yani dev sunucusundan da gerçek mail çıkar. Bu yüzden mail tabanı
# DEBUG'tan bağımsız olarak her zaman publik adrestir.
EMAIL_BASE_URL = resolve_email_base_url(os.environ.get("EMAIL_BASE_URL", ""), CANONICAL_HOST)
OLD_HOSTS = [h for h in os.environ.get("OLD_HOSTS", "coolvpn.app,www.coolvpn.app,www.vpnsterr.com").split(",") if h.strip()]

# Eklenti/havuz köprüsü: siteyi token-imzalayan otorite yapan paylaşılan sır.
# Havuz (pool.vpnsterr.com) AYNI değeri kullanıp sadece doğrular.
# .strip() ve tırnak soyma ŞART: havuzun env.py'ı bunu yapıyor; site ham
# okusaydı, panele yanlışlıkla tırnaklı/sonunda boşluklu girilen bir değer
# site tarafında imzaya dahil olur, havuzda temizlenir, imza tutmaz ve HER
# premium cihaz sessizce free'ye düşerdi. İki taraf artık aynı temizliği yapar.
EXTENSION_SHARED_SECRET = os.environ.get("EXTENSION_SHARED_SECRET", "").strip().strip('"').strip("'").strip()
EXTENSION_TOKEN_TTL_SECONDS = int(os.environ.get("EXTENSION_TOKEN_TTL_SECONDS", "3600"))  # prod .env'de: https://vpnsterr.com

# ------------ Extension follow gate (Linksterr promoted campaigns)
# Before a FREE user connects, the extension asks them to follow one sponsored
# TikTok/Instagram account; campaigns and the report live in Linksterr
# (landing/helpers/follow_gate.py). The secret is the same value Linksterr has
# as PARTNER_SECRET_VPNSTERR, >= 32 chars; empty or short = gate off and the
# extension connects as before. Never put it in the extension.
LINKSTERR_PARTNER_BASE = os.environ.get("LINKSTERR_PARTNER_BASE", "https://linksterr.com").strip().rstrip("/")
LINKSTERR_PARTNER_SECRET = os.environ.get("LINKSTERR_PARTNER_SECRET", "").strip().strip('"').strip("'").strip()
# Kill switch without touching the secret (0 = no gate for anyone, at once).
EXTENSION_FOLLOW_GATE = os.environ.get("EXTENSION_FOLLOW_GATE", "1").strip().lower() in ("1", "true", "yes", "on")
# Use Cloudflare's country (CF-IPCountry) to order campaigns the way Linksterr
# does (priority countries first). 0 = everyone gets the global order.
EXTENSION_FOLLOW_GATE_GEO = os.environ.get("EXTENSION_FOLLOW_GATE_GEO", "1").strip().lower() in ("1", "true", "yes", "on")
# 1 = the gate shows a "Skip" link that connects without following. Off by
# default (owner: no connect without a follow); here so a Chrome Web Store
# objection can be answered from the server, without a store resubmission.
EXTENSION_FOLLOW_GATE_SKIPPABLE = os.environ.get("EXTENSION_FOLLOW_GATE_SKIPPABLE", "0").strip().lower() in ("1", "true", "yes", "on")
# After a follow is confirmed, no gate for this many minutes on that browser.
EXTENSION_FOLLOW_GATE_COOLDOWN_MIN = int(os.environ.get("EXTENSION_FOLLOW_GATE_COOLDOWN_MIN", "30") or 30)

# ------------ Apps
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sitemaps",             # <-- sitemap.xml
    "django.contrib.sites",                # <-- GEREKLİ
    "allauth",                             # <-- GEREKLİ
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",

    "landing",
    "blog",
    "retention",
]

SITE_ID = 1  # <-- Sites framework

# ------------ Auth backends
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/dashboard/"   # istersen farklı bir sayfa
LOGOUT_REDIRECT_URL = "home"   # varsa home route’unun adı

ACCOUNT_LOGOUT_REDIRECT_URL = "/"

# ------------ Account (e-posta odaklı)
# allauth'un kendi kayit sayfasi kapali: siteden linki yok, gercek akis
# /auth/email-upsert-login/ ve orada Turnstile var. Bkz. account_adapter.py
ACCOUNT_ADAPTER = "landing.account_adapter.ClosedSignupAdapter"
ACCOUNT_AUTHENTICATION_METHOD = "email"
ACCOUNT_EMAIL_REQUIRED = True
ACCOUNT_USERNAME_REQUIRED = False
ACCOUNT_EMAIL_VERIFICATION = "optional"   # prod’da 'mandatory' yap
ACCOUNT_LOGIN_ATTEMPTS_LIMIT = 5
ACCOUNT_LOGIN_ATTEMPTS_TIMEOUT = 300
ACCOUNT_PASSWORD_MIN_LENGTH = 5

# ------------ Allauth / Google (hardcode)
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")

# Parola sıfırlama / e-posta doğrulama linklerini allauth bu protokol +
# Sites tablosundaki domain (vpnsterr.com) ile kurar. Dev'de bile https:
# bu linkler e-postaya gömülüyor, alıcı hiçbir zaman bu makinede değil ve
# http kalsaydı sıfırlama token'ı ilk adımda düz metin üzerinden giderdi.
# Site tek protokol konuşur: https. www yok, http yok.
ACCOUNT_DEFAULT_HTTP_PROTOCOL = "https"

# ------------ Middleware
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "core.middleware.DomainRedirectMiddleware",  # coolvpn.app -> vpnsterr.com 301
    "whitenoise.middleware.WhiteNoiseMiddleware",  # static dev/prod rahatlığı
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "allauth.account.middleware.AccountMiddleware",  # <-- GEREKLİ
    "core.middleware.CoopAllowPopupsMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

SECURE_CROSS_ORIGIN_OPENER_POLICY = None  # global COOP yazmasın

# Dev’de bazı POST’lar için faydalı:
CSRF_TRUSTED_ORIGINS = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
]

# ------------ i18n
LANGUAGE_CODE = "en"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ("en", "English"),
    # Şimdilik sadece İngilizce. Diğer dilleri açmak için bu listeyi geri genişlet:
    # ("tr", "Türkçe"), ("ar", "العربية"), ("fa", "فارسی"), ("ru", "Русский"),
    # ("zh-hans", "简体中文"), ("hi", "हिन्दी"), ("ur", "اردو"), ("id", "Bahasa Indonesia"),
    # ("ms", "Bahasa Melayu"), ("de", "Deutsch"), ("fr", "Français"), ("es", "Español"),
    # ("it", "Italiano"), ("nl", "Nederlands"), ("pl", "Polski"), ("uk", "Українська"),
    # ("he", "עברית"), ("ro", "Română"), ("az", "Azərbaycan dili"),
]
LOCALE_PATHS = [BASE_DIR / "locale"]
LANGUAGE_COOKIE_NAME = "django_language"
LANGUAGE_COOKIE_SAMESITE = "Lax"

# ------------ Templates
ROOT_URLCONF = "core.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",   # <-- GEREKLİ (allauth)
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.seo",
            ],
            'libraries': {
                'flags': 'landing.templatetags.flags',
            }
        },
    },
]

WSGI_APPLICATION = "core.wsgi.application"

# ------------ DB
DATABASES = {
    "default": {
        "ENGINE": os.environ.get("DB_ENGINE", "django.db.backends.postgresql"),
        "NAME": os.environ.get("DB_NAME", "postgres"),
        "USER": os.environ.get("DB_USER", ""),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "HOST": os.environ.get("DB_HOST", ""),
        "PORT": os.environ.get("DB_PORT", "5432"),
    }
}


# ------------ Cache
# NOT a page cache: the only thing that touches the cache in this project is
# rate limiting (checkout, assistant, support). That is precisely why the
# backend has to be SHARED.
#
# Leaving CACHES undefined meant Django's default LocMemCache, which is
# per-process. With more than one gunicorn worker every worker counted
# separately, so the "6 checkout sessions per user per hour" brake was really
# 6 x workers, and it reset on every deploy. It is not a theory: the brake
# shipped 2026-09-10 and on 2026-09-17 one single account still pushed 9 cards
# through in 9 minutes.
#
# The database is the shared store we already have. Cache traffic here is a
# handful of rows per payment attempt, so Postgres is nowhere near stressed,
# and unlike Redis it costs nothing extra. The cache table is created by
# retention/migrations/0002, so a fresh deploy needs no manual step.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "vpnsterr_cache",
        "TIMEOUT": 300,
        "OPTIONS": {"MAX_ENTRIES": 10000, "CULL_FREQUENCY": 3},
    }
}

# ------------ Cookie security
# The site is https-only, so the session and CSRF cookies must never be allowed
# onto a plain-http request. Without these two flags a single http:// hit on the
# apex -- a typed address, an old link, a captive portal -- puts the session
# cookie on the wire in clear text before the redirect happens.
#
# NOT enabled here, on purpose:
#   SECURE_SSL_REDIRECT   - Cloudflare already forces https at the edge, and
#                           turning it on in Django as well risks a redirect
#                           loop if the proxy headers are ever not trusted.
#   SECURE_HSTS_SECONDS   - HSTS is hard to undo. Set it at Cloudflare, where it
#                           can be switched off again the same day.
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

# Salt for the e-mail fingerprints in the retention app. Deliberately separate
# from SECRET_KEY, which gets rotated -- see retention/models.py.
RETENTION_EMAIL_SALT = os.environ.get("RETENTION_EMAIL_SALT", "vpnsterr-retention-v1")


# ------------ E-posta (şifre sıfırlama vb.) — dev: console, prod: SMTP (.env)
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "VPNsterr <support@vpnsterr.com>")

# ------------ Resend — işlem/pazarlama mailleri (welcome, premium aktif, ticket)
# Boşsa landing.helpers.mailer Django EMAIL_BACKEND'e düşer (dev'de console).
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
NOREPLY_EMAIL = os.environ.get("NOREPLY_EMAIL", "VPNsterr <noreply@vpnsterr.com>").strip()

# ---- TESTLER ASLA GERÇEK E-POSTA GÖNDERMEZ ----------------------------------
# Django'nun test koşucusu EMAIL_BACKEND'i locmem'e çevirir ama bizim mailer'ı
# bu KURTARMAZ: RESEND_API_KEY doluysa doğrudan Resend'e HTTP atıyor ve
# Django backend'ini hiç görmüyor. Sonuç: test suite'i her koştuğunda
# eski@t.test / insan@t.test gibi UYDURMA adreslere gerçek mail gitti.
# ".test" var olmayan bir TLD; her biri bounce oldu ve bounce'lar gönderim
# itibarını aşağı çeker — yani gerçek müşterinin maili spam'e düşer.
# Anahtarı test modunda boşaltmak tek güvenilir çözüm: mailer o zaman
# Django'nun locmem backend'ine düşer ve hiçbir şey dışarı çıkmaz.
_RUNNING_TESTS = ((len(sys.argv) > 1 and sys.argv[1] == "test")
                  or "PYTEST_CURRENT_TEST" in os.environ)
if _RUNNING_TESTS:
    RESEND_API_KEY = ""
    EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
# Ticket/escalation bildirimlerinin yönlendiği operatör adresi.
SUPPORT_FORWARD_EMAIL = os.environ.get("SUPPORT_FORWARD_EMAIL", "").strip()

# ------------ AI asistan (köşedeki chatbox) — Claude
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
ASSISTANT_MODEL = os.environ.get("ASSISTANT_MODEL", "claude-haiku-4-5-20251001").strip()

# ------------ Static
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ============================================================
# Stripe — anahtarlar .env'den gelir
# ============================================================
STRIPE_PUBLISHABLE_KEY = os.environ.get("STRIPE_PUBLISHABLE_KEY", "") or os.environ.get("STRIPE_PUBLISH_KEY", "")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

# ============================================================
# NOWPayments (TRX sabit)
# ============================================================
NOWPAYMENTS = {
    "BASE_URL": "https://api.nowpayments.io/v1",
    "PAY_CURRENCY": "TRX",  # ödemeyi TRON (TRX) ile topla
    "SUCCESS_URL": f"{SITE_URL}/payment/success/",
    "CANCEL_URL":  f"{SITE_URL}/payment/cancel/",
    "IPN_URL":     f"{SITE_URL}/api/payment/nowpayments/ipn/",
    # Güvenlik & auth — .env'den gelir
    "API_KEY":    os.environ.get("NOWPAYMENTS_API_KEY", ""),
    "IPN_SECRET": os.environ.get("NOWPAYMENTS_IPN_SECRET", ""),
    # Ücreti kim öder? True → müşteri (NOWPayments fee)
    "FEE_PAID_BY_USER": True,
}

# Kısa erişim için düz değişkenler (opsiyonel)
NOWPAYMENTS_API_KEY = NOWPAYMENTS["API_KEY"]
NOWPAYMENTS_IPN_SECRET = NOWPAYMENTS["IPN_SECRET"]
NOWPAYMENTS_BASE_URL = NOWPAYMENTS["BASE_URL"]
NOWPAYMENTS_PAY_CURRENCY = NOWPAYMENTS["PAY_CURRENCY"]
NOWPAYMENTS_SUCCESS_URL = NOWPAYMENTS["SUCCESS_URL"]
NOWPAYMENTS_CANCEL_URL = NOWPAYMENTS["CANCEL_URL"]
NOWPAYMENTS_IPN_URL = NOWPAYMENTS["IPN_URL"]
NOWPAYMENTS_FEE_PAID_BY_USER = NOWPAYMENTS["FEE_PAID_BY_USER"]
ORDER_PENDING_TTL_HOURS = 5
