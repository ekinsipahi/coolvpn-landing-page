"""Sitemap ve indekslenmemesi gereken sayfalar.

NEDEN VAR (2026-12-09): 33 URL'nin yalnız 3'ünde (blog yazıları) lastmod
vardı. Google changefreq/priority'yi yok sayar; bir sayfanın değiştiğini
söyleyen tek sinyal lastmod. En çok gösterim alan sayfa baştan yazıldığında
Google'a bunu söyleyecek hiçbir şey yoktu.

Tarihler elle tutuluyor (deploy tarihi her sayfayı her gün "değişmiş"
gösterir, Google da lastmod'u tümden yok saymayı öğrenir). Bu yüzden
burada git geçmişiyle karşılaştırılıyor: sayfayı değiştirip tarihi
ilerletmeyi unutursan bu test söyler.
"""
import shutil
import subprocess
from datetime import date
from pathlib import Path

from django.test import TestCase

from core.sitemaps import StaticViewSitemap

ROOT = Path(__file__).resolve().parent.parent

# Sayfa -> içeriğini belirleyen dosyalar.
SOURCES = {
    "home": ["landing/templates/landing/home.html"],
    "pricing": ["landing/templates/landing/pricing.html"],
    "vpn_extension": ["landing/templates/landing/vpn_extension.html"],
    "free_vpn": ["landing/templates/landing/free_vpn.html"],
    "free_vpn_android": ["landing/templates/landing/mobile_app.html"],
    "free_vpn_iphone": ["landing/templates/landing/mobile_app_ios.html"],
    "free_vpn_chromebook": ["landing/templates/landing/free_vpn_chromebook.html"],
    "best_vpn": ["landing/templates/landing/best_vpn.html"],
    "best_free_vpn_extension": ["landing/templates/landing/best_free_vpn_extension.html"],
    "faq": ["landing/templates/landing/faq.html", "landing/helpers/faq_content.py"],
    "support": ["landing/templates/landing/support.html"],
    "changelog": ["landing/helpers/changelog_content.py"],
    "privacy_policy": ["landing/templates/landing/privacy_policy.html"],
    "terms_of_service": ["landing/templates/landing/terms.html"],
    "refund_policy": ["landing/templates/landing/refund_policy.html"],
    "acceptable_use": ["landing/templates/landing/acceptable_use.html"],
    "feature": ["landing/templates/landing/feature_detail.html",
                "landing/helpers/features_content.py"],
}


class SitemapTests(TestCase):
    def setUp(self):
        self.body = self.client.get("/sitemap.xml").content.decode()

    def test_every_static_page_has_a_lastmod(self):
        names = [n for n, _, _ in StaticViewSitemap.PAGES if n != "blog:index"]
        missing = [n for n in names if n not in StaticViewSitemap.LASTMOD]
        self.assertEqual(missing, [], "lastmod'u olmayan sayfa Google'a değiştiğini söyleyemez")
        self.assertIn("feature", StaticViewSitemap.LASTMOD)

    def test_lastmod_is_rendered(self):
        self.assertIn("<lastmod>2026-12-09</lastmod>", self.body)

    def test_every_page_with_lastmod_has_a_known_source(self):
        self.assertEqual(sorted(StaticViewSitemap.LASTMOD), sorted(SOURCES))

    def test_lastmod_is_not_older_than_the_last_commit(self):
        """Sayfa commit'lendi ama LASTMOD ilerletilmedi mi?"""
        if not shutil.which("git") or not (ROOT / ".git").exists():
            self.skipTest("git geçmişi yok (ör. deploy ortamı)")
        stale = []
        for name, files in SOURCES.items():
            out = subprocess.run(["git", "log", "-1", "--format=%cs", "--", *files],
                                 cwd=ROOT, capture_output=True, text=True).stdout.strip()
            if not out:
                continue
            committed = date.fromisoformat(out)
            if committed > StaticViewSitemap.LASTMOD[name]:
                stale.append(f"{name}: içerik {committed}, lastmod {StaticViewSitemap.LASTMOD[name]}")
        self.assertEqual(stale, [], "core/sitemaps.py LASTMOD'u ilerlet")

    def test_coming_soon_stub_is_not_in_the_sitemap(self):
        self.assertNotIn("/products/desktop/", self.body)


class NoindexTests(TestCase):
    def _robots(self, path):
        html = self.client.get(path).content.decode()
        start = html.index('name="robots"')
        return html[start:start + 80]

    def test_stub_pages_are_noindex(self):
        self.assertIn("noindex", self._robots("/products/desktop/"))

    def test_account_delete_is_public_but_noindex(self):
        r = self.client.get("/account/delete/")
        self.assertEqual(r.status_code, 200, "Play Data safety girişsiz açılmasını istiyor")
        self.assertIn("noindex", self._robots("/account/delete/"))

    def test_money_pages_stay_indexable(self):
        for path in ("/", "/best-free-vpn-extension/", "/free-vpn/", "/free-vpn-android/", "/free-vpn-chromebook/"):
            self.assertIn("index,follow", self._robots(path), path)


class SitemapWithBlogPostsTests(TestCase):
    """2026-12-09 canlıda 500: blog:index lastmod'u datetime, diğerleri date.

    Django aynı sitemap içindeki lastmod'ları karşılaştırıyor; date ile datetime
    karşılaştırılamaz (TypeError). Yerel testlerde blog boştu, prod'da değil.
    """

    def setUp(self):
        from django.utils import timezone

        from blog.models import BlogCategory, BlogPost
        cat = BlogCategory.objects.create(name="Guides", slug="guides")
        BlogPost.objects.create(title="A post", slug="a-post", category=cat, body="<p>x</p>",
                                status=BlogPost.STATUS_PUBLISHED,
                                published_at=timezone.now() - timezone.timedelta(days=1))

    def test_sitemap_renders_with_published_posts(self):
        r = self.client.get("/sitemap.xml")
        self.assertEqual(r.status_code, 200)
        body = r.content.decode()
        self.assertIn("/blog/", body)
        self.assertIn("<lastmod>", body)
