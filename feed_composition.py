"""Publication evidence kept separately from interest matches and library offers."""
import json
import re

import collection_sources
import discovery
import edition_checks
import families
import feed_queue
import local_extract
import nsfw_policy
import sale_policy
import storage as s
from domain import Item, accepts, digest, norm, score


VERSION = 1
_CATEGORY_RESTRICTION = 'Действует ограничение категории.'
SEPARATE_PRODUCTS = re.compile(
    r'\b(?:разные модели|отдельные товары|разные серии|независимые товары|'
    r'разные производители|продаются только вместе|не продаются отдельно|'
    r'(?:три|трех|четыре|четырех|[3-9]\d*) (?:фигурки|фигурок|статуи|статуй|персонаж(?:а|ей)))\b')


def has_category_restriction(report):
    """Include the legacy reason and a blocked retry over an earlier complete report."""
    return any(attempt.get('category_restriction') or attempt.get('reason') == _CATEGORY_RESTRICTION
               for attempt in (report, report.get('last_attempt') or {}))


def _revision(post):
    # A VK browser observation can add images without changing the feed fingerprint.
    return digest(discovery.fingerprint(post), post.get('date'), post.get('images'))


def _key(post):
    return 'feed-composition:' + digest(post['source'], post['url'], _revision(post))


def _context_key(url):
    return 'feed-composition-current:' + digest(url)


def _blocked(c, item, *, suspended=False):
    key = nsfw_policy.identity(item)
    feedback = s.meta(c, 'nsfw:feedback:' + key, {})
    ordinary = feedback.get('decision') == 'excluded' and not feedback.get('sale_unverified')
    if item.get('nsfw_reason') == nsfw_policy.MODEL_RULE_REASON and not feedback:
        model = s.meta(c, 'nsfw:model-feedback:' + key, {})
        ordinary = (model.get('decision') == 'excluded' and model.get('batch')
                    and nsfw_policy.model_matches(c, item, model))
    return (nsfw_policy.explicit_age_conflict(item)
            or s.meta(c, 'nsfw:veto:' + key) or not suspended and s.meta(c, 'nsfw:conflict:' + key)
            or item.get('nsfw_status') == 'excluded' and not ordinary)


def admissible(c, offers):
    rows = [item for item in offers if not _blocked(c, item)]
    if len(rows) != len(offers):
        # A prohibited seed cannot be the source of an otherwise eligible synthetic row.
        return [item for item in rows if not item.get('_recovered')]
    return rows


def _source_enabled(c, post):
    owner = s.meta(c, 'shared-gallery-owner:' + digest(post['url']), {})
    shops = collection_sources.shops(c)
    sellers = [shop for shop in shops if any(source['url'] == post['source']
               and source['role'] not in ('Правила', 'Отзывы') for source in shop['sources'])]
    return (collection_sources.allows(collection_sources.policy(c), post)
            and len(sellers) == 1
            and not sale_policy.source_disabled(c, post['url'])
            and not sale_policy.bulk_excluded_item(c, post, post)
            and not owner.get('outside_interest') and owner.get('grouping') != 'distinct'
            and owner.get('category') != 'excluded')


def _source_allowed(c, post):
    return (feed_queue.is_latest(c, post) and _source_enabled(c, post)
            and not sale_policy.preview_post(post) and not sale_policy.mixed_sale_reason(post))


def _mixed_report(c, url, source_fingerprint):
    key = s.meta(c, _context_key(url))
    report = s.meta(c, key, {}) if key else {}
    if (not report.get('mixed_reason') or report.get('url') != url or report.get('version') != VERSION
            or source_fingerprint and source_fingerprint != report['source_fingerprint']
            or s.meta(c, feed_queue.latest_key(report)) not in (None, report['fingerprint'])
            or not _source_enabled(c, report)):
        return None
    return report


def review_context(c, url, *, source_fingerprint=None):
    """Small, current summary for review. Never expose the other products or their frames."""
    report = _mixed_report(c, url, source_fingerprint)
    if report is None:
        return None
    return dict(product_count=len(report['products']), mixed_reason=report['mixed_reason'],
                price_scope=report['price_scope'],
                restricted_count=sum(p['state'] == 'restricted' for p in report['products']))


def mixed_media(c, item):
    """Keep the restriction even when the source was disabled or edited during a download."""
    return bool(s.meta(c, 'feed-composition-mixed:' + digest(item['url'], item.get('source_fingerprint'))))


def source_album(c, url, *, source_fingerprint):
    """Return originals for attribution only. These are never individual listing photos."""
    report = _mixed_report(c, url, source_fingerprint)
    if not source_fingerprint or not report:
        return []
    return s.meta(c, 'feed-composition-media:' + report['revision'], [])


