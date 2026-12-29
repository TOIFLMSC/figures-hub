"""Project the local library into a paged, read-only view. No URLs leave the PC."""

from contextlib import closing
from pathlib import Path
import json
import secrets
import sqlite3
import stat

import albums
import families
import my_collection
import storage
import sale_policy
from domain import norm, offer_channel, seller_display

PAGE = 24
FIELDS = (
    "name", "character", "franchise", "maker", "scale", "height_cm", "vendor",
    "price", "currency", "status", "condition", "total", "total_range", "deposit",
    "price_confidence", "deadline", "checked", "photo_scope",
)


def plain(value):
    return value if isinstance(value, (str, int, float)) else None


def photos(item):
    cache = item.get("gallery_cache", {})
    local = item.get("photos", [])
    remote = item.get("gallery_urls") or [item.get("image")]
    assigned = item.get("photo_scope") == "assigned"
    values = local if assigned else [*local, *remote, *cache.values()]
    for value in values:
        if not isinstance(value, str):
            continue
        name = cache.get(value, value).removeprefix("/api/media/")
        if albums.FILE.fullmatch(name):
            yield name


class Library:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.folder = self.path.parent

    def snapshot(self):
        # Read a consistent set of rows quickly, then release the read transaction.
        uri = self.path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            collection = my_collection.report(db)
            redirects = families.redirect_map(db)
            metadata = dict(db.execute("""
                SELECT key,value FROM metadata WHERE key GLOB 'photo-assignment:*'
                OR key GLOB 'owner-family-presentation:*' OR key GLOB 'owner-variant-label:*'
            """))
            rows = db.execute("""
                SELECT e.key,e.favorite,e.manual,l.lot,l.value,l.checked,a.files,
                       m.family,m.variant,f.name AS title,matched.lot IS NOT NULL AS matched
                FROM listings l JOIN editions e ON e.key=l.edition
                LEFT JOIN albums a ON a.lot=l.lot
                LEFT JOIN family_members m ON m.edition=e.key
                LEFT JOIN figure_families f ON f.id=m.family
                LEFT JOIN (SELECT DISTINCT lot FROM matches) matched ON matched.lot=l.lot
                ORDER BY e.rowid DESC,l.rowid DESC
            """).fetchall()

        excluded = albums.promotional_frames(self.folder)
        grouped = {}
        publications = []
        for row in rows:
            item = json.loads(row["value"])
            if not sale_policy.supported(item):
                continue
            family = row["family"] or row["key"]
            item["family_id"] = redirects.get(family, family)
            item["variant_id"] = row["variant"] or row["key"]
            item["checked"] = row["checked"]
            item["photos"] = ["/api/media/" + name for name in json.loads(row["files"] or "[]")]
            item["photos"] = albums.clean_product_gallery(item, item["photos"], excluded)
            grouped.setdefault(row["key"], []).append((row, item))
            publications.append(item)
        storage.annotate_source_photos(publications)
        cards = {}
        for entries in grouped.values():
            first, model = entries[0]
            family = model["family_id"]
            display = json.loads(metadata.get("owner-family-presentation:" + family, "{}"))
            card = cards.setdefault(family, {
                "title": display.get("title") or first["title"] or model["name"],
                "favorite": False, "collection": collection.get(family, {}).get("status"),
                "offers": [], "photos": [], "archived": True,
            })
            card["favorite"] |= bool(first["favorite"])
            visible = [pair for pair in entries if first["manual"] or first["favorite"] or pair[0]["matched"]]
            card["archived"] &= not visible
            label = json.loads(metadata.get("owner-variant-label:" + first["key"], "null"))
            for row, item in visible or entries:
                if item.get("photo_scope") == "shared":
                    selected = json.loads(metadata.get("photo-assignment:" + row["lot"], "[]"))
                    frames = storage.assignment_frames(item, item["photos"], selected)
                    confirmed = [v for v in frames if v in selected]
                    if confirmed:
                        item.update(photo_scope="assigned", photos=confirmed)
                offer = {key: plain(item.get(key)) for key in FIELDS}
                url = item.get("url", "")
                offer["vendor"] = seller_display(url, item.get("vendor") or offer_channel(url))
                offer["variant"] = label or item.get("variant")
                bounds = item.get("total_range")
                if isinstance(bounds, list) and len(bounds) == 2:
                    offer["total_range"] = [plain(n) for n in bounds]
                offer["photos"] = list(dict.fromkeys(photos(item)))
                card["photos"].extend(offer["photos"])
                card["offers"].append(offer)
        for family, card in cards.items():
            display = json.loads(metadata.get("owner-family-presentation:" + family, "{}"))
            cover = display.get("cover")
            if cover in card["photos"]:
                card["photos"].insert(0, cover)
        return list(cards.values())

    def read(self, name):
        if not albums.FILE.fullmatch(name):
            return None
        base = self.folder / "media"
        file = base / name
        try:
            for path in (base, file):
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    return None
            if file.resolve() != file or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            if name in albums.promotional_frames(self.folder):
                return None
            return albums.cached(self.folder, name)
        except OSError:
            return None


def page(cards, query, favorite, collection, offset, grants):
    words = norm(query).split()
    matches = []
    for card in cards:
        if favorite and not card["favorite"] or collection and not card["collection"]:
            continue
        if words:
            text = [card["title"]]
            for offer in card["offers"]:
                text.extend(offer.get(k) or "" for k in (
                    "name", "variant", "character", "franchise", "maker", "vendor", "scale"
                ))
            haystack = norm(" ".join(text))
            if not all(word in haystack for word in words):
                continue
        matches.append(card)
    result = []
    for card in matches[offset:offset + PAGE]:
        ids = {name: grants.setdefault(name, secrets.token_hex(16)) for name in card["photos"]}
        offers = [dict(o, photos=[ids[n] for n in o["photos"]]) for o in card["offers"]]
        result.append(dict(card, offers=offers, photos=list(ids.values())))
    return {"cards": result, "total": len(matches), "next": offset + len(result)}
