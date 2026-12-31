"""Seller evidence for an inbox entry. The owner's selection lives in forum_inbox."""
from datetime import datetime, UTC
import json
import time

import collection_sources
import discovery
import families
import family_category
import feed_composition
import feed_queue
import local_extract
import nsfw_policy
import sale_policy
import storage as s
from domain import Item, digest


VERSION = 1
INCOMPLETE = 'Не удалось подтвердить весь состав публикации. Избранное пока не изменено.'
CATEGORY = 'Требуется сверка категории выпуска. Выбор комплектации сохранится отдельно.'
CHOICE = 'Выберите комплектацию из публикации.'
STALE = 'Публикация изменилась. Требуется повторная проверка состава.'


def _key(row):
    return 'repost:composition:' + str(row['id'])


def evidence(c, row):
    result = s.meta(c, _key(row), {})
    if result.get('url') == row['url']:
        return result
    return {}


def latest(c, url):
    return s.meta(c, feed_queue.latest_key(dict(url=url)), '')


def verified_edit(previous, observed):
    """Compare full source observations. A caption-only recheck cannot prove an album."""
    fields = ('url', 'source', 'date', 'text', 'photo_ids')
    if any(key not in previous or previous[key] != observed.get(key) for key in fields):
        return False
    ids = observed['photo_ids']
    if (not isinstance(ids, list) or not ids or any(type(i) is not int or i <= 0 for i in ids)
            or len(set(ids)) != len(ids) or 'edited' not in previous or not observed.get('edited')
            or any(previous.get(k) != observed.get(k) for k in ('id', 'album', 'album_ids', 'photo'))
            or any(observed.get(k) for k in ('images', 'rebuild_generation'))
            or previous.get('images') != observed.get('images')):
        return False
    try:
        published = datetime.fromisoformat(previous['date'])
        old = datetime.fromisoformat(previous['edited']) if previous['edited'] is not None else published
        new = datetime.fromisoformat(observed['edited'])
    except (TypeError, ValueError):
        return False
    if published.tzinfo is None and len(previous['date']) == 10:
        published = published.replace(tzinfo=UTC)
        if previous['edited'] is None:
            old = published
    return all(t.tzinfo for t in (published, old, new)) and published <= old < new


def listings(c, url):
    return [json.loads(value) for value, in c.execute("""
        SELECT value FROM listings WHERE json_extract(value,'$.url')=? COLLATE NOCASE
        AND NOT coalesce(json_extract(value,'$.source_superseded'),0)
        ORDER BY lot""", (url,))]


def snapshot(c, url):
    """Guard an extraction between its claim and the final transaction."""
    return digest(latest(c, url), s.dump(listings(c, url)), s.dump(collection_sources.policy(c)))


def retry_key(row):
    return 'repost:retry:' + str(row['id'])


def retry_candidate(c):
    """Recover older pending rows once per parser revision or changed seller evidence."""
    for row in c.execute("""SELECT i.* FROM forum_inbox i
        WHERE i.dismissed=0 AND i.url<>'' AND i.attempt<=?
        AND (i.state='Нужна проверка' OR (i.state='Добавлено' AND i.edition<>''
             AND EXISTS (SELECT 1 FROM editions WHERE key=i.edition AND favorite=1)))
        ORDER BY i.state='Добавлено',i.id""", (time.time(),)):
        data = evidence(c, row)
        if row['state'] == 'Добавлено' and not data:
            offers = listings(c, row['url'])
            if len(offers) != 1 or offers[0].get('photo_scope') != 'shared':
                continue
        if not data and row['state'] == 'Нужна проверка' and not row['variants'] and not listings(c,row['url']):
            continue
        if data and data.get('version') == VERSION and data['snapshot'] == snapshot(c, row['url']):
            continue
        stamp = digest(VERSION, snapshot(c, row['url']))
        if s.meta(c, retry_key(row)) != stamp:
            s.remember(c, retry_key(row), stamp)
            return row
    return None


def restricted(c, post, items):
    url = post['url']
    owner = s.meta(c, 'shared-gallery-owner:' + digest(url), {})
    return (not feed_queue.is_latest(c, post)
            or not collection_sources.allows(collection_sources.policy(c), post)
            or sale_policy.source_disabled(c, url)
            or sale_policy.bulk_excluded_item(c, post, post)
            or sale_policy.preview_post(post) or sale_policy.bulk_publication(post, items)
            or nsfw_policy.explicit_age_conflict(dict(nsfw_reason=post['text']))
            or owner.get('outside_interest') or owner.get('category') == 'excluded'
            or owner.get('grouping') == 'distinct'
            or any(nsfw_policy.explicit_age_conflict(item)
                   or s.meta(c, 'nsfw:veto:' + nsfw_policy.identity(item))
                   or s.meta(c, 'nsfw:conflict:' + nsfw_policy.identity(item)) for item in items))


