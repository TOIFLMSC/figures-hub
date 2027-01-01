"""Read-only photo selection for ordinary-only views and delivery."""
from collections import defaultdict
import json
from pathlib import Path

import albums
from domain import digest
import storage as s


def _binding(c, item, selected, files):
    source = item.get('source_url') or item['url'].rpartition('/')[0]
    latest = s.meta(c, 'feed:latest:' + digest(source, item['url']))
    return digest(item['lot'], item['key'], item['url'], item.get('source_fingerprint'), latest,
                  selected, files, item.get('gallery_urls'), item.get('gallery_cache'), item.get('image'))


def remember_binding(c, lot):
    """Bind the owner's selected frames to the album and publication reviewed in the UI."""
    row = c.execute('SELECT l.value,a.files FROM listings l LEFT JOIN albums a ON a.lot=l.lot '
                    'WHERE l.lot=?', (lot,)).fetchone()
    selected = s.meta(c, 'photo-assignment:' + lot, [])
    proof = _binding(c, json.loads(row['value']), selected, json.loads(row['files'] or '[]'))
    s.remember(c, 'photo-assignment-proof:' + lot, proof)


def _selected(c, item, files, selected, proof, shared, excluded):
    if item.get('source_superseded') or item.get('identity_ambiguous'):
        return []
    if not isinstance(selected, list) or not all(isinstance(name, str) for name in selected):
        return []
    if selected and proof and proof != _binding(c, item, selected, files):
        return []
    local = ['/api/media/' + name for name in files]
    local = albums.clean_product_gallery(item, local, excluded)
    cache = item.get('gallery_cache') or {}
    if selected:
        frames = s.assignment_frames(item, local, selected)
        if not set(selected) <= set(frames):
            return []
        # Historical local assignments name the exact content. A mutable URL
        # alone cannot establish the identity of an old remote frame.
        if not proof and any(url not in local for url in selected):
            return []
        names = [cache.get(url, url).removeprefix('/api/media/') for url in selected]
    elif shared or item.get('photo_scope') or item.get('shared_variant_ids'):
        return []
    else:
        names = [url.removeprefix('/api/media/') for url in local]
        names.extend(value.removeprefix('/api/media/') for value in cache.values())
    return [name for name in dict.fromkeys(names) if albums.FILE.fullmatch(name) and name not in excluded]


def names(c, items, *, folder=None, excluded=None):
    """Read complete source siblings, even if the current search shows only one lot."""
    import photo_attribution
    items = {d['lot']: d for d in items}
    if not items:
        return {}
    folder = folder or Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if excluded is None:
        excluded = albums.promotional_frames(folder)
    clarified = photo_attribution.scoped(c, items.values())
    sources = defaultdict(list)
    for row in c.execute("""SELECT l.value, a.files, p.value AS selection, b.value AS proof,
                                   m.family, m.variant
                            FROM listings l LEFT JOIN albums a ON a.lot=l.lot
                            LEFT JOIN family_members m ON m.edition=l.edition
                            LEFT JOIN metadata p ON p.key='photo-assignment:'||l.lot
                            LEFT JOIN metadata b ON b.key='photo-assignment-proof:'||l.lot
                            WHERE json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))""",
                         (json.dumps(list({d['url'] for d in items.values()})),)):
        item = json.loads(row['value'])
        sources[item['url']].append((item, row))
    result = {lot: [] for lot in items}
    for siblings in sources.values():
        identities = {(row['family'], row['variant']) for _, row in siblings}
        shared = len(identities) > 1 or any(item.get('photo_scope') for item, _ in siblings)
        assigned = defaultdict(set)
        for item, row in siblings:
            lot = item['lot']
            selected = json.loads(row['selection'] or '[]')
            files = json.loads(row['files'] or '[]')
            if lot in clarified:
                chosen = clarified[lot]
            else:
                chosen = _selected(c, item, files, selected, json.loads(row['proof'] or 'null'), shared, excluded)
            # A stale sibling cannot grant use of a frame it still claims.
            cache = item.get('gallery_cache') or {}
            if isinstance(selected, list):
                for url in selected:
                    if isinstance(url, str):
                        assigned[cache.get(url, url).removeprefix('/api/media/')].add((row['family'], row['variant']))
            for name in chosen:
                assigned[name].add((row['family'], row['variant']))
            if lot in items and row['family'] and item['key'] == items[lot]['key']:
                result[lot] = chosen
        for item, _ in siblings:
            lot = item['lot']
            if lot in result:
                result[lot] = [name for name in result[lot] if len(assigned[name]) == 1]
    usable = albums.usable_files(folder, {name for frames in result.values() for name in frames})
    return {lot: [name for name in frames if name in usable] for lot, frames in result.items()}


def urls(c, items, **options):
    return {lot: ['/api/media/' + name for name in frames]
            for lot, frames in names(c, items, **options).items()}


def restrict(item, photos):
    """Keep only the verified local media in a search response."""
    for field in ('shared_photos', 'accessory_photos', 'publication_photos', 'family_cover', 'family_cover_kind', 'cover', 'art', 'album_version',
                  'photo_ids', 'photo_fingerprints', 'gallery_source', 'shared_photo_count'):
        item.pop(field, None)
    item.update(photos=photos, image='', gallery_cache={}, gallery_urls=[], source_photo_count=len(photos),
                photo_scope='assigned' if photos else 'shared')