def source_album_revision(c, item):
    """Pin the exact observation, including photo IDs, before starting a download."""
    fingerprint = item.get('source_fingerprint')
    report = _mixed_report(c, item['url'], fingerprint) if fingerprint else None
    return report['revision'] if report else None


def check_source_album(c, post, images):
    """A VK observation may change the album while leaving the caption unchanged."""
    report = _mixed_report(c, post['url'], digest(post['text']))
    if report and report.get('source_images') != digest(images):
        s.remember(c, 'feed-composition-media:' + report['revision'], [])


def remember_source_album(c, item, files, *, revision):
    """Only a complete source revision can supply an ordered album for attribution."""
    import albums

    if (not revision or revision != source_album_revision(c, item)
            or not files or len(files) != item.get('source_photo_count')
            or not all(albums.FILE.fullmatch(name) for name in files)):
        return False
    s.remember(c, 'feed-composition-media:' + revision, files)
    return True


def _index(post, item):
    """Only explicit seller dimensions or barcode qualify a cross-shop review."""
    signature = families.descriptor(item)[0]
    if not signature or not item.get('model_family') or not item.get('scale'):
        return None
    height = item.get('height_cm')
    barcode = edition_checks.barcode(item)
    text = post['text']
    if barcode and barcode in text:
        proof = barcode
    elif height and any(float(value.replace(',', '.')) == height for value in
                        re.findall(r'(?im)^\s*(?:высота|размер)\s*:\s*(\d+(?:[.,]\d+)?)\s*см\b', text)):
        proof = height
    else:
        return None
    return 'feed-composition-model:' + digest(signature, item['scale'], proof)


def _related(c, post, report):
    """Return seller evidence for review only. No links or decisions are written."""
    if not report['complete'] or report.get('last_attempt') or report.get('products'):
        return {}
    result = {}
    for anchor in report['offers']:
        if not nsfw_policy.confirmed(anchor):
            continue
        index = _index(post, anchor)
        if not index:
            continue
        for key in s.meta(c, index, []):
            earlier = s.meta(c, key, {})
            if (earlier.get('version') != VERSION or not earlier.get('complete')
                    or earlier.get('last_attempt') or earlier['source'] == post['source']
                    or earlier['fingerprint'] != s.meta(c, feed_queue.latest_key(earlier))):
                continue
            for item in earlier['offers']:
                if (item['shop_id'] == anchor['shop_id'] or item.get('nsfw') or item.get('nsfw_status')
                        or _blocked(c, item) or not sale_policy.active_result(c, item)
                        or not collection_sources.allows(collection_sources.policy(c), item)
                        or nsfw_policy.apply_feedback(c, item) != item
                        or families.option(item) != 'named:standard'
                        or item.get('height_cm') != anchor.get('height_cm')
                        or edition_checks.barcode(item) != edition_checks.barcode(anchor)):
                    continue
                if not any(shop['id'] == item['shop_id'] and any(source['url'] == earlier['source']
                           and source['role'] not in ('Отзывы', 'Правила') for source in shop['sources'])
                           for shop in collection_sources.shops(c)):
                    continue
                owner = s.meta(c, 'shared-gallery-owner:' + digest(item['url']), {})
                if owner.get('outside_interest') or owner.get('grouping') == 'distinct' or owner.get('category') == 'excluded':
                    continue
                result[key] = item
    return result


def _with_related(c, post, report):
    candidates = _related(c, post, report)
    keys = sorted(candidates)
    return dict(report, related_keys=keys, related=[candidates[key] for key in keys])


def related(c, post):
    """Resolve current, separately reviewable seller offers for one source revision."""
    report = read(c, post)
    return report['related'] if report else []


def _quote(item):
    return (nsfw_policy.identity(item), item.get('price'), item.get('deposit'), item.get('currency'),
            item.get('shop_id'), item.get('source_fingerprint'), item.get('source_url'),
            item.get('model_family'), item.get('scale'), item.get('jan'), item.get('height_cm'),
            item.get('source_photo_count'), tuple(item.get('gallery_urls') or []), item.get('photo_scope'))


def same_staged_offers(offers, items):
    # Reports precede storage normalization of RUB rates and tags.
    try:
        staged = [Item.model_validate(o).normalized() for o in offers]
        return all(Item.model_validate(d).normalized() in staged for d in items if d.get('variant'))
    except ValueError:
        return False


