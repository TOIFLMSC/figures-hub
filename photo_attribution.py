"""Project current images and reserve accessory frames within their family."""
from collections import defaultdict
import json

from domain import digest


def _legacy(c, shared):
    """Check singleton survivors against the same feed warnings used by the review."""
    if not shared:
        return set(), {}
    import historical_photos
    token = (c.total_changes, c.execute('PRAGMA data_version').fetchone()[0])
    cached = getattr(c, '_legacy_warning_cache', None)
    if cached and cached[0] == token and c.in_transaction:
        return cached[1:]
    warnings = historical_photos.warnings_by_url(c)
    singletons = {url for url, in c.execute("""SELECT json_extract(value,'$.url') AS source
        FROM listings WHERE source IN (SELECT value FROM json_each(?))
        GROUP BY source HAVING count(*)=1""", (json.dumps(list(warnings)),))} if warnings else set()
    if c.in_transaction and hasattr(c, '__dict__'):
        c._legacy_warning_cache = token, singletons, warnings
    return singletons, warnings


def family_accessories(c):
    """Include historical labels even when the original gallery is no longer visible."""
    token = (c.total_changes, c.execute('PRAGMA data_version').fetchone()[0])
    cached = getattr(c, '_family_accessory_cache', None)
    if cached and cached[0] == token and c.in_transaction:
        return cached[1]
    # Reimports can change the lot ID while preserving the same publication.
    claims = c.execute("""SELECT m.family, frame.key
        FROM metadata p
        JOIN json_each(p.value, '$.labels') frame
        JOIN listings l ON l.lot=json_extract(p.value,'$.lot')
                      OR json_extract(l.value,'$.url')=json_extract(p.value,'$.source')
        JOIN family_members m ON m.edition=l.edition
        WHERE p.key GLOB 'photo-clarification:*' AND frame.value='accessory'""")
    result = defaultdict(set)
    for family, name in claims:
        result[family].add(name)
    if c.in_transaction and hasattr(c, '__dict__'):
        c._family_accessory_cache = token, result
    return result


def _overlaps(c, items, reserved):
    """Look up ordinary albums in affected families in one batch, including cached URLs."""
    if not reserved or not items:
        return {}
    rows = c.execute("""SELECT l.lot, m.family, a.files, l.value
        FROM family_members m JOIN listings l ON l.edition=m.edition
        LEFT JOIN albums a ON a.lot=l.lot
        WHERE m.family IN (SELECT value FROM json_each(?))""", (json.dumps(list(reserved)),))
    result = {}
    for lot, family, local, value in rows:
        if lot not in items:
            continue
        item = json.loads(value)
        values = [*json.loads(local or '[]'), *(item.get('gallery_cache') or {}).values(),
                  *(item.get('gallery_urls') or []), item.get('image', '')]
        names = {str(v).removeprefix('/api/media/') for v in values}
        if not names.isdisjoint(reserved[family]):
            result[lot] = names
    return result


def _current(c, items, *, delivery=False):
    """Resolve guarded lots once. A blocked lot must still suppress legacy fallback."""
    mixed = {k.split(':', 1)[1] for k, in c.execute(
        "SELECT key FROM metadata WHERE key GLOB 'feed-composition-mixed:*'")}
    answers = c.execute("""SELECT json_extract(value,'$.lot'),json_extract(value,'$.source')
                           FROM metadata WHERE key GLOB 'photo-clarification:*'""").fetchall()
    answered = {lot for lot, _ in answers}
    answered_sources = {url for _, url in answers if url}
    # The shared album lives only in the library. Never let a legacy attachment
    # impersonate a portrait when the common publication has been grouped.
    import publication_gallery
    answered_sources.update(p['source'] for p in publication_gallery.records(c))
    # Several aliases becoming one variant must never promote a common
    # album to portrait evidence, even after its display proof expires.
    import same_post_quotes
    answered_sources.update(p['url'] for p in same_post_quotes.records(c))
    holds = {k.split(':',1)[1] for k, in c.execute(
        "SELECT key FROM metadata WHERE key GLOB 'photo-history-warning:*'")}
    items = list(items)
    shared = {d['url'] for d in items if d.get('photo_scope')=='shared'}
    singletons, warnings = _legacy(c, shared)
    # A legacy gallery may have one owner-selected portrait and unassigned siblings.
    # A private delivery must never fall back to the full album for any of them.
    selected_sources = set()
    if delivery:
        selected_sources = {url for url, in c.execute("""
            SELECT DISTINCT json_extract(l.value,'$.url') FROM listings l
            JOIN metadata m ON m.key='photo-assignment:'||l.lot
            WHERE json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))
            AND json_array_length(m.value)>0""", (json.dumps([d['url'] for d in items]),))}
    guarded = mixed | holds
    targets = {d['lot']: d for d in items if d['lot'] in answered or d['url'] in selected_sources or
               d['url'] in answered_sources or
               (d['url'] in shared and d['url'] in singletons) or
               digest(d['url'], d.get('source_fingerprint')) in guarded}
    reserved = family_accessories(c) if answers else {}
    by_item = {d['lot']: d for d in items}
    overlaps = _overlaps(c, by_item, reserved)
    candidates = overlaps.keys() - targets.keys()
    targets.update({lot: by_item[lot] for lot in candidates})
    if not targets:
        return {}, set()
    from photo_clarification import Projection
    keys = {row[0] for row in c.execute(
        'SELECT DISTINCT edition FROM listings WHERE lot IN (SELECT value FROM json_each(?))',
        (json.dumps(list(targets)),))}
    projection = Projection(c, keys, warnings=warnings if shared else None, reserved=reserved)
    result = {}
    ordinary = set()
    for lot, item in targets.items():
        a = projection.by_lot.get(lot)
        result[lot] = [], []
        if (not a or a.protected or a.conflict or a.item['url'] != item['url']
                or a.item.get('source_fingerprint') != item.get('source_fingerprint')):
            continue
        a = projection.visible(a)
        if lot in candidates and not (a.mixed or a.owner or a.answer):
            ordinary.add(lot)
            portraits = [name for name in a.shown if name in overlaps[lot]]
        else:
            portraits = [name for name in a.shown if name in a.assigned]
        result[lot] = portraits, [name for name in a.shown if name in a.accessories]
    return result, ordinary


def evidence(c, items, *, delivery=False):
    """Distinguish filtered ordinary albums from owner-selected evidence."""
    current, ordinary = _current(c, items, delivery=delivery)
    return {lot: portraits for lot, (portraits, _) in current.items()}, ordinary


def scoped(c, items, *, delivery=False):
    """Return portrait names only. Missing key keeps legacy handling, [] blocks fallback."""
    return evidence(c, items, delivery=delivery)[0]


def gallery(c, items):
    """Keep accessories separate from the portrait list used as evidence."""
    current, _ = _current(c, items)
    return {lot: (['/api/media/' + n for n in portraits], ['/api/media/' + n for n in accessories])
            for lot, (portraits, accessories) in current.items()}


def blocked_covers(c, presentations):
    """A historical accessory cannot become a family cover when its gallery goes dark."""
    covers = {p['family_id']: p['family_cover'].removeprefix('/api/media/')
              for p in presentations.values() if p.get('family_cover')}
    if not covers:
        return set()
    return {family for family, names in family_accessories(c).items() if covers.get(family) in names}
