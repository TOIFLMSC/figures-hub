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
from domain import Item, accepts, digest, score


VERSION = 1
_CATEGORY_RESTRICTION = 'Действует ограничение категории.'


def has_category_restriction(report):
    """Include the legacy reason and a blocked retry over an earlier complete report."""
    return any(attempt.get('category_restriction') or attempt.get('reason') == _CATEGORY_RESTRICTION
               for attempt in (report, report.get('last_attempt') or {}))


def _revision(post):
    # A VK browser observation can add images without changing the feed fingerprint.
    return digest(discovery.fingerprint(post), post.get('date'), post.get('images'))


def _key(post):
    return 'feed-composition:' + digest(post['source'], post['url'], _revision(post))


def _blocked(c, item):
    key = nsfw_policy.identity(item)
    feedback = s.meta(c, 'nsfw:feedback:' + key, {})
    ordinary = feedback.get('decision') == 'excluded' and not feedback.get('sale_unverified')
    return (nsfw_policy.explicit_age_conflict(item)
            or s.meta(c, 'nsfw:veto:' + key) or s.meta(c, 'nsfw:conflict:' + key)
            or item.get('nsfw_status') == 'excluded' and not ordinary)


def admissible(c, offers):
    rows = [item for item in offers if not _blocked(c, item)]
    if len(rows) != len(offers):
        # A prohibited seed cannot be the source of an otherwise eligible synthetic row.
        return [item for item in rows if not item.get('_recovered')]
    return rows


def _source_allowed(c, post):
    owner = s.meta(c, 'shared-gallery-owner:' + digest(post['url']), {})
    shops = collection_sources.shops(c)
    sellers = [shop for shop in shops if any(source['url'] == post['source']
               and source['role'] not in ('Правила', 'Отзывы') for source in shop['sources'])]
    return (feed_queue.is_latest(c, post) and collection_sources.allows(collection_sources.policy(c), post)
            and len(sellers) == 1
            and not sale_policy.source_disabled(c, post['url'])
            and not sale_policy.bulk_excluded_item(c, post, post)
            and not sale_policy.preview_post(post) and not sale_policy.mixed_sale_reason(post)
            and not owner.get('outside_interest') and owner.get('grouping') != 'distinct'
            and owner.get('category') != 'excluded')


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
    if not report['complete'] or report.get('last_attempt'):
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


def _stored(c, report):
    rows = [json.loads(row[0]) for row in c.execute(
        "SELECT value FROM listings WHERE json_extract(value,'$.url')=?", (report['url'],))]
    offers = [d for d in rows if not d.get('source_superseded') and sale_policy.active_result(c, d)
              and not _blocked(c, d)]
    expected = {_quote(item) for item in report['offers']}
    saved = [d for d in offers if _quote(d) in expected]
    if len(offers) == len(report['offers']) == 1:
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
    allowed = admissible(c, offers)
    report = local_extract.offer_coverage(post, allowed)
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
    report['category_restriction'] = len(allowed) != len(offers)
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
    if previous and previous['complete'] and (not report['complete'] or
            {_quote(item) for item in previous['offers']} != {_quote(item) for item in rows}):
        previous['last_attempt'] = {k: report[k] for k in ('complete', 'reason', 'blocks', 'category_restriction')}
        previous.pop('related', None)
        previous.pop('related_keys', None)
        report = previous
    elif report['complete']:
        for item in rows:
            if item.get('nsfw') or item.get('nsfw_status') or families.option(item) != 'named:standard':
                continue
            index = _index(post, item)
            if index:
                entries = s.meta(c, index, [])
                if _key(post) not in entries:
                    s.remember(c, index, [*entries, _key(post)])
    s.remember(c, _key(post), report)
    return report


def finish(c, post, report):
    if report is None:
        return None
    result = _stored(c, report)
    s.remember(c, _key(post), result)
    return _with_related(c, post, result)


def incomplete(report):
    if not report:
        return False
    if report.get('last_attempt') or report.get('unresolved_revision'):
        return True
    if report['complete'] is not False:
        return False
    blocks = [b for b in report['blocks'] if b['status'] != 'ignored']
    # A single unlabelled quote is not by itself evidence of missing options.
    return len(blocks) > 1 or any(b['kind'] == 'variant' or b['status'] == 'incomplete' for b in blocks)


def protect_existing(c, post, report):
    """Do not let a partial extraction overwrite even a different seller revision."""
    if not incomplete(report):
        return False
    return bool(report.get('last_attempt') or c.execute(
        "SELECT 1 FROM listings WHERE json_extract(value,'$.url')=? LIMIT 1", (post['url'],)).fetchone())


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
