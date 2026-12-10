# core/sitemaps.py
from datetime import date

from django.contrib.sitemaps import Sitemap
from django.urls import reverse


class StaticViewSitemap(Sitemap):
    """
    Tüm public sayfalar, 20 dil için i18n alternates (hreflang) ile.
    prefix_default_language=False olduğundan 'en' prefixsiz üretilir.
    """
    i18n = True
    alternates = True
    x_default = True
    protocol = "https"

    # (url_name, changefreq, priority) — name "feature:<slug>" ise feature_detail'e çözülür
    FEATURE_SLUGS = ["no-logs", "anonymous-vpn", "kill-switch", "ad-blocker",
                     "speed", "per-tab-routing", "auto-connect", "support",
                     "webrtc", "split-tunneling"]

    PAGES = [
        ("home",                  "weekly",  1.0),
        ("pricing",               "weekly",  0.9),
        ("vpn_extension",         "weekly",  0.9),
        ("free_vpn",              "weekly",  0.9),
        ("free_vpn_android",      "weekly",  0.9),
        ("free_vpn_iphone",       "monthly", 0.6),
        ("free_vpn_chromebook",   "weekly",  0.8),
        ("best_vpn",              "weekly",  0.8),
        ("best_free_vpn_extension", "weekly", 0.8),
        ("faq",                   "monthly", 0.6),
        ("support",               "monthly", 0.6),
        ("changelog",             "weekly",  0.5),
        ("blog:index",            "weekly",  0.5),
        # products:desktop YOK: "coming soon" taslağı (stubs/simple.html,
        # noindex). Uygulama çıkıp gerçek sayfa yazılınca geri ekle.
        ("privacy_policy",        "yearly",  0.3),
        ("terms_of_service",      "yearly",  0.3),
        ("refund_policy",         "yearly",  0.3),
        ("acceptable_use",        "yearly",  0.3),
    ]

    # Sayfanın İÇERİĞİNİN son gerçekten değiştiği gün. Google changefreq ve
    # priority'yi yok sayar ama lastmod'a bakar: değişen sayfayı yeniden
    # taramanın tek sinyali bu. Deploy tarihi ya da dosya mtime'ı KULLANMA:
    # her deploy'da hepsi "bugün" olur, Google da lastmod'u bu site için
    # tamamen görmezden gelmeyi öğrenir. Sayfayı değiştirdiğinde tarihi
    # ilerlet; core/tests_sitemap.py git geçmişiyle karşılaştırıp unutursan
    # kırmızı yanar.
    LASTMOD = {
        "home": date(2026, 9, 26),
        "pricing": date(2026, 9, 26),
        "vpn_extension": date(2026, 12, 9),
        "free_vpn": date(2026, 12, 9),
        "free_vpn_android": date(2026, 12, 9),
        "free_vpn_iphone": date(2026, 10, 7),
        "free_vpn_chromebook": date(2026, 12, 9),
        "best_vpn": date(2026, 9, 6),
        "best_free_vpn_extension": date(2026, 12, 9),
        "faq": date(2026, 12, 9),
        "support": date(2026, 9, 17),
        "changelog": date(2026, 9, 12),
        "privacy_policy": date(2026, 12, 10),
        "terms_of_service": date(2026, 9, 17),
        "refund_policy": date(2026, 9, 17),
        "acceptable_use": date(2026, 9, 17),
        "feature": date(2026, 9, 6),  # /features/<slug>/ hepsi tek şablon + içerik dosyası
    }

    def items(self):
        names = [name for name, _, _ in self.PAGES]
        names += [f"feature:{slug}" for slug in self.FEATURE_SLUGS]
        return names

    def lastmod(self, item):
        if item == "blog:index":
            # Blog listesi yeni yazı yayınlandığında değişir.
            from django.utils import timezone

            from blog.models import BlogPost
            latest = (BlogPost.objects
                      .filter(status=BlogPost.STATUS_PUBLISHED,
                              published_at__lte=timezone.now())
                      .order_by("-updated_at").values_list("updated_at", flat=True).first())
            # date döndür: LASTMOD'daki date'lerle aynı sitemap'te karşılaştırılıyor,
            # datetime gelirse Django TypeError atar ve sitemap 500 olur.
            return timezone.localdate(latest) if latest else None
        key = "feature" if item.startswith("feature:") else item
        return self.LASTMOD.get(key)

    def location(self, item):
        if item.startswith("feature:"):
            return reverse("feature_detail", kwargs={"slug": item.split(":", 1)[1]})
        return reverse(item)

    def changefreq(self, item):
        if item.startswith("feature:"):
            return "monthly"
        return dict((n, c) for n, c, _ in self.PAGES).get(item, "monthly")

    def priority(self, item):
        if item.startswith("feature:"):
            return 0.7
        return dict((n, p) for n, _, p in self.PAGES).get(item, 0.5)


