"""Owner attribution for a single source revision, independent of the comparison journal.

The stored labels are scoped to the lot, commercial identity, source revision and
set of original files. They never replace an existing owner selection or count
as a control answer. Only character frames establish portrait attribution.

POST /api/photos accepts {case_id, revision, labels: {filename: label}} for
the currently shown frames. The server resolves the lot in the same SQLite
write transaction. Only the separate comparison POST can close the case.
Unresolved cases wait for independent evidence without asking the same question.
"""
from collections import defaultdict
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import albums
import collection_sources
from domain import digest, norm, now
import edition_checks
import feed_composition
import feed_queue
import historical_photos
import nsfw_policy
import review_media
import sale_policy
import sfw_media
import storage
from duplicate_review_pilot import bundle_contains_single, pilot_signature


LABELS = {'character': 'Персонаж', 'accessory': 'Элемент комплектации',
          'shared': 'Совместное', 'other': 'Другой товар',
          'ad': 'Реклама', 'unsure': 'Не уверен'}
ADVICE = {'character': 'этот персонаж', 'shared': 'совместное фото',
          'other': 'другой персонаж', 'ad': 'реклама', 'unsure': 'не уверен'}
CHANGED = 'Состав публикации или привязка фото изменились. Обновите сверку.'
PROTECTED = 'Показ исходной публикации или её кадров ограничен.'
MISSING = 'Нет доступных кадров для уточнения. Нужно восстановить исходный альбом.'
UNRESOLVED = 'Принадлежность кадров не подтверждена. Нужны независимые сведения о товаре.'
VERSIONS = 'У предложений одного поста разные редакции или состав альбома. Требуется проверка источника.'


def _name(item, value):
    value = (item.get('gallery_cache') or {}).get(value, value)
    return str(value).removeprefix('/api/media/').removeprefix('file:')


def _public(url):
    if albums.POST.fullmatch(url):
        return True
    if re.fullmatch(r'https://vk\.(?:ru|com)/wall-\d+_\d+', url):
        return True
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        return (parsed.scheme == 'https' and not parsed.username and not parsed.port
                and not parsed.query and not parsed.fragment
                and re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z]{2,}', host)
                and not host.endswith(('t.me', 'telegram.me', 'vk.ru', 'vk.com', '.local', '.internal')))
    except ValueError:
        return False


def _blocked(c, item, rule, *, category=False):
    url = item['url']
    owner = storage.meta(c, 'shared-gallery-owner:' + digest(url), {})
    key = nsfw_policy.identity(item)
    return (not _public(url) or not collection_sources.allows(rule, item)
            or (not category and not sale_policy.supported(item)) or sale_policy.source_disabled(c, url)
            or sale_policy.bulk_excluded_item(c, item)
            or any(item.get(k) for k in ('private', 'source_private', 'restricted', 'age_restricted',
                                         'source_restricted', 'source_superseded', 'source_replaced',
                                         'identity_ambiguous', 'source_disabled', 'source_non_sale'))
            or owner.get('outside_interest') or owner.get('category') == 'excluded'
            or owner.get('grouping') == 'distinct'
            or nsfw_policy.explicit_age_conflict(item)
            or nsfw_policy.explicit_age_conflict({'nsfw_reason': storage.meta(c, 'nsfw:feedback:'+key, {}).get('reason')})
            or storage.meta(c, 'nsfw:veto:' + key)
            or (not category and storage.meta(c, 'nsfw:conflict:' + key)))


def _restricted(c, item, context):
    return bool(context.get('restricted_count') or (context and not item.get('source_fingerprint'))
                or (feed_composition.mixed_media(c, item) and not context)
                or (not context and storage.meta(c, feed_composition._context_key(item['url']))))


def _history_warning(c, item):
    fingerprint = item.get('source_fingerprint')
    values = (fingerprint,) if fingerprint else (None, '')
    return any(storage.meta(c, 'photo-history-warning:' + digest(item['url'], value)) for value in values)


def _history_hold(c, item, context, warnings):
    if context or item.get('photo_scope') != 'shared':
        return False
    url = item['url']
    if not _history_warning(c, item):
        if warnings is None:
            warnings = historical_photos.warnings_by_url(c)
        if url not in warnings:
            return False
    return c.execute("""SELECT count(*) FROM listings WHERE json_extract(value,'$.url')=?""",
                     (url,)).fetchone()[0] <= 1


