"""
pages_config.py
---------------
User-editable configuration: which pages to click, how many parallel sessions,
and which sites to warm up the proxy IP on.

Quick guide
-----------
• enabled=False   → skip that page entirely
• sessions_per_batch → sessions scheduled per loop iteration for that page
  (MAX_CONCURRENT_SESSIONS limits how many run together)
• selectors        → Playwright a:has-text() CTAs that open affiliate links
• warmup_sites     → sites visited before driprated to build IP trust with DataDome
• confirm_domain   → domain expected in the final redirect URL (marks click ✅)

CLICKS_PER_SESSION_MIN/MAX choose a distinct link sample from each page's
available links. A page with fewer links is capped by that inventory.
KELKOO_PUBLISHER_SUB_ID in .env applies to every page.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import List
from urllib.parse import quote, urlencode

from dotenv import load_dotenv

load_dotenv()


@dataclass
class RunConfig:
    """
    Central run defaults used by main.py.
    Keep day-to-day tuning here so CLI flags are optional.
    """

    # If True, running `python main.py --loop` uses multi-page mode automatically.
    default_multi_page: bool = True

    # Page names to run in default multi-page mode. Use ["all"] for all enabled pages.
    default_pages: List[str] = field(default_factory=lambda: ["all"])

    # Gap between loop batches in seconds.
    # Set to None to use LOOP_INTERVAL_MIN / LOOP_INTERVAL_MAX from .env (recommended).
    # Set an explicit int here only to override .env without touching it.
    interval_min_sec: int | None = None
    interval_max_sec: int | None = None

    # Single-page mode fallback session count per run.
    sessions_per_run: int = 1


@dataclass
class PageConfig:
    name: str                # identifier used in logs and reports
    url: str                 # full URL of the page to browse
    enabled: bool            # False = skip this page entirely
    kelkoo_domain: str       # full kelkoo redirect domain (for DataDome cookie injection)
    confirm_domain: str      # domain expected in final redirect URL (marks click ✅)
    sessions_per_batch: int  # sessions scheduled for this page per loop iteration
    selectors: List[str]     # Playwright a:has-text() selectors for affiliate CTAs
    warmup_sites: List[str]  # sites visited to warm up the proxy IP
    kelkoo_only: bool = True  # if True, only click links containing kelkoogroup.net
    click_all_links: bool = False  # if True, click every found kelkoo link sequentially
    synthetic_only: bool = False  # True = use configured merchant URLs without loading the source page
    seed_affiliate_url: str | None = None  # base affiliate URL used for synthesized links
    synthetic_merchant_urls: List[str] = field(default_factory=list)  # merchant URLs to inject into seed
    affiliate_id: str | None = None  # optional per-page attribution override
    affiliate_origin_referer: str | None = None
    affiliate_traffic_type: str | None = None  # None inherits .env; "" omits this optional parameter
    additional_seed_affiliate_urls: List[str] = field(default_factory=list)
    additional_confirm_domains: List[str] = field(default_factory=list)


RUN_CONFIG = RunConfig()


def resolve_page_names(names: List[str]) -> List[str]:
    """Expand page aliases once, keeping country-specific selections independent."""
    aliases = {
        "garden": ("gardenit",), "garden_it": ("gardenit",),
        "garden_fr": ("gardenfr",),
        "secret sales": ("sales",), "secretsales": ("sales",),
        "beauty": ("beautyuk", "beautyge"), "beautyde": ("beautyge",),
    }
    resolved = {}
    for value in names:
        for token in value.split(","):
            token = token.strip().lower()
            if token:
                for name in aliases.get(token, (token,)):
                    resolved.setdefault(name, None)
    return list(resolved)

_AFFILIATE_ID = "b760696e-ce68-47a8-92fa-df195c16907b"
_AFFILIATE_ORIGIN_REFERER = "driprated"
_AFFILIATE_TRAFFIC_TYPE = "Programmatic"


def _affiliate_seed(
    country: str,
    merchant_url: str,
    *,
    affiliate_id: str = _AFFILIATE_ID,
    origin_referer: str = _AFFILIATE_ORIGIN_REFERER,
    traffic_type: str = _AFFILIATE_TRAFFIC_TYPE,
) -> str:
    """Build the canonical fallback URL for one country and merchant."""
    values = {
        "country": country,
        "id": affiliate_id,
        "merchantUrl": merchant_url,
        "originReferer": origin_referer,
        "publisherSubId": os.getenv("KELKOO_PUBLISHER_SUB_ID", "238002"),
    }
    if traffic_type:
        values["publisherTrafficType"] = traffic_type
    query = urlencode(values, quote_via=quote)
    return f"https://{country}-go.kelkoogroup.net/permanentLinkGo?{query}"

_COMMON_KELKOO_SELECTORS = [
    "a[href*='kelkoogroup.net']",
    "a:has-text('Shop Now')",
    "a:has-text('Shop')",
    "a:has-text('View Deal')",
    "a:has-text('See Deal')",
    "a:has-text('See Price')",
    "a:has-text('Buy Now')",
]

_UK_WARMUP_SITES = [
    "https://www.bbc.co.uk/",
    "https://www.amazon.co.uk/",
    "https://www.johnlewis.com/",
    "https://www.argos.co.uk/",
    "https://www.currys.co.uk/",
]


# ══════════════════════════════════════════════════════════════════════════════
#  PAGES — edit enabled / sessions_per_batch to tune which pages run and how
#          many parallel sessions each gets.
# ══════════════════════════════════════════════════════════════════════════════

PAGES: List[PageConfig] = [

    # ── Luggage (/luggage → Go Places UK) ────────────────────────────────────
    PageConfig(
        name="luggage",
        url="https://driprated.com/luggage",
        enabled=True,
        kelkoo_domain="uk-go.kelkoogroup.net",
        confirm_domain="goplaces.co.uk",
        sessions_per_batch=4,
        selectors=_COMMON_KELKOO_SELECTORS + [
            "a:has-text('Shop Go Places')",
            "a:has-text('View Full Range at Go Places')",
        ],
        warmup_sites=[
            "https://www.marksandspencer.com/",
            "https://www.boots.com/",
            *_UK_WARMUP_SITES,
        ],
        seed_affiliate_url=_affiliate_seed("uk", "https://www.goplaces.co.uk/"),
        synthetic_merchant_urls=["https://www.goplaces.co.uk/"],
    ),

    # ── Kitchen (/kitchen → Harts of Stur UK) ────────────────────────────────
    PageConfig(
        name="kitchen",
        url="https://driprated.com/kitchen",
        enabled=True,
        kelkoo_domain="uk-go.kelkoogroup.net",
        confirm_domain="hartsofstur.com",
        sessions_per_batch=3,
        selectors=_COMMON_KELKOO_SELECTORS,
        warmup_sites=[
            "https://www.waitrose.com/",
            "https://www.sainsburys.co.uk/",
            "https://www.lakeland.co.uk/",
            "https://www.dunelm.com/",
            *_UK_WARMUP_SITES,
        ],
        seed_affiliate_url=_affiliate_seed("uk", "https://www.hartsofstur.com/"),
        synthetic_merchant_urls=["https://www.hartsofstur.com/"],
    ),

    # ── Furniture (/furniture → Wayfair UK) ────────────────────────────────
    PageConfig(
        name="furniture",
        url="https://driprated.com/furniture",
        enabled=True,
        kelkoo_domain="uk-go.kelkoogroup.net",
        confirm_domain="wayfair.co.uk",
        sessions_per_batch=4,
        selectors=_COMMON_KELKOO_SELECTORS + [
            "a:has-text('Browse All Picks')",
            "a:has-text('Shop Furniture')",
            "a:has-text('Shop by Category')",
            "a:has-text('Shop Wayfair')",
        ],
        warmup_sites=[
            "https://www.wayfair.co.uk/",
            "https://www.ikea.com/gb/en/",
            "https://www.dunelm.com/",
            "https://www.made.com/",
            *_UK_WARMUP_SITES,
        ],
        seed_affiliate_url=_affiliate_seed("uk", "https://www.wayfair.co.uk/"),
        synthetic_merchant_urls=["https://www.wayfair.co.uk/"],
    ),

    # ── Furniture BE (/furniture → La Redoute Belgium) ───────────────────────
    PageConfig(
        name="furniture_lare",
        url="https://driprated.com/furniture",
        enabled=True,
        kelkoo_domain="be-go.kelkoogroup.net",
        confirm_domain="laredoute.be",
        sessions_per_batch=4,
        synthetic_only=True,
        selectors=_COMMON_KELKOO_SELECTORS + [
            "a:has-text('Shop Furniture')",
            "a:has-text('Shop La Redoute')",
            "a:has-text('La Redoute')",
        ],
        warmup_sites=[
            "https://www.laredoute.be/",
            "https://www.ikea.com/be/fr/",
            "https://www.amazon.com.be/",
            "https://www.brico.be/",
            "https://www.leenbakker.be/",
        ],
        seed_affiliate_url=_affiliate_seed("be", "https://www.laredoute.be/"),
        synthetic_merchant_urls=[
            "https://www.laredoute.be/",
            "https://www.laredoute.be/pplp/100/cat-75363.aspx",
            "https://www.laredoute.be/pplp/100/75363/158092/cat-75396.aspx?cl=1",
            "https://www.laredoute.be/pplp/100/75363/75409/cat-75412.aspx?cl=1",
            "https://www.laredoute.be/pplp/100/75363/75438/cat-75440.aspx?cl=1",
        ],
    ),

    # ── Garden IT (/garden → Agrieuro IT) ────────────────────────────────────
    PageConfig(
        name="gardenit",
        url="https://driprated.com/garden",
        enabled=True,
        kelkoo_domain="it-go.kelkoogroup.net",
        confirm_domain="agrieuro.com",
        sessions_per_batch=3,
        selectors=_COMMON_KELKOO_SELECTORS,
        warmup_sites=[
            "https://www.amazon.it/",
            "https://www.mediaworld.it/",
            "https://www.leroymerlin.it/",
            "https://www.unieuro.it/",
            "https://www.eprice.it/",
        ],
        seed_affiliate_url=_affiliate_seed("it", "https://www.agrieuro.com/"),
        synthetic_merchant_urls=["https://www.agrieuro.com/"],
    ),

    # ── Garden FR (/garden → Agrieuro FR) ────────────────────────────────────
    PageConfig(
        name="gardenfr",
        url="https://driprated.com/garden",
        enabled=True,
        kelkoo_domain="fr-go.kelkoogroup.net",
        confirm_domain="agrieuro.fr",
        sessions_per_batch=3,
        selectors=_COMMON_KELKOO_SELECTORS,
        warmup_sites=[
            "https://www.amazon.fr/",
            "https://www.leroymerlin.fr/",
            "https://www.castorama.fr/",
            "https://www.manomano.fr/",
            "https://www.cdiscount.com/",
        ],
        seed_affiliate_url=_affiliate_seed("fr", "https://www.agrieuro.fr/"),
        synthetic_merchant_urls=["https://www.agrieuro.fr/"],
    ),

    # ── Beauty UK (/beauty → Notino UK) ─────────────────────────────────
    PageConfig(
        name="beautyuk",
        url="https://driprated.com/beauty",
        enabled=True,
        kelkoo_domain="uk-go.kelkoogroup.net",
        confirm_domain="notino.co.uk",
        sessions_per_batch=3,
        selectors=_COMMON_KELKOO_SELECTORS + [
            "a:has-text('Shop Beauty')",
            "a:has-text('Shop Now')",
            "a:has-text('View Deal')",
        ],
        warmup_sites=[
            "https://www.notino.co.uk/",
            "https://www.boots.com/",
            "https://www.lookfantastic.com/",
            *_UK_WARMUP_SITES,
        ],
        seed_affiliate_url=_affiliate_seed(
            "uk",
            "https://www.notino.co.uk",
            affiliate_id="b760696e-ce68-47a8-92fa-df195c16907b",
            origin_referer="driprated",
            traffic_type="Price comparison",
        ),
        synthetic_merchant_urls=[
            "https://www.notino.co.uk",
            "https://www.notino.co.uk/fragrance/",
            "https://www.notino.co.uk/makeup/",
            "https://www.notino.co.uk/hair-care/",
            "https://www.notino.co.uk/skin-care/",
            "https://www.notino.co.uk/bath-and-body/",
        ],
        affiliate_id="b760696e-ce68-47a8-92fa-df195c16907b",
        affiliate_origin_referer="driprated",
        affiliate_traffic_type="Price comparison",
    ),

    # ── Beauty Germany (/beauty → Notino DE) ────────────────────────────
    PageConfig(
        name="beautyge",
        url="https://driprated.com/beauty",
        enabled=True,
        kelkoo_domain="de-go.kelkoogroup.net",
        confirm_domain="notino.de",
        sessions_per_batch=3,
        selectors=_COMMON_KELKOO_SELECTORS + [
            "a:has-text('Shop Beauty')",
            "a:has-text('Shop Now')",
            "a:has-text('View Deal')",
        ],
        warmup_sites=["https://www.notino.de/"],
        seed_affiliate_url=_affiliate_seed(
            "de", "https://www.notino.de",
            traffic_type="Price comparison",
        ),
        synthetic_merchant_urls=["https://www.notino.de"],
        affiliate_id="b760696e-ce68-47a8-92fa-df195c16907b",
        affiliate_origin_referer="driprated",
        affiliate_traffic_type="Price comparison",
    ),

    # ── Pharmica UK (provided affiliate link) ─────────────────────────────
    PageConfig(
        name="pharmicauk",
        url="https://www.pharmica.co.uk",
        enabled=True,
        kelkoo_domain="uk-go.kelkoogroup.net",
        confirm_domain="pharmica.co.uk",
        sessions_per_batch=3,
        selectors=[],
        warmup_sites=[],
        synthetic_only=True,
        seed_affiliate_url=_affiliate_seed(
            "uk", "https://www.pharmica.co.uk", traffic_type="",
        ),
        synthetic_merchant_urls=[
            "https://www.pharmica.co.uk",
            "https://www.pharmica.co.uk/vitamins-supplements/",
            "https://www.pharmica.co.uk/vitamins-supplements/onevit/",
            "https://www.pharmica.co.uk/pain-relief/",
            "https://www.pharmica.co.uk/hay-fever/",
            "https://www.pharmica.co.uk/healthcare/digestive/",
        ],
        affiliate_id="b760696e-ce68-47a8-92fa-df195c16907b",
        affiliate_origin_referer="driprated",
        affiliate_traffic_type="",
    ),

    # ── AliExpress UK (provided affiliate link) ──────────────────────────
    PageConfig(
        name="aliexpressuk",
        url="https://aliexpress.com",
        enabled=True,
        kelkoo_domain="uk-go.kelkoogroup.net",
        confirm_domain="aliexpress.com",
        sessions_per_batch=3,
        selectors=[],
        warmup_sites=[],
        synthetic_only=True,
        seed_affiliate_url=_affiliate_seed(
            "uk", "https://aliexpress.com", traffic_type="Content",
        ),
        synthetic_merchant_urls=[
            "https://aliexpress.com",
            "https://aliexpress.com/w/wholesale-kitchen-accessories.html",
            "https://aliexpress.com/w/wholesale-home-decor.html",
            "https://aliexpress.com/w/wholesale-garden-tools.html",
            "https://aliexpress.com/w/wholesale-beauty-accessories.html",
            "https://aliexpress.com/w/wholesale-phone-accessories.html",
        ],
        affiliate_id=_AFFILIATE_ID,
        affiliate_origin_referer="driprated",
        affiliate_traffic_type="Content",
    ),

    # ── Sales (/sales → Secret Sales UK) ───────────────────────────────────
    PageConfig(
        name="sales",
        url="https://driprated.com/sales",
        enabled=True,
        kelkoo_domain="uk-go.kelkoogroup.net",
        confirm_domain="secretsales.com",
        sessions_per_batch=4,
        selectors=_COMMON_KELKOO_SELECTORS + [
            "a:has-text('Shop Secret Sales')",
            "a:has-text('Shop SecretSales')",
            "a:has-text('Shop Sales')",
        ],
        warmup_sites=[
            "https://www.secretsales.com/",
            "https://www.next.co.uk/",
            "https://www.asos.com/",
            "https://www.boohoo.com/",
            "https://www.selfridges.com/",
            *_UK_WARMUP_SITES,
        ],
        seed_affiliate_url=_affiliate_seed("uk", "https://www.secretsales.com/"),
        synthetic_merchant_urls=[
            "https://www.secretsales.com/",
            "https://www.secretsales.com/women",
            "https://www.secretsales.com/men",
            "https://www.secretsales.com/beauty",
            "https://www.secretsales.com/home-and-garden",
            "https://www.secretsales.com/sports",
            "https://www.secretsales.com/kids",
            "https://www.secretsales.com/brands",
            "https://www.secretsales.com/new-in",
            "https://www.secretsales.com/sale",
        ],
    ),
]

# ── Global settings ──────────────────────────────────────────────────────────
REPORT_DIR = "data/reports"   # daily report files saved here
