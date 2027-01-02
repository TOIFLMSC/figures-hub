"""Seller captions for comparison only. They are never votes or merge evidence."""
import json
import re

import collection_sources
import discovery
from domain import canonical_scale, compatible_title, digest, norm
import feed_queue
import storage
import variant_prices as prices


def _key(url):
    return 'review-price-label:' + digest(url)


def _contains(text, part):
    return bool(part) and ' '+norm(part)+' ' in ' '+norm(text)+' '


def _quotes(text):
    """Read complete price blocks, keeping deposits separate and rejecting loose amounts."""
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    if not lines:
        return None
    header, *lines = lines
    if (not prices._HEADER.fullmatch(header) and not header.casefold().startswith('статуя ')
            or re.search(r'₽|\d\s*(?:руб|RUB)|\b(?:или|на выбор)\b', header, re.I)):
        return None
    body, fields = [], {}
    for line in lines:
        meta = prices._META.fullmatch(line)
        if meta:
            name = prices._ALIASES.get(meta[1].casefold(), meta[1].casefold())
            if name in fields or re.search(r'₽|\d\s*(?:руб|RUB)', line, re.I):
                return None
            fields[name] = meta[2]
        elif (prices._NOTE.fullmatch(line) or prices._ROUTE.fullmatch(line)
              or re.fullmatch(r'Стоимость на момент публикации! Доплата — по курсу на момент релиза\.|'
                              r'Исполним вашу мечту, привезём желаемую фигурку|#\w+(?:\s+#\w+)*', line)):
            continue
        else:
            route = re.fullmatch(r'Доставка из (?:Китая|Тайваня|Японии) \(([^()]+)\)', line, re.I)
            body.append(route[1] if route else line)
    maker = fields.get('производитель', '')
    names = prices._character_names(fields.get('персонаж', ''))
    if not _contains(header, maker) or not any(_contains(header, n) for n in names):
        return None
    # A single explicit bundle in the title can also have one unlabelled price.
    if re.search(r'\bfigure\s+(?:and|&)\s+art frame$', header, re.I) and prices._quote(body, 0):
        body.insert(0, 'Комплект фигурки и Art Frame')
    result = {}
    index = 0
    while index < len(body):
        label = body[index]
        quote = prices._quote(body, index + 1)
        if (not quote or len(label) > 110 or re.search(r'[₽:<>]|\d\s*(?:руб|RUB)|\bили\b', label, re.I)
                or not (prices._VARIANT.fullmatch(label) or re.fullmatch(
                    r'(?:обычная|стандартная|делюкс|эксклюзивная) версия \([^()]+\)|'
                    r'версия (?:[a-dа-г]|с DLC 18\+) \([^()]+\)|\+ (?:тело 18\+|сменное тело без одежды)|'
                    r'комплект фигурки и Art Frame', label, re.I))):
            return None
        amount, deposit, index = quote
        if amount in result or any(prices.equivalent(label, old) for old, _ in result.values()):
            return None
        result[amount] = label, deposit
    scales = {canonical_scale(v) for v in prices._SCALE.findall(header+' '+fields.get('масштаб',''))}
    if not result or len(scales) != 1:
        return None
    heights = prices.dimensions(fields)
    if heights is None:
        return None
    return result, norm(maker), {norm(n) for n in names}, scales.pop(), fields.get('источник'), heights


def _rows(c, url):
    return [json.loads(row[0]) for row in c.execute(
        "SELECT value FROM listings WHERE json_extract(value,'$.url')=? ORDER BY lot", (url,))]


def _same_label(label, saved):
    if prices.equivalent(label, saved) or prices.equivalent(re.sub(r'[()]', '', label), saved):
        return True
    # Explicit alternate spellings used by the older offer extractor.
    aliases = {
        'эксклюзивная версия (+ сменное тело без одежды)': 'эксклюзивная версия со сменным телом',
        '+ тело 18+': 'комплект с дополнительным телом 18+',
        'версия с dlc 18+ (сменное тело)': 'версия с dlc 18+',
    }
    return aliases.get(label.casefold()) == saved.casefold()