def blocked_category(c, row, *, warnings=None):
    """An old category card may still refer to a restricted original album."""
    rule = collection_sources.policy(c)
    if _review_age(c, row):
        return True
    for item in row.get('items', [row['item']]):
        context = feed_composition.review_context(c, item['url'], source_fingerprint=item.get('source_fingerprint'))
        if (_blocked(c, item, rule, category=True) or _restricted(c, item, context or {})
                or _history_hold(c, item, context, warnings)):
            return True
    return False


def _review_age(c, row):
    try:
        nsfw_policy._check_age(c, dict(row, key=row.get('key') or nsfw_policy.identity(row['item'])), '')
    except ValueError:
        return True
    return False


def _files(c, item, local):
    originals = feed_composition.source_album(c, item['url'], source_fingerprint=item.get('source_fingerprint'))
    if originals or feed_composition.mixed_media(c, item):
        return list(dict.fromkeys(originals))
    urls = item.get('gallery_urls') or []
    cached = review_media.cached_files(c, item) if all(isinstance(v, str) for v in urls) else []
    values = [*local, *cached, *urls,
              item.get('image', ''), *(item.get('gallery_cache') or {}).values()]
    return list(dict.fromkeys(name for value in values if albums.FILE.fullmatch(name := _name(item, value))))


@dataclass
class Album:
    key: str
    item: dict
    files: list
    context: dict
    mixed: bool
    protected: bool
    owner: set
    common: set
    revision: str
    answer: dict
    shown: list
    assigned: set
    choices: list
    ownership: tuple
    conflict: bool = False
    legacy: bool = False
    version_conflict: bool = False
    cast: tuple = ()
    named_cast: tuple = ()
    accessories: set = field(default_factory=set)

    @property
    def lot(self):
        return self.item['lot']

    @property
    def journal_key(self):
        return 'photo-clarification:' + self.revision

    @property
    def proof(self):
        return (self.revision, self.protected, self.mixed, self.ownership, self.legacy, sorted(self.shown),
                sorted(self.assigned), sorted(self.common), sorted(self.choices),
                self.answer.get('labels'), self.conflict)


def _versions(rows):
    """A pre-fingerprint row can share a cache, never confer ownership on a frame."""
    fingerprints = {item.get('source_fingerprint') or '' for _, item in rows}
    if len(fingerprints) == 1:
        return False, False
    if len(fingerprints) != 2 or '' not in fingerprints:
        return False, True
    files = json.loads(rows[0][0]['files'] or '[]')
    if not files or len(set(files)) != len(files) or not all(albums.FILE.fullmatch(n) for n in files):
        return False, True
    matches = all(json.loads(row['files'] or '[]') == files and
                  item.get('source_photo_count') in (0, None, len(files)) for row, item in rows)
    return matches, not matches


