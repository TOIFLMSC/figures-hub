"""Project only current individual images from a mixed source. No DB mutations."""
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


def _current(c, items, *, delivery=False):
    """Resolve guarded lots once. A blocked lot must still suppress legacy fallback."""
    mixed = {k.split(':', 1)[1] for k, in c.execute(
        "SELECT key FROM metadata WHERE key GLOB 'feed-composition-mixed:*'")}
    answers = c.execute("""SELECT json_extract(value,'$.lot'),json_extract(value,'$.source')
                           FROM metadata WHERE key GLOB 'photo-clarification:*'""").fetchall()
    answered = {lot for lot, _ in answers}
    answered_sources = {url for _, url in answers if url}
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
    if not targets:
        return {}
    from photo_clarification import Projection
    keys = {row[0] for row in c.execute(
        'SELECT DISTINCT edition FROM listings WHERE lot IN (SELECT value FROM json_each(?))',
        (json.dumps(list(targets)),))}
    by_lot = Projection(c, keys, warnings=warnings if shared else None).by_lot
    result = {}
    for lot, item in targets.items():
        a = by_lot.get(lot)
        result[lot] = None
        if (not a or a.protected or a.conflict or a.item['url'] != item['url']
                or a.item.get('source_fingerprint') != item.get('source_fingerprint')):
            continue
        result[lot] = a
    return result


def scoped(c, items, *, delivery=False):
    """Return portrait names only. Missing key keeps legacy handling, [] blocks fallback."""
    return {lot: [n for n in a.shown if n in a.assigned] if a else []
            for lot, a in _current(c, items, delivery=delivery).items()}


def gallery(c, items):
    """Keep accessories separate from the portrait list used as evidence."""
    result = {}
    for lot, album in _current(c, items).items():
        portraits, accessories = [], []
        if album:
            for name in album.shown:
                if name in album.assigned:
                    portraits.append('/api/media/' + name)
                if name in album.accessories:
                    accessories.append('/api/media/' + name)
        result[lot] = portraits, accessories
    return result


def blocked_covers(c, presentations):
    """A historical accessory cannot become a family cover when its gallery goes dark."""
    covers = {p['family_id']: p['family_cover'].removeprefix('/api/media/')
              for p in presentations.values() if p.get('family_cover')}
    if not covers:
        return set()
    # The same publication can acquire a new lot on reimport. Limit the exclusion
    # to its families, so an unrelated listing can still use the same image.
    claims = c.execute("""SELECT m.family, frame.key
        FROM metadata p
        JOIN json_each(p.value, '$.labels') frame
        JOIN listings l ON l.lot=json_extract(p.value,'$.lot')
                      OR json_extract(l.value,'$.url')=json_extract(p.value,'$.source')
        JOIN family_members m ON m.edition=l.edition
        WHERE p.key GLOB 'photo-clarification:*' AND frame.value='accessory'""")
    return {family for family, name in claims if covers.get(family) == name}