_ALTERNATIVE = re.compile(r'\bдругая комплектация\s*[—:-]\s*([1-9]\d{0,9}|[1-9]\d{0,2}(?: \d{3}){1,3})\s*₽(?=\.|$)', re.I)


def _legacy_matches(old, quotes, heights):
    note = old.get('evidence') or ''
    amounts = [int(n.replace(' ', '')) for n in _ALTERNATIVE.findall(note)]
    if not old.get('source_fingerprint') or amounts:
        if sorted(amounts) != sorted(quotes.keys() - {old['price']}):
            return False
    rest = ' '.join([_ALTERNATIVE.sub(' ', note), *(old.get('tags') or [])])
    # Only the explicitly separated alternative price is harmless. A deposit,
    # extra price, different size or option in the saved facts is a veto.
    if prices._OTHER_CLOTHING.search(rest) or re.search(
            r'[₽$€]|\b(?:руб\w*|RUB|CNY|USD|JPY|EUR|комплектаци\w*|без|не|только|делюкс|'
            r'эксклюзивн\w*|обычн\w*|DX|EX|депозит\w*|аванс\w*|стоимость\w*)\b',
            rest.replace('без уточнения оси', '').replace('Депозит входит в цену.', ''), re.I):
        return False
    for n in re.findall(r'(\d+(?:[.,]\d+)?)\s*(?:см|cm)\b', rest, re.I):
        if float(n.replace(',', '.')) not in heights:
            return False
    return not re.search(r'\d\s*(?:м|мм|mm|m)\b', rest, re.I)


def _match(post, items):
    parsed = _quotes(post['text'])
    if not parsed:
        return None
    quotes, maker, names, scale, franchise, heights = parsed
    empty = [d for d in items if not d.get('variant')]
    named = [d for d in items if d.get('variant')]
    if (len(empty) != 1 or len(named) != len(quotes)
            or {d.get('price') for d in named} != quotes.keys()):
        return None
    old = empty[0]
    ids = post.get('photo_ids')
    fp = digest(post['text'])
    if (not old.get('shop_id') or not old.get('date') or not isinstance(ids, list) or not ids
            or not all(type(i) is int and i > 0 for i in ids) or ids != sorted(set(ids))
            or old.get('source_fingerprint') not in (None, '', fp)
            or old.get('price') not in quotes or old.get('model_family')
            or any(d.get('source_fingerprint') != fp or d.get('source_url') != post['source']
                   or d.get('source_photo_count') != len(ids) for d in named)):
        return None
    old_names = {norm(n) for n in re.split(r'[/()]', old.get('character') or '') if n.strip()}
    for d in items:
        aliases = {norm(n) for n in re.split(r'[/()]', d.get('character') or '') if n.strip()}
        if (norm(d.get('maker') or '') != maker or not aliases & names & old_names
                or franchise and not compatible_title(franchise, d.get('franchise') or '')
                or not franchise and d.get('franchise')
                or d.get('shop_id') != old['shop_id'] or d.get('date') != old['date']
                or d.get('currency') != 'RUB'
                or (d.get('status') != 'preorder' and not (d is old and d.get('status') == 'archive'))
                or d.get('deposit') != quotes[d['price']][1]
                or canonical_scale(d.get('scale') or '') != scale
                or any(canonical_scale(v) != scale for v in prices._SCALE.findall(d.get('name') or ''))
                or d.get('source_url') and d['source_url'] != post['source']
                or any(d.get(k) for k in ('source_disabled','source_superseded','source_replaced',
                                          'identity_ambiguous','identity_issue','sku','jan','defects'))):
            return None
    if not all(_same_label(quotes[d['price']][0], d['variant']) for d in named):
        return None
    target = next(d for d in named if d['price'] == old['price'])
    label = quotes[old['price']][0]
    if prices.parse(post['text']) and not all(prices.matches(post['text'], d) for d in items):
        return None
    heights.update(d['height_cm'] for d in items if d.get('height_cm'))
    if len(heights) > 1 or not _legacy_matches(old, quotes, heights):
        return None
    # A copy without a revision must still name this model. Do not infer
    # anything from the mere presence of a matching number in a note.
    title = prices._SCALE.sub('', old.get('name', ''))
    if label == 'Комплект фигурки и Art Frame':
        title = re.sub(r'\bfigure\s+(?:and|&)\s+art frame$', '', title, flags=re.I)
    if norm(title) not in names and not (norm(title) == norm(old['character'].split(' / ')[0])
                                        and any(_contains(title, n) for n in names)):
        return None
    return old, target['variant']