def _restricted_reports(c, posts):
    """A failed retry may veto the old album without changing its text or feed revision."""
    restricted = set()
    for value, in c.execute("""SELECT value FROM metadata WHERE key GLOB 'feed-composition:*'
            AND json_extract(value,'$.url') IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(posts)),)):
        report = json.loads(value)
        if not feed_composition.has_category_restriction(report):
            continue
        url = report['url']
        latest = storage.meta(c, feed_queue.latest_key(report))
        if (latest == report.get('fingerprint') if latest is not None else
                any(item.get('source_fingerprint') == report.get('source_fingerprint') for _, item in posts[url])):
            restricted.add(url)
    return restricted


def _reviews_for_posts(c, posts, categories):
    if categories is not None:
        for _, review in categories.records:
            if any(item.get('url') in posts for item in review.get('items', [review['item']])):
                yield review
        return
    for value, in c.execute("""SELECT value FROM records WHERE kind='nsfw_reviews' AND
            EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(records.value,'$.items'),
                    json_array(json_extract(records.value,'$.item')))) AS offer
                WHERE json_extract(offer.value,'$.url') IN (SELECT value FROM json_each(?)))""",
            (json.dumps(sorted(posts)),)):
        yield json.loads(value)


class Projection:
    """Read only the editions in this review and the other rows of their source posts."""
    def __init__(self, c, keys, *, warnings=None, reserved=None, categories=None):
        self.connection = c
        self._categories = categories
        self.by_key = defaultdict(list)
        self.by_lot = {}
        self.excluded = {}
        self._attachments = {}
        self._posts = {}
        self._legacy_names = set()
        self._legacy_permissions = None
        self._warnings = warnings
        if not keys:
            return
        if reserved is None:
            from photo_attribution import family_accessories
            reserved = family_accessories(c)
        folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
        hidden = albums.promotional_frames(folder)
        rule = collection_sources.policy(c)
        posts = defaultdict(list)
        for row in c.execute('''SELECT l.edition,l.value,a.files,m.family,m.variant,m.manual
            FROM listings l LEFT JOIN albums a USING(lot) LEFT JOIN family_members m USING(edition)
            WHERE json_extract(l.value,'$.url') IN (
              SELECT json_extract(value,'$.url') FROM listings WHERE edition IN (SELECT value FROM json_each(?)))
            ORDER BY l.lot''', (json.dumps(sorted(keys)),)):
            item = json.loads(row['value'])
            posts[item['url']].append((row, item))
        # A filtered sibling can survive only in the historical review journal.
        restricted = _restricted_reports(c, posts)
        for review in _reviews_for_posts(c, posts, categories):
            age = _review_age(c, review)
            for item in review.get('items', [review['item']]):
                if _blocked(c, item, rule, category=True) or age:
                    restricted.add(item['url'])
        for url, rows in posts.items():
            blocked = url in restricted or any(_blocked(c, item, rule) for _, item in rows)
            old_row, version_conflict = _versions(rows)
            blocked |= version_conflict
            siblings = []
            for row, item in rows:
                lot = item['lot']
                fingerprint = item.get('source_fingerprint')
                legacy = old_row and not fingerprint
                context = feed_composition.review_context(c, url, source_fingerprint=fingerprint) or {}
                mixed = bool(context or item.get('photo_scope') == 'shared' or len(rows) > 1)
                protected = bool(blocked or _restricted(c, item, context))
                local = json.loads(row['files'] or '[]')
                self._attachments[lot] = local
                files = _files(c, item, local)
                order = storage.meta(c, 'owner-gallery-order:' + lot, {})
                selected = storage.meta(c, 'photo-assignment:' + lot, [])
                binding = storage.meta(c, 'photo-assignment-proof:' + lot)
                owner = {_name(item, v) for v in selected}
                common = {_name(item, v) for v in order.get('shared', [])}
                scope = storage.meta(c, 'owner-photo-scope:' + lot, {})
                identity = {k: item.get(k) for k in ('lot', 'url', 'source_url', 'shop_id', 'name', 'maker',
                    'character', 'franchise', 'variant', 'jan', 'scale', 'height_cm', 'source_fingerprint',
                    'source_photo_count', 'photo_scope', 'nsfw_status', 'nsfw', 'evidence', 'image',
                    'production', 'model_family')}
                # The original mixed album is authoritative even if a legacy attachment survives.
                attachment = [] if feed_composition.mixed_media(c, item) else sorted(set(local))
                revision = pilot_signature([identity, row['edition'], row['family'], row['variant'], row['manual'],
                    review_media.feed_version(c, item), context, sorted(files), attachment,
                    sorted(set(item.get('gallery_urls', []))), item.get('gallery_cache') or {}])
                answer = storage.meta(c, 'photo-clarification:' + revision, {})
                conflict = bool(owner & common or (order and order.get('url') != url)
                                or not (owner | common) <= set(files)
                                or (not binding and any(not v.startswith('/api/media/') and
                                                        not albums.FILE.fullmatch(v) for v in selected))
                                or (binding and binding != sfw_media._binding(c, item, selected, local)))
                if (len(rows) == 1 and not context and item.get('photo_scope') == 'shared'
                        and not protected and not (owner and binding and not conflict)
                        and not any(v == 'character' for v in answer.get('labels', {}).values())):
                    if warnings is None:
                        warnings = historical_photos.warnings_by_url(c)
                    protected = _history_hold(c, item, context, warnings)
                shown = [] if protected or legacy else [name for name in files
                                                         if name not in hidden and albums.usable(folder, name)]
                album = Album(row['edition'], item, files, context, mixed, protected, owner, common,
                              revision, answer, shown, set(), [], (sorted(selected), order, binding, scope),
                              conflict, legacy, version_conflict)
                self.by_lot[lot] = album
                self.by_key[album.key].append(album)
                hidden_accessories = reserved.get(row['family'], set()).intersection(files)
                if hidden_accessories:
                    self.excluded[lot] = hidden_accessories
                siblings.append(album)
            # The full cast is part of existing advice keys, including empty labels.
            cast = tuple(sorted({str(a.item.get('character') or '') for a in siblings}))
            named_cast = tuple(sorted({a.item['character'] for a in siblings if _named_character(a.item)}))
            for album in siblings:
                album.cast = cast
                album.named_cast = named_cast
            self._assign(siblings)
            self._posts[url] = siblings
            if old_row and not any(a.protected or a.conflict for a in siblings):
                selected = {a.legacy for a in siblings if a.key in keys}
                if selected == {False, True}:
                    self._legacy_names.update(self._attachments[siblings[0].lot])
        self._warnings = warnings

    def visible(self, album):
        """Filter copies in the same family without changing the original album or its journal key."""
        excluded = self.excluded.get(album.lot)
        if not excluded:
            return album
        return replace(album, shown=[n for n in album.shown if n not in excluded or n in album.accessories],
                       choices=[n for n in album.choices if n not in excluded],
                       assigned=album.assigned - excluded, common=album.common - excluded)

    @staticmethod
    def _assign(siblings):
        """Other lots' positive labels and shared covers cannot become a new portrait."""
        shared = set().union(*(a.common | {n for n, v in a.answer.get('labels', {}).items() if v == 'shared'}
                               for a in siblings))
        for album in siblings:
            labels = album.answer.get('labels', {})
            others = set().union(*(other.owner | {n for n, v in other.answer.get('labels', {}).items()
                                                  if v in ('character', 'accessory')}
                                   for other in siblings if other is not album))
            assigned = album.owner | {n for n, value in labels.items() if value == 'character'}
            accessories = {n for n, value in labels.items() if value == 'accessory'}
            album.conflict |= bool((assigned | accessories) & (shared | others)
                                   or any(name in labels and labels[name] != 'character' for name in album.owner))
            album.common = shared & set(album.shown)
            album.assigned = assigned & set(album.shown) - shared - others
            if accessories and album.answer.get('ownership') == pilot_signature(album.ownership):
                album.accessories = accessories & set(album.shown) - shared - others
            album.choices = [name for name in album.shown
                             if name not in shared | others | assigned and name not in labels]


