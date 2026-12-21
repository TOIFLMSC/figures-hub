from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

import markets


class TestMarkets(TestCase):
    def test_catalog_and_defaults(self):
        entries = markets.catalog("")
        self.assertEqual({row["group"] for row in entries},
                         {"Россия", "Япония", "Китай", "Производители", "Resin"})
        self.assertEqual(len({row["id"] for row in entries}), len(entries))
        for row in entries:
            self.assertEqual(set(row), {"id", "label", "group", "domain", "url"})
            self.assertEqual(urlsplit(row["url"]).scheme, "https")
            self.assertEqual(urlsplit(row["url"]).hostname.removeprefix("www."), row["domain"])
        domains, routes = markets.selection([], "")
        self.assertEqual(domains, [row["domain"] for row in entries])
        self.assertEqual(routes, ["Бандеролька", "Добропост"])

    def test_query_is_data_only(self):
        query = "Марин + 喜多川海夢 #1935 &url=https://example.org/?q=test"
        for row in markets.catalog(query):
            target = urlsplit(row["url"])
            self.assertEqual(target.scheme, "https")
            self.assertFalse(target.fragment)
            args = parse_qs(target.query)
            if target.hostname == "www.google.com":
                self.assertEqual(args, {"q": ["site:" + row["domain"] + " " + query]})
            else:
                self.assertEqual(target.hostname.removeprefix("www."), row["domain"])
                self.assertEqual(list(args.values()), [[query]])

    def test_selections_and_foreign_route_hints(self):
        domains, routes = markets.selection(["ozon", "ozon", "avito"], "Kaede")
        self.assertEqual(domains, ["ozon.ru", "avito.ru"])
        self.assertEqual(routes, [])
        domains, routes = markets.selection(["mercari", "taobao"], "Kaede")
        self.assertEqual(domains, ["jp.mercari.com", "taobao.com"])
        self.assertEqual(routes, list(markets.ROUTES))
        self.assertEqual(markets.selection(["alter"], "Kaede")[1], [])

    def test_unknown_id_never_falls_back_to_all_sites(self):
        for ids in [["ozon", "bad"], ["example.com"], ["https://example.org"], "ozon", None]:
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                markets.selection(ids, "")
