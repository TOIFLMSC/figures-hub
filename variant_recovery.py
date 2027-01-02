"""Reconcile an unlabelled copy with one line of a verified seller price list."""
import json
import re

import albums
import collection_sources
from domain import Item, digest
import discovery
import edition_checks
import feed_composition
import feed_queue
import local_extract
import nsfw_policy
import review_media
import same_post_identity as identity
import same_post_options
import storage
import stores
import variant_prices as prices


def _observed_album(ids, items):
    return (isinstance(ids, list) and bool(ids) and all(type(n) is int and n > 0 for n in ids)
            and ids == sorted(set(ids))
            and any(i.get('source_photo_count') == len(ids) for i in items if i.get('source_fingerprint')))


def _source(c, url, items, fingerprint, observation):
    source = next((d['source_url'] for d in items if d.get('source_url')), '')
    post = dict(url=url, source=source)
    owners = [shop['id'] for shop in collection_sources.shops(c) if any(
        entry['url'] == source and entry['role'] not in ('Правила','Отзывы') for entry in shop['sources'])]
    if (owners != [items[0].get('shop_id')] or
            not feed_composition._source_enabled(c, dict(post,text=(observation or {}).get('text', '')))):
        return None
    latest = storage.meta(c, feed_queue.latest_key(post))
    reports = [json.loads(row[0]) for row in c.execute("""
        SELECT value FROM metadata WHERE key GLOB 'feed-composition:*'
        AND json_extract(value,'$.url')=?""", (url,))]
    if (not source or storage.meta(c, feed_composition._context_key(url))
            or storage.meta(c, 'feed-composition-mixed:'+digest(url, fingerprint))):
        return None
    if reports:
        active = [r for r in reports if r.get('fingerprint') == latest]
        if len(active) != 1:
            return None
        r = active[0]
        if (not latest or not _observed_album(r.get('photo_ids'), items)
                or r.get('source_fingerprint') != fingerprint or r.get('source') != source
                or r.get('complete') is not True or r.get('verified_variants') is not True
                or r.get('last_attempt') or r.get('unresolved_revision') or r.get('products')
                or r.get('mixed_reason') or r.get('separate_products') is not False
                or feed_composition.has_category_restriction(r)):
            return None
        table = r.get('variant_prices')
        if not table or len(r['offers']) != len(table):
            return None
        if not feed_composition.same_staged_offers(r['offers'], items):
            return None
        if r.get('verified_dimensions') is not True and any(
                d.get('height_cm') is None for d in items if not d.get('variant')):
            return None
        if any(digest(storage.dump(d)) not in r.get('variant_headings', [])
               for d in items if not d.get('variant')):
            return None
        return table, latest, r
    # For the historical audit the caller supplies the seller's exact original.
    # Do not infer a lost heading from the shortened notes on the listing.
    if not observation or observation.get('url') != url or observation.get('source') != source:
        return None
    text = observation.get('text')
    ids = observation.get('photo_ids')
    if (not text or digest(text) != fingerprint or not _observed_album(ids, items)
            or 'edited' not in observation or latest != discovery.fingerprint(observation)
            or not all(prices.matches(text, d) for d in items)):
        return None
    post.update(text=text, photo_ids=ids, edited=observation['edited'])
    if not feed_composition._source_allowed(c, post) or local_extract.publication_products(text):
        return None
    report = local_extract.offer_coverage(post, [d for d in items if d.get('variant')])
    if report.get('variant_prices') and not nsfw_policy.explicit_age_conflict(dict(nsfw_reason=text)):
        return report['variant_prices'], latest, None


_SIZE = re.compile(r'(?:указан размер|размер|высота)\s*[:—–-]?\s*(\d+(?:[.,]\d+)?)\s*см'
                   r'(?:\s+без уточнения оси)?\.?', re.I)
_DELIVERY = re.compile(r'доставка из (?:китая|тайваня)(?: оплачивается отдельно)?[.!]?', re.I)