def _routes(items, blocks):
    """Two seller dispatch quotes can be a single product, never a choice of model."""
    if len(items) != 2 or len(blocks) != 2 or any(b['kind'] != 'route' for b in blocks):
        return False
    import duplicate_review_pilot
    return duplicate_review_pilot.dispatch_pair(items[:1], items[1:])


def coverage(post, items):
    """Use the feed parser, including its independent checks of price and deposit."""
    report = local_extract.offer_coverage(post, items)
    blocks = [b for b in report['blocks'] if b['status'] != 'ignored']
    if (not report.get('products') and not report.get('mixed_reason')
            and len(items) == len(blocks) == 1 and blocks[0]['kind'] == 'unknown'):
        # One unconditional price with no paid heading is a simple offer.
        # A title alone is insufficient evidence for a second option.
        block = blocks[0]
        item = items[0]
        if (block['price'] and block['status'] in ('ambiguous', 'missing')
                and not block['contents'] and not block['route']
                and not item.get('identity_ambiguous')
                and all(item.get(k) == block[k] for k in ('price', 'deposit', 'currency'))
                and not local_extract._UNPARSED.match(block['title'])
                and not local_extract.article_codes(item) - {local_extract._field(post['text'], 'артикул')}
                and local_extract._matches(dict(block, title=item.get('variant') or 'standard'),
                                           dict(item, variant=item.get('variant') or 'standard'), post)):
            block.update(status='matched', reason='Одна полная цена и согласованные условия продажи.')
            report.update(complete=True, reason='Подтверждено одно предложение.')
    report['routes'] = bool(report['complete'] and _routes(items, blocks))
    if len(items) > 1 and report['complete'] and not (report['verified_variants'] or report['routes']):
        report.update(complete=False, reason='Границы выпуска требуют проверки.')
    if any(b['kind'] in ('accessory', 'route') for b in blocks) and not report['routes']:
        report.update(complete=False, reason='Требуется проверить состав и условия доставки.')
    return report


def current(c, post):
    """Current seller rows are evidence even when no interest matched them."""
    if restricted(c, post, []):
        return []
    report = feed_composition.read(c, post)
    if report and report.get('complete') and not report.get('last_attempt'):
        return report['offers']
    return [item for item in listings(c, post['url'])
            if item.get('source_fingerprint') == digest(post['text'])
            and sale_policy.active_result(c, item)]


def legacy_snapshot(c, row, post):
    """Validate earlier staged proposals before reusing them in the usual import transaction."""
    if not row['variants']:
        return None
    data = json.loads(row['variants'])
    if data == {}:
        return None
    if not isinstance(data, dict) or not isinstance(data.get('post'), dict) or 'version' not in data:
        raise ValueError(INCOMPLETE)
    original = data['post']
    if (original.get('url') != row['url'] or original.get('source') != post['source']
            or original.get('text') != post['text'] or discovery.fingerprint(original) != discovery.fingerprint(post)
            or data.get('version') != latest(c, row['url'])):
        raise ValueError(STALE)
    if (not isinstance(data.get('items'), list) or not data['items']
            or not isinstance(data.get('photos'), list) or not isinstance(data.get('previous'), list)):
        raise ValueError(INCOMPLETE)
    items = [Item.model_validate(item).model_dump() for item in data['items']]
    fingerprint = digest(post['text'])
    if any(item['url'] != row['url'] or item['source_url'] != post['source']
           or item['source_fingerprint'] != fingerprint for item in items):
        raise ValueError(STALE)
    if restricted(c, post, items):
        raise ValueError(INCOMPLETE)
    if any(d.get('source_fingerprint') not in (None, '', fingerprint) for d in listings(c, row['url'])):
        raise ValueError(STALE)
    if coverage(post, items)['complete']:
        return items, data['photos']
    # An old stage can contain just the one paid block recognised at the time.
    # Every proposed row must still match its own seller block before we use
    # any current evidence. A wrong price must never disappear in a merge.
    blocks = local_extract.offer_coverage(post, items)['blocks']
    if (sum(b['status'] == 'matched' for b in blocks) != len(items)
            or any(b['status'] not in ('matched', 'missing', 'ignored') for b in blocks)):
        raise ValueError(INCOMPLETE)
    saved = current(c, post)
    if restricted(c, post, saved):
        raise ValueError(INCOMPLETE)
    combined = list(saved)
    for item in items:
        same = [d for d in saved if nsfw_policy.identity(d) == nsfw_policy.identity(item)]
        if not same:
            combined.append(item)
        elif len(same) != 1 or any(same[0].get(k) != item.get(k) for k in (
                'price', 'deposit', 'currency', 'shop_id', 'vendor', 'model_family', 'jan', 'height_cm')):
            raise ValueError(INCOMPLETE)
    return combined, data['photos']