def confirmed(c, item, files):
    """None means no current clarification. An empty list is a deliberate exclusion."""
    if not c.execute("""SELECT 1 FROM metadata WHERE key GLOB 'photo-clarification:*'
                     AND json_extract(value,'$.lot')=? LIMIT 1""", (item['lot'],)).fetchone():
        return None
    projection = Projection(c, {item['key']})
    album = projection.by_lot.get(item['lot'])
    if not album or not album.answer:
        return None
    if (album.conflict or album.protected or album.item['url'] != item['url']
            or album.item.get('source_fingerprint') != item.get('source_fingerprint')):
        return []
    album = projection.visible(album)
    allowed = {_name(item, v) for v in files}
    return ['/api/media/' + n for n in album.shown if n in album.assigned & allowed]


def _image_suffixes(names):
    return re.compile('|'.join(sorted({re.escape(name[64:]) for name in names})))


def _matches(value, names, suffixes):
    """Scan each serialized row once, independent of the requested gallery size."""
    found = set()
    if not value:
        return found
    for match in suffixes.finditer(value):
        start = match.start() - 64
        if start >= 0 and value[start] in '0123456789abcdef':
            name = value[start:match.end()]
            if name in names:
                found.add(name)
    return found


def _mentions(c, query, columns, names):
    """For one thumbnail, filter in SQLite and avoid transferring unrelated rows."""
    if len(names) == 1:
        where = ' OR '.join(f'instr({column},?)' for column in columns)
        for row in c.execute(query + ' AND (' + where + ')', [next(iter(names))] * len(columns)):
            yield row, names
        return
    suffixes = _image_suffixes(names)
    for row in c.execute(query):
        found = set().union(*(_matches(row[column], names, suffixes) for column in columns))
        if found:
            yield row, found


