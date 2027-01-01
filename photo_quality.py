"""Local agreement with owner labels. Never request, infer or train a model here."""
from collections import Counter
from dataclasses import replace
import json

import photo_advice
import photo_clarification
import storage


def score(labels, hints):
    counts = Counter(albums=1)
    for name, actual in labels.items():
        hint = hints.get(name)
        if actual == 'accessory':
            counts['accessory'] += 1  # Outside the current Sol taxonomy.
        elif actual == 'unsure':
            counts['owner_unsure'] += 1
        elif hint == 'unsure':
            counts['abstained'] += 1
        elif not isinstance(hint, str) or hint not in photo_clarification.ADVICE:
            counts['missing'] += 1
        else:
            counts['matched' if actual == hint else 'different'] += 1
    return counts


def record(c, step, payload):
    """Freeze counts in the same transaction, from the exact pre-answer projection."""
    if step['step'] != 'photos':
        return
    album = step['album']
    answer = storage.meta(c, album.journal_key)
    if not answer or answer['revision'] != payload['revision'] or answer['case_id'] != payload['case_id']:
        return  # Replay while another side is already awaiting an answer.
    key = 'photo-quality:' + album.revision
    if storage.meta(c, key) is None:
        storage.remember(c, key, score(answer['labels'], photo_advice.suggestions(c, album)))


def _legacy_score(c, album):
    labels = album.answer['labels']
    before = replace(album, answer={}, assigned=set(), choices=list(labels), common=album.common-set(labels))
    hints = photo_advice.suggestions(c, before)
    return score(labels, hints) if hints else None


def freeze_legacy(c, album):
    key = 'photo-quality:' + album.revision
    if not album.answer.get('carried_from') and storage.meta(c, key) is None:
        counts = _legacy_score(c, album)
        if counts:
            storage.remember(c, key, counts)


def summary(c):
    total = Counter()
    frozen = set()
    for key, raw in c.execute("SELECT key,value FROM metadata WHERE key GLOB 'photo-quality:*'"):
        total.update(json.loads(raw))
        frozen.add(key.split(':', 1)[1])
    # Legacy reviews have no score. Reconstruct only an exactly matching advice
    # key. A filename, lot or repeated case alone cannot establish a prediction.
    legacy = {}
    for key, raw in c.execute("SELECT key,value FROM metadata WHERE key GLOB 'photo-clarification:*'"):
        if key.split(':', 1)[1] in frozen:
            continue
        row = json.loads(raw)
        if row.get('method') == 'owner' and not row.get('carried_from'):
            legacy[key] = row
    if legacy:
        lots = [a['lot'] for a in legacy.values()]
        keys = {r[0] for r in c.execute(
            'SELECT edition FROM listings WHERE lot IN (SELECT value FROM json_each(?))', (json.dumps(lots),))}
        projection = photo_clarification.Projection(c, keys)
        for key, row in legacy.items():
            album = projection.by_lot.get(row['lot'])
            labels = row['labels']
            if (not album or album.journal_key != key or album.protected or album.conflict
                    or not set(labels) <= set(album.shown)):
                total['unverified_albums'] += 1
                continue
            counts = _legacy_score(c, album)
            if counts:
                total.update(counts)
            else:
                total['unverified_albums'] += 1
    return {k: total[k] for k in ('albums', 'matched', 'different', 'abstained', 'missing',
                                  'owner_unsure', 'accessory', 'unverified_albums')}
