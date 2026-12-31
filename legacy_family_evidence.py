"""Library-only links from an independently verified historical gallery.

The archive reader supplies a complete proof. Its checksum detects accidental
edits. The saved owner decision, live offers and original media remain binding.
"""
from hashlib import sha256
import json
from pathlib import Path

import albums
import edition_checks
import family_category
import nsfw_policy
import nsfw_shadow
import review_media
import storage as s
from domain import accepts, digest


def checksum(record):
    data = {k: v for k, v in record.items() if k != 'checksum'}
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return sha256(encoded.encode('utf-8')).hexdigest()


def _shared_answer(c, family, owner, shared, items):
    """A shared gallery needs independent owner answers for all its positions."""
    url = items[0]['url']
    if (not isinstance(shared, dict) or shared.get('source') != url
            or shared.get('grouping') != 'variants' or shared.get('category') != 'adult'
            or shared.get('families') != [family] or shared.get('outside_interest')
            or shared.get('at') != owner['at'] or shared.get('note') != owner['note']
            or type(shared.get('number')) is not int or shared['number'] < 1):
        return False
    audits = shared.get('audit_case_ids')
    if (not isinstance(audits, list) or not audits
            or any(not isinstance(key, str) or not key.startswith('A-') or len(key) <= 2 for key in audits)
            or len(set(audits)) != len(audits)):
        return False
    lots = shared.get('listings')
    fingerprints = {item.get('source_fingerprint') for item in items}
    versions = {version for item in items if (version := review_media.feed_version(c, item))}
    if (not isinstance(lots, list) or len(lots) != len(items)
            or any(not isinstance(lot, str) for lot in lots)
            or sorted(lots) != sorted(item['lot'] for item in items)
            or not all(fingerprints) or shared.get('fingerprints') != sorted(fingerprints)
            or shared.get('feed_versions') != sorted(versions)):
        return False
    numbers = shared.get('applied_category_reviews')
    if (not isinstance(numbers, list) or len(numbers) != len(items)
            or any(type(number) is not int or number < 1 for number in numbers)
            or len(set(numbers)) != len(numbers)):
        return False
    identities = {nsfw_policy.identity(item): item for item in items}
    for number in numbers:
        try:
            review = s.get(c, nsfw_policy.REVIEW_KIND, number)
        except LookupError:
            return False
        key = review.get('key')
        if (not isinstance(key, str) or key not in identities or review.get('state') != 'adult'
                or review.get('decision_origin') != 'owner' or review.get('updated') != owner['at']
                or review.get('reason') != owner['note']):
            return False
        candidates = review.get('items', [review.get('item')])
        if not isinstance(candidates, list) or not candidates:
            return False
        item = identities.pop(key)
        for candidate in [review.get('item'), *candidates]:
            if (not isinstance(candidate, dict) or candidate.get('url') != url
                    or nsfw_policy.identity(candidate) != key or nsfw_policy.explicit_age_conflict(candidate)
                    or not family_category._same_review_media(c, item, candidate)
                    or nsfw_shadow.classifier_text([candidate]) != nsfw_shadow.classifier_text([item])
                    or any(candidate.get(field) != item.get(field) for field in
                           ('gallery_urls', 'gallery_cache', 'photo_scope'))):
                return False
    return not identities


def _valid_offer(c, item, proof, record, meta, owner):
    key = nsfw_policy.identity(item)
    feedback = meta.get('nsfw:feedback:' + key)
    source = meta.get('shared-gallery-owner:' + digest(item['url']))
    if record != dict(identity=key, listing_hash=sha256(s.dump(item).encode('utf-8')).hexdigest(),
                      feedback=feedback, shared=source):
        return False
    if (proof['protected'] or proof['assignment'] or not proof['files']
            or item.get('identity_ambiguous') or meta.get('edition:ambiguous:' + item['key'])
            or item.get('nsfw_status') not in ('', 'review', 'adult')
            or bool(item.get('nsfw')) != (item.get('nsfw_status') == 'adult')
            or meta.get('nsfw:model-feedback:' + key) or meta.get('nsfw:conflict:' + key)
            or meta.get('nsfw:veto:' + key) or nsfw_policy.duplicate_promotion(c, item)
            or not item.get('source_fingerprint') or not item.get('source_photo_count')
            or len(proof['files']) != item['source_photo_count']):
        return False
    if source is not None and (not isinstance(source, dict) or source.get('outside_interest')
                               or source.get('grouping') == 'distinct' or source.get('category') != 'adult'):
        return False
    if feedback is not None and (not isinstance(feedback, dict) or feedback.get('decision') != 'adult'
                                 or feedback.keys() != {'decision', 'reason', 'at'}
                                 or not family_category._review_time(feedback['at']) or not isinstance(feedback['reason'], str)
                                 or not feedback['reason'].strip()
                                 or nsfw_policy.explicit_age_conflict(dict(nsfw_reason=feedback['reason']))):
        return False
    if owner['source'] == 'previous-reviewed-family-gallery':
        return feedback == dict(decision='adult', at=owner['at'], reason=owner['note'])
    return source is None and (feedback is None or family_category._review_time(feedback['at'])
                               < family_category._review_time(owner['at']))