def _confirmed_heading(c, report, rows=None):
    # The historical heading remains a listing for its history. Count the
    # two named quotes only while all three rows still match the same proof.
    if (not report.get('variant_prices') or report.get('complete') is not True
            or report.get('verified_variants') is not True or report.get('last_attempt')
            or report.get('unresolved_revision') or report.get('mixed_reason')
            or report.get('products') or report.get('separate_products') is not False
            or has_category_restriction(report) or len(report['offers']) != 2):
        return None
    url = report['url']
    proof = s.meta(c, 'same-post-quote:'+digest(url))
    if (not proof or not proof.get('price_heading') or proof['latest'] != report['fingerprint']
            or proof['fingerprint'] != report['source_fingerprint'] or proof['source'] != report['source']
            or len(proof['files']) != len(report['photo_ids'])):
        return None
    if rows is None:
        rows = [json.loads(v) for v, in c.execute(
            "SELECT value FROM listings WHERE json_extract(value,'$.url')=?", (url,))]
    headings = [d for d in rows if not d.get('variant')]
    if (len(rows) != 3 or len(headings) != 1 or headings[0]['lot'] != proof['price_heading']
            or digest(s.dump(headings[0])) not in report.get('variant_headings', [])):
        return None
    if not same_staged_offers(report['offers'], rows):
        return None
    import same_post_quotes
    return proof if proof in same_post_quotes.current(c) else None


def _remember_report(c, post, report):
    # Rebind only a still-current proof. The first full reimport may add a
    # composition, and later ones may update interest targets and matches.
    proof = _confirmed_heading(c, report)
    s.remember(c, _key(post), report)
    if proof and report.get('stored_complete') is not False:
        import publication_gallery
        url = report['url']
        proof['composition'] = publication_gallery.compositions(c, {url:proof})[url]
        s.remember(c, 'same-post-quote:'+digest(url), proof)


def _stored(c, report):
    rows = [json.loads(row[0]) for row in c.execute(
        "SELECT value FROM listings WHERE json_extract(value,'$.url')=?", (report['url'],))]
    offers = [d for d in rows if not d.get('source_superseded') and sale_policy.active_result(c, d)
              and not _blocked(c, d)]
    if len(offers) == 3 and (proof := _confirmed_heading(c, report, offers)):
        offers = [d for d in offers if d['lot'] != proof['price_heading']]
    expected = {_quote(item) for item in report['offers']}
    saved = [d for d in offers if _quote(d) in expected]
    if not report.get('products') and len(offers) == len(report['offers']) == 1:
        current, item = offers[0], report['offers'][0]
        # The quote key alone omits the seller's article and age evidence.
        codes = local_extract.article_codes(current) | local_extract.article_codes(item)
        if len(codes) > 1 or any(nsfw_policy.explicit_age_conflict(d) for d in (current, item)):
            saved = []
        elif (not saved and edition_checks.same_single_post(current, item)
              and not edition_checks.single_post_protected(c, current, item)):
            saved = [current]
    lots = sorted(d['lot'] for d in saved)
    matches = {}
    for lot in lots:
        for row in c.execute("SELECT interest FROM matches WHERE lot=?", (lot,)):
            matches.setdefault(str(row[0]), []).append(lot)
    complete = report['complete']
    if complete is True:
        complete = (len(saved) == len(offers) == len(report['offers'])
                    and len({_quote(d) for d in saved}) == len(saved))
        if complete and report['verified_variants']:
            members = [families.membership(c, d['key']) for d in saved]
            complete = (not any(m['manual'] for m in members)
                        and len({m['family'] for m in members}) == 1
                        and len({m['variant'] for m in members}) == len(saved))
    return dict(report, stored_complete=complete, stored_lots=lots, matches=matches)


def read(c, post):
    """Read only this source revision. Recheck materialization against today's library."""
    if not _source_allowed(c, post):
        return None
    report = s.meta(c, _key(post))
    if not report or report.get('version') != VERSION:
        return None
    if not report.get('products') and local_extract.publication_products(post['text']):
        return None
    if any(_blocked(c, item) or not sale_policy.supported(item, post) or not sale_policy.active_result(c, item)
           or nsfw_policy.apply_feedback(c, item, post) != item for item in report['offers']):
        return None
    return _with_related(c, post, _stored(c, report))


def reusable(c, post, targets):
    """Only an unchanged, fully materialized NSFW feed can bypass extraction."""
    if not targets or any(q['kind'] != 'NSFW' or not q.get('nsfw_confirmed_only') for q in targets):
        return False
    report = read(c, post)
    if not report or not report['verified_variants'] or not report['stored_complete'] or report.get('last_attempt'):
        return False
    if report['targets'] != {str(q['id']): q['revision'] for q in targets}:
        return False
    for q in targets:
        lots = report['matches'].get(str(q['id']), [])
        if not lots:
            return False
        for lot in lots:
            item = json.loads(c.execute('SELECT value FROM listings WHERE lot=?', (lot,)).fetchone()[0])
            if not (score(q, item) and accepts(q, item) and s.within(q, item)):
                return False
            if s.meta(c, 'family-category-owner:' + families.membership(c, item['key'])['family']):
                return False
    return True


