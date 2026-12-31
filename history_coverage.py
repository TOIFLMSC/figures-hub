"""Offline publication inventory. Run only on a local SQLite snapshot.

audit(snapshot_path, texts_path=None) returns a JSON-ready dictionary. The optional
UTF-8 file maps exact publication URLs to captions or arrays of captions/observations.
Only observations with explicit edited and photo_ids can prove a feed fingerprint.
Only fingerprints and controlled facts leave this module, never raw captions,
listing evidence, paths, media URLs, metadata values or free-form decisions.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re

import collection_sources
import discovery
import feed_composition
import feed_queue
import local_extract
import sale_policy
import storage
from domain import digest, dispatch_origin


_PUBLIC = re.compile(r'https://(?:t\.me/[a-zA-Z0-9_]+(?:/[1-9]\d*)?|'
                     r'vk\.(?:ru|com)/(?:wall-?\d+_\d+|[a-zA-Z0-9_.]+))')
_POST = re.compile(r'https://(?:t\.me/[a-zA-Z0-9_]+/[1-9]\d*|vk\.(?:ru|com)/wall-?\d+_\d+)')
_HASH = re.compile(r'[a-f0-9]{24}')
_HISTORY = ('rebuild:tg-observed:', 'vk:history-seen:', 'vk:history-replay-seen:',
            'vk:history-versions:', 'vk:history-media-only:', 'vk:history-dated:',
            'vk:history-date-values:', 'vk:history-date-labels:', 'vk:history-dates-before-recheck:',
            'vk:history-release-sampled:')
_STATES = {'Добавлено': 'added', 'Пропущено по фильтрам или нет подтверждённого лота': 'skip_or_no_match',
           'Ожидает разбора': 'pending', 'Состав уже подтверждён': 'reused',
           'Сохранены защищённые предложения подборки': 'protected',
           'Нужна проверка': 'review', 'Отменено': 'cancelled', 'Ошибка': 'error',
           'В очереди': 'queued', 'В работе': 'running', 'no_match': 'no_match',
           'parsed': 'parsed', 'removed': 'removed', 'deleted': 'deleted', 'unavailable': 'unavailable'}


def _link(url):
    # Never pass through query parameters, credentials, private groups or arbitrary paths.
    return url if _PUBLIC.fullmatch(url) and not url.startswith('https://t.me/c/') else None


def _hash(value):
    return value if isinstance(value, str) and _HASH.fullmatch(value) else None


def _id(value):
    return digest(value) if value else None


def _date(value):
    return value[:10] if isinstance(value, str) and re.fullmatch(r'\d{4}-\d\d-\d\d', value[:10]) else None


def _amount(value):
    return value if type(value) in (float, int) and 0 <= value <= 10**10 and math.isfinite(value) else None


def _objects(value):
    """Walk references in old job payloads, search results, reviews and archived decisions."""
    if isinstance(value, dict):
        yield value
        for key, child in value.items():
            if isinstance(key, str) and _POST.fullmatch(key):
                yield {'url': key}
            if key in ('source', 'anchor', 'post', 'post_url', 'history_url') and isinstance(child, str):
                if _POST.fullmatch(child):
                    yield {'url': child}
            elif key in ('sources', 'source_urls', 'urls', 'links', 'posts', 'observed') and isinstance(child, list):
                for url in child:
                    if isinstance(url, str) and _POST.fullmatch(url):
                        yield {'url': url}
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


@dataclass
class _Publication:
    url: str
    sources: set = field(default_factory=set)
    evidence: Counter = field(default_factory=Counter)
    decisions: Counter = field(default_factory=Counter)
    exclusions: set = field(default_factory=set)
    captions: dict = field(default_factory=dict)
    expected: set = field(default_factory=set)
    feeds: dict = field(default_factory=lambda: defaultdict(set))
    compositions: list = field(default_factory=list)
    offers: list = field(default_factory=list)
    latest: set = field(default_factory=set)
    dates: set = field(default_factory=set)
    versions: set = field(default_factory=set)

    def observe(self, item, origin):
        self.evidence[origin] += 1
        source = item.get('source_url') or item.get('source')
        if isinstance(source, str) and source.startswith('https://') and source != self.url:
            self.sources.add(source)
        date = _date(item.get('date') or item.get('posted'))
        if date:
            self.dates.add(date)
        fp = _hash(item.get('source_fingerprint'))
        if fp:
            self.expected.add(fp)
        if item.get('source_disabled'):
            self.exclusions.add('disabled_offer')
        if item.get('source_superseded'):
            self.evidence['superseded'] += 1
        if item.get('source_replaced'):
            self.evidence['replaced'] += 1
        if item.get('status') == 'archive':
            self.evidence['archived'] += 1
        if item.get('source_non_sale') or item.get('source_bulk_unattributed'):
            self.evidence['excluded_offer'] += 1
        if origin == 'listing':
            self.offers.append(item)
            evidence = item.get('evidence') or ''
            if evidence.startswith('Публикация больше недоступна при повторной проверке.'):
                self.exclusions.add('unavailable')
            elif evidence.startswith('В подтверждённой области повторного сбора публикация'):
                self.evidence['missing_in_scan'] += 1
            elif evidence.startswith('Исходная публикация изменилась;'):
                self.evidence['edited'] += 1
        if origin == 'repost' and item.get('error') == 'Исходное объявление недоступно.':
            self.exclusions.add('unavailable')
        if origin in ('job', 'repost', 'composition', 'history', 'watch', 'record', 'archive'):
            state = _STATES.get(item.get('state') or item.get('status'))
            if state:
                self.decisions[state] += 1
            if state in ('removed', 'deleted', 'unavailable'):
                self.exclusions.add(state)
        if origin == 'watch' and _hash(item.get('version')):
            self.expected.add(item['version'])
        if origin == 'composition':
            self.compositions.append(item)
            self._bind(item.get('fingerprint'), fp)
        if origin in ('job', 'repost', 'history', 'archive', 'record') and isinstance(item.get('text'), str):
            text = item['text']
            if not text.strip():
                self.evidence['empty_caption'] += 1
                return
            actual = digest(text)
            if item.get('source_fingerprint') and fp != actual:
                self.evidence['caption_conflict'] += 1
                return
            if item.get('fingerprint') and (not {'edited', 'photo_ids'} <= item.keys() or
                                            item['fingerprint'] != discovery.fingerprint(item)):
                self.evidence['caption_conflict'] += 1
                return
            self.captions[actual] = text
            self.expected.add(actual)
            if 'edited' in item and 'photo_ids' in item:
                self._bind(discovery.fingerprint(item), actual)
                self.versions.add(feed_composition._revision(item))

    def _bind(self, feed, caption):
        if _hash(feed):
            if caption:
                self.feeds[feed].add(caption)
            else:
                self.feeds.setdefault(feed, set())


def _texts(path):
    if path is None:
        return {}
    raw = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(raw, dict):
        raise ValueError('Expected a URL to caption mapping')
    result = {}
    for url, texts in raw.items():
        if isinstance(texts, (str, dict)):
            texts = [texts]
        if not url.startswith('https://') or not isinstance(texts, list):
            raise ValueError('Expected HTTPS URLs and captions')
        for item in texts:
            if isinstance(item, str):
                continue
            if not isinstance(item, dict) or not isinstance(item.get('text'), str):
                raise ValueError('Expected a caption or observation')
            if not isinstance(item.get('edited'), (str, type(None))) or not isinstance(
                    item.get('photo_ids'), (list, type(None))):
                raise ValueError('Invalid observation fields')
            if item.get('photo_ids') is not None and not all(type(i) is int for i in item['photo_ids']):
                raise ValueError('Invalid photo IDs')
        result[url] = texts
    return result


def _inventory(c, texts, policy):
    publications = {}
    pointers = {}
    boundaries = defaultdict(list)
    invalid = Counter()

    def add(url, origin, item=None):
        if not isinstance(url, str) or not url.startswith('https://'):
            invalid[origin] += 1
            return
        pub = publications.setdefault(url, _Publication(url))
        pub.observe(item or {}, origin)
        return pub

    def inspect(value, origin):
        for item in _objects(value):
            url = item.get('url') or item.get('postUrl')
            if isinstance(url, str) and (_POST.fullmatch(url) or
                                        any(field in item for field in ('source_fingerprint', 'lot', 'price',
                                                                        'text', 'variant'))):
                add(url, origin, item)

    for row in c.execute('SELECT kind,value FROM records ORDER BY id'):
        kind = row['kind']
        if kind == 'shops':
            continue
        origin = {'jobs': 'job', 'searches': 'search', 'nsfw_reviews': 'review'}.get(kind, 'record')
        value = json.loads(row['value'])
        inspect(value, origin)
        if kind == 'jobs':
            for decision in value.get('decisions', []):
                if isinstance(decision, dict) and isinstance(decision.get('url'), str) and not _POST.fullmatch(decision['url']):
                    add(decision['url'], 'job', decision)
            for gap in value.get('gaps', []):
                if isinstance(gap, str):
                    url = gap.split(' · ', 1)[0]
                    if _POST.fullmatch(url):
                        add(url, 'job_gap')
    for row in c.execute('SELECT lot,edition,value FROM listings ORDER BY lot'):
        item = json.loads(row['value'])
        add(item.get('url'), 'listing', dict(item, lot=row['lot'], key=row['edition']))
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'forum_inbox' in tables:
        for row in c.execute('SELECT * FROM forum_inbox ORDER BY id'):
            data = dict(row)
            for url in sorted({data.get('history_url'), data.get('url')} - {'', None}):
                pub = add(url, 'repost', data)
                if pub and data.get('dismissed'):
                    pub.exclusions.add('dismissed_repost')
            if data.get('variants'):
                inspect(json.loads(data['variants']), 'repost')
    for row in c.execute('SELECT key,value FROM metadata ORDER BY key'):
        key = row['key']
        value = json.loads(row['value'])
        if key.startswith('feed:latest:'):
            pointers[key] = _hash(value)
        elif key.startswith('feed-composition:'):
            url = value.get('url')
            if not url or not value.get('source') or not _hash(value.get('revision')) or not isinstance(
                    value.get('offers'), list) or key != (
                    'feed-composition:' + digest(value['source'], url, value['revision'])):
                invalid['composition'] += 1
                inspect(value, 'metadata')
                continue
            pub = add(url, 'composition', value)
            if pub:
                pub.versions.add(value['revision'])
                for item in value.get('offers', []):
                    if item.get('url') != url:
                        add(item.get('url'), 'metadata', item)
        elif key.startswith(_HISTORY):
            source = key[key.index('https://'):] if 'https://' in key else None
            for url in value:
                if not isinstance(url, str) or not url.startswith('https://'):
                    continue
                observation = {'source': source}
                if key.startswith('vk:history-date-values:'):
                    observation['date'] = value[url]
                if key.startswith('vk:history-media-only:'):
                    observation['date'] = value[url].get('date')
                pub = add(url, 'history', observation)
                if key.startswith('vk:history-versions:'):
                    version = value[url]
                    version = version.get('digest') if isinstance(version, dict) else version
                    if _hash(version):
                        pub.versions.add(version)
                if key.startswith('vk:history-media-only:'):
                    pub.evidence['media_only'] += 1
        elif key.startswith(('tg:history-plan', 'vk:history-plan', 'vk:history-previous:',
                             'vk:history-before-')):
            for source, entry in value.get('sources', {}).items():
                bounds = {k: n for k in ('upper', 'known_upper', 'messages', 'posts', 'pages',
                                         'missing', 'dated', 'media_only', 'live_checkpoint')
                          if type(n := entry.get(k)) is int}
                bounds['boundary'] = entry.get('state') == 'boundary'
                bounds['cutoff'] = _date(entry.get('cutoff') or value.get('cutoff'))
                bounds['oldest'] = _date(entry.get('oldest'))
                bounds['verified_oldest'] = _date(entry.get('verified_oldest'))
                bounds['blocked'] = len(entry.get('coverage_blocked') or [])
                bounds['source_reconciled'] = bool(entry.get('source_reconciled'))
                bounds['removed'] = entry.get('state') == 'removed'
                boundaries[source].append(bounds)
                inspect(entry, 'history')
        elif key.startswith('bulk-source:'):
            pub = add(value.get('url'), 'bulk', {'source_fingerprint': value.get('fingerprint')})
            if pub and not value.get('reopened_at'):
                pub.evidence['bulk_excluded'] += 1
        elif key.startswith(('seen:', 'queued:', 'rebuild:queued:', 'rebuild:observation:')):
            invalid['opaque_' + key.split(':', 1)[0]] += 1
        elif key == 'watchpilot':
            inspect(value.get('events', []), 'watch')
        elif key.startswith(('retired-', 'forum:rebuild:archive:')):
            inspect(value, 'archive')
        else:
            inspect(value, 'metadata')

    for url, captions in texts.items():
        pub = add(url, 'external')
        for item in captions:
            text = item if isinstance(item, str) else item['text']
            if text.strip():
                fp = digest(text)
                pub.captions[fp] = text
            else:
                pub.evidence['empty_caption'] += 1
    for pub in publications.values():
        if pub.url.startswith('https://t.me/') and not pub.sources:
            pub.sources.add(pub.url.rpartition('/')[0])
        if not pub.sources and pub.url.startswith(('https://vk.ru/wall', 'https://vk.com/wall')):
            for source, wall in (policy or {}).get('walls', {}).items():
                if pub.url.startswith('https://vk.ru/wall' + str(wall) + '_'):
                    pub.sources.add(source)
        for source in sorted(pub.sources) or [None]:
            key = feed_queue.latest_key({'source': source, 'url': pub.url})
            if key in pointers:
                pub.latest.add(pointers.pop(key))
        if len(pub.sources) > 1:
            pub.exclusions.add('source_conflict')
        if len(pub.latest) > 1 or None in pub.latest:
            pub.exclusions.add('feed_conflict')
        for item in texts.get(pub.url, []):
            if not isinstance(item, dict) or not item['text'].strip() or not {'edited', 'photo_ids'} <= item.keys():
                continue
            feed = discovery.fingerprint(dict(item, url=pub.url))
            if feed in pub.latest or feed in pub.feeds:
                fp = digest(item['text'])
                pub.expected.add(fp)
                pub._bind(feed, fp)
    return publications, pointers, boundaries, invalid


def _offer(c, item, members, matches, albums):
    lot, edition = item['lot'], item['key']
    source_fp = _hash(item.get('source_fingerprint'))
    flags = [flag for flag in ('source_disabled', 'source_replaced', 'source_superseded',
                               'source_non_sale', 'source_bulk_unattributed', 'identity_ambiguous')
             if item.get(flag)]
    if item.get('status') == 'archive':
        flags.append('archive')
    if feed_composition._blocked(c, item):
        flags.append('category_restriction')
    if not sale_policy.active_result(c, item):
        flags.append('inactive')
    member = members.get(edition, {})
    files = albums.get(lot, [])
    assigned = storage.meta(c, 'photo-assignment:' + lot, [])
    count = item.get('source_photo_count') or 0
    gallery = item.get('gallery_urls') or []
    cached = item.get('gallery_cache') or {}
    return dict(lot=_id(lot), edition=_id(edition), family=_id(member.get('family')),
                variant=_id(member.get('variant')), source_fingerprint=source_fp,
                option=_id(local_extract._variant_key(item.get('variant') or '')),
                route=dispatch_origin(item) or None, price=_amount(item.get('price')), deposit=_amount(item.get('deposit')),
                currency=item.get('currency') if item.get('currency') in ('RUB', 'JPY', 'USD', 'CNY', 'EUR') else None,
                flags=flags, stored_matches=matches[lot], shop_id=_shop(item.get('shop_id')),
                photos=dict(expected=count, album=len(set(files)), gallery=len(set(gallery)),
                            cached=len(set(cached.values())), assigned=len(assigned),
                            shortfall=bool(count > max(len(set(files)), len(set(cached.values())))),
                            shared=item.get('photo_scope') == 'shared'))


def _shop(value):
    return value if type(value) is int else None


def _label(block):
    kind = block['kind']
    title = block['title']
    if kind == 'route':
        return dispatch_origin({'variant': title}) or None
    if kind == 'variant':
        label = local_extract._variant_key(re.sub(r'\s*\([^()]+\)$', '', title))
        if label in ('standard', 'dlc', 'a', 'b', 'c', 'a+b', 'ex', 'dx', 'deluxe', '18+'):
            return label
    return None


def _blocks(post, items, extracted, exclusions, current, uncertain_rows, all_offers):
    stored = local_extract.offer_coverage(post, items)
    staged = local_extract.offer_coverage(post, extracted) if extracted is not None else None
    results = []
    for order, block in enumerate(stored['blocks']):
        status = block['status']
        kind = block['kind']
        label = _label(block)
        candidates = [item for item in items if local_extract._matches(block, item, post)]
        # The caption can be verified for an old listing even when its feed edit is unknown.
        # Count only prices absent from the entire URL, including superseded and archived rows.
        same_price = any((item.get('price'), item.get('currency')) == (block['price'], block['currency'])
                         for item in all_offers)
        snapshot_gap = (not current and status == 'missing' and kind in ('variant', 'accessory')
                        and not same_price and not exclusions and not uncertain_rows)
        extraction = staged['blocks'][order]['status'] if staged is not None else 'unknown'
        reason = status
        if status == 'missing':
            if kind == 'route' and not label:
                reason = 'unknown_route'
            elif same_price:
                # Price alone is not identity. An unmatched equal quote may be a
                # different edition, a spelling change, or an incomplete deposit.
                reason = 'unknown_match'
            elif any(local_extract._matches(block, dict(item, price=block['price'], deposit=block['deposit'],
                                                         currency=block['currency']), post) for item in items):
                reason = 'quote_conflict'
            elif uncertain_rows:
                reason = 'unresolved_listing'
            elif exclusions:
                reason = 'excluded'
            elif kind == 'route':
                reason = 'route_missing'
            elif not current:
                reason = 'unverified_revision'
            else:
                reason = 'missing'
        if status == 'matched':
            first = 'none_observed'
        elif status == 'ignored':
            first = 'condition_or_repeat'
        elif reason != 'missing':
            first = reason
        elif extraction == 'missing':
            first = 'composition'
        elif extraction == 'matched':
            first = 'materialization_or_filter'
        else:
            first = 'unknown'
        results.append(dict(index=order + 1, kind=kind, label=label, heading=_id(block['title']),
                            snapshot_gap=snapshot_gap, same_price_on_url=same_price,
                            contents=_id(block['contents']), price=block['price'], deposit=block['deposit'],
                            currency=block['currency'], extraction=extraction, status=reason,
                            first_difference=first, lots=[_id(item['lot']) for item in candidates]))
    return results


def _revision(c, pub, fp, current, source, rows):
    text = pub.captions.get(fp)
    reports = [r for r in pub.compositions if r.get('source_fingerprint') == fp]
    selected = [r for r in reports if r.get('fingerprint') in pub.latest]
    if not selected and not current:
        selected = reports
    report = selected[0] if len(selected) == 1 else None
    items = [item for item in pub.offers if item.get('source_fingerprint') == fp]
    exclusions = set(pub.exclusions)
    for item in items:
        exclusions.update(rows[item['lot']]['flags'])
    post = dict(url=pub.url, source=source, source_fingerprint=fp)
    if text:
        post['text'] = text
        if sale_policy.preview_post(post):
            exclusions.add('preview')
        if sale_policy.mixed_sale_reason(post, items):
            exclusions.add('mixed_sale')
        if sale_policy.ENDED.search(text):
            exclusions.add('ended')
    if sale_policy.bulk_excluded_item(c, post, post):
        exclusions.add('bulk_or_live_photo')
    if any(feed_composition.has_category_restriction(entry) or
           any(feed_composition._blocked(c, item) for item in entry['offers']) for entry in selected):
        exclusions.add('category_restriction')
    if report and report.get('last_attempt'):
        exclusions.add('later_attempt')
    unknown = any(not _hash(item.get('source_fingerprint')) for item in pub.offers)
    if current and any(item.get('source_fingerprint') != fp and not item.get('source_superseded')
                       for item in pub.offers):
        unknown = True
    if len(selected) > 1:
        exclusions.add('multiple_compositions')
    extracted = report['offers'] if report else None
    if extracted is not None and any(item.get('source_fingerprint') != fp or item.get('url') != pub.url
                                     for item in extracted):
        exclusions.add('composition_conflict')
        extracted = None
    blocks = _blocks(post, items, extracted, exclusions, current, unknown, pub.offers) if text else []
    feeds = sorted(feed for feed, captions in pub.feeds.items() if fp in captions)
    revision_status = 'unknown'
    if current:
        revision_status = 'current'
    elif pub.latest and feeds:
        revision_status = 'historical'
    return dict(source_fingerprint=fp, text_status='verified' if text else 'missing',
                revision_status=revision_status, current=current, feeds=feeds,
                composition_revisions=sorted(r['revision'] for r in reports),
                extracted_count=len(extracted) if extracted is not None else None,
                stored_count=len(items), exclusions=sorted(exclusions), blocks=blocks)


def _publication(c, pub, policy, sellers, members, matches, albums):
    source = next(iter(pub.sources)) if len(pub.sources) == 1 else None
    shops = sellers.get(source, set())
    if policy is not None and not collection_sources.allows(policy, dict(url=pub.url, source=source)):
        pub.exclusions.add('outside_collection')
    if sale_policy.source_disabled(c, pub.url):
        pub.exclusions.add('disabled_source')
    if not source or not shops:
        pub.exclusions.add('unknown_seller')
    if len(shops) > 1:
        pub.exclusions.add('ambiguous_seller')
    if any(item.get('shop_id') and item['shop_id'] not in shops for item in pub.offers):
        pub.exclusions.add('seller_mismatch')
    owner = storage.meta(c, 'shared-gallery-owner:' + digest(pub.url), {})
    if owner.get('outside_interest') or owner.get('grouping') == 'distinct' or owner.get('category') == 'excluded':
        pub.exclusions.add('owner_restriction')
    if pub.evidence['caption_conflict']:
        pub.exclusions.add('caption_conflict')
    if pub.evidence['bulk_excluded'] and not pub.expected:
        pub.exclusions.add('bulk_excluded')
    rows = {item['lot']: _offer(c, item, members, matches, albums) for item in pub.offers}
    latest = next(iter(pub.latest)) if len(pub.latest) == 1 else None
    current = pub.feeds.get(latest, set())
    if len(current) > 1:
        pub.exclusions.add('caption_conflict')
    active = next(iter(current)) if len(current) == 1 else None
    revisions = [_revision(c, pub, fp, fp == active, source, rows) for fp in sorted(pub.expected)]
    for fp in sorted(pub.captions.keys() - pub.expected):
        revisions.append(dict(source_fingerprint=fp, text_status='unverified', revision_status='unknown',
                              current=False, blocks=[]))
    if not pub.captions:
        status = 'text_missing'
    elif active and active not in pub.captions:
        status = 'current_text_missing'
    elif not active:
        status = 'unknown_revision'
    else:
        status = 'verified'
    text_status = status
    if pub.exclusions:
        status = 'excluded'
    return dict(id=_id(pub.url), url=_link(pub.url), source=_link(source) if source else None,
                source_id=_id(source), shop_id=next(iter(shops)) if len(shops) == 1 else None,
                dates=sorted(pub.dates), evidence=dict(pub.evidence), decisions=dict(pub.decisions),
                exclusions=sorted(pub.exclusions), status=status, text_status=text_status, latest=latest,
                observed_revisions=sorted(pub.versions), revisions=revisions, offers=list(rows.values()))


def _summary(publications):
    counts = Counter(dict.fromkeys(('verified', 'text_missing', 'current_text_missing', 'unknown_revision',
                                    'excluded', 'current_revisions', 'zero_extracted', 'blocks', 'paid_blocks',
                                    'matched_blocks', 'missing_offers', 'missing_variants', 'missing_accessories',
                                    'publications_with_gaps', 'quote_conflicts', 'unresolved_blocks',
                                    'ambiguous_matches', 'unknown_matches', 'snapshot_missing_offers',
                                    'snapshot_missing_variants', 'zero_rows', 'skip_or_no_match',
                                    'unverified_sources', 'verified_texts', 'historical_revisions',
                                    'photo_shortfalls', 'with_stored_matches', 'stored_offers', 'revisions',
                                    'snapshot_missing_accessories', 'snapshot_publications_with_gaps',
                                    'snapshot_paid_blocks', 'snapshot_verified_revisions'), 0))
    counts['publications'] = len(publications)
    reasons = Counter()
    for pub in publications:
        counts[pub['text_status']] += 1
        counts['excluded'] += bool(pub['exclusions'])
        counts['stored_offers'] += len(pub['offers'])
        counts['zero_rows'] += not pub['offers']
        counts['skip_or_no_match'] += bool(pub['decisions'].get('skip_or_no_match'))
        counts['unverified_sources'] += pub['text_status'] != 'verified'
        counts['photo_shortfalls'] += sum(offer['photos']['shortfall'] for offer in pub['offers'])
        counts['with_stored_matches'] += any(offer['stored_matches'] for offer in pub['offers'])
        reasons.update(pub['exclusions'])
        snapshot_gaps = []
        for revision in pub['revisions']:
            counts['revisions'] += 1
            counts['verified_texts'] += revision['text_status'] == 'verified'
            counts['historical_revisions'] += revision['revision_status'] == 'historical'
            if not revision['current']:
                if revision['text_status'] == 'verified':
                    counts['snapshot_verified_revisions'] += 1
                    counts['snapshot_paid_blocks'] += sum(
                        b['kind'] in ('variant', 'accessory') and b['price'] is not None
                        for b in revision['blocks'])
                    snapshot_gaps.extend(b for b in revision['blocks'] if b['snapshot_gap'])
                continue
            counts['current_revisions'] += 1
            counts['zero_extracted'] += revision['extracted_count'] == 0
            reasons.update(set(revision['exclusions']) - set(pub['exclusions']))
            blocks = revision['blocks']
            counts['blocks'] += len(blocks)
            counts['paid_blocks'] += sum(b['kind'] in ('variant', 'accessory', 'route') and b['price'] is not None
                                         for b in blocks)
            counts['matched_blocks'] += sum(b['status'] == 'matched' for b in blocks)
            missing = [b for b in blocks if b['status'] == 'missing']
            counts['missing_offers'] += len(missing)
            counts['missing_variants'] += sum(b['kind'] == 'variant' for b in missing)
            counts['missing_accessories'] += sum(b['kind'] == 'accessory' for b in missing)
            counts['publications_with_gaps'] += bool(missing)
            counts['quote_conflicts'] += sum(b['status'] == 'quote_conflict' for b in blocks)
            counts['unknown_matches'] += sum(b['status'] == 'unknown_match' for b in blocks)
            counts['unresolved_blocks'] += sum(b['status'] not in ('matched', 'ignored', 'missing') for b in blocks)
            counts['ambiguous_matches'] += sum(b['status'] == 'ambiguous' for b in blocks)
        counts['snapshot_missing_offers'] += len(snapshot_gaps)
        counts['snapshot_missing_variants'] += sum(b['kind'] == 'variant' for b in snapshot_gaps)
        counts['snapshot_missing_accessories'] += sum(b['kind'] == 'accessory' for b in snapshot_gaps)
        counts['snapshot_publications_with_gaps'] += bool(snapshot_gaps)
    return dict(counts, exclusions=dict(reasons))


def audit(snapshot_path, texts_path=None):
    """Read one transaction. Never initialize, migrate, write, or contact a provider."""
    texts = _texts(texts_path)
    with storage.db(snapshot_path, read_only=True) as c:
        policy = collection_sources.policy(c)
        pubs, pointers, boundaries, invalid = _inventory(c, texts, policy)
        sellers = defaultdict(set)
        for shop in collection_sources.shops(c):
            for source in shop['sources']:
                if source['role'] not in ('Отзывы', 'Правила'):
                    sellers[source['url']].add(shop['id'])
        members = {r['edition']: dict(r) for r in c.execute('SELECT edition,family,variant FROM family_members')}
        matches = Counter(row[0] for row in c.execute('SELECT lot FROM matches'))
        albums = {row[0]: json.loads(row[1] or '[]') for row in c.execute('SELECT lot,files FROM albums')}
        publications = [_publication(c, pubs[url], policy, sellers, members, matches, albums)
                        for url in sorted(pubs)]

    by_source = defaultdict(list)
    by_shop = defaultdict(list)
    for pub in publications:
        by_source[pub['source_id']].append(pub)
        by_shop[pub['shop_id']].append(pub)
    sources = []
    for source in sorted(set(boundaries) | {s for pub in pubs.values() for s in pub.sources}):
        group = by_source.get(_id(source), [])
        dates = sorted(date for pub in group for date in pub['dates'])
        sources.append(dict(source=_link(source), source_id=_id(source), bounds=boundaries.get(source, []),
                            oldest=dates[0] if dates else None, newest=dates[-1] if dates else None,
                            summary=_summary(group)))
    if None in by_source:
        sources.append(dict(source=None, source_id=None, bounds=[], summary=_summary(by_source[None])))
    return dict(publications=publications, summary=_summary(publications), by_source=sources,
                by_shop=[dict(shop_id=shop, summary=_summary(group)) for shop, group in by_shop.items()],
                orphan_feed_latest=[dict(key=_hash(k.removeprefix('feed:latest:')), fingerprint=v)
                                    for k, v in pointers.items()], unknown_references=dict(invalid),
                limitations=[
                    'Publication counts are lower bounds. Unlinked feed hashes and opaque queue markers cannot '
                    'be inverted or counted as distinct additional publications.',
                    'Only the snapshot is inspected. No remote availability, unrecorded revisions, '
                    'deleted posts or unseen message counts can be inferred.',
                    'A caption digest alone does not prove the current feed revision. A skip decision '
                    'does not distinguish filtering, no match or missing extraction.',
                    'Missing offers count explicit current seller blocks, not eligible purchases. '
                    'Historical edits, rejected or unverified cases require separate review.',
                    'Snapshot gaps count explicit paid variants and accessories in verified non-current '
                    'or unknown revisions whose price and currency are absent across the URL. '
                    'A historical gap does not establish a missing current offer.',
                    'Photo counts describe stored references, not file integrity or correct assignments. '
                    'Stored matches are not the projected library. Family categories, owner conflicts, '
                    'cross-source duplicates and incorrect splits require separate verification.',
                ])