def _verified(c, family, offers, snapshot, meta, record, owner):
    if not isinstance(record, dict) or not isinstance(owner, dict):
        return False
    source = owner.get('source')
    if (source not in ('family-review', 'previous-reviewed-family-gallery')
            or owner.get('category') != 'adult' or not family_category._review_time(owner.get('at'))
            or not isinstance(owner.get('note'), str)
            or 'catalog_snapshot' in owner or owner.get('review_invalidated') or owner.get('ordinary_only')
            or nsfw_policy.explicit_age_conflict(dict(nsfw_reason=owner.get('note')))
            or record.keys() != {'version', 'family', 'source', 'case_id', 'owner', 'text', 'ordered_lots',
                                 'catalog_snapshot', 'offers', 'interests', 'checksum'}
            or type(record['version']) is not int or record['version'] != 1
            or record['family'] != family or record['source'] != source or record['case_id'] != 'F-' + family
            or record['owner'] != owner or record['catalog_snapshot'] != snapshot
            or not isinstance(record['interests'], dict)
            or any(not key.isascii() or not key.isdecimal() or not isinstance(value, str) or not value
                   for key, value in record['interests'].items())
            or record['checksum'] != checksum(record)):
        return False
    items = {item['lot']: item for item, _ in offers}
    order = record['ordered_lots']
    entries = record['offers']
    if (not isinstance(order, list) or not isinstance(entries, dict) or not items
            or len(items) != len(offers) or len(order) != len(items) or len(snapshot) != len(items)
            or any(not isinstance(lot, str) for lot in order) or set(order) != items.keys()
            or entries.keys() != items.keys() or {row['lot'] for row in snapshot} != items.keys()
            or len({nsfw_policy.identity(item) for item in items.values()}) != len(items)):
        return False
    text = nsfw_shadow.classifier_text([items[lot] for lot in order])
    if text != record['text'] or owner.get('text_input') != 'text:' + sha256(text.encode('utf-8')).hexdigest():
        return False
    evidence = family_category._evidence([(items[row['lot']], row) for row in snapshot])
    if any(owner.get(k) != v for k, v in evidence.items() if k != 'text_input'):
        return False
    if (c.execute('SELECT count(*) FROM family_members WHERE family=?', (family,)).fetchone()[0]
            != len({row['edition'] for row in snapshot})):
        return False
    if c.execute('SELECT 1 FROM family_redirects WHERE old=?', (family,)).fetchone():
        return False
    by_url = {}
    for row in snapshot:
        item = items[row['lot']]
        by_url.setdefault(item['url'], []).append(item)
        if not _valid_offer(c, item, row, entries[item['lot']], meta, owner):
            return False
    if source == 'previous-reviewed-family-gallery':
        for url, positions in by_url.items():
            if not _shared_answer(c, family, owner, meta.get('shared-gallery-owner:' + digest(url)), positions):
                return False
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    files = {name for row in snapshot for name in row['files']}
    return files == albums.usable_files(folder, files)


def matches(c, family, offers, snapshot, meta, interests):
    """Return display links only, never a release status or a notification grant."""
    record = meta[family_category.HISTORICAL_EVIDENCE + family]
    owner = meta.get('family-category-owner:' + family)
    if not _verified(c, family, offers, snapshot, meta, record, owner):
        return {}
    allowed = record['interests']
    decision_at = family_category._review_time(owner['at'])
    result = {}
    for q in interests:
        created = family_category._review_time(q.get('created'))
        if (not created or created >= decision_at or not q.get('revision')
                or allowed.get(str(q['id'])) != q['revision']):
            continue
        try:
            if s.get(c, 'interests', q['id']) != q:
                continue
        except LookupError:
            continue
        for item, _ in offers:
            visible = edition_checks.annotate(dict(item))
            if item['key'] not in q.get('excluded_editions', []) and accepts(q, visible) and s.within(q, visible):
                result.setdefault(item['lot'], {})[q['id']] = 100
    return result