def _same_size(heading, named, evidence):
    """Compare the one stated dimension only after the original has verified the named lot."""
    height = named.get('height_cm')
    if not height or any(d.get('dimensions_cm') or d.get('tags') for d in (heading, named)):
        return False
    # A matching substring in a negation or a description of packaging is not a measurement.
    # Strip the punctuation left by removing the separately verified alternative price.
    bare = evidence.strip().removesuffix('.').strip()
    match = _SIZE.fullmatch(bare)
    if not match or float(match[1].replace(',', '.')) != height:
        return False
    context = (named.get('evidence') or '').strip()
    if context and not _DELIVERY.fullmatch(context):
        match = _SIZE.fullmatch(context)
        if not match or float(match[1].replace(',', '.')) != height:
            return False
    return True


def _legacy_terms(c, heading, named, table):
    # Only the explicitly marked alternative price is independent of this quote.
    other = [amount for amount in table.values() if amount != named['price']]
    evidence = heading.get('evidence', '')
    if len(other) == 1:
        evidence, count = re.subn(r'(?i)\bдругая комплектация\s*[—:-]\s*'+str(other[0])+
                                  r'\s*₽(?=\.|$)', '', evidence)
        if not heading.get('source_fingerprint') and count != 1:
            return False
    if (heading.get('model_family') or heading.get('photo_scope') or
            same_post_options.possible(' '.join([evidence, *heading.get('tags', [])]))):
        return False
    # This comparison must never fill the historical listing or its saved quote.
    comparable = dict(heading, evidence=evidence)
    if heading.get('height_cm') is None and _same_size(heading, named, evidence):
        comparable['height_cm'] = named['height_cm']
    return identity._terms(c, [comparable, named])


def _recover(c, text, named, table):
    post = dict(text=text, url=named['url'], source=named['source_url'])
    recovered = local_extract.versioned_preorder(post, named)
    if len(recovered) != len(table) or len(recovered) != 2:
        return None
    raw = nsfw_policy.apply_source_prior(c, recovered[1], post)
    if (not nsfw_policy.confirmed(raw) or raw.get('nsfw_status') != named.get('nsfw_status')
            or storage.meta(c, 'nsfw:review:'+nsfw_policy.identity(raw))):
        return None
    new = Item.model_validate(stores.prepare(raw, storage.rows(c,'shops'))).normalized()
    key, lot = new['key'], new['lot']
    # A deleted listing may still have an owner binding, a pending review or
    # a delivery history. Never silently resurrect it as a new option.
    protected = [prefix + nsfw_policy.identity(new) for prefix in (
        'nsfw:feedback:', 'nsfw:model-feedback:', 'nsfw:review:', 'nsfw:review-alias:',
        'nsfw:veto:', 'nsfw:conflict:')]
    protected.extend(prefix + lot for prefix in (
        'manual-edition:', 'verified-source-edition:', 'owner-photo-scope:', 'owner-gallery-order:',
        'photo-assignment:', 'photo-assignment-proof:', 'owner-shared-quote:'))
    protected.extend(prefix + key for prefix in (
        'owner-variant-label:', 'edition:ambiguous:', 'family-category-owner:', 'owner-family-presentation:'))
    if (any(storage.meta(c,k) is not None for k in protected) or feed_composition._blocked(c,new)
            or any(c.execute(f'SELECT 1 FROM {table} WHERE lot=?',(lot,)).fetchone()
                   for table in ('albums','price_events','notices','matches'))
            or c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? OR right_key=?',(key,key)).fetchone()
            or c.execute('SELECT 1 FROM duplicate_identity WHERE edition=?',(key,)).fetchone()
            or c.execute('SELECT 1 FROM family_members WHERE edition=? OR family=?',(key,key)).fetchone()
            or c.execute("SELECT 1 FROM metadata WHERE key GLOB 'photo-clarification:*' AND json_extract(value,'$.lot')=?",(lot,)).fetchone()):
        return None
    if (new.get('shop_id') != named['shop_id'] or new['price'] != table.get(new['variant'])
            or c.execute('SELECT 1 FROM editions WHERE key=?', (new['key'],)).fetchone()
            or c.execute('SELECT 1 FROM listings WHERE lot=?', (new['lot'],)).fetchone()):
        return None
    return new