def _stamp(items):
    return digest(json.dumps(items, ensure_ascii=False, sort_keys=True))


def _owner(c, source, shop):
    return [s['id'] for s in collection_sources.shops(c)
            if any(entry['url'] == source and entry['role'] not in ('Правила', 'Отзывы')
                   for entry in s['sources'])] == [shop]


def _report(c, url, latest):
    import feed_composition as feed
    if storage.meta(c, feed._context_key(url)):
        return False
    reports = [json.loads(v) for v, in c.execute("""SELECT value FROM metadata
        WHERE key GLOB 'feed-composition:*' AND json_extract(value,'$.url')=?""", (url,))]
    if not reports:
        return None
    active = [r for r in reports if r.get('fingerprint') == latest]
    if len(active) != 1:
        return False
    r = active[0]
    if (r.get('complete') is not True or r.get('products') or r.get('mixed_reason')
            or r.get('last_attempt') or r.get('unresolved_revision') or r.get('separate_products')
            or feed.has_category_restriction(r)):
        return False
    return digest(storage.dump(r))


def capture(c, post):
    """Save only the confirmed line and input digests, never the Telegram caption."""
    import feed_composition as feed
    url = post['url']
    if not post.get('photo_ids') or not post.get('text') or 'edited' not in post:
        return False
    items = _rows(c, url)
    if len(items) < 2 or all(d.get('variant') for d in items):
        return False
    latest = discovery.fingerprint(post)
    if (latest != storage.meta(c, feed_queue.latest_key(post)) or not feed._source_allowed(c, post)
            or feed.SEPARATE_PRODUCTS.search(norm(post['text']))):
        return False
    match = _match(post, items)
    if not match:
        return False
    old, label = match
    report = _report(c, url, latest)
    if report is False or not _owner(c, post['source'], old['shop_id']):
        return False
    proof = dict(url=url, source=post['source'], shop=old['shop_id'], latest=latest, stamp=_stamp(items),
                 report=report, lot=old['lot'], label=label)
    if storage.meta(c, _key(url)) != proof:
        storage.remember(c, _key(url), proof)
    return True


def labels(c, sides):
    import feed_composition as feed
    if len(sides) != 2 or not all(len(side) == 1 for side in sides):
        return {}
    pair = [side[0].item for side in sides]
    url = pair[0]['url']
    if pair[1]['url'] != url or sum(bool(d.get('variant')) for d in pair) != 1:
        return {}
    proof = storage.meta(c, _key(url))
    if (not proof or proof['url'] != url or proof['lot'] not in {d['lot'] for d in pair}
            or proof['latest'] != storage.meta(c, feed_queue.latest_key(proof))
            or proof['stamp'] != _stamp(_rows(c, url))
            or proof['report'] != _report(c, url, proof['latest'])
            or not _owner(c, proof['source'], proof.get('shop'))
            or not feed._source_enabled(c, dict(url=url, source=proof['source'], text=''))
            or any(storage.meta(c, 'owner-variant-label:'+d['key']) for d in pair)):
        return {}
    return {proof['lot']: proof['label']}