def stage(c, post, offers, targets):
    """Register eligible seller facts before scoring. Never discard a prior verified snapshot."""
    if not _source_allowed(c, post):
        return None
    products = local_extract.publication_products(post['text'])
    earlier = s.meta(c, _key(post), {}) if products else {}
    restricted = [p['span'] for p in earlier.get('products', []) if p['state'] == 'restricted']
    allowed = admissible(c, offers)
    rejected = [item for item in offers if item not in allowed]
    report = local_extract.offer_coverage(post, allowed, products=products, rejected=rejected,
                                          restricted_spans=restricted)
    if products:
        allowed = local_extract.matched_products(post, report, allowed)
    if report.get('mixed_reason'):
        if post.get('images'):
            report['source_images'] = digest(post['images'])
        for item in allowed:
            # The album stays available for attribution by source revision only.
            item.update(photo_scope='shared', image='', gallery_urls=[], gallery_cache={}, gallery_source='')
    if report['complete'] is not True:
        # Only a complete commercial reading can replace previously saved paid
        # variants. A parsed row alone cannot prove the other options disappeared.
        # Old databases may lack composition snapshots.
        previous = c.execute("""SELECT 1 FROM listings
            WHERE json_extract(value,'$.url')=? AND NOT coalesce(json_extract(value,'$.source_superseded'),0)
              AND json_extract(value,'$.variant')<>'' AND json_extract(value,'$.price')>0
            LIMIT 1""", (post['url'],)).fetchone()
        if previous:
            report.update(unresolved_revision=True, reason='Новая редакция не подтверждает прежние комплектации.')
    report['category_restriction'] = bool(rejected or any(
        p['state'] == 'restricted' for p in report.get('products', [])))
    if report['category_restriction']:
        report.update(complete=False, verified_variants=False, reason=_CATEGORY_RESTRICTION)
    if report['verified_variants']:
        for item in allowed:
            item['photo_scope'] = 'shared'
    rows = [Item.model_validate(item).model_dump() for item in allowed]
    report.update(version=VERSION, source=post['source'], url=post['url'], revision=_revision(post),
                  fingerprint=discovery.fingerprint(post), source_fingerprint=digest(post['text']),
                  photo_ids=post.get('photo_ids', []), offers=rows,
                  targets={str(q['id']): q['revision'] for q in targets})
    previous = read(c, post)
    if previous and previous['complete'] and not (products and report['category_restriction']) and (
            not report['complete'] or
            {_quote(item) for item in previous['offers']} != {_quote(item) for item in rows}):
        previous['last_attempt'] = {k: report[k] for k in ('complete', 'reason', 'blocks', 'category_restriction')}
        previous.pop('related', None)
        previous.pop('related_keys', None)
        report = previous
    elif report['complete'] and not products:
        for item in rows:
            if item.get('nsfw') or item.get('nsfw_status') or families.option(item) != 'named:standard':
                continue
            index = _index(post, item)
            if index:
                entries = s.meta(c, index, [])
                if _key(post) not in entries:
                    s.remember(c, index, [*entries, _key(post)])
    # The normalized offers do not retain the post text. Keep explicit
    # contradictions even when a failed reparse preserves the prior offers.
    report['separate_products'] = bool(SEPARATE_PRODUCTS.search(norm(post['text'])))
    import same_post_options
    report['possible_options'] = same_post_options.possible(post['text'])
    if report.get('variant_prices') and not report.get('last_attempt'):
        import variant_prices
        report['verified_dimensions'] = bool(variant_prices.parse(post['text']))
        # The full caption is available here only. Bind eligible legacy
        # headings to their exact existing bytes, never to a URL alone.
        report['variant_headings'] = sorted(digest(s.dump(d)) for d in (
            json.loads(row[0]) for row in c.execute(
                "SELECT value FROM listings WHERE json_extract(value,'$.url')=?", (post['url'],)))
            if not d.get('variant') and variant_prices.matches(post['text'], d))
    _remember_report(c, post, report)
    if report.get('mixed_reason'):
        s.remember(c, _context_key(post['url']), _key(post))
        s.remember(c, 'feed-composition-mixed:' + digest(post['url'], report['source_fingerprint']), True)
    return report


def finish(c, post, report):
    if report is None:
        return None
    result = _stored(c, report)
    _remember_report(c, post, result)
    if result.get('complete') and any(d.get('variant') for d in result.get('offers', ())):
        import review_prices
        review_prices.capture(c, post)
    return _with_related(c, post, result)


