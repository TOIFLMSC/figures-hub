"""A shared view of one verified publication, never a portrait assignment."""
from collections import defaultdict
import json

import feed_composition
import feed_queue
from domain import digest


def item_proof(d):
    """A reparse of the same source can change the price or the meaning of a variant."""
    fields = ('key', 'lot', 'url', 'source_url', 'source_fingerprint', 'shop_id', 'vendor',
              'name', 'franchise', 'character', 'variant', 'model_family', 'maker', 'scale',
              'height_cm', 'production', 'jan', 'sku', 'evidence', 'currency', 'price',
              'deposit', 'status', 'nsfw', 'nsfw_status', 'source_photo_count', 'photo_scope',
              'source_text', 'source_superseded', 'source_restricted', 'restricted', 'identity_ambiguous',
              'condition', 'deadline', 'expected_by', 'released_on', 'defects', 'gallery_source')
    values = [d.get(field) if field != 'evidence' else (d.get(field) or '').strip().rstrip('.')
              for field in fields]
    return digest(json.dumps(values, sort_keys=True, ensure_ascii=False))


def records(c):
    for raw, in c.execute("SELECT value FROM metadata WHERE key GLOB 'publication-family:*'"):
        yield json.loads(raw)


def compositions(c, proofs, *, legacy_family=False):
    """A blocked retry can modify a report while both fingerprints stay unchanged."""
    from storage import meta
    active = defaultdict(list)
    for raw, in c.execute("""SELECT value FROM metadata WHERE key GLOB 'feed-composition:*'
            AND json_extract(value,'$.url') IN (SELECT value FROM json_each(?)) ORDER BY key""",
            (json.dumps(list(proofs)),)):
        report = json.loads(raw)
        url = report['url']
        if proofs[url]['latest'] in (None, report.get('fingerprint')):
            # Older presentation groups predate this field. An explicit negative
            # adds no options. Never normalize a same-post identity proof.
            if legacy_family and report.get('possible_options') is False:
                del report['possible_options']
            active[url].append(report)
    return {u: digest(json.dumps([active[u], meta(c, feed_composition._context_key(u)),
                                 feed_composition.mixed_media(c, dict(url=u, source_fingerprint=p['fingerprint']))],
                                sort_keys=True, ensure_ascii=False))
            for u, p in proofs.items()}


def current(c, families=None):
    """A split, reimport, extra sibling or new source revision invalidates the proof."""
    proofs = {p['source']: p for p in records(c) if families is None or p['family'] in families}
    if not proofs:
        return {}
    reports = compositions(c, proofs)
    changed = {u: p for u, p in proofs.items() if p.get('composition') != reports[u]}
    if changed:
        reports.update(compositions(c, changed, legacy_family=True))
    grouped = defaultdict(list)
    for row in c.execute("""SELECT json_extract(l.value,'$.url') AS source,
            json_extract(l.value,'$.source_fingerprint'),l.lot,l.edition,m.family,m.variant,
            json_extract(l.value,'$.source_url'),l.value
            FROM listings l LEFT JOIN family_members m ON l.edition=m.edition
            WHERE source IN (SELECT value FROM json_each(?))""", (json.dumps(list(proofs)),)):
        grouped[row[0]].append(row)
    result = {}
    from storage import meta
    for url, rows in grouped.items():
        p = proofs[url]
        fp = p['fingerprint']
        if (not fp or p.get('composition') != reports[url] or
                meta(c, feed_queue.latest_key(dict(url=url, source=rows[0][6]))) != p.get('latest') or
                any(row[1] != fp or row[4] != p['family'] for row in rows) or
                any(p.get('items', {}).get(row[2]) != item_proof(json.loads(row[7])) for row in rows) or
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
    from photo_clarification import Projection, allowed_frames
    for d in offers.values():
        d.pop('publication_photos', None)
        d.pop('publication_price', None)
    proofs = current(c, {p['family_id'] for p in presentations.values()})
    if not proofs:
        return
    projection = Projection(c, {k for p in proofs.values() for k in p['keys']})
    galleries = {f: frames(c, p, projection) for f, p in proofs.items()}
    allowed = allowed_frames(c, {n for names in galleries.values() for n in names})
    for p in proofs.values():
        photos = ['/api/media/' + n for n in galleries[p['family']] if n in allowed]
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