def _category_sources(c, names, categories=None):
    cache = {row['key']: found for row, found in _mentions(c,
        "SELECT key,value FROM metadata WHERE key GLOB 'review-media:*'", ('value',), names)}
    query = "SELECT value FROM records WHERE kind='nsfw_reviews'"
    if not cache and categories is None:
        for row, found in _mentions(c, query, ('value',), names):
            yield json.loads(row['value']), found
        return
    suffixes = _image_suffixes(names)
    records = categories.records if categories is not None else ((value, json.loads(value)) for value, in c.execute(query))
    for value, row in records:
        found = _matches(value, names, suffixes)
        if cache:
            for item in row.get('items', [row['item']]):
                if item.get('url') and all(isinstance(v, str) for v in item.get('gallery_urls', [])):
                    found.update(cache.get(review_media.key(item), ()))
        if found:
            yield row, found


def _listing_sources(c, names):
    """Keep each name's own set of editions, including detached source albums."""
    keys = defaultdict(set)
    for row, found in _mentions(c, """SELECT l.edition,l.value,a.files FROM listings l
            LEFT JOIN albums a USING(lot) WHERE 1""", ('value', 'files'), names):
        keys[row['edition']].update(found)
    revisions = {row['key'].removeprefix('feed-composition-media:'): found for row, found in _mentions(c,
        "SELECT key,value FROM metadata WHERE key GLOB 'feed-composition-media:*'", ('value',), names)}
    detached = set().union(*revisions.values())
    unresolved = set()
    if revisions:
        sources = defaultdict(set)
        for url, revision in c.execute("""SELECT json_extract(value,'$.url'),json_extract(value,'$.revision')
                FROM metadata WHERE key GLOB 'feed-composition:*' AND json_extract(value,'$.revision')
                IN (SELECT value FROM json_each(?))""", (json.dumps(list(revisions)),)):
            sources[url].update(revisions[revision])
        for key, url in c.execute("""SELECT edition,json_extract(value,'$.url') FROM listings
                WHERE json_extract(value,'$.url') IN (SELECT value FROM json_each(?))""",
                (json.dumps(list(sources)),)):
            keys[key].update(sources[url])
        # A detached file without its source report may not be revived by a namesake.
        unresolved = detached.difference(*sources.values())
    return keys, detached, unresolved


def allowed_frames(c, names, *, warnings=None, categories=None):
    """Resolve all requested thumbnails against one current, transaction-local projection."""
    names = {name for name in names if isinstance(name, str) and albums.FILE.fullmatch(name)}
    if not names:
        return set()
    if warnings is None:
        warnings = historical_photos.warnings_by_url(c)
    keys, detached, denied = _listing_sources(c, names)
    listed = set().union(*keys.values())
    category = set()
    for row, found in _category_sources(c, names, categories):
        if blocked_category(c, row, warnings=warnings):
            denied.update(found)
        elif row.get('state') in ('pending', 'adult', 'excluded') and found - listed - denied:
            for item in row.get('items', [row['item']]):
                category.update(found.intersection(_files(c, item, [])))
    category.difference_update(listed, denied, detached)
    allowed = set()
    if category:
        folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
        allowed.update(albums.usable_files(folder, category - albums.promotional_frames(folder)))
    if listed - denied:
        projection = Projection(c, keys, warnings=warnings, categories=categories)
        for siblings in projection._posts.values():
            requested = set().union(*(keys.get(a.key, ()) for a in siblings))
            for album in siblings:
                if album.legacy and not album.protected:
                    continue
                frames = requested.intersection(album.files)
                if album.protected or album.conflict:
                    denied.update(frames)
                    continue
                denied.update(frames.difference(album.shown))
                labels = album.answer.get('labels', {})
                denied.update(n for n in frames if labels.get(n) == 'ad')
                allowed.update(n for n in frames if labels.get(n) not in ('other', 'unsure'))
    return allowed - denied


def media_allowed(c, name, *, warnings=None):
    """An old thumbnail URL must not bypass the current publication restrictions."""
    return name in allowed_frames(c, (name,), warnings=warnings)


def _legacy_visible(projection, album):
    """Check all participating posts once, only when rendering a legacy comparison."""
    if projection._legacy_permissions is None:
        c = projection.connection
        folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
        allowed = allowed_frames(c, projection._legacy_names, warnings=projection._warnings,
                                 categories=projection._categories)
        projection._legacy_permissions = {n for n in allowed if albums.cached(folder, n)}
    return projection._legacy_permissions.intersection(projection._attachments[album.lot])