def incomplete(report):
    if not report:
        return False
    if report.get('last_attempt') or report.get('unresolved_revision'):
        return True
    if report['complete'] is not False:
        return False
    if report.get('mixed_reason'):
        return True
    blocks = [b for b in report['blocks'] if b['status'] != 'ignored']
    # A single unlabelled quote is not by itself evidence of missing options.
    return len(blocks) > 1 or any(b['kind'] == 'variant' or b['status'] == 'incomplete' for b in blocks)


def protect_existing(c, post, report):
    """Do not let a partial extraction overwrite even a different seller revision."""
    if not incomplete(report):
        return False
    return bool(report.get('last_attempt') or c.execute(
        "SELECT 1 FROM listings WHERE json_extract(value,'$.url')=? LIMIT 1", (post['url'],)).fetchone())


def _deferred_key(number, url):
    return 'feed-deferred:' + digest(number, url)


def _aliases(*labels):
    from domain import norm
    return {norm(part) for label in labels for part in re.split(r'[/()]', label) if norm(part)}


def _one_character(value):
    if re.search(r'[,;&+]|\b(?:и|and|with|x)\b', value, re.I):
        return False
    names = _aliases(value)
    if len(names) <= 1:
        return True
    # Distinct names in the same script may describe two people, not a translation.
    return (len(names) == 2 and any(re.search('[а-я]', name) for name in names)
            and any(re.search('[a-z]', name) for name in names)
            and all(re.fullmatch(r'[а-я0-9 ]+|[a-z0-9 ]+', name) for name in names))


def _exact_targets(c, post, candidate, decision, *, adult_only=False):
    """Allow only full field matches. A model hint, fuzzy score or substring is not evidence."""
    import family_category
    import stores

    item = Item.model_validate(dict(candidate, nsfw=decision == 'adult', nsfw_status=decision)).normalized()
    item = stores.reprice_item(item, collection_sources.shops(c))
    if _quote(item) != _quote(candidate) or not collection_sources.allows(collection_sources.policy(c), item):
        return
    for q in feed_queue.current_targets(c, post):
        field = {'Персонаж': 'character', 'Тайтл': 'franchise'}.get(q['kind'])
        if field and not adult_only:
            names = _aliases(q['query'], *q.get('aliases', []))
            labels = _aliases(item[field])
            if not labels or not labels <= names:
                continue
            if q.get('franchise') and not _aliases(item['franchise']) <= _aliases(q['franchise']):
                continue
        elif q['kind'] != 'NSFW' or decision != 'adult':
            continue
        if item['key'] in q.get('excluded_editions', []) or q.get('months') == 0:
            continue
        rank = score(dict(q, aliases=sorted(names)) if field else q, item)
        if (rank and family_category.accepts_projected(q, item, {item['lot']: decision})
                and s.within(q, item)):
            yield q, rank


def _single_offer(c, post, candidate, report, *, existing=None, suspended_lot=None):
    """Only a single, fully attributed sale with its original source revision can return."""
    import vk_dataset
    import reposts

    # remember_review suspends a previously confirmed lot before we can bind it.
    # Only that exact saved quote may pass its own temporary conflict marker.
    suspended = (existing and existing['lot'] == suspended_lot and existing.get('nsfw_status') == 'review'
                 and existing.get('nsfw_reason') == candidate.get('nsfw_reason')
                 and _quote(existing) == _quote(candidate))
    if (not report or report.get('version') != VERSION or incomplete(report)
            or has_category_restriction(report) or len(report['offers']) != 1
            or report['offers'][0] != candidate or candidate.get('photo_scope')
            or candidate.get('nsfw_status') != 'review' or candidate.get('nsfw')
            or not _source_allowed(c, post) or _blocked(c, candidate, suspended=suspended)
            or nsfw_policy.explicit_age_conflict(dict(nsfw_reason=post['text']))
            or report['revision'] != _revision(vk_dataset.enriched_post(c, post))
            or report['fingerprint'] != s.meta(c, feed_queue.latest_key(post))
            or not candidate['date'] or not candidate['shop_id'] or not candidate['vendor']
            or not candidate['price'] or candidate['status'] not in sale_policy.LIVE
            or not sale_policy.active_result(c, candidate) or not sale_policy.supported(candidate, post)
            or sale_policy.media_archived(c, candidate, post) or sale_policy.replaced_heading(c, candidate, post)
            or nsfw_policy.duplicate_promotion(c, candidate)
            or s.meta(c, 'shared-gallery-owner:' + digest(post['url']))
            or s.meta(c, 'post-identity-review:' + digest(post['url'], candidate['source_fingerprint']))):
        return False
    if reposts.available(c) and c.execute(
            "SELECT 1 FROM forum_inbox WHERE url=? COLLATE NOCASE AND dismissed=0", (post['url'],)).fetchone():
        return False
    shop = next((shop for shop in collection_sources.shops(c) if shop['id'] == candidate['shop_id']
                 and any(source['url'] == post['source'] and source['role'] not in ('Правила', 'Отзывы')
                         for source in shop['sources'])), None)
    if (not shop or candidate['source_url'] != post['source']
            or candidate['source_fingerprint'] != digest(post['text'])
            or candidate['date'] != post.get('date', '')[:10]
            or not _one_character(candidate['character'])
            or len(local_extract.article_codes(candidate)) > 1
            or sale_policy.FIGURE_SET.search(post['text'])
            or any(len(re.findall(r'(?im)^\s*(?:' + label + r')\s*:', post['text'])) > 1
                   for label in ('персонаж', 'источник|тайтл', 'студия|производитель', 'масштаб', 'артикул'))):
        return False
    photos = post.get('images') or post.get('photo_ids') or []
    if (not photos or len(set(photos)) != len(photos) or len(photos) != candidate['source_photo_count']
            or candidate['gallery_urls'] != post.get('images', [])):
        return False
    return True


