"""Offline checks for preserving and selecting both Notino country routes."""
import ast
import logging
import os
from pathlib import Path
import random
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, quote, urlencode, unquote, urlparse, urlsplit, urlunsplit

from config.pages_config import PAGES, _affiliate_seed, resolve_page_names
from src.proxy_health import ProxyConnectionRetry


class BeautyCountryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "tasks/affiliate_click_task.py"
        tree = ast.parse(path.read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name == "AffiliateClickTask")
        names = {"_collect_affiliate_links", "_canonicalize_affiliate_url",
                 "_build_affiliate_from_seed", "_rewrite_it_kelkoo_to_fr",
                 "_expected_merchant_domain", "_click_links"}
        methods = [n for n in cls.body if getattr(n, "name", "") in names]
        # Execute URL/selection methods only: no browser launch, proxy import or traffic.
        namespace = dict(globals(), ElementHandle=object,
                         logger=logging.getLogger(__name__), _RESIDENTIAL_POOL=[],
                         CaptchaProxyRetry=type("CaptchaProxyRetry", (Exception,), {}),
                         HB=SimpleNamespace(delay=AsyncMock()))
        exec(compile(ast.fix_missing_locations(ast.Module(body=methods, type_ignores=[])),
                     str(path), "exec"), namespace)
        methods_class = type("URLMethods", (), {name: namespace[name] for name in names})
        self.task = methods_class()
        self.task._cfg = next(p for p in PAGES if p.name == "beautyge")
        self.task.settings = SimpleNamespace(
            affiliate_id="default-id", affiliate_origin_referer="default-origin",
            affiliate_traffic_type="default-traffic", affiliate_sub_id="default-sub",
            luggage_clicks_min=1, luggage_clicks_max=1,
        )
        self.task._failures = []

    def link(self, country, merchant):
        return _affiliate_seed(country, merchant)

    async def collect(self, urls):
        elements = [SimpleNamespace(get_attribute=AsyncMock(return_value=u)) for u in urls]
        self.task.page = SimpleNamespace(query_selector_all=AsyncMock(return_value=elements))
        return await self.task._collect_affiliate_links()

    def test_german_product_and_country_are_preserved(self):
        merchant = "https://www.notino.de/search.asp?exps=perfume+brand&sort=price"
        url = self.task._canonicalize_affiliate_url(self.link("de", merchant))
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(urlsplit(url).hostname, "de-go.kelkoogroup.net")
        self.assertEqual(query["country"], ["de"])
        self.assertEqual(query["merchantUrl"], [merchant])
        self.assertEqual(query["id"], [self.task._cfg.affiliate_id])
        self.assertEqual(query["originReferer"], ["driprated"])
        self.assertEqual(query["publisherTrafficType"], ["Price comparison"])
        self.assertEqual(query["publisherSubId"], ["default-sub"])

    async def test_germany_retains_only_german_product_links(self):
        urls = [self.link("de", f"https://www.notino.de/search.asp?exps=item{i}")
                for i in range(10)]
        links = await self.collect(urls)
        self.assertEqual(len(links), 10)
        self.assertTrue(all(urlsplit(u).hostname == "de-go.kelkoogroup.net" for u, _ in links))
        self.assertTrue(all(el is not None for _, el in links))

    async def test_published_country_links_are_selected_independently(self):
        urls = [self.link("de", "https://www.notino.de/product/"),
                self.link("uk", "https://www.notino.co.uk/product/")]
        for name, host in (("beautyge", "de-go.kelkoogroup.net"),
                           ("beautyuk", "uk-go.kelkoogroup.net")):
            with self.subTest(name=name):
                self.task._cfg = next(p for p in PAGES if p.name == name)
                links = await self.collect(urls)
                self.assertEqual(len(links), 1)
                self.assertEqual(urlsplit(links[0][0]).hostname, host)
                self.assertIsNotNone(links[0][1])

    async def test_uk_uses_uk_fallback_when_page_contains_only_german_links(self):
        self.task._cfg = next(p for p in PAGES if p.name == "beautyuk")
        links = await self.collect([self.link("de", "https://www.notino.de/product/")])
        self.assertEqual(len(links), 6)
        self.assertEqual(urlsplit(links[0][0]).hostname, "uk-go.kelkoogroup.net")
        self.assertEqual(parse_qs(urlsplit(links[0][0]).query)["merchantUrl"],
                         ["https://www.notino.co.uk"])
        self.assertIsNone(links[0][1])

    async def test_empty_page_uses_only_the_selected_country_fallback(self):
        for name, domain in (("beautyuk", "notino.co.uk"), ("beautyge", "notino.de")):
            with self.subTest(name=name):
                self.task._cfg = next(p for p in PAGES if p.name == name)
                links = await self.collect([])
                self.assertEqual(len(links), len(self.task._cfg.synthetic_merchant_urls))
                self.assertEqual(parse_qs(urlsplit(links[0][0]).query)["merchantUrl"],
                                 ["https://www." + domain])
                self.assertIsNone(links[0][1])

    async def test_click_selection_stays_within_requested_country(self):
        urls = [self.link("de", "https://www.notino.de/product/"),
                self.link("uk", "https://www.notino.co.uk/product/")]
        for name, host in (("beautyge", "de-go.kelkoogroup.net"),
                           ("beautyuk", "uk-go.kelkoogroup.net")):
            with self.subTest(name=name):
                self.task._cfg = next(p for p in PAGES if p.name == name)
                self.task._click_one_affiliate = AsyncMock()
                await self.task._click_links(await self.collect(urls))
                self.task._click_one_affiliate.assert_awaited_once()
                href = self.task._click_one_affiliate.await_args.args[1]
                self.assertEqual(urlsplit(href).hostname, host)

    def test_confirmation_uses_selected_country(self):
        for name, country, domain in (("beautyuk", "uk", "notino.co.uk"),
                                      ("beautyge", "de", "notino.de")):
            with self.subTest(name=name):
                self.task._cfg = next(p for p in PAGES if p.name == name)
                self.assertEqual(self.task._expected_merchant_domain(
                    self.link(country, "https://www." + domain + "/product/")), domain)

    async def test_wrong_country_merchant_is_rejected_even_on_matching_kelkoo_host(self):
        self.task._cfg = next(p for p in PAGES if p.name == "beautyuk")
        wrong = self.link("uk", "https://www.notino.de/product/")
        self.assertIsNone(self.task._canonicalize_affiliate_url(wrong))
        links = await self.collect([wrong])
        self.assertEqual(len(links), 6)
        self.assertEqual(parse_qs(urlsplit(links[0][0]).query)["merchantUrl"],
                         ["https://www.notino.co.uk"])
        self.assertIsNone(self.task._canonicalize_affiliate_url(
            self.link("uk", "https://notino.co.uk.example.com/product/")))

    def test_other_country_redirect_host_is_not_rewritten(self):
        self.assertIsNone(self.task._canonicalize_affiliate_url(
            self.link("uk", "https://www.notino.co.uk/product/")))

    async def test_kitchen_keeps_existing_country_filter(self):
        self.task._cfg = next(p for p in PAGES if p.name == "kitchen")
        links = await self.collect([
            self.link("de", "https://www.notino.de/product/"),
            self.link("uk", "https://www.hartsofstur.com/brands/sage.html"),
        ])
        self.assertEqual(len(links), 1)
        query = parse_qs(urlsplit(links[0][0]).query)
        self.assertEqual(query["country"], ["uk"])
        self.assertEqual(query["merchantUrl"], ["https://www.hartsofstur.com/brands/sage.html"])

    async def test_garden_fr_still_rewrites_it_links(self):
        self.task._cfg = next(p for p in PAGES if p.name == "gardenfr")
        links = await self.collect([
            self.link("it", "https://www.agrieuro.com/robots-tondeuses-c-59.html"),
        ])
        self.assertEqual(len(links), 1)
        self.assertEqual(urlsplit(links[0][0]).hostname, "fr-go.kelkoogroup.net")
        self.assertEqual(parse_qs(urlsplit(links[0][0]).query)["merchantUrl"],
                         ["https://www.agrieuro.fr/robots-tondeuses-c-59.html"])

    async def test_pharmicauk_uses_global_sub_id_and_six_distinct_targets(self):
        self.task._cfg = next(p for p in PAGES if p.name == "pharmicauk")
        links = await self.collect([])
        self.assertTrue(self.task._cfg.enabled)
        self.assertTrue(self.task._cfg.synthetic_only)
        self.assertEqual(self.task._cfg.sessions_per_batch, 3)
        self.assertEqual(len(links), 6)
        url, element = links[0]
        self.assertIsNone(element)
        self.assertEqual(urlsplit(url).hostname, "uk-go.kelkoogroup.net")
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query, {
            "country": ["uk"],
            "id": ["b760696e-ce68-47a8-92fa-df195c16907b"],
            "merchantUrl": ["https://www.pharmica.co.uk"],
            "originReferer": ["driprated"],
            "publisherSubId": ["default-sub"],
        })
        self.assertEqual(self.task._expected_merchant_domain(url), "pharmica.co.uk")

    async def test_short_routes_follow_global_four_to_six_link_budget(self):
        self.task.settings.luggage_clicks_min = 4
        self.task.settings.luggage_clicks_max = 6
        for name in ("beautyuk", "pharmicauk", "aliexpressuk"):
            with self.subTest(name=name):
                self.task._cfg = next(p for p in PAGES if p.name == name)
                self.task._click_one_affiliate = AsyncMock()
                links = await self.collect([])
                await self.task._click_links(links)
                calls = self.task._click_one_affiliate.await_args_list
                self.assertGreaterEqual(len(calls), 4)
                self.assertLessEqual(len(calls), 6)
                self.assertEqual(len({c.args[1] for c in calls}), len(calls))
                self.assertEqual(self.task._cfg.sessions_per_batch, 3)

    def test_every_route_uses_settings_sub_id_instead_of_published_value(self):
        for cfg in PAGES:
            with self.subTest(page=cfg.name):
                self.task._cfg = cfg
                query = parse_qs(urlsplit(cfg.seed_affiliate_url).query)
                query["publisherSubId"] = ["old-published-value"]
                source = urlunsplit(urlsplit(cfg.seed_affiliate_url)._replace(
                    query=urlencode(query, doseq=True)))
                url = self.task._canonicalize_affiliate_url(source)
                self.assertEqual(parse_qs(urlsplit(url).query)["publisherSubId"], ["default-sub"])

    def test_seed_uses_current_environment_sub_id(self):
        with patch.dict(os.environ, {"KELKOO_PUBLISHER_SUB_ID": "another-sub-id"}):
            url = _affiliate_seed("uk", "https://www.wayfair.co.uk")
        self.assertEqual(parse_qs(urlsplit(url).query)["publisherSubId"], ["another-sub-id"])

    async def test_aliexpressuk_keeps_provided_merchant_and_content_traffic(self):
        self.task._cfg = next(p for p in PAGES if p.name == "aliexpressuk")
        links = await self.collect([])
        self.assertTrue(self.task._cfg.synthetic_only)
        self.assertEqual(self.task._cfg.sessions_per_batch, 3)
        query = parse_qs(urlsplit(links[0][0]).query)
        self.assertEqual(query["merchantUrl"], ["https://aliexpress.com"])
        self.assertEqual(query["publisherTrafficType"], ["Content"])
        self.assertEqual(query["publisherSubId"], ["default-sub"])
        self.assertEqual(self.task._expected_merchant_domain(links[0][0]), "aliexpress.com")

    def test_furniture_already_targets_wayfair(self):
        cfg = next(p for p in PAGES if p.name == "furniture")
        self.assertEqual(cfg.confirm_domain, "wayfair.co.uk")
        self.assertEqual(cfg.kelkoo_domain, "uk-go.kelkoogroup.net")
        self.assertEqual(parse_qs(urlsplit(cfg.seed_affiliate_url).query)["merchantUrl"],
                         ["https://www.wayfair.co.uk/"])

    def test_unspecified_traffic_type_still_inherits_global_value(self):
        self.task._cfg = next(p for p in PAGES if p.name == "kitchen")
        url = self.task._canonicalize_affiliate_url(
            self.link("uk", "https://www.hartsofstur.com/"))
        self.assertEqual(parse_qs(urlsplit(url).query)["publisherTrafficType"], ["default-traffic"])


class PageSelectionTests(unittest.TestCase):
    def test_legacy_beauty_selects_both_countries(self):
        self.assertEqual(resolve_page_names(["beauty"]), ["beautyuk", "beautyge"])

    def test_explicit_country_is_independent(self):
        self.assertEqual(resolve_page_names(["beautyuk"]), ["beautyuk"])
        self.assertEqual(resolve_page_names(["beautyge"]), ["beautyge"])

    def test_both_countries_are_deduplicated(self):
        self.assertEqual(resolve_page_names(["beauty,beautyuk", "beautyge"]),
                         ["beautyuk", "beautyge"])

    def test_existing_aliases_keep_working(self):
        self.assertEqual(resolve_page_names(["garden_it,garden_fr", "secret sales"]),
                         ["gardenit", "gardenfr", "sales"])


if __name__ == "__main__":
    unittest.main()
