"""Verified reimports of a seller quote. Keep every original lot and its history."""
import json

from domain import digest
import review_media


def records(c):
    for value, in c.execute("SELECT value FROM metadata WHERE key GLOB 'same-post-quote:*'"):
        yield json.loads(value)


def stamp(c, url):
    """Only the exact, still-unified editions and album at this revision."""
    rows = c.execute("""SELECT l.value, a.files, m.family, m.variant, m.manual
          FROM listings l JOIN family_members m ON l.edition=m.edition
          LEFT JOIN albums a ON l.lot=a.lot
          WHERE json_extract(l.value,'$.url')=? ORDER BY l.lot""", (url,))
    return digest(json.dumps([(json.loads(raw), files, family, variant, manual,
                               review_media.feed_version(c, json.loads(raw)))
                              for raw, files, family, variant, manual in rows],
                             sort_keys=True, ensure_ascii=False))


def current(c):
    for proof in records(c):
        if stamp(c, proof['url']) == proof['stamp']:
            yield proof


def archived(c, cases):
    groups = {key: p['url'] for p in current(c) for key in p['keys']}
    result = set()
    for case in cases:
        keys = set(case.get('keys', ()))
        if (case.get('kind') != 'nsfw' and len(keys) > 1 and keys <= groups.keys()
                and len({groups[k] for k in keys}) == 1):
            result.add(case['id'])
    return result
