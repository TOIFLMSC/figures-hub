"""One library projection per app and database, independent of worker ticks."""
import hashlib
import marshal
import os
import secrets
from pathlib import Path
from threading import Lock, Thread

import albums
import comparisons
from domain import now
import exchange
import family_category
import forum
import nsfw_policy
import sfw_media
import parcel_reference
import storage
import stores
import tariffs


# Read through the caller's SQLite snapshot. Job progress, notification
# delivery, inbox leases and bot cursors are independent of the catalogue.
_TABLES = ("listings", "editions", "matches", "albums", "price_events", "family_members",
           "figure_families", "family_redirects", "family_aliases", "duplicate_feedback",
           "duplicate_review_answers", "duplicate_review_derived")
_PREFIXES = ("photo-assignment:", "photo-assignment-proof:", "preorder-bonus:", "owner-", "reviewed-reprint:",
             "photo-clarification:", "photo-history-warning:", "feed-composition-current:", "feed-composition-mixed:",
             "feed-composition-media:", "feed-composition:",
             "review-original-album:", "shared-gallery-owner:", "family-category-owner:",
             "nsfw:veto:", "nsfw:conflict:", "nsfw:feedback:", "nsfw:model-feedback:",
             "nsfw:source-", "sources:", "compare:", "bookari-live-photo:",
             "review-media:", "feed:latest:", "verified-single-gallery:", "verified-six-gallery:",
             "dispatch-album:", "manual-edition:", "edition:ambiguous:", "bulk-source:",
             "nsfw:review:", "review-batch-plan:", "review-batch-result:", "review-batch-revalidation:",
             "nsfw:model-batch-approved:", "pending-family-batch-result:", "pending-family-application:")
_QUERIES = [
    # Only feed warnings and the sources they affect can invalidate historical photo permissions.
    """SELECT id,json_extract(value,'$.gaps'),json_extract(value,'$.decisions') FROM records
       WHERE kind='jobs' AND json_extract(value,'$.kind')='feed'
       AND json_array_length(value,'$.gaps')>0 ORDER BY id""",
    "SELECT id,kind,value FROM records WHERE kind IN ('shops','interests','nsfw_reviews') ORDER BY id",
    "SELECT edition,owned,state FROM forum_inbox WHERE dismissed=0 AND (owned=1 OR state='Добавлено') ORDER BY id",
    "SELECT key,value FROM metadata WHERE key IN ('exchange:rates','parcel:references') OR "
    + " OR ".join(f"key GLOB '{prefix}*'" for prefix in _PREFIXES),
]


def _signature(c, folder):
    digest = hashlib.sha256()
    tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for sql in [f"SELECT * FROM {table}" for table in _TABLES if table in tables] + _QUERIES:
        digest.update(sql.encode())
        cursor = c.execute(sql)
        cursor.row_factory = None
        for row in cursor:
            digest.update(marshal.dumps(row, 2))
    digest.update(now()[:10].encode())
    digest.update(marshal.dumps(sorted(albums.promotional_frames(folder)), 2))
    # Editing a file in place need not change its directory timestamp.
    # Directory enumeration supplies file metadata without decoding originals.
    for name in (".fingerprints", ".detail-v1", ""):
        digest.update(marshal.dumps(name, 2))
        try:
            with os.scandir(folder / "media" / name) as entries:
                for entry in entries:
                    filename = entry.name.removesuffix(".json") if name == ".fingerprints" else entry.name
                    if albums.FILE.fullmatch(filename):
                        info = entry.stat(follow_symlinks=False)
                        digest.update(marshal.dumps((entry.name, info.st_mode, info.st_size,
                                                     info.st_mtime_ns, info.st_ctime_ns), 2))
        except FileNotFoundError:
            digest.update(b"missing")
        except OSError:
            # Incomplete metadata must not authorize reuse of an older snapshot.
            return None
    return digest.digest()


class Library(list):
    def __init__(self, rows):
        super().__init__(rows)
        self.generation = secrets.token_hex(16)


class Projection:
    def __init__(self, path, remote, *, category_actions=False):
        self.path = path
        self.folder = Path(path).parent
        self.remote = remote
        self.category_actions = category_actions
        self.lock = Lock()
        self.signature = self.value = None

    def prime(self, prepare=None):
        """Prepare the first catalogue in process memory, without creating grants."""
        def warm():
            try:
                with storage.db(self.path, read_only=True) as c:
                    shops = [{k: v for k, v in row.items() if k not in ("thread_id", "revision", "posts")}
                             for row in storage.rows(c, "shops")]
                    library, _, _ = self.read(c, shops, storage.meta(c, 'exchange:rates', {}),
                                              storage.meta(c, 'parcel:references', []))
                if prepare is not None:
                    prepare(library)
            except Exception as error:
                # The ordinary request will retry and report persistent failures.
                import logging
                logging.getLogger(__name__).warning("Library warmup failed (%s)", type(error).__name__)
        worker = Thread(target=warm, name="library-warmup", daemon=True)
        worker.start()
        return worker

    def read(self, c, shops, fx, parcels):
        with self.lock:
            signature = _signature(c, self.folder)
            if signature is not None and self.signature == signature:
                return self.value
            statuses = {}
            display_statuses = {}
            delivery = {}
            interests = storage.rows(c, 'interests')
            matches = family_category.matches(c, interests, statuses=statuses,
                                              display_statuses=display_statuses, delivery=delivery)
            category_links = display_statuses, matches
            library = Library(stores.describe_costs(storage.library(c, category_links=category_links), shops))
            library.category_statuses = statuses
            library.category_versions = {}
            ordinary = {q['id'] for q in interests if q.get('sfw_only')}
            library.sfw_media = sfw_media.urls(c, [d for g in library for d in g['offers']
                                                   if ordinary.intersection(d['matches'])], folder=self.folder)
            if self.category_actions and any(family_category.is_nsfw(q) for q in interests):
                visible = {item['lot'] for group in library for item in group['offers']
                           if not item.get('source_superseded') and item['lot'] in statuses}
                library.category_versions = nsfw_policy.decision_versions(c, lots=visible)
            for group in library:
                for item in group["offers"]:
                    exchange.describe(item, fx)
                    parcel_reference.attach(item, parcels)
                    item["parcel_examples"] = parcel_reference.comparable(item, parcels)
                    if item.get("parcel_reference") or item.get("parcel_examples"):
                        item["costs"] = tariffs.describe(item, shops)
                    # gallery.js compares fingerprints only for frames without a photo ID.
                    ids = item.get("photo_ids", {})
                    item["photo_fingerprints"] = {u: fp for u, fp in item.get("photo_fingerprints", {}).items()
                                                  if not ids.get(u)}
            coverage = comparisons.describe(c, library, compact=self.remote)
            routing = forum.report_routes(c, category_links=(statuses, delivery)) if forum.config(c) else None
            self.value = (library, coverage, routing)
            self.signature = signature
            return self.value