def legacy_gallery(projection, sources):
    """An ordered local copy can illustrate the post, never identify the old lot."""
    if len(sources) != 2 or sum(a.legacy for a in sources) != 1:
        return []
    current = next(a for a in sources if not a.legacy)
    url = current.item['url']
    siblings = projection._posts[url]
    original = projection._attachments[current.lot]
    if (not original or not (albums.POST.fullmatch(url) or re.fullmatch(r'https://vk\.(?:ru|com)/wall-\d+_\d+', url))
            or not any(not a.legacy and a.item.get('source_photo_count') == len(original) for a in siblings)):
        return []
    compared = {a.lot for a in sources}
    if not compared <= {a.lot for a in siblings}:
        return []
    c = projection.connection
    source = current.item.get('source_url') or url.rsplit('/', 1)[0]
    for a in siblings:
        item = a.item
        if (a.protected or a.conflict or a.version_conflict or a.context
                or item.get('shop_id') != current.item.get('shop_id')
                or (item.get('source_url') or url.rsplit('/', 1)[0]) != source
                or item.get('gallery_source') not in (None, '', url)
                or projection._attachments[a.lot] != original or set(a.files) != set(original)
                or projection.excluded.get(a.lot) or a.accessories
                or (a.legacy and (a.owner or a.answer))
                or (not a.legacy and set(a.shown) != set(original))
                or (a.answer and a.answer.get('ownership') != pilot_signature(a.ownership))
                or (a.owner and a.owner | a.common != set(original))
                or (a.lot not in compared and a.assigned)
                or any(label not in ('character', 'shared') for label in a.answer.get('labels', {}).values())
                or _history_warning(c, item)):
            return []
    verified = storage.meta(c, 'review-original-album:' + digest(url), {})
    if verified and (verified.get('fingerprint') != current.item.get('source_fingerprint')
                     or set(verified.get('files', ())) != set(original)
                     or verified.get('version') != review_media.feed_version(c, current.item)):
        return []
    if _legacy_visible(projection, current) != set(original):
        return []
    return original


def _shared_gallery(projection, sources):
    """Only original frames common to this publication, never an inferred portrait."""
    first = sources[0].item
    url = first['url']
    siblings = projection._posts[url]
    fingerprint = first.get('source_fingerprint')
    if (not fingerprint or not (albums.POST.fullmatch(url) or url.startswith(('https://vk.ru/wall-', 'https://vk.com/wall-')))
            or any(a.legacy or a.protected or a.conflict or a.item.get('gallery_source') not in (None, '', url)
                   or a.item.get('shop_id') != first.get('shop_id') or a.item.get('source_url') != first.get('source_url')
                   for a in siblings)):
        return None
    c = projection.connection
    original = feed_composition.source_album(c, url, source_fingerprint=fingerprint)
    if not original:
        if any(a.context or feed_composition.mixed_media(c, a.item) for a in siblings):
            return []
        original = projection._attachments[sources[0].lot]
        if any(set(projection._attachments[a.lot]) != set(original) for a in siblings):
            return None
        verified = storage.meta(c, 'review-original-album:' + digest(url), {})
        if verified and (verified.get('fingerprint') != fingerprint or set(verified.get('files', ())) != set(original)
                         or verified.get('version') != review_media.feed_version(c, first)):
            return None
        if not verified and any(a.item.get('photo_scope') != 'shared' for a in siblings):
            return None
    files = set(original)
    if not files:
        return []
    if (len(files) != len(original) or any(not albums.FILE.fullmatch(n) for n in files)
            or any(a.item.get('source_photo_count') != len(files) or set(a.files) != files for a in siblings)):
        return None
    visible = files.copy()
    compared = {a.lot for a in sources}
    portraits = set().union(*(a.assigned for a in sources))
    for album in siblings:
        visible.intersection_update(album.shown)
        visible.difference_update(projection.excluded.get(album.lot, ()))
        if album.lot not in compared:
            visible.difference_update(album.assigned)
        visible.difference_update(n for n, label in album.answer.get('labels', {}).items()
                                  if label in ('accessory', 'ad', 'unsure') or label == 'other' and n not in portraits)
    return [n for n in original if n in visible]


def _named_character(item):
    """A sculpture title or a studio name alone cannot identify a character."""
    placeholders = {'', 'unknown', 'art unknown', 'original', 'original character', 'original work',
                    'unnamed', 'no name', 'no title', 'not specified', 'оригинал', 'оригинальный персонаж',
                    'неизвестно', 'неизвестный', 'неизвестная', 'неизвестный персонаж', 'персонаж',
                    'не указан', 'не указана', 'не указано', 'без имени', 'без тайтла', 'без названия'}
    for field in ('character', 'franchise'):
        aliases = {norm(value) for value in re.split(r'[/()]', item.get(field) or '') if value.strip()}
        if not aliases or aliases & placeholders or not any(re.search(r'[^\W\d_]', name) for name in aliases):
            return False
    return True