def _exact_quote(c, post, candidate, report):
    from domain import norm

    if not all(candidate[field] for field in ('character', 'franchise', 'maker')):
        return False
    if report['complete'] is True:
        return True
    # A single unlabelled quote has no edition name. Require a second, independent
    # reading of all structured seller facts, including the full amount and deposit.
    blocks = [block for block in report['blocks'] if block['status'] != 'ignored']
    if (report['complete'] is not None or len(blocks) != 1 or candidate['variant']
            or any(blocks[0][key] != candidate[key] for key in ('price', 'currency', 'deposit'))):
        return False
    parsed, _ = local_extract.extract(post, s.get(c, 'shops', candidate['shop_id']))
    if (not parsed or not _one_character(parsed['character'])
            or any(norm(parsed[key]) != norm(candidate[key]) for key in ('franchise', 'maker', 'scale'))
            or any(parsed[key] != candidate[key] for key in ('price', 'deposit', 'currency', 'status'))):
        return False
    if _aliases(parsed['character']) == _aliases(candidate['character']):
        return True
    names = _aliases(parsed['character'], candidate['character'])
    return any(q['kind'] == 'Персонаж' and names <= _aliases(q['query'], *q.get('aliases', []))
               for q, _ in _exact_targets(c, post, candidate, 'excluded'))


def defer(c, post, report, item, targets, number, files, *, suspended_lot=None):
    """Freeze only eligible targets of this review. An empty marker prevents a legacy fallback."""
    if not post.get('targets') or item.get('_recovered'):
        return
    key = _deferred_key(number, post['url'])
    candidate = nsfw_policy.review_candidate(item, post)
    s.remember(c, key, {})
    existing = nsfw_policy.existing_offer(c, candidate)
    if not _single_offer(c, post, candidate, report, existing=existing, suspended_lot=suspended_lot):
        return
    if existing and _quote(existing) != _quote(candidate):
        return
    exact = not existing and _exact_quote(c, post, candidate, report)
    if not exact and not existing and (candidate['variant'] or report['blocks']):
        return
    permitted = {str(q['id']): q['revision'] for q in targets}
    eligible = {str(q['id']): q['revision'] for decision in ('adult', 'excluded')
                for q, _ in _exact_targets(c, post, candidate, decision, adult_only=not exact)
                if permitted.get(str(q['id'])) == q['revision']}
    if not eligible:
        return
    fields = ('source', 'url', 'date', 'text', 'edited', 'photo_ids', 'images', 'origin',
              'rebuild_generation', 'rebuild_epoch')
    source = {field: post[field] for field in fields if field in post}
    s.remember(c, key, dict(post=dict(source, targets=eligible), candidate=digest(s.dump(candidate)),
                            files=list(files), exact=exact, existing=existing['lot'] if existing else None,
                            suspended_lot=suspended_lot))


