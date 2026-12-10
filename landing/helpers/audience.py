"""
landing/helpers/audience.py — who is asking, for the ORDER of the follow
gate's offer. A copy of Linksterr's gateway/audience.py (32b2023).

Owner 2026-12-09: the IP country alone is not enough (Russian speakers come
through a VPN with a foreign IP; Instagram is blocked in Russia, TikTok in
some other countries). So, like Linksterr's /r/ gate, the offer reads:

  * the keyboard layout (navigator.keyboard.getLayoutMap, 8 keys),
  * the device's PREFERRED language (navigator.language, else Accept-Language),
  * the time zone (a VPN doesn't change it) and the IP country.

Each campaign says what it wants: priority_languages (e.g. "ru,uk,be,kk",
"it", "es") and/or priority_countries ("US,AU"). Rank, highest first
(follow_gate.priority_rank): keyboard 3 > preferred language 2 > English-if-
listed or a priority country by IP or time zone 1.

Blocked platforms: a clean IP from a country that blocks a platform is not
offered it (no Instagram for a Russian IP). Linksterr sends its own list with
the campaigns (blocked_platforms); BLOCKED_DEFAULT is only the fallback. We
can't tell a VPN/proxy IP apart here, so `tunnel` stays False: when the gate
opens the user is not yet on our VPN.

Nothing here is stored or sent to Linksterr: it only orders the offer.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import unquote

from .geo_regions import country_filters, matches_country
from .tz_countries import TZ_COUNTRY

BLOCKED_DEFAULT = {
    "instagram": "RU,IR,CN,KP,TM",
    "tiktok": "IN,AF,IR,CN,KP,KG,JO",
}
CLIENT_MAX = 600

_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8}){0,3}$")
_CODE_RE = re.compile(r"^[a-z]{2,3}$")
_CC_RE = re.compile(r"^[A-Z]{2}$")
_CYR = re.compile(r"[Ѐ-ӿ]")


def default_blocked() -> dict[str, set[str]]:
    return {p: set(codes.split(",")) for p, codes in BLOCKED_DEFAULT.items()}


@dataclass
class Audience:
    cc: str = ""                 # IP country (ISO2, upper)
    tunnel: bool = False         # VPN/proxy IP: not detectable here, see the module doc
    lang: str = ""               # preferred language, primary subtag (ru, it, es ...)
    kb: str = ""                 # keyboard layout language (ru, uk, it ...) or ""
    tz: str = ""                 # IANA time zone
    tzc: str = ""                # time zone's country (ISO2)
    block_lists: dict | None = field(default=None, repr=False)   # Linksterr's blocked_platforms

    @property
    def countries(self) -> list[str]:
        """Where the visitor probably is: the IP (unless it is a tunnel and the time zone says more) + time zone."""
        out = []
        if self.cc and not (self.tunnel and self.tzc):
            out.append(self.cc)
        if self.tzc and self.tzc not in out:
            out.append(self.tzc)
        return out

    def in_geo(self, spec: str) -> bool:
        if not (spec or "").strip():
            return False
        return any(matches_country(spec, c) for c in self.countries)

    def matches_targeting(self, spec: str) -> bool:
        """Linksterr PromotedCampaign.matches_country with an Audience: excluded if any of the visitor's
        countries is excluded; with an include list, one of them must be in it."""
        places = self.countries
        if not places:
            return matches_country(spec, "")
        include, exclude = country_filters(spec)
        return not (set(places) & exclude) and (not include or bool(set(places) & include))

    @property
    def blocked(self) -> set[str]:
        """Platforms this visitor cannot open (clean IP in a country that blocks them)."""
        if self.tunnel or not self.cc:
            return set()
        lists = self.block_lists if self.block_lists is not None else default_blocked()
        return {p for p, codes in lists.items() if self.cc in codes}


def parse_languages(spec: str) -> set[str]:
    return {t.strip().lower() for t in (spec or "").replace(";", ",").split(",") if _CODE_RE.match(t.strip().lower())}


def primary(tag: str) -> str:
    tag = (tag or "").strip()
    if not _LANG_RE.match(tag):
        return ""
    return tag.split("-")[0].lower()


def preferred_from_header(header: str) -> str:
    """Accept-Language's first entry ("ru-RU,ru;q=0.9,en;q=0.8" -> "ru")."""
    first = (header or "").split(",")[0].split(";")[0].strip()
    return primary(first)


def tz_country(tz: str) -> str:
    return TZ_COUNTRY.get(tz or "", "")


def keyboard_language(chars: str) -> str:
    """The layout's language from the characters on 8 keys, in this order:
    KeyQ, KeyA, KeyS, KeyY, Semicolon, Quote, BracketLeft, BracketRight."""
    s = (chars or "")[:8].lower()
    if len(s) < 8:
        return ""
    q, a, _s, y, semi, quote, bl, _br = s
    if _CYR.search(s):
        if set(s) & set("іїєґ"):
            return "uk"
        if "ў" in s:
            return "be"
        return "ru"
    if re.search(r"[؀-ۿ]", s):
        return "ar"
    if re.search(r"[Ͱ-Ͽ]", s):
        return "el"
    if re.search(r"[֐-׿]", s):
        return "he"
    if semi == "ò" or quote == "à" or bl == "è":
        return "it"
    if semi == "ñ":
        return "es"
    if semi == "ş" or bl == "ğ":
        return "tr"
    if semi == "ç":
        return "pt"
    if semi == "ö" or quote == "ä" or bl == "ü" or y == "z":
        return "de"
    if q == "a" and a == "q":
        return "fr"
    return ""


def parse_client(raw) -> dict:
    """The extension's signals (?aud= JSON), validated: {"l": "ru-RU", "ls": [...], "k": "8 chars", "z": tz}.
    Anything malformed is dropped; it only orders the offer, so nothing in it is trusted further."""
    if isinstance(raw, str):
        if not raw or len(raw) > CLIENT_MAX:
            return {}
        try:
            raw = json.loads(unquote(raw))
        except (ValueError, TypeError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    lang = raw.get("l")
    if isinstance(lang, str) and _LANG_RE.match(lang.strip()[:35]):
        out["l"] = lang.strip()[:35]
    langs = raw.get("ls")
    if isinstance(langs, list):
        out["ls"] = [x.strip()[:35] for x in langs[:4] if isinstance(x, str) and _LANG_RE.match(x.strip()[:35])]
    kb = raw.get("k")
    if isinstance(kb, str) and len(kb) == 8:
        out["k"] = kb
    tz = raw.get("z")
    if isinstance(tz, str) and len(tz) <= 40 and tz_country(tz):
        out["z"] = tz
    return out


def build(cc: str = "", header: str = "", client: dict | None = None, block_lists: dict | None = None,
          geo: bool = True) -> Audience:
    """geo=False (EXTENSION_FOLLOW_GATE_GEO off): no IP or time-zone country, only language and keyboard."""
    client = client or {}
    cc = (cc or "").strip().upper()[:2]
    tz = client.get("z", "") if geo else ""
    return Audience(cc=cc if geo and _CC_RE.match(cc) else "",
                    lang=primary(client.get("l", "")) or preferred_from_header(header),
                    kb=keyboard_language(client.get("k", "")), tz=tz, tzc=tz_country(tz),
                    block_lists=block_lists)


def as_audience(who) -> Audience:
    """Callers may pass the IP country string (tests, old code) or an Audience."""
    if isinstance(who, Audience):
        return who
    return build(cc=who if isinstance(who, str) else "")
