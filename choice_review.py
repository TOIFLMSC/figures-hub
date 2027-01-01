"""Apply an explicit choice grouping without making it a product identity label."""
from dataclasses import replace

import choice_offers
import photo_clarification
import storage


def compatible(albums):
    accessories = set().union(*(a.accessories for a in albums))
    return not any(a.protected or a.conflict or a.version_conflict
                   or accessories.intersection(a.assigned | a.owner | a.common) for a in albums)


def apply(c, keys, revision):
    before = photo_clarification.Projection(c, keys)
    relevant = [a for a in before.by_lot.values() if a.key in keys]
    if not compatible(relevant):
        raise ValueError(photo_clarification.CHANGED)
    choice_offers.apply(c, keys, revision)
    carry(c, keys, relevant)


def carry(c, keys, relevant):
    # Membership participates in the photo journal key. The only change allowed
    # here is this transaction's move to the new family, never a change of lot.
    after = photo_clarification.Projection(c, keys)
    for a in relevant:
        b = after.by_lot.get(a.lot)
        if not b or (b.answer and b.journal_key != a.journal_key):
            raise ValueError(photo_clarification.CHANGED)
        if not a.answer or a.journal_key == b.journal_key:
            continue
        if a.answer.get('ownership') != photo_clarification.pilot_signature(a.ownership):
            raise ValueError(photo_clarification.CHANGED)
        import photo_quality
        photo_quality.freeze_legacy(c, a)
        storage.remember(c, b.journal_key, dict(a.answer, carried_from=a.journal_key))
    checked = photo_clarification.Projection(c, keys)
    for a in relevant:
        b = checked.by_lot.get(a.lot)
        if not b or replace(b, revision=a.revision, answer=a.answer) != a:
            raise ValueError(photo_clarification.CHANGED)