def _confirmed_lot(c, row, item, entry):
    """A fresh listing correction covers only materialized offers from this exact review."""
    import vk_dataset

    post = entry['post']
    report = s.meta(c, _key(post), {})
    saved = nsfw_policy.existing_offer(c, item)
    if (not saved or saved.get('nsfw_status') != row['state'] or _quote(saved) != _quote(item)
            or _quote(s.source_quote(c, item)) != _quote(item)
            or not sale_policy.active_result(c, saved) or saved.get('source_superseded')
            or not _source_allowed(c, post) or _blocked(c, saved)
            or not collection_sources.allows(collection_sources.policy(c), saved)
            or not any(shop['id'] == saved['shop_id'] and any(source['url'] == post['source']
                       and source['role'] not in ('Правила', 'Отзывы') for source in shop['sources'])
                       for shop in collection_sources.shops(c))
            or report.get('revision') != _revision(vk_dataset.enriched_post(c, post))
            or report.get('fingerprint') != s.meta(c, feed_queue.latest_key(post))
            or report.get('last_attempt') or has_category_restriction(report)
            or len(report.get('offers', [])) != 1 or _quote(report['offers'][0]) != _quote(saved)):
        return None
    if entry.get('existing'):
        return saved['lot'] if saved['lot'] == entry['existing'] else None
    if saved['lot'] not in report.get('stored_lots', []):
        return None
    album = c.execute('SELECT files FROM albums WHERE lot=?', (saved['lot'],)).fetchone()
    files = _originals(c, item, entry)
    if files and album and json.loads(album[0]) == files:
        return saved['lot']
    return None


def deferred(c, row, *, correction=False):
    """Resolve the pending review before decide() records new category feedback."""
    items = row.get('items', [row['item']])
    result = {}
    for item in items:
        entry = s.meta(c, _deferred_key(row['id'], item['url']))
        if entry is None:
            continue
        result[item['url']] = {}
        if (correction and row['state'] in ('adult', 'excluded') and entry
                and row['key'] == nsfw_policy.identity(item) and entry['candidate'] == digest(s.dump(item))):
            lot = _confirmed_lot(c, row, item, entry)
            if lot:
                # Updating a confirmed lot must never enroll a later interest or replay the offer.
                result[item['url']] = dict(existing=lot, post=dict(targets={}))
            continue
        if (not entry or row['state'] != 'pending' or row['item'] not in items
                or sum(d['url'] == item['url'] for d in items) != 1
                or row['key'] != nsfw_policy.identity(item) or entry['candidate'] != digest(s.dump(item))
                or s.meta(c, 'nsfw:review:' + row['key']) != row['id']
                or any(s.meta(c, prefix + row['key']) for prefix in
                       ('nsfw:feedback:', 'nsfw:veto:', 'nsfw:model-feedback:'))):
            continue
        post = entry['post']
        report = s.meta(c, _key(post))
        saved = nsfw_policy.existing_offer(c, item) if entry.get('existing') else None
        if not _single_offer(c, post, item, report, existing=saved, suspended_lot=entry.get('suspended_lot')):
            continue
        if entry.get('existing'):
            if saved and saved['lot'] == entry['existing'] and _quote(saved) == _quote(item):
                result[item['url']] = entry
        elif (not c.execute("SELECT 1 FROM listings WHERE json_extract(value,'$.url')=?", (post['url'],)).fetchone()
              and (not entry['exact'] or _exact_quote(c, post, item, report))):
            result[item['url']] = entry
    return result


def _originals(c, item, entry):
    from pathlib import Path
    import albums
    import review_media

    record = s.meta(c, review_media.key(item), {})
    files = entry['files']
    if record:
        if record.get('feed_version') != review_media.feed_version(c, item):
            return []
        if files and files != record.get('files'):
            return []
        files = record.get('files', [])
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if (len(files) != item['source_photo_count'] or len(set(files)) != len(files)
            or set(files) & albums.promotional_frames(folder)
            or not all(albums.usable(folder, name) for name in files)):
        return []
    return files