def _basis(sides, *, ordinary=False):
    if len(sides) != 2 or any(len(side) != 1 for side in sides):
        return ''
    left, right = (side[0].item for side in sides)
    if left['url'] == right['url']:
        if bundle_contains_single(left, right) or bundle_contains_single(right, left):
            return 'В одной публикации отдельно указаны набор и входящая в него фигурка'
        return ''
    jan = edition_checks.barcode(left)
    if (jan and jan == edition_checks.barcode(right) and not edition_checks.incompatible(left, right)
            and not edition_checks.release_disagreement(left, right)):
        return 'Совпадает подтверждённый JAN ' + jan
    named = (ordinary and all(_named_character(d) for d in (left, right))
             and norm(left['name']) == norm(right['name']) and norm(left.get('maker') or '') not in ('', 'unknown')
             and left.get('shop_id') and right.get('shop_id') and left['shop_id'] != right['shop_id']
             and left.get('source_fingerprint') and right.get('source_fingerprint')
             and left['source_fingerprint'] != right['source_fingerprint']
             and not edition_checks.release_disagreement(left, right))
    if ((left.get('variant') or named) and left.get('variant') == right.get('variant')
            and left.get('height_cm') == right.get('height_cm') and edition_checks.identity(left, right)
            and not edition_checks.incompatible(left, right)):
        if not left.get('variant'):
            return 'Совпадают название, производитель, персонаж, тайтл, масштаб и высота'
        return 'Совпадают производитель, персонаж, версия, масштаб и высота'
    return ''


def _references(sources):
    """Only a separately assigned portrait of the same named edition is a reference."""
    references = {}
    for target in sources:
        if not target.mixed or target.assigned or target.answer:
            continue
        left = target.item
        article = nsfw_policy.article_number(left)
        if not article or not left.get('source_fingerprint') or not left.get('shop_id'):
            continue
        for donor in sources:
            right = donor.item
            if (not donor.assigned or not right.get('source_fingerprint') or not right.get('shop_id')
                    or right['shop_id'] == left['shop_id'] or right['url'] == left['url']
                    or right['source_fingerprint'] == left['source_fingerprint']
                    or nsfw_policy.article_number(right) != article or edition_checks.incompatible(left, right)
                    or edition_checks.release_disagreement(left, right)):
                continue
            if not all(left.get(k) and norm(left[k]) == norm(right.get(k) or '')
                       for k in ('name', 'maker', 'franchise', 'character', 'scale', 'variant')):
                continue
            matching = set(target.choices) & donor.assigned
            if matching:
                references.setdefault(target.lot, set()).update(matching)
    return references


def _suggestions(c, album):
    """Read current advice for visible frames only. The provider owns freshness checks."""
    try:
        import photo_advice
    except ModuleNotFoundError as exc:
        if exc.name != 'photo_advice':
            raise
        return {}
    read = getattr(photo_advice, 'suggestions', None)
    if not read:
        return {}
    labels = read(c, album)
    if not isinstance(labels, dict):
        return {}
    return {name: ADVICE[label] for name in album.choices
            if isinstance(label := labels.get(name), str) and label in ADVICE}


