"""Reconstruct boundaries only from a matching archived post. Never manufacture a listing."""
from collections import defaultdict, Counter
from functools import cached_property
import json

import discovery
from domain import digest
import feed_composition
import feed_queue
import local_extract
import nsfw_policy
import storage


def warnings_by_url(c):
    result = defaultdict(set)
    for raw, in c.execute("""SELECT value FROM records WHERE kind='jobs'
            AND json_extract(value,'$.kind')='feed' AND json_array_length(value,'$.gaps')>0"""):
        job = json.loads(raw)
        warnings = {s for s in job.get('gaps', []) if isinstance(s, str)
                    and nsfw_policy.explicit_age_conflict({'evidence': s})}
        if warnings:
            for decision in job.get('decisions', []):
                if isinstance(decision, dict) and decision.get('url'):
                    result[decision['url']].update(warnings)
    return result


class WarningSources:
    """Membership-only view scoped to one review build. Load history on first use."""
    def __init__(self, c):
        self.connection = c

    @cached_property
    def urls(self):
        return warnings_by_url(self.connection)

    def __contains__(self, url):
        return url in self.urls


def recover(c, url, captures, items, warnings, *, record=False):
    """A batch warning alone cannot identify a restricted character or prove image ownership."""
    if isinstance(captures, dict):
        captures = [captures]
    versions = {d.get('source_fingerprint') for d in items}
    values = {(p.get('text'), p.get('edited'), tuple(p.get('photo_ids') or []))
              for p in captures if isinstance(p, dict) and p.get('text')
              and versions == {digest(p['text'])} and p.get('photo_ids') and 'edited' in p}
    if len(values) != 1:
        return 'missing_or_changed_source'
    text, edited, ids = values.pop()
    if (not all(type(i) is int and i > 0 for i in ids) or len(set(ids)) != len(ids)
            or any(d.get('url') != url or d.get('source_photo_count') != len(ids) for d in items)):
        return 'changed_gallery'
    post = dict(url=url, source=url.rpartition('/')[0], text=text, edited=edited,
                date=items[0]['date'], photo_ids=list(ids))
    if storage.meta(c, feed_queue.latest_key(post)) != discovery.fingerprint(post):
        return 'unknown_revision'
    products = local_extract.publication_products(text)
    if not products:
        return 'no_independent_blocks'
    if not feed_composition._source_allowed(c, post):
        return 'unavailable'
    # A missing block remains unresolved. Never treat a seller's price per unit as a set.
    restricted = [p['span'] for p in products if any(
        local_extract._mentions(p, message) for message in warnings if
        nsfw_policy.explicit_age_conflict({'evidence': message}))]
    report = local_extract.offer_coverage(post, items, products=products, restricted_spans=restricted)
    if not report.get('mixed_reason'):
        return 'unresolved'
    if (feed_composition.mixed_media(c, items[0])
            and feed_composition.review_context(c, url, source_fingerprint=digest(text))):
        return 'already_recorded'
    if record:
        # Store an isolation marker, never a commercial report or a new feed cursor.
        identity = digest(url, digest(text))
        storage.remember(c, 'feed-composition-mixed:' + identity, True)
        if restricted or not report['complete']:
            return 'held_restricted' if restricted else 'held_unresolved'
    return 'restricted' if restricted else 'mixed'


def audit(c, captures, *, record=False):
    if record and not c.in_transaction:
        raise ValueError('Explicit transaction required')
    sources = defaultdict(list)
    for value, in c.execute("""SELECT value FROM listings WHERE json_extract(value,'$.url') IN
            (SELECT json_extract(value,'$.url') FROM listings
             WHERE json_extract(value,'$.photo_scope')='shared')"""):
        item = json.loads(value)
        sources[item['url']].append(item)
    warnings = warnings_by_url(c)
    states = {url: recover(c, url, captures.get(url) or [], items, warnings.get(url, ()), record=record)
              for url, items in sources.items()}
    held = []
    for url in warnings.keys() & sources.keys():
        if len(sources[url]) != 1:
            continue
        item = sources[url][0]
        fingerprint = item.get('source_fingerprint')
        if (not fingerprint or storage.meta(c, 'photo-assignment:' + item['lot'])
                or feed_composition.review_context(c, url, source_fingerprint=fingerprint)
                or c.execute("""SELECT 1 FROM listings WHERE json_extract(value,'$.url')=?
                             AND lot<>? LIMIT 1""", (url, item['lot'])).fetchone()):
            continue
        held.append(url)
        if record:
            storage.remember(c, 'photo-history-warning:' + digest(url, fingerprint), True)
    return dict(states=states, counts=dict(Counter(states.values())), legacy_holds=sorted(held))