def restore(c, candidate, entry, decision, label):
    """Write once, then check the effective release category and bind only approved goals."""
    import albums
    import family_category
    import stores

    post = entry['post']
    files = _originals(c, candidate, entry)
    if not files:
        return
    item = dict(candidate, nsfw=decision == 'adult', nsfw_status=decision, nsfw_reason=label)
    if nsfw_policy.apply_feedback(c, item, post) != item or s.source_quote(c, item) != item:
        return
    d = stores.reprice_item(Item.model_validate(item).normalized(), collection_sources.shops(c))
    adult_only = not entry['exact'] or label == nsfw_policy.SOURCE_RULE_REASON
    targets = list(_exact_targets(c, post, item, decision, adult_only=adult_only))
    if not targets or any(s.meta(c, prefix + d['lot']) for prefix in
                          ('manual-edition:', 'owner-photo-scope:', 'photo-assignment:', 'owner-gallery-order:')):
        return
    if (s.meta(c, 'edition:ambiguous:' + d['key']) or s.meta(c, 'owner-variant-label:' + d['key'])
            or c.execute("SELECT 1 FROM albums WHERE lot=?", (d['lot'],)).fetchone()):
        return
    # Edition resolution and family assignment can write aliases. Roll them back
    # together with the listing if the current catalogue no longer proves it.
    c.execute('SAVEPOINT deferred_offer')
    original = (d['key'], d['lot'])
    edition_checks.resolve(c, d)
    valid = not d.get('identity_ambiguous') and (d['key'], d['lot']) == original
    if valid:
        s.store_item(c, d)
        albums.attach(c, d['lot'], files)
        family = families.membership(c, d['key'])['family']
        status = family_category.project(c, family_ids={family}, active_only=True)
        valid = (status.get(d['lot']) == decision and (d['key'], d['lot']) == original
                 and _quote(d) == _quote(candidate) and not s.meta(c, 'family-category-owner:' + family))
    if valid:
        for q, rank in targets:
            s.remember_interest(c, dict(q, notify=False), d, rank, local=True)
        finish(c, post, dict(s.meta(c, _key(post)), offers=[item]))
    else:
        c.execute('ROLLBACK TO deferred_offer')
        if c.stored_posts:
            c.stored_posts.pop(post['url'], None)
    c.execute('RELEASE deferred_offer')


def _compatible(c, family, item):
    """Do not create a new association across a protected or incompatible edition."""
    if s.meta(c, 'family-category-owner:' + family, {}).get('category') == 'excluded':
        return False
    signature = families.descriptor(item)[0]
    if not signature or not item.get('scale') or not item.get('variant'):
        return False
    for row in c.execute('''SELECT l.value,m.manual FROM listings l JOIN family_members m
                            ON m.edition=l.edition WHERE m.family=?''', (family,)):
        old = json.loads(row['value'])
        if (row['manual'] or _blocked(c, old) or old.get('identity_ambiguous')
                or families.descriptor(old)[0] != signature or old.get('scale') != item['scale']
                or old.get('jan') != item.get('jan') or old.get('height_cm') != item.get('height_cm')
                or s.meta(c, 'manual-edition:' + old['lot']) or s.meta(c, 'owner-photo-scope:' + old['lot'])
                or s.meta(c, 'photo-assignment:' + old['lot'])):
            return False
        if old['lot'] == item['lot']:
            if (old['key'] != item['key'] or nsfw_policy.identity(old) != nsfw_policy.identity(item)
                    or old.get('nsfw') or old.get('nsfw_reason') or old.get('source_url') != item.get('source_url')
                    or old.get('shop_id') != item.get('shop_id') or old.get('url') != item.get('url')
                    or old.get('source_replaced') or old.get('source_superseded')
                    or old.get('source_fingerprint') == item.get('source_fingerprint')):
                return False
            continue
        if old.get('key') == item['key'] or families.option(old) == families.option(item):
            return False
        if c.execute("SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=? AND decision!='same'",
                     sorted((old['key'], item['key']))).fetchone():
            return False
    return True


def save_companions(c, post, report, matched):
    """Store a proven sibling as an offer only. Its category, alerts and matches stay independent."""
    if not report or not report['verified_variants'] or report.get('last_attempt'):
        return []
    anchors = [d for d in matched if nsfw_policy.confirmed(d) and not _blocked(c, d)]
    if not anchors:
        return []
    families_found = {families.membership(c, d['key'])['family'] for d in anchors}
    if len(families_found) != 1:
        return []
    family = families_found.pop()
    saved = []
    for item in report['offers']:
        if item.get('nsfw') or item.get('nsfw_status') not in ('', 'review') or item.get('nsfw_reason'):
            continue
        if _blocked(c, item) or nsfw_policy.apply_feedback(c, item, post) != item:
            continue
        if nsfw_policy.duplicate_promotion(c, item) or not sale_policy.active_result(c, item):
            continue
        d = Item.model_validate(s.source_quote(c, item)).normalized()
        if _quote(d) != _quote(item) or not _compatible(c, family, d):
            continue
        if s.meta(c, 'manual-edition:' + d['lot']) or s.meta(c, 'edition:ambiguous:' + d['key']):
            continue
        original = (d['key'], d['lot'])
        edition_checks.resolve(c, d)
        if d.get('identity_ambiguous') or (d['key'], d['lot']) != original:
            continue
        # A failed association must not leave a stray listing or a new alias.
        c.execute('SAVEPOINT feed_companion')
        s.store_item(c, d)
        if families.membership(c, d['key'])['family'] != family:
            c.execute('ROLLBACK TO feed_companion')
            if c.stored_posts:
                c.stored_posts.pop(d['url'], None)
        else:
            saved.append(d)
        c.execute('RELEASE feed_companion')
    return saved