def remember(c, row, post, items, photos, report, status, reason):
    """Record the commercial reading separately from the personal choice."""
    data = dict(version=VERSION, url=row['url'], post=post, items=items, photos=photos,
                report=report, status=status, reason=reason,
                snapshot=snapshot(c, row['url']), revision=discovery.fingerprint(post))
    s.remember(c, _key(row), data)
    if row['state'] == 'Добавлено':
        c.execute("UPDATE forum_inbox SET lease='' WHERE id=?", (row['id'],))
    else:
        c.execute("""UPDATE forum_inbox SET state='Нужна проверка',error=?,lease=''
                     WHERE id=?""", (reason, row['id']))


def preview(c, row):
    data = evidence(c, row)
    if not data:
        if row['state'] == 'Нужна проверка' and row['url']:
            return dict(status='unavailable', reason=row['error'] or INCOMPLETE, blocks=[])
        return None
    status, reason = data['status'], data['reason']
    if row['state'] in ('Ожидает', 'В работе'):
        status, reason = 'recovering', 'Проверяем состав публикации.'
    elif not feed_queue.is_latest(c, data['post']):
        status, reason = 'incomplete', STALE
    elif status == 'choice' and not available(c, row, data):
        status, reason = 'incomplete', STALE
    blocks = [{k: b[k] for k in ('title', 'price', 'deposit', 'currency', 'status', 'reason')}
              for b in data['report']['blocks']]
    return dict(status=status, reason=reason, blocks=blocks)


def available(c, row, data):
    """Recheck the exact commercial set and the effective category before showing it."""
    post = data['post']
    items = listings(c, row['url'])
    if (data['version'] != VERSION or not data['report']['complete']
            or restricted(c, post, items)
            or not coverage(post, items)['complete']
            or any(not sale_policy.active_result(c, d) or not collection_sources.allows(
                collection_sources.policy(c), d) or d.get('source_fingerprint') != digest(post['text'])
                   for d in items)):
        return []
    members = [families.membership(c, d['key']) for d in items]
    ids = {m['family'] for m in members}
    if data['report']['verified_variants']:
        if len(ids) != 1 or len({m['variant'] for m in members}) != len(items):
            return []
    else:
        import reposts
        if not all(reposts.eligible(c, d) for d in items):
            return []
    if (data['report']['verified_variants']
            or any(s.meta(c, 'family-category-owner:' + family) for family in ids)
            or any(s.meta(c, 'nsfw:feedback:' + nsfw_policy.identity(d), {}).get('scope')
                   or s.meta(c, 'nsfw:model-feedback:' + nsfw_policy.identity(d)) for d in items)):
        status = family_category.project(c, family_ids=ids, active_only=True)
        if any(status.get(d['lot']) not in ('adult', 'excluded') for d in items):
            return []
    return items


def choices(c, row):
    """One opaque token per option, bound to *all* current offers and seller evidence."""
    data = evidence(c, row)
    if not data or data['status'] != 'choice' or data['report']['routes']:
        return {}
    items = available(c, row, data)
    if not items:
        return {}
    revision = [row['id'], row['url'], data.get('revision'), latest(c, row['url'])]
    for item in sorted(items, key=lambda d: d['lot']):
        member = families.membership(c, item['key'])
        album = c.execute('SELECT files FROM albums WHERE lot=?', (item['lot'],)).fetchone()
        revision.append([item, member, album[0] if album else '',
                         s.meta(c, 'photo-assignment:' + item['lot']),
                         s.meta(c, 'family-category-owner:' + member['family'])])
    signature = digest(s.dump(revision))
    return {'repost:' + digest(signature, item['lot']): item for item in items}