class BlogPostSitemap(Sitemap):
    """Yayınlanmış blog yazıları.

    i18n=False: blog tek dilde (İngilizce) yazılıyor, statik sayfalardaki
    gibi 20 dillik alternate üretmek yanlış olurdu.
    """
    changefreq = "monthly"
    priority = 0.6
    protocol = "https"

    def items(self):
        from django.utils import timezone

        from blog.models import BlogPost
        return (BlogPost.objects
                .filter(status=BlogPost.STATUS_PUBLISHED,
                        published_at__lte=timezone.now())
                .select_related("category")
                .order_by("-published_at"))

    def location(self, obj):
        return obj.absolute_url

    def lastmod(self, obj):
        return obj.updated_at


class BlogCategorySitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.5
    protocol = "https"

    def items(self):
        # Tek sorgu: kategori başına .exists() (N+1) yerine join + distinct.
        from blog.models import BlogCategory, BlogPost
        return list(BlogCategory.objects
                    .filter(posts__status=BlogPost.STATUS_PUBLISHED)
                    .distinct().order_by("pk"))

    def location(self, obj):
        return obj.absolute_url


SITEMAPS = {
    "static": StaticViewSitemap,
    "blog": BlogPostSitemap,
    "blog-categories": BlogCategorySitemap,
}



# ---------------------------------------------------------------------------
# Önbellekli sitemap view'i.
#
# Sitemap her istekte birkaç sorgu + tüm URL'lerin render'ı demek; botlar
# (Google, Bing, Yandex, SEO tarayıcıları) bunu sık çeker. Çıktı dil ve
# kullanıcıdan bağımsız, o yüzden hazır XML tek bir anahtarda tutulur:
# isabette tek cache okuması, veritabanına sorgu yok. Blog yazısı
# kaydedilince/silinince anahtar silinir, gerisi SITEMAP_TTL'de tazelenir.
# Cache-Control ile Cloudflare da kenarda saklayabilir.
# ---------------------------------------------------------------------------
SITEMAP_CACHE_KEY = "sitemap:xml:v1"
SITEMAP_TTL = 6 * 60 * 60
_KEEP_HEADERS = ("X-Robots-Tag", "Last-Modified")


def cached_sitemap(request):
    from django.contrib.sitemaps.views import sitemap as sitemap_view
    from django.core.cache import cache
    from django.http import HttpResponse

    hit = cache.get(SITEMAP_CACHE_KEY)
    if hit is None:
        resp = sitemap_view(request, sitemaps=SITEMAPS)
        resp.render()
        if resp.status_code != 200:
            return resp  # hatayı önbelleğe yazma
        hit = {"body": resp.content,
               "headers": {h: resp[h] for h in _KEEP_HEADERS if resp.has_header(h)}}
        cache.set(SITEMAP_CACHE_KEY, hit, SITEMAP_TTL)
    out = HttpResponse(hit["body"], content_type="application/xml; charset=utf-8")
    for h, v in hit["headers"].items():
        out[h] = v
    out["Cache-Control"] = "public, max-age=3600, s-maxage=21600"
    return out


def _drop_sitemap_cache(**_kwargs):
    from django.core.cache import cache
    cache.delete(SITEMAP_CACHE_KEY)


def _connect_invalidation():
    from django.db.models.signals import post_delete, post_save
    for sender in ("blog.BlogPost", "blog.BlogCategory"):
        post_save.connect(_drop_sitemap_cache, sender=sender,
                          dispatch_uid=f"sitemap-cache-save-{sender}")
        post_delete.connect(_drop_sitemap_cache, sender=sender,
                            dispatch_uid=f"sitemap-cache-delete-{sender}")


_connect_invalidation()