def project(projection, spec, *, allow_suggestions=False, blind_urls=()):
    """Return a display step and evidence. The signed proposal and its ID stay intact."""
    sides = [[projection.visible(a) for a in projection.by_key[key]] for key in spec.get('keys', [])]
    sources = [album for side in sides for album in side]
    if not any(a.mixed or a.protected or a.conflict or a.lot in projection.excluded for a in sources):
        return None
    result = dict(step='comparison', sides=sides, proof=[a.proof for a in sources], basis='', references={})
    if any(a.version_conflict for a in sources):
        return dict(result, step='waiting', reason=VERSIONS)
    if not all(sides) or any(a.protected or a.conflict for a in sources):
        return dict(result, step='waiting', reason=PROTECTED)
    mixed = [a for a in sources if a.mixed]
    urls = {a.item['url'] for a in sources}
    ordinary = not (spec.get('signed_pilot') or spec.get('nightly_control')
                    or spec.get('reason') == 'Контрольная выборка.' or not urls.isdisjoint(blind_urls))
    result['basis'] = _basis(sides, ordinary=ordinary)
    if ordinary and len(urls) == 1 and len(sides) == 2:
        legacy = any(a.legacy for a in sources)
        gallery = legacy_gallery(projection, sources) if legacy else _shared_gallery(projection, sources)
        if gallery:
            result['basis'] = result['basis'] or 'Один пост. Сверьте состав и условия предложений.'
            result['proof'].append(sorted(gallery))
            return dict(result, gallery=gallery)
        if legacy:
            for side in sides:
                for i, album in enumerate(side):
                    if album.legacy or not (album.assigned or album.common):
                        continue
                    visible = _legacy_visible(projection, album)
                    if not (album.assigned | album.common) <= visible:
                        side[i] = replace(album, assigned=album.assigned & visible, common=album.common & visible)
            sources = [album for side in sides for album in side]
            result['proof'] = [a.proof for a in sources]
        if any(a.assigned for a in sources):
            result['basis'] = result['basis'] or 'Один пост. Сверьте состав и условия предложений.'
            return result
        if not result['basis'] and not any(a.common for a in sources):
            return dict(result, step='waiting', reason=VERSIONS if gallery is None else MISSING)
    references = result['references'] = _references(sources)
    if result['basis'] or all(any(a.assigned or references.get(a.lot) or (not a.mixed and a.shown)
                                  for a in side) for side in sides):
        return result
    # A verified common publication can be reviewed as an entire set.
    if len(urls) == 1 and any(a.common for a in sources):
        result['basis'] = 'Общий кадр публикации. Сверьте состав и условия предложений.'
        return result
    if ordinary and any(not _named_character(a.item) for a in sources):
        result['basis'] = 'Сверьте название, параметры и условия предложений. Персонаж не подтверждён.'
        return result
    for album in mixed:
        if album.choices and not album.answer and not album.assigned and album.lot not in references:
            allow_suggestions = allow_suggestions and album.item['url'] not in blind_urls
            suggestions = _suggestions(projection.connection, album) if allow_suggestions else {}
            return dict(result, step='photos', album=album, suggestions=suggestions, advice_allowed=allow_suggestions)
    if any(not a.shown for a in sources):
        return dict(result, step='waiting', reason=MISSING)
    return dict(result, step='waiting', reason=UNRESOLVED)


def comparison_proof(spec, step):
    """The owner may acknowledge before the merge worker receives its turn."""
    if not step or step['step'] != 'comparison':
        return None
    return pilot_signature([spec['id'], sorted(spec['keys']), spec.get('identity_revision'),
                            step['proof'], step['basis']])


def save(c, index, payload):
    """Validate and append exactly one complete classification under BEGIN IMMEDIATE."""
    if not isinstance(payload, dict) or set(payload) != {'case_id', 'revision', 'labels'}:
        raise ValueError('Проверьте состав ответа.')
    cid, revision, labels = (payload[k] for k in ('case_id', 'revision', 'labels'))
    if (not isinstance(cid, str) or not isinstance(revision, str) or not isinstance(labels, dict)
            or not labels or not all(isinstance(v, str) and v in LABELS for v in labels.values())):
        raise ValueError('Для каждого кадра выберите один вариант.')
    question = index.questions.get(cid, {})
    step = index.photos.get(cid)
    if not step or question.get('state') not in ('open', 'recovery'):
        raise ValueError(CHANGED)
    for side in step['sides']:
        for album in side:
            saved = album.answer
            if saved.get('case_id') == cid and saved.get('revision') == revision:
                if (saved['labels'] != labels or album.protected or album.conflict
                        or saved['ownership'] != pilot_signature(album.ownership)
                        or not set(labels) <= set(album.shown)):
                    raise ValueError(CHANGED)
                return dict(saved=True, case_id=cid)
    if step['step'] != 'photos' or revision != question['revision']:
        raise ValueError(CHANGED)
    album = step['album']
    if set(labels) != set(album.choices) or album.answer:
        raise ValueError(CHANGED)
    storage.remember(c, album.journal_key, dict(case_id=cid, revision=revision, labels=labels,
        lot=album.lot, source=album.item['url'], fingerprint=album.item.get('source_fingerprint'),
        ownership=pilot_signature(album.ownership), method='owner', at=now()))
    return dict(saved=True, case_id=cid)
