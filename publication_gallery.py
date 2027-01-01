"""A shared view of one verified publication, never a portrait assignment."""
from collections import defaultdict
import json

import edition_checks
import feed_composition
import feed_queue


def records(c):
    for raw, in c.execute("SELECT value FROM metadata WHERE key GLOB 'publication-family:*'"):
        yield json.loads(raw)


def current(c, families=None):
    """A split, reimport, extra sibling or new source revision invalidates the proof."""
    proofs = {p['source']: p for p in records(c) if families is None or p['family'] in families}
    if not proofs:
        return {}
    latest = edition_checks.source_revisions(c)
    grouped = defaultdict(list)
    for row in c.execute("""SELECT json_extract(l.value,'$.url') AS source,
            json_extract(l.value,'$.source_fingerprint'),l.lot,l.edition,m.family,m.variant,
            json_extract(l.value,'$.source_url')
            FROM listings l LEFT JOIN family_members m ON l.edition=m.edition
            WHERE source IN (SELECT value FROM json_each(?))""", (json.dumps(list(proofs)),)):
        grouped[row[0]].append(row)
    result = {}
    from storage import meta
    for url, rows in grouped.items():
        p = proofs[url]
        fp = p['fingerprint']
        if (not fp or latest.get(url, {fp}) != {fp} or
                meta(c, feed_queue.latest_key(dict(url=url, source=rows[0][6]))) != p.get('latest') or
                any(row[1] != fp or row[4] != p['family'] for row in rows) or
                sorted(row[2] for row in rows) != p['lots'] or
                sorted({row[3] for row in rows}) != p['keys'] or
                len({row[5] for row in rows}) != len(p['keys'])):
            continue
        result[p['family']] = p
    return result


def frames(c, proof, projection):
    """Use originals present for all members. The review cache cannot add a frame."""
    albums = []
    for lot in proof['lots']:
        album = projection.by_lot.get(lot)
        if not album or album.protected or album.conflict or album.legacy or album.version_conflict:
            return []
        albums.append(projection.visible(album))
    original = feed_composition.source_album(c, proof['source'], source_fingerprint=proof['fingerprint'])
    if not original:
        rows = [json.loads(r[0] or '[]') for r in c.execute(
            'SELECT files FROM albums WHERE lot IN (SELECT value FROM json_each(?)) ORDER BY lot',
            (json.dumps(proof['lots']),))]
        if len(rows) != len(albums) or not rows or any(set(r) != set(rows[0]) for r in rows):
            return []
        original = rows[0]
    visible = set(original)
    common = set()
    for album in albums:
        visible.intersection_update(album.shown)
        common.update(album.common)
        visible.difference_update(album.accessories)
        visible.difference_update(n for n, label in album.answer.get('labels', {}).items()
                                  if label in ('ad', 'accessory'))
    # Manual group photos precede a preview hint. Neither is proof of identity.
    preview = proof.get('preview')
    if any(preview in a.assigned for a in albums):
        preview = None
    return sorted(dict.fromkeys(n for n in original if n in visible),
                  key=lambda n: (n not in common, n != preview))


def present(c, offers, presentations):
    """Only the full library receives the common view, after the portrait filter."""
    from photo_clarification import Projection
    for d in offers.values():
        d.pop('publication_photos', None)
        d.pop('publication_price', None)
    proofs = current(c, {p['family_id'] for p in presentations.values()})
    if not proofs:
        return
    projection = Projection(c, {k for p in proofs.values() for k in p['keys']})
    for p in proofs.values():
        photos = ['/api/media/' + n for n in frames(c, p, projection)]
        for key in p['keys']:
            display = presentations.get(key)
            if display and p['labels'].get(key):
                display.setdefault('variant_label', p['labels'][key])
        for lot in p['lots']:
            if lot in offers:
                d = offers[lot]
                hint = p.get('evidence_prices', {}).get(d['key'])
                if hint and not d.get('price') and d.get('source_fingerprint') == p['fingerprint']:
                    d['publication_price'] = hint
            if photos and lot in offers:
                offers[lot]['publication_photos'] = photos
