"""Verified reimports of a seller quote. Keep every original lot and its history."""
import json

from domain import digest
import feed_queue


def records(c):
    for value, in c.execute("SELECT value FROM metadata WHERE key GLOB 'same-post-quote:*'"):
        yield json.loads(value)


def latest(c, proof):
    from storage import meta
    return meta(c, feed_queue.latest_key(proof))


def stamp(c, url, *, price_lines=False):
    """Only the exact, still-unified editions and album at this revision."""
    rows = c.execute("""SELECT l.value, a.files, m.family, m.variant, m.manual
          FROM listings l JOIN family_members m ON l.edition=m.edition
          LEFT JOIN albums a ON l.lot=a.lot
          WHERE json_extract(l.value,'$.url')=? ORDER BY l.lot""", (url,))
    from storage import meta
    state = [tuple(row) for row in rows]
    if price_lines:
        # A repeat import adds the derived count to older shared listings.
        # Keep hashing the exact source count, ordered files and all other fields.
        for i, (raw, files, *membership) in enumerate(state):
            item = json.loads(raw)
            count = item.get('source_photo_count')
            if (item.get('variant') and item.get('photo_scope') == 'shared'
                    and type(count) is int and count > 0 and len(json.loads(files or '[]')) == count
                    and 'shared_photo_count' not in item):
                item['shared_photo_count'] = count
            state[i] = (json.dumps(item,sort_keys=True,ensure_ascii=False),files,*membership)
    state.append(meta(c, 'review-original-album:'+digest(url)))
    return digest(json.dumps(state, sort_keys=True, ensure_ascii=False))


def current(c, *, warnings=None, categories=None):
    import publication_gallery
    from photo_clarification import allowed_frames
    from storage import meta

    proofs = {p['url']: p for p in records(c) if p['latest'] == latest(c, p)
              and p['stamp'] == stamp(c, p['url'], price_lines=bool(p.get('price_heading')))}
    if not proofs:
        return
    reports = publication_gallery.compositions(c, proofs)
    allowed = allowed_frames(c, {n for p in proofs.values() for n in p['files']}, warnings=warnings,
                             categories=categories)
    for url, p in proofs.items():
        if (p['composition'] == reports[url] and allowed.issuperset(p['files'])
                and not any(meta(c, 'photo-history-warning:'+digest(url, fp))
                            for fp in (None, '', p['fingerprint']))):
            yield p


def archived(c, cases, *, warnings=None, categories=None):
    groups = {key: p['url'] for p in current(c, warnings=warnings, categories=categories) for key in p['keys']}
    result = set()
    for case in cases:
        keys = set(case.get('keys', ()))
        if (case.get('kind') != 'nsfw' and len(keys) > 1 and keys <= groups.keys()
                and len({groups[k] for k in keys}) == 1):
            result.add(case['id'])
    return result
