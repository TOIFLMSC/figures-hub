"""An allowlist for discovery and manual checks. No network access on page load."""
from typing import NamedTuple
from urllib.parse import urlencode


# Shipping hints only. A route, payment method and price need separate verification.
ROUTES = ("Бандеролька", "Добропост")


class _Market(NamedTuple):
    id: str
    label: str
    host: str
    group: str

    @property
    def domain(self):
        return self.host.removeprefix("www.")

    def link(self, query):
        home = "https://" + self.host
        if not query:
            return home + "/"
        if self.id == "amiami":
            return home + "/eng/search/list/?" + urlencode({"s_keywords": query})
        if self.id == "mercari":
            return home + "/search?" + urlencode({"keyword": query})
        # Avoid guessing search paths for sites with dynamic or gated storefronts.
        return "https://www.google.com/search?" + urlencode({"q": f"site:{self.domain} {query}"})


_MARKETS = (
    _Market("ozon", "Ozon", "www.ozon.ru", "Россия"),
    _Market("wb", "Wildberries", "www.wildberries.ru", "Россия"),
    _Market("yandex", "Яндекс Маркет", "market.yandex.ru", "Россия"),
    _Market("avito", "Авито", "www.avito.ru", "Россия"),
    _Market("amiami", "AmiAmi", "www.amiami.com", "Япония"),
    _Market("hobbysearch", "HobbySearch", "www.1999.co.jp", "Япония"),
    _Market("solaris", "Solaris Japan", "solarisjapan.com", "Япония"),
    _Market("mercari", "Mercari", "jp.mercari.com", "Япония"),
    _Market("mandarake", "Mandarake", "order.mandarake.co.jp", "Япония"),
    _Market("yahoo", "Yahoo! Auctions Japan", "auctions.yahoo.co.jp", "Япония"),
    _Market("taobao", "Taobao", "www.taobao.com", "Китай"),
    _Market("xianyu", "Xianyu · 闲鱼", "www.goofish.com", "Китай"),
    _Market("goodsmile", "Good Smile Company", "www.goodsmile.com", "Производители"),
    _Market("alter", "ALTER", "www.alter-web.jp", "Производители"),
    _Market("kotobukiya", "Kotobukiya", "www.kotobukiya.co.jp", "Производители"),
    _Market("prime1", "Prime 1 Studio", "www.prime1studio.com", "Resin"),
    _Market("figurama", "Figurama Collectors", "figurama-collectors.com", "Resin"),
    _Market("figureart", "FigureArt Store", "www.figureart.store", "Resin"),
)


def catalog(query: str) -> list[dict[str, str]]:
    """Return manual search links or site homepages when no query is entered."""
    return [dict(id=m.id, label=m.label, domain=m.domain, group=m.group, url=m.link(query.strip()))
            for m in _MARKETS]


def selection(ids: list[str], query: str) -> tuple[list[str], list[str]]:
    """Return allowed domains in catalogue order. An empty list opts into all sources."""
    if not isinstance(ids, (list, tuple)) or any(not isinstance(i, str) for i in ids):
        raise ValueError("Нужен список площадок.")
    selected = set(ids)
    entries = [m for m in _MARKETS if not selected or m.id in selected]
    if selected and len(entries) != len(selected):
        raise ValueError("Неизвестная площадка. Обновите список источников.")
    foreign = any(m.group in ("Япония", "Китай", "Resin") for m in entries)
    return [m.domain for m in entries], list(ROUTES) if foreign else []
