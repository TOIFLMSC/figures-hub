"""Single-release historical recovery on disposable SQLite copies.

Only copy_snapshot() creates a writable workspace. The source database and media
are read-only. No worker, delivery, owner-answer or training paths are invoked.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, UTC
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

import albums
import collection_sources
import discovery
import family_category
import families
import feed_composition
import feed_queue
import local_extract
import nsfw_policy
import repost_composition
import review_media
import sale_policy
import storage as s
from domain import Item, digest, dispatch_origin


class RecoveryConflict(ValueError):
    """The exact evidence or the state needed for safe undo has changed."""


@dataclass(frozen=True)
class Plan:
    status: str
    reason: str
    publication: str
    snapshot: str
    family: str = ''
    revision: str = ''
    additions: tuple = ()
    photos: tuple = field(default=(), repr=False)
    _post: str = field(default='', repr=False)
    _previous: str = field(default='', repr=False)
    repost_id: int = 0
    _reobserved: str = field(default='', repr=False)

    def summary(self):
        return dict(status=self.status, reason=self.reason, publication=self.publication,
                    snapshot=self.snapshot, family=self.family, revision=self.revision,
                    repost_id=self.repost_id or None,
                    additions=[dict(edition=e, price=p, deposit=d, currency=currency)
                               for e, p, d, currency in self.additions], photos=len(self.photos))


# Only these rows can be changed. Other tables are fingerprinted, including
# owner decisions, interests, price history, matches, jobs and the outbox.
_KEYS = {'metadata': 'key', 'editions': 'key', 'listings': 'lot', 'albums': 'lot',
         'price_events': 'id', 'family_members': 'edition', 'family_aliases': 'signature',
         'figure_families': 'id', 'forum_inbox': 'id'}
_JOURNAL = 'history_recovery_journal'


def _snapshot(c):
    """Fingerprint the whole logical snapshot, retaining preimages only where writes are allowed."""
    fingerprint = sha256()
    mutable = {}
    immutable = {}
    tables = c.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name<>? ORDER BY name",
                       (_JOURNAL,)).fetchall()
    for table, schema in tables:
        table_hash = sha256(s.dump([table, schema]).encode())
        quoted = '"' + table.replace('"', '""') + '"'
        if table in _KEYS:
            mutable[table] = {}
        sort = _KEYS.get(table, 'rowid')
        for row in c.execute(f'SELECT * FROM {quoted} ORDER BY {sort}'):
            values = list(row)
            table_hash.update(s.dump(values).encode())
            if table in _KEYS:
                mutable[table][row[_KEYS[table]]] = values
        fingerprint.update(table_hash.digest())
        if table not in _KEYS:
            immutable[table] = table_hash.digest()
    return fingerprint.hexdigest(), mutable, immutable


def _media_root(path):
    root = Path(path).absolute()
    if root.name != 'media':
        root = root / 'media'
    if root.resolve() != root or root.is_symlink() or root.is_junction():
        raise RecoveryConflict('unsafe_media_directory')
    return root


def _frames(root, names, destination=None):
    """Validate original bytes and names before copying only the selected gallery."""
    if any(not isinstance(name, str) or not albums.FILE.fullmatch(name) for name in names):
        raise RecoveryConflict('unsafe_photo_name')
    if not names or len(set(names)) != len(names):
        raise RecoveryConflict('incomplete_album')
    if (root.name != 'media' or not root.is_dir() or (root / '.promotional').is_symlink()
            or (root / '.promotional').is_junction()):
        raise RecoveryConflict('unsafe_media_directory')
    if destination is not None and (destination.resolve() != destination or destination.is_junction()):
        raise RecoveryConflict('unsafe_copy_photo')
    for name in names:
        path = root / name
        if path.is_symlink() or path.is_junction() or (root / '.promotional' / name).exists():
            raise RecoveryConflict('unsafe_or_promotional_photo')
        data = albums.cached(root.parent, name)
        if not data or not albums.usable(root.parent, name):
            raise RecoveryConflict('invalid_photo')
        if destination is not None:
            target = destination / name
            if target.is_symlink() or target.is_junction():
                raise RecoveryConflict('unsafe_copy_photo')
            if target.exists():
                if target.read_bytes() != data:
                    raise RecoveryConflict('changed_copy_photo')
            else:
                with target.open('xb') as output:
                    output.write(data)


def _album(c, anchor, post, report):
    row = c.execute('SELECT files FROM albums WHERE lot=?', (anchor['lot'],)).fetchone()
    names = json.loads(row[0] or '[]') if row else []
    if (not isinstance(names, list) or anchor.get('photo_scope') != 'shared'
            or len(names) != len(post['photo_ids'])
            or anchor.get('source_photo_count') != len(names)):
        raise RecoveryConflict('incomplete_album')
    proof = s.meta(c, review_media.key(anchor), {})
    original = s.meta(c, 'review-original-album:' + digest(post['url']), {})
    feed = discovery.fingerprint(post)
    verified = proof.get('feed_version') == feed and proof.get('files') == names
    original_verified = (original.get('version') == feed and original.get('fingerprint') == digest(post['text'])
                         and sorted(names) == original.get('files'))
    if ((proof.get('feed_version') == feed and not verified)
            or (original.get('version') == feed and not original_verified)):
        raise RecoveryConflict('conflicting_album')
    if not verified and not original_verified:
        raise RecoveryConflict('unbound_album')
    if report and report.get('photo_ids') != post['photo_ids']:
        raise RecoveryConflict('changed_album')
    return tuple(names)


def _evidence(c, post, *, allow_complete=False):
    required = {'url', 'source', 'text', 'date', 'edited', 'photo_ids'}
    if not required <= post.keys() or not isinstance(post.get('edited'), (str, type(None))) or not all(
            isinstance(post[k], str) and post[k].strip() for k in ('url', 'source', 'text', 'date')):
        raise RecoveryConflict('incomplete_observation')
    ids = post['photo_ids']
    if (not isinstance(ids, list) or not ids or any(type(i) is not int or i <= 0 for i in ids)
            or len(set(ids)) != len(ids) or post.get('images') or post.get('rebuild_generation')
            or not albums.POST.fullmatch(post['url']) or post['url'].rsplit('/', 1)[0] != post['source']):
        raise RecoveryConflict('ambiguous_observation')
    feed = discovery.fingerprint(post)
    if s.meta(c, feed_queue.latest_key(post)) != feed:
        raise RecoveryConflict('unknown_or_changed_revision')
    if not feed_composition._source_allowed(c, post):
        raise RecoveryConflict('source_restricted')
    if s.meta(c, 'shared-gallery-owner:' + digest(post['url'])):
        raise RecoveryConflict('owner_decision')
    if c.execute("""SELECT 1 FROM forum_inbox WHERE dismissed AND (url=? OR history_url=?)""",
                 (post['url'], post['url'])).fetchone():
        raise RecoveryConflict('dismissed_repost')
    report = s.meta(c, feed_composition._key(post))
    if report and (report.get('version') != feed_composition.VERSION or report.get('last_attempt')
                   or feed_composition.has_category_restriction(report)
                   or report.get('fingerprint') != feed or report.get('revision') != feed_composition._revision(post)
                   or report.get('source_fingerprint') != digest(post['text'])
                   or report.get('url') != post['url'] or report.get('source') != post['source']):
        raise RecoveryConflict('restricted_or_stale_composition')
    rows = [json.loads(r[0]) for r in c.execute(
        "SELECT value FROM listings WHERE json_extract(value,'$.url')=?", (post['url'],))]
    if not rows or any(item.get('source_fingerprint') != digest(post['text'])
                       or item.get('source_url') != post['source'] or item.get('date') != post['date'][:10]
                       or item.get('status') != 'preorder' or item.get('source_superseded')
                       or item.get('source_replaced') or item.get('identity_ambiguous')
                       or not sale_policy.active_result(c, item) or feed_composition._blocked(c, item)
                       or not collection_sources.allows(collection_sources.policy(c), item) for item in rows):
        raise RecoveryConflict('ambiguous_listing')
    coverage = local_extract.offer_coverage(post, rows)
    if coverage['verified_variants'] and not allow_complete:
        return None
    anchors = [item for item in rows if nsfw_policy.confirmed(item)]
    if len(anchors) != 1 or len(rows) != (2 if coverage['verified_variants'] else 1):
        raise RecoveryConflict('no_unique_anchor')
    anchor = anchors[0]
    member = families.membership(c, anchor['key'])
    family = member['family']
    if (member['manual'] or not member['name'] or s.meta(c, 'family-category-owner:' + family)
            or s.meta(c, 'nsfw:model-feedback:' + nsfw_policy.identity(anchor))
            or s.meta(c, 'nsfw:feedback:' + nsfw_policy.identity(anchor), {}).get('scope')
            or s.meta(c, 'owner-family-presentation:' + family)
            or s.meta(c, 'manual-edition:' + anchor['lot'])
            or s.meta(c, 'manual-catalog-model:' + digest(post['url']))
            or s.meta(c, 'owner-photo-scope:' + anchor['lot'])
            or s.meta(c, 'photo-assignment:' + anchor['lot'])
            or s.meta(c, 'owner-gallery-order:' + anchor['lot'])
            or c.execute('SELECT count(*) FROM family_members WHERE family=?', (family,)).fetchone()[0] != len(rows)
            or c.execute('SELECT 1 FROM editions WHERE key=? AND manual', (anchor['key'],)).fetchone()
            or c.execute('SELECT count(*) FROM listings WHERE edition=?', (anchor['key'],)).fetchone()[0] != 1):
        raise RecoveryConflict('protected_family')
    shops = [shop for shop in collection_sources.shops(c) if any(
        src['url'] == post['source'] and src['role'] not in ('Правила', 'Отзывы') for src in shop['sources'])]
    if len(shops) != 1 or shops[0]['id'] != anchor.get('shop_id'):
        raise RecoveryConflict('seller_mismatch')
    if family_category.project(c, family_ids={family}, active_only=True).get(anchor['lot']) != 'adult':
        raise RecoveryConflict('category_not_confirmed')
    if coverage['verified_variants']:
        if (report and (not report.get('verified_variants') or not feed_composition._stored(c, report)['stored_complete'])
                or any(families.membership(c, d['key'])['family'] != family
                       or families.membership(c, d['key'])['manual'] or dispatch_origin(d)
                       or s.meta(c, 'manual-edition:' + d['lot']) or s.meta(c, 'photo-assignment:' + d['lot'])
                       or s.meta(c, 'owner-photo-scope:' + d['lot']) or s.meta(c, 'owner-gallery-order:' + d['lot'])
                       for d in rows)):
            raise RecoveryConflict('protected_family')
        photos = _album(c, anchor, post, report)
        if any(_album(c, item, post, report) != photos for item in rows):
            raise RecoveryConflict('changed_album')
        return family, anchor, None, rows, photos
    if report and report.get('verified_variants'):
        offers = report['offers']
        if not any(feed_composition._quote(item) == feed_composition._quote(anchor) for item in offers):
            raise RecoveryConflict('changed_anchor')
    elif report and (len(report.get('offers', [])) != 1 or
                     feed_composition._quote(report['offers'][0]) != feed_composition._quote(anchor)):
        raise RecoveryConflict('ambiguous_prior_composition')
    else:
        offers = local_extract.versioned_preorder(post, anchor)
    if (len(offers) != 2 or not local_extract.offer_coverage(post, offers)['verified_variants']
            or any(item.get('source_fingerprint') != digest(post['text'])
                   or item.get('source_url') != post['source'] or item.get('shop_id') != anchor['shop_id']
                   or item.get('source_photo_count') != anchor['source_photo_count']
                   or item.get('photo_scope') != 'shared' or item.get('gallery_urls') != anchor.get('gallery_urls')
                   or item.get('gallery_cache') != anchor.get('gallery_cache') for item in offers)):
        raise RecoveryConflict('unproven_composition')
    candidates = [item for item in offers if feed_composition._quote(item) != feed_composition._quote(anchor)]
    if len(candidates) != 1:
        raise RecoveryConflict('ambiguous_candidate')
    candidate = Item.model_validate(candidates[0]).normalized()
    if dispatch_origin(anchor) or dispatch_origin(candidate):
        raise RecoveryConflict('dispatch_route_requires_review')
    if (candidate.get('nsfw') or candidate.get('nsfw_status') not in ('', 'review') or candidate.get('nsfw_reason')
            or candidate['price'] == anchor['price'] or feed_composition._blocked(c, candidate)
            or any(s.meta(c, prefix + nsfw_policy.identity(candidate))
                   for prefix in ('nsfw:feedback:', 'nsfw:model-feedback:', 'nsfw:review:', 'nsfw:review-alias:'))
            or s.meta(c, 'verified-source-edition:' + candidate['lot'])
            or s.meta(c, 'edition:ambiguous:' + candidate['key'])
            or s.meta(c, 'manual-edition:' + candidate['lot'])
            or s.meta(c, 'owner-photo-scope:' + candidate['lot'])
            or s.meta(c, 'photo-assignment:' + candidate['lot'])
            or s.meta(c, 'owner-gallery-order:' + candidate['lot'])
            or c.execute('SELECT 1 FROM albums WHERE lot=?', (candidate['lot'],)).fetchone()
            or c.execute('SELECT 1 FROM price_events WHERE lot=?', (candidate['lot'],)).fetchone()
            or c.execute('SELECT 1 FROM editions WHERE key=?', (candidate['key'],)).fetchone()
            or c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key IN (?,?) OR right_key IN (?,?)',
                         (anchor['key'], candidate['key']) * 2).fetchone()
            or not feed_composition._compatible(c, family, candidate)):
        raise RecoveryConflict('protected_or_ambiguous_candidate')
    return family, anchor, candidate, offers, _album(c, anchor, post, report)


def _prepare(c, post, root, snapshot):
    publication = digest(post.get('url', ''))
    try:
        evidence = _evidence(c, post)
        if evidence is None:
            # Offer coverage makes a commercial repair unnecessary. This branch
            # has not verified a common family, its category or its photographs.
            return Plan('unchanged', 'commercial_coverage_only', publication, snapshot)
        family, _, candidate, _, photos = evidence
        _frames(root, photos)
    except RecoveryConflict as error:
        return Plan('skipped', str(error), publication, snapshot)
    return Plan('ready', 'verified', publication, snapshot, family, feed_composition._revision(post),
                ((candidate['key'], candidate['price'], candidate['deposit'], candidate['currency']),),
                photos, s.dump(post))


def prepare(snapshot_path, post, *, media_dir=None):
    """Plan one exact observation. media_dir accepts the media folder or its parent."""
    root = _media_root(media_dir or Path(snapshot_path).parent / 'media')
    with s.db(snapshot_path, read_only=True) as c:
        return _prepare(c, post, root, _snapshot(c)[0])


def _pending_repost(c, observed):
    row = c.execute("""SELECT * FROM forum_inbox WHERE url=? AND NOT dismissed
                       AND state='Нужна проверка' AND edition='' AND owned=0 AND lease='' AND variants IN ('','{}')""",
                    (observed['url'],)).fetchone()
    if not row:
        raise RecoveryConflict('no_pending_repost')
    if s.meta(c, feed_composition._key(observed)) is not None:
        raise RecoveryConflict('existing_revision')
    if any(job.get('mode') == 'feed' and job['state'] in ('В очереди', 'В работе')
           and any(p['url'] == observed['url'] for p in job.get('posts', []))
           for job in s.rows(c, 'jobs')):
        raise RecoveryConflict('active_feed')
    return row


def _repost_evidence(c, previous, observed):
    if not repost_composition.verified_edit(previous, observed):
        raise RecoveryConflict('unverified_edit')
    row = _pending_repost(c, observed)
    evidence = _evidence(c, previous, allow_complete=True)
    photos = evidence[-1]
    prior = repost_composition.evidence(c, row)
    if prior and (prior.get('revision') != discovery.fingerprint(previous)
                  or prior.get('status') not in ('choice', 'incomplete')
                  or prior.get('photos') and prior['photos'] != list(photos)):
        raise RecoveryConflict('conflicting_repost')
    return row, evidence


def _prepare_repost(c, previous, observed, root, snapshot):
    publication = digest(previous.get('url', ''))
    try:
        row, (family, _, candidate, _, photos) = _repost_evidence(c, previous, observed)
        _frames(root, photos)
    except RecoveryConflict as error:
        return Plan('skipped', str(error), publication, snapshot)
    additions = ((candidate['key'], candidate['price'], candidate['deposit'], candidate['currency']),) if candidate else ()
    return Plan('ready', 'verified_edit', publication, snapshot, family, feed_composition._revision(observed),
                additions, photos, s.dump(observed), s.dump(previous), row['id'])


def _advance_revision(c, previous, post, anchor):
    """Rebind only originals already proved by the previous feed observation."""
    latest = feed_queue.latest_key(post)
    version = discovery.fingerprint(post)
    s.remember(c, latest, version)
    keys = {latest}
    for key, field in ((review_media.key(anchor), 'feed_version'),
                       ('review-original-album:' + digest(post['url']), 'version')):
        proof = s.meta(c, key)
        if proof and proof.get(field) == discovery.fingerprint(previous):
            s.remember(c, key, dict(proof, **{field: version}))
            keys.add(key)
    return keys


def _instant(value):
    try:
        instant = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise RecoveryConflict('unverified_time') from None
    if instant.utcoffset() is None:
        raise RecoveryConflict('unverified_time')
    return instant


def _reobserved_post(observations):
    first, second = observations['first'], observations['second']
    fields = ('url', 'source', 'text', 'date', 'edited', 'photo_ids')
    if (any(k not in first or k not in second for k in fields)
            or any(first.get(k) != second.get(k) for k in (*fields, 'id', 'album', 'album_ids', 'photo'))
            or any(p.get('images') or p.get('rebuild_generation') for p in (first, second))):
        raise RecoveryConflict('conflicting_observations')
    ids = first['photo_ids']
    if (not isinstance(ids, list) or len(ids) < 2 or any(type(i) is not int or i <= 0 for i in ids)
            or sorted(set(ids)) != ids or first.get('album_ids', ids) != ids
            or not all(isinstance(first[k], str) and first[k].strip() for k in ('url', 'source', 'text'))
            or not albums.POST.fullmatch(first['url']) or first['url'].rsplit('/', 1)[0] != first['source']
            or 'id' in first and first['id'] != int(first['url'].rsplit('/', 1)[1])):
        raise RecoveryConflict('ambiguous_observation')
    times = observations['observed_at']
    if not isinstance(times, (tuple, list)) or len(times) != 2:
        raise RecoveryConflict('unverified_time')
    cutoff = _instant(observations['snapshot_at'])
    if not (_instant(first['date']) <= cutoff < _instant(first['edited'])
            <= _instant(times[0]) < _instant(times[1]) <= datetime.now(UTC)):
        raise RecoveryConflict('unverified_time')
    return first, cutoff


def _verify_originals(names, originals):
    if (not isinstance(names, (tuple, list)) or not isinstance(originals, (list, tuple))
            or len(names) != len(originals)
            or any(not isinstance(name, str) or not albums.FILE.fullmatch(name) or type(data) is not bytes
                   or sha256(data).hexdigest() != Path(name).stem for name, data in zip(names, originals))):
        raise RecoveryConflict('changed_album')


def _reobserved_evidence(c, root, observations, originals):
    """Establish fresh evidence on a disposable connection, never infer an earlier caption or album."""
    post, cutoff = _reobserved_post(observations)
    latest = feed_queue.latest_key(post)
    expected = observations['expected_latest']
    if (not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{24}', expected)
            or s.meta(c, latest) != expected or expected == discovery.fingerprint(post)):
        raise RecoveryConflict('unknown_or_changed_revision')
    row = _pending_repost(c, post)
    if (s.meta(c, repost_composition._key(row)) is not None
            or s.meta(c, 'review-original-album:' + digest(post['url'])) is not None
            or s.meta(c, 'feed-composition-mixed:' + digest(post['url'], digest(post['text'])))
            or c.execute("""SELECT 1 FROM metadata WHERE key LIKE 'feed-composition:%'
                          AND json_extract(value,'$.url')=?""", (post['url'],)).fetchone()):
        raise RecoveryConflict('conflicting_repost')
    listings = c.execute("""SELECT l.value,l.checked,a.files FROM listings l LEFT JOIN albums a USING(lot)
                           WHERE json_extract(l.value,'$.url')=? COLLATE NOCASE""", (post['url'],)).fetchall()
    if len(listings) != 1:
        raise RecoveryConflict('no_unique_anchor')
    anchor = json.loads(listings[0]['value'])
    if _instant(listings[0]['checked']) > cutoff:
        raise RecoveryConflict('unverified_time')
    proof = review_media.key(anchor)
    if s.meta(c, proof) is not None:
        raise RecoveryConflict('conflicting_album')
    names = json.loads(listings[0]['files'] or '[]')
    if not isinstance(names, list) or len(names) != len(post['photo_ids']):
        raise RecoveryConflict('changed_album')
    _verify_originals(names, originals)
    _frames(root, names)
    # Re-run the strict historical proof against the newly observed revision.
    # The connection is either the disposable planning database or the apply transaction.
    version = discovery.fingerprint(post)
    s.remember(c, latest, version)
    s.remember(c, proof, dict(feed_version=version, files=names))
    return row, _evidence(c, post), {latest, proof}


def _reobserved_plan(snapshot, observations, row, evidence):
    family, _, candidate, _, photos = evidence
    post = observations['first']
    publication = digest(post['url'])
    additions = ((candidate['key'], candidate['price'], candidate['deposit'], candidate['currency']),)
    return Plan('ready', 'verified_reobservation', publication, snapshot, family, feed_composition._revision(post),
                additions, photos, s.dump(post), repost_id=row['id'], _reobserved=s.dump(observations))


def _changes(before, after, candidate, post, *, metadata=(), repost_id=0):
    allowed = {}
    if candidate:
        allowed = {'listings': candidate['lot'], 'editions': candidate['key'], 'albums': candidate['lot'],
                   'family_members': candidate['key']}
    metadata = {feed_composition._key(post), *metadata}
    changes = []
    for table, old in before.items():
        new = after[table]
        for key in old.keys() | new.keys():
            if old.get(key) == new.get(key):
                continue
            if table == 'metadata':
                valid = key in metadata and key in new
            elif table == 'forum_inbox':
                valid = (repost_id and key == repost_id and key in old and key in new
                         and old[key][:4] == new[key][:4] and old[key][5:] == new[key][5:])
            elif table == 'price_events' and candidate:
                valid = key not in old and key in new and new[key][1] == candidate['lot']
            else:
                valid = key == allowed.get(table) and key in new and key not in old
            if not valid:
                raise RecoveryConflict('unexpected_change:' + table)
            changes.append([table, key, old.get(key), new[key]])
    if {key for table, key, *_ in changes if table == 'metadata'} != metadata:
        raise RecoveryConflict('incomplete_write')
    if not candidate:
        return changes
    written = [table for table, *_ in changes if table not in ('metadata', 'forum_inbox')]
    if len(written) != len(allowed) + 1 or set(written) != set(allowed) | {'price_events'}:
        raise RecoveryConflict('incomplete_write')
    if after['editions'][candidate['key']][1:3] != [0, 0]:
        raise RecoveryConflict('unexpected_edition_action')
    price = next(json.loads(written[2]) for table, _, _, written in changes if table == 'price_events')
    if any(price[k] != candidate[k] for k in ('price', 'deposit', 'currency')):
        raise RecoveryConflict('changed_price')
    return changes


@dataclass(frozen=True)
class _Copy:
    path: Path
    _root: Path

    def prepare(self, post):
        return prepare(self.path, post, media_dir=self._root)

    def prepare_repost(self, previous, observed):
        """Plan a newer edit of the same post using two complete offline observations."""
        with s.db(self.path, read_only=True) as c:
            return _prepare_repost(c, previous, observed, self._root, _snapshot(c)[0])

    def prepare_reobserved_repost(self, first, second, originals, *, expected_latest, snapshot_at, observed_at):
        """Use a trusted capture time for the exact old pointer and two independent source reads.

        The caller supplies timezone-aware ISO timestamps and the ordered original Telegram bytes.
        The planning database is separate even from the disposable copy.
        """
        observations = dict(first=first, second=second, expected_latest=expected_latest,
                            snapshot_at=snapshot_at, observed_at=observed_at)
        with s.db(self.path, read_only=True) as source, closing(sqlite3.connect(':memory:')) as check:
            check.row_factory = sqlite3.Row
            source.backup(check)
            snapshot = _snapshot(check)[0]
            try:
                row, evidence, _ = _reobserved_evidence(check, self._root, observations, originals)
            except RecoveryConflict as error:
                return Plan('skipped', str(error), digest(first.get('url', '')), snapshot)
            return _reobserved_plan(snapshot, observations, row, evidence)

    def apply_reobserved_repost(self, plan, originals, *, confirm_latest):
        if not plan._reobserved or json.loads(plan._reobserved)['expected_latest'] != confirm_latest:
            raise RecoveryConflict('confirmation_required')
        return self._apply(plan, originals)

    def apply(self, plan):
        if plan._reobserved:
            raise RecoveryConflict('confirmation_required')
        return self._apply(plan, None)

    def _apply(self, plan, originals):
        if plan.status != 'ready':
            return dict(status=plan.status, added=0)
        post = json.loads(plan._post)
        with s.db(self.path) as c:
            snapshot, before, protected = _snapshot(c)
            if snapshot != plan.snapshot:
                if c.execute(f'''SELECT 1 FROM {_JOURNAL}
                                 WHERE before_hash=? AND after_hash=? AND revision=? AND family=? AND NOT undone''',
                             (plan.snapshot, snapshot, plan.revision, plan.family)).fetchone():
                    if plan._reobserved:
                        _verify_originals(plan.photos, originals)
                    return dict(status='unchanged', added=0)
                raise RecoveryConflict('changed_snapshot')
            metadata = set()
            if plan._reobserved:
                observations = json.loads(plan._reobserved)
                row, evidence, metadata = _reobserved_evidence(
                    c, self._root, observations, originals)
                if _reobserved_plan(snapshot, observations, row, evidence) != plan:
                    raise RecoveryConflict('changed_plan')
                family, anchor, candidate, offers, photos = evidence
            elif plan._previous:
                previous = json.loads(plan._previous)
                if _prepare_repost(c, previous, post, self._root, snapshot) != plan:
                    raise RecoveryConflict('changed_plan')
                row, (family, anchor, candidate, offers, photos) = _repost_evidence(c, previous, post)
                metadata = _advance_revision(c, previous, post, anchor)
            else:
                if _prepare(c, post, self._root, snapshot) != plan:
                    raise RecoveryConflict('changed_plan')
                family, anchor, candidate, offers, photos = _evidence(c, post)
            _frames(self._root, photos, self.path.parent / 'media')
            composition = feed_composition.stage(c, post, offers, [])
            if not composition or not composition['verified_variants'] or composition.get('last_attempt'):
                raise RecoveryConflict('composition_not_verified')
            if candidate:
                saved = feed_composition.save_companions(c, post, composition, [anchor])
                # Do not run storage.db's deferred repost callback for a historical repair.
                c.stored_posts = None
                if len(saved) != 1 or saved[0]['lot'] != candidate['lot']:
                    raise RecoveryConflict('companion_not_saved')
                albums.attach(c, candidate['lot'], photos)
            result = feed_composition.finish(c, post, composition)
            if not result['stored_complete'] or len(result['stored_lots']) != 2:
                raise RecoveryConflict('incomplete_family')
            if candidate:
                member = families.membership(c, candidate['key'])
                if member['family'] != family or member['variant'] == families.membership(c, anchor['key'])['variant']:
                    raise RecoveryConflict('changed_variant')
            statuses = family_category.project(c, family_ids={family}, active_only=True)
            if any(statuses.get(lot) != 'adult' for lot in result['stored_lots']):
                raise RecoveryConflict('changed_category')
            if plan.repost_id:
                report = repost_composition.coverage(post, offers)
                repost_composition.remember(c, row, post, offers, list(photos), report, 'choice',
                                             repost_composition.CHOICE)
                metadata.add(repost_composition._key(row))
                choices = repost_composition.choices(c, row)
                if {item['lot'] for item in choices.values()} != set(result['stored_lots']):
                    raise RecoveryConflict('choice_not_available')
            end, after, current_protected = _snapshot(c)
            if current_protected != protected:
                raise RecoveryConflict('unexpected_protected_change')
            changes = _changes(before, after, candidate, post, metadata=metadata, repost_id=plan.repost_id)
            if any(json.loads(after['albums'][lot][1]) != list(photos) for lot in result['stored_lots']):
                raise RecoveryConflict('changed_album')
            change_id = uuid4().hex
            c.execute(f'INSERT INTO {_JOURNAL} VALUES(?,?,?,?,?,?,0)',
                      (change_id, family, plan.revision, snapshot, end, s.dump(changes)))
            outcome = dict(status='applied', added=int(candidate is not None), change_id=change_id,
                           family=family, photos=len(photos))
            if candidate:
                outcome.update(price=candidate['price'], deposit=candidate['deposit'])
            return outcome

    def rollback(self, change_id):
        with s.db(self.path) as c:
            row = c.execute(f'SELECT * FROM {_JOURNAL} WHERE id=?', (change_id,)).fetchone()
            if not row:
                raise RecoveryConflict('unknown_change')
            if row['undone']:
                return dict(status='unchanged', removed=0)
            snapshot, rows, _ = _snapshot(c)
            if snapshot != row['after_hash']:
                raise RecoveryConflict('changed_since_application')
            for table, key, previous, written in reversed(json.loads(row['changes'])):
                if table not in _KEYS or rows[table].get(key) != written:
                    raise RecoveryConflict('changed_row')
                if previous is None:
                    c.execute(f'DELETE FROM {table} WHERE {_KEYS[table]}=?', (key,))
                elif table == 'metadata' and previous[0] == key:
                    c.execute('UPDATE metadata SET value=? WHERE key=?', (previous[1], key))
                elif table == 'forum_inbox' and previous[0] == key:
                    c.execute('UPDATE forum_inbox SET error=? WHERE id=?', (previous[4], key))
                else:
                    raise RecoveryConflict('invalid_journal')
            if _snapshot(c)[0] != row['before_hash']:
                raise RecoveryConflict('rollback_mismatch')
            c.execute(f'UPDATE {_JOURNAL} SET undone=1 WHERE id=?', (change_id,))
            return dict(status='rolled_back', removed=int(any(t == 'listings' for t, *_ in json.loads(row['changes']))))


@contextmanager
def copy_snapshot(snapshot_path, *, media_dir=None):
    """A disposable database backup with its own media directory and atomic journal."""
    root = _media_root(media_dir or Path(snapshot_path).parent / 'media')
    with TemporaryDirectory(prefix='figures-history-') as directory:
        path = Path(directory) / 'copy.sqlite'
        (path.parent / 'media').mkdir()
        with s.db(snapshot_path, read_only=True) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
            target.execute(f'''CREATE TABLE {_JOURNAL}(
                id TEXT PRIMARY KEY, family TEXT, revision TEXT, before_hash TEXT,
                after_hash TEXT, changes TEXT, undone INTEGER)''')
            target.commit()
        yield _Copy(path, root)


def dry_run(snapshot_path, post, *, media_dir=None):
    """Measure one repair, repeat from new evidence and verify a complete rollback."""
    with copy_snapshot(snapshot_path, media_dir=media_dir) as copy:
        plan = copy.prepare(post)
        if plan.status != 'ready':
            return dict(plan=plan.summary(), added=0, replay_added=0, rolled_back=False)
        result = copy.apply(plan)
        repeat = copy.apply(copy.prepare(post))
        if repeat != {'status': 'unchanged', 'added': 0}:
            raise RecoveryConflict('not_idempotent')
        undo = copy.rollback(result['change_id'])
        if copy.prepare(post) != plan:
            raise RecoveryConflict('rollback_mismatch')
        return dict(plan=plan.summary(), added=result['added'], replay_added=repeat['added'],
                    rolled_back=undo['removed'] == 1)
