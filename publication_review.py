"""Reconcile proven variants of one seller post. No owner vote or model call."""
from pathlib import Path
import json

import choice_review
import duplicate_review_pilot as pilot
import forum
import nightly_review
import photo_clarification
import publication_family
import publication_gallery
import storage


def sources(c):
    return [r[0] for r in c.execute("""
        SELECT json_extract(l.value,'$.url') AS url FROM listings l
        JOIN family_members m ON l.edition=m.edition
        GROUP BY url HAVING count(DISTINCT m.family)>1 ORDER BY url""") if r[0]]


def reserved(c, manifest):
    cases, reviews, pairs = nightly_review.reserved(c)
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if (folder/'nsfw-retrained-audit.sqlite').is_file():
        from nightly_family_forecasts import reserved_family_reviews
        reviews.update(reserved_family_reviews(folder)[1])
    keys = {k for pair in pairs for k in pair}
    for spec in manifest['cases']:
        if spec['id'] in cases or spec.get('signed_pilot') or spec.get('nightly_control'):
            keys.update(spec.get('keys', ()))
    for raw, in c.execute("""SELECT value FROM records WHERE kind='nsfw_reviews'
            AND id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(reviews)),)):
        row = json.loads(raw)
        keys.update(i.get('key') for i in row.get('items') or [row.get('item') or {}])
    return keys


def proposals(c, manifest):
    held = reserved(c, manifest)
    for url in sources(c):
        plan = publication_family.plan(c, url, carry_photos=True)
        if plan and held.isdisjoint(plan['keys']):
            yield url, plan


def _preview(c, albums):
    # Prefer an existing joint hint, then a frame of the complete set. This is
    # a display order only. No extra inference, assignment or training label.
    import photo_advice
    hints = [(a, photo_advice.suggestions(c, a)) for a in albums]
    for a, labels in hints:
        for name in a.shown:
            if labels.get(name) == 'shared':
                return name
    for a, labels in hints:
        if pilot.explicit_figure_bundle(a.item):
            return next((n for n in a.shown if labels.get(n) == 'character'), None)


def apply(c, manifest, url, plan):
    if not reserved(c, manifest).isdisjoint(plan['keys']):
        raise ValueError('Сравнение вошло в контрольную выборку.')
    projection = photo_clarification.Projection(c, plan['keys'])
    albums = [projection.by_lot[lot] for lot in plan['lots'] if lot in projection.by_lot]
    answered = {row[0] for row in c.execute("""SELECT json_extract(value,'$.lot')
            FROM metadata WHERE key GLOB 'photo-clarification:*'
            AND json_extract(value,'$.source')=?""", (url,))}
    if answered - {a.lot for a in albums if a.answer}:
        raise ValueError(photo_clarification.CHANGED)
    if (len(albums) != len(plan['lots']) or not choice_review.compatible(albums) or
            any(a.legacy or a.owner for a in albums)):
        raise ValueError('Проверить состав или ручное назначение фото.')
    for album in albums:
        if album.answer and album.answer.get('ownership') != pilot.pilot_signature(album.ownership):
            raise ValueError(photo_clarification.CHANGED)
    preview = _preview(c, albums)
    family = publication_family.apply(c, url, plan['revision'], carry_photos=True)
    choice_review.carry(c, plan['keys'], albums)
    key = 'publication-family:' + family
    proof = storage.meta(c, key)
    stamp = publication_gallery.compositions(c, {url: proof})[url]
    storage.remember(c, key, dict(proof, preview=preview, composition=stamp))
    return family


def sweep(database, manifest):
    """Plan in a read snapshot. Revalidate each group under a short write lock."""
    path = Path(database).resolve().with_name('duplicate-review-current.json')
    with storage.db(database, read_only=True) as c:
        pending = list(proposals(c, manifest))
    done = 0
    for url, plan in pending:
        try:
            with forum._guard, storage.db(database) as c:
                if not path.is_file() or json.loads(path.read_bytes()) != manifest:
                    break
                apply(c, manifest, url, plan)
            done += 1
        except ValueError:
            # An owner edit or source update won the race. Leave the question intact.
            continue
    return done