def plan(c, url, observation=None):
    if not (albums.POST.fullmatch(url) or identity._POST.fullmatch(url)):
        return None
    rows = [dict(r) for r in c.execute("""SELECT l.lot,l.edition,l.value,a.files,m.family,m.variant,
            m.manual,e.manual AS saved,e.favorite,i.confirmed
        FROM listings l JOIN family_members m ON m.edition=l.edition
        JOIN editions e ON e.key=l.edition LEFT JOIN albums a ON a.lot=l.lot
        LEFT JOIN duplicate_identity i ON i.edition=l.edition
        WHERE json_extract(l.value,'$.url')=? ORDER BY l.lot""", (url,))]
    if len(rows) not in (2,3) or len({r['family'] for r in rows}) < 2:
        return None
    items = [json.loads(r['value']) for r in rows]
    unnamed = [d for d in items if not d.get('variant')]
    named = [d for d in items if d.get('variant')]
    if len(unnamed) != 1 or len({d['key'] for d in items}) != len(items):
        return None
    heading = unnamed[0]
    fingerprint = named[0].get('source_fingerprint')
    if (not fingerprint or any(d.get('source_fingerprint') != fingerprint for d in named)
            or any((d['key'], d['lot']) != (r['edition'], r['lot']) or not r['variant']
                   or d.get('source_fingerprint') not in (None, '', fingerprint)
                   or d.get('status') != 'preorder' or d.get('currency') != 'RUB' or d.get('deposit') is not None
                   or d.get('defects') or d.get('jan') or d.get('sku') or local_extract.article_codes(d)
                   or d.get('identity_ambiguous') or d.get('source_disabled') or d.get('source_superseded')
                   or d.get('source_replaced') or d.get('nsfw_status') not in ('adult','excluded')
                   or bool(d.get('nsfw')) != (d['nsfw_status'] == 'adult')
                   or edition_checks.category_differs(named[0], d) for d,r in zip(items,rows))):
        return None
    source = _source(c, url, items, fingerprint, observation)
    if not source:
        return None
    table = source[0]
    if len(table) != 2 or len(set(table.values())) != 2:
        return None
    labels = [prices.resolve(table, d['price'], d['currency']) for d in named]
    if (not all(labels) or len(set(labels)) != len(named) or
            any(not prices.equivalent(d['variant'], label) for d,label in zip(named, labels))):
        return None
    target = prices.resolve(table, heading.get('price'), heading['currency'])
    if target not in labels:
        return None
    primary = named[labels.index(target)]
    if (not _legacy_terms(c, heading, primary, table) or identity._protected(c,items,rows,fingerprint)
            or any(d.get('shop_id') != primary['shop_id'] or d.get('date') != primary['date'] for d in items)):
        return None
    files = identity._album(c, items, rows)
    if not files:
        return None
    for item in items:
        proof = storage.meta(c, review_media.key(item))
        if proof is not None and (not isinstance(proof, dict)
                or proof.get('feed_version') != source[1] or proof.get('files') != files):
            return None
    extra = None
    if len(named) < len(table):
        if source[2] or not observation:
            return None
        extra = _recover(c, observation['text'], primary, table)
        if not extra:
            return None
    return dict(keys=sorted(d['key'] for d in items), lots=sorted(d['lot'] for d in items),
                bound_heading=heading['lot'] if source[2] else None,
                pair=[heading['key'],primary['key']], repeated=[heading['lot'],primary['lot']],
                primary=primary['lot'], extra=extra, fingerprint=fingerprint, files=files,
                title=primary['model_family'], revision=digest('seller-table-v1',
                json.dumps([source, rows, table, extra], ensure_ascii=False, sort_keys=True)))
