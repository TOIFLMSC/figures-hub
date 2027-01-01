"""Group a complete publication for display while keeping each edition and quote separate."""
import json
import re

import albums
from domain import canonical_scale, digest, dispatch_origin, norm, preorder_bonus
import edition_checks
import families
import family_category
import feed_composition
import feed_queue
import identity_merge
import local_extract
import nsfw_policy
import photo_clarification
import publication_gallery
import sale_policy
import shared_gallery_resolution as gallery
import storage


_SCALE = re.compile(r'(?<!\d)1\s*[/：:]\s*\d+(?:\.\d+)?')
_UNKNOWN = {'', 'unknown', 'unknown artist', 'неизвестно', 'неизвестный', 'не указан',
            'без названия', 'фигурка', 'фигурки', 'статуя', 'figure', 'statue', 'studio',
            'персонаж', 'набор', 'комплект', 'серия', 'collection', 'series', 'art unknown',
            'версия', 'вариант', 'цвет', 'version', 'variant', 'standard', 'deluxe', 'art', 'original',
            'базовая версия', 'обычная версия', 'стандартная версия', 'расширенная версия', 'версия a',
            'версия b', 'base version', 'basic version', 'standard version', 'deluxe version',
            'standard ver', 'deluxe ver', 'standard edition', 'deluxe edition'}
_SINGLE = re.compile(r'\b(?:одиночн\w* фигурк\w*|одн(?:а|у|ой) фигурк\w*|кажд\w* фигурк\w*|'
                     r'за (?:одну|одного|каждую|каждого|1 шт)|отдельн\w* фигурк\w*)\b')
_PAIR = re.compile(r'\b(?:пар[ауые]|парн\w* (?:набор|комплект)|(?:набор|комплект) из (?:двух|2) '
                   r'(?:фигурок|статуй|персонажей))\b')
_HEIGHT_PAIR = re.compile(r'\bв\s+паре\s+«\s*\d+(?:[.,]\d+)?\s*/\s*\d+(?:[.,]\d+)?\s*см\s*»', re.I)
_SEPARATE = feed_composition.SEPARATE_PRODUCTS
_UNIT_CHOICE = re.compile(r'\b(?:одного|одну) из (?:двух|2) (?:персонажей|фигурок|статуй)\b')
_PRICE = re.compile(r'(?<!\d)(\d+(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})?)\s*'
                    r'(CNY|JPY|RUB|USD|EUR|₽|руб(?:лей|ля|ль)?|юан\w*|иен\w*)(?!\w)', re.I)
_PRICE_LABEL = re.compile(
    r'(?:^|[.!?;\n])\s*(?:(?:объявлена|указана|опубликована|опубликованная|отдельная|полная)\s+)*'
    r'(?:цена|стоимость)\s+(?P<role>за\s+пару(?:\s+фигурок)?|пары(?:\s+фигурок)?|'
    r'за\s+одну(?:\s+фигурку)?|(?:одиночной|одной|каждой)\s+фигурки)'
    r'(?:\s+составляет)?\s*[:—–-]?\s*$', re.I)
_PRICE_UNCERTAIN = re.compile(r'\b(?:цена|стоимость)\s+(?:пока\s+)?не\s+(?:объявлена|указана|подтверждена|известна)\b'
                              r'|\bне\s+(?:подтверждена|объявлена|указана|известна)\s+(?:цена|стоимость)\b', re.I)
_PRICE_CONFLICT = re.compile(r'^\s*(?:[,—–:()\-]\s*)?(?:не\s+(?:подтверждена|объявлена|указана|известна)'
                             r'|депозит|аванс|задаток|доплата|доставка|предоплата|скидка)\b', re.I)
_SERIES_MARKER = r'(?:серия|серии|линейка|линейки)'
_FIGURES_MARKER = r'(?:две фигурки|двух фигурок|две статуи|два персонажа|двух персонажей|2 фигурки|2 фигурок)'
_OUTFIT = re.compile(r'\b(?:dress|uniform|outfit|costume|suit|swimsuit|bikini|shirt|плать\w*|костюм\w*|'
                     r'наряд\w*|купальник\w*|форма|одежда)\b')
_GENERIC_SERIES = re.compile(r'\b(?:предзаказ\w*|pre order|preorder|stock|распродажа|доставка|'
                             r'лимитированное издание|limited edition|обычная версия|базовая версия)\b')
_COLOR = re.compile(r'(?:черн|красн|син|голуб|фиолетов|сер|бел|розов|зелен|желт|оранжев)'
                    r'(?:ое|ее|ый|ий|ая|яя|ие|ые)|black|red|blue|white|purple|pink|green|yellow|orange|grey|gray')
_TIERS = {'standard': 'standard', 'обычная': 'standard', 'стандартная': 'standard',
          'regular': 'standard', 'deluxe': 'deluxe', 'расширенная': 'deluxe', 'делюкс': 'deluxe',
          'extended': 'deluxe', 'упрощенная': 'simple', 'simple': 'simple', 'dx': 'deluxe'}
_OPTION_MARKER = re.compile(r'^(?:версия|вариант|цвет|version|color) | (?:версия|ver|version|edition)$')


def _known(value):
    words = norm(value or '')
    return (words not in _UNKNOWN and bool(re.search(r'[^\W\d_]', words))
            and not re.search(r'\b(?:unknown|неизвестн\w*|не указан\w*)\b', words))


def _heading(item):
    """Keep the original wording for display, ignoring only the scale for comparison."""
    name = _SCALE.sub('', item['name'])
    return ' '.join(name.strip(' —-·').split())


def _amounts(item):
    """Read price evidence only for comparison. Never write a price back to the lot."""
    text = item.get('evidence') or ''
    prices = []
    for value, currency in _PRICE.findall(text):
        currency = currency.upper()
        if currency.startswith('РУБ') or currency == '₽':
            currency = 'RUB'
        if currency.startswith('ЮАН'):
            currency = 'CNY'
        if currency.startswith('ИЕН'):
            currency = 'JPY'
        if currency != item['currency']:
            return None
        prices.append(float(value.replace(' ', '').replace('\u00a0', '').replace(',', '.')))
    return prices


def _published_price(item, *, bundle):
    """Require a single amount with an explicit price label scoped to this position."""
    text = item.get('evidence') or ''
    amounts = _amounts(item)
    if not amounts or len(amounts) != 1 or sale_policy.ESTIMATE.search(text) or _PRICE_UNCERTAIN.search(text):
        return None
    amount = _PRICE.search(text)
    label = _PRICE_LABEL.search(text[:amount.start()])
    if not label or ('пар' in label['role'].casefold()) != bundle:
        return None
    if _PRICE_CONFLICT.match(text[amount.end():]):
        return None
    return amounts[0]


def _pair_prices(singles, bundle):
    items = [*singles, bundle]
    if all(d.get('price') is not None for d in items):
        prices = [d['price'] for d in items]
    elif all(d.get('price') is None for d in items):
        prices = [_published_price(d, bundle=False) for d in singles]
        prices.append(_published_price(bundle, bundle=True))
    else:
        return None
    if not all(prices) or not max(prices[:-1]) < prices[-1] <= sum(prices[:-1]):
        return None
    return {d['key']: price for d, price in zip(items, prices)}


def _pair(items):
    """A set must account for both singles exactly, including the heading and count."""
    if len(items) != 3:
        return None
    sets = [d for d in items if _PAIR.fullmatch(norm(d.get('variant') or ''))]
    if len(sets) != 1:
        return None
    bundle = sets[0]
    singles = [d for d in items if d is not bundle]
    title, _, suffix = _heading(bundle).partition(' — ')
    if suffix and not _PAIR.fullmatch(norm(suffix)):
        return None
    if bundle.get('height_cm') and any(d.get('height_cm') not in (None, bundle['height_cm']) for d in singles):
        return None
    prices = _pair_prices(singles, bundle)
    if not prices:
        return None

    names = {norm(d['character']) for d in singles}
    if len(names) == 2:
        if any(not _known(d['character']) or norm(_heading(d)) != norm(d['character']) or norm(d.get('variant') or '') not in
               ('', 'отдельная статуя', 'одна фигурка', 'одиночная фигурка') for d in singles):
            return None
        for value in (title, bundle['character']):
            parts = re.split(r'\s*[,+&]\s*|\s+(?:и|and)\s+', value, flags=re.I)
            if len(parts) != 2 or {norm(part) for part in parts} != names:
                return None
        labels = {d['key']: d['character'] for d in singles}
    else:
        if norm(title) != norm(bundle['character']) or norm(title) not in names:
            return None
        labels = {}
        for d in singles:
            head, _, tail = _heading(d).partition(' — ')
            label = norm(tail)
            variant = norm(d.get('variant') or '')
            if norm(head) != norm(title) or label not in ('первая фигурка', 'вторая фигурка'):
                return None
            if variant not in (label, label+' из пары', label+' из пары точное название версии неизвестно'):
                return None
            labels[d['key']] = tail
        if len({norm(v) for v in labels.values()}) != 2:
            return None
    labels[bundle['key']] = bundle['variant']
    result = dict(title=bundle['name'].partition(' — ')[0], labels=labels, reason='Две фигурки и общий комплект')
    if bundle.get('price') is None:
        result['evidence_prices'] = prices
    return result


def _named_series(items, title, *, explicit=False):
    """Bind the exact heading to a series label, or to the group of figures in the post."""
    name = norm(title)
    if len(name.split()) < 2:
        return False
    marker = _SERIES_MARKER if explicit or _OUTFIT.search(name) else f'(?:{_SERIES_MARKER}|{_FIGURES_MARKER})'
    pattern = re.compile(r'\b'+marker+' '+re.escape(name)+r'\b')
    return all(pattern.search(norm(d.get('evidence') or '')) for d in items)


def _series(items, rows):
    """An explicit common series and one unit price, with distinct represented characters."""
    if len(items) != 2 or not _known(items[0].get('franchise')):
        return None
    if len({norm(d['character']) for d in items}) != 2:
        return None
    if len({(d.get('price'), d.get('deposit')) for d in items}) != 1:
        return None
    if not all(_SINGLE.search(norm(d.get('evidence') or '')) for d in items):
        return None
    if not items[0].get('price'):
        prices = [_published_price(d, bundle=False) for d in items]
        if not all(prices) or prices[0] != prices[1]:
            return None
    # A quoted pair of heights describes the order of the figures, not the price scope.
    if any(_PAIR.search(norm(_HEIGHT_PAIR.sub(' ', d.get('evidence') or ''))) for d in items):
        return None
    if len({norm(d.get('variant') or '') for d in items}) != 1:
        return None
    titles, names, prefixes = [], set(), []
    for d in items:
        name = _heading(d)
        label = d.get('variant') or ''
        if label:
            if not name.casefold().endswith(' '+label.casefold()):
                return None
            prefix = name[:-len(label)].strip(' —-')
            if not _known(prefix):
                return None
            names.add(norm(prefix))
            aliases = [v.strip() for v in d['character'].split(' / ')]
            matches = [v for v in aliases if norm(prefix).endswith(' '+norm(v))]
            prefixes.append(prefix[:-len(matches[0])].strip(' —-') if len(matches) == 1 else '')
            titles.append(label)
        else:
            character, _, title = name.partition(' — ')
            if norm(character) != norm(d['character']):
                return None
            names.add(norm(character))
            titles.append(title)
    if (len(names) != 2 or not _known(titles[0]) or norm(titles[0]) != norm(titles[1])
            or len(norm(titles[0]).split()) < 2 and _OUTFIT.fullmatch(norm(titles[0]))
            or _GENERIC_SERIES.search(norm(titles[0]))
            or _COLOR.fullmatch(norm(titles[0])) or norm(titles[0]) in _TIERS):
        return None
    common_line = (len(prefixes) == 2 and _known(prefixes[0]) and norm(prefixes[0]) == norm(prefixes[1]))
    if items[0].get('variant') and not common_line:
        if not all(_UNIT_CHOICE.search(norm(d.get('evidence') or '')) for d in items):
            return None
    if len({d.get('height_cm') for d in items}) > 1:
        # Different heights require the same explicit line on both sides of the names.
        files = [json.loads(row['files'] or '[]') for row in rows]
        if (not common_line or not all(d.get('height_cm') and d.get('price') for d in items)
                or not files[0] or files[0] != files[1]
                or len(set(files[0])) != items[0].get('source_photo_count')):
            return None
    if common_line:
        titles[0] = prefixes[0]+' '+titles[0]
    if not items[0].get('variant') and not _named_series(items, titles[0]):
        return None
    return dict(title=titles[0], labels={d['key']: d['character'] for d in items},
                reason='Одна серия с ценой за фигурку')


def _options(items):
    """Distinct colors, explicit adjacent version codes or named packages of one model."""
    if len({norm(d['character']) for d in items}) != 1 or len({d.get('height_cm') for d in items}) != 1:
        return None
    titles, labels = [], {}
    for d in items:
        title, _, suffix = d['name'].partition(' — ')
        label = d.get('variant') or suffix
        if not label or suffix and _OPTION_MARKER.sub('', norm(suffix)) != _OPTION_MARKER.sub('', norm(label)):
            return None
        if not suffix:
            if not title.casefold().endswith(' '+label.casefold()):
                return None
            title = title[:-len(label)].strip(' —-')
        if not _known(_SCALE.sub('', title)):
            return None
        if d.get('model_family') and norm(_SCALE.sub('', title)) != norm(_SCALE.sub('', d['model_family'])):
            return None
        labels[d['key']] = label
        titles.append(title)
    if len({norm(t) for t in titles}) != 1:
        return None
    values = [norm(v) for v in labels.values()]
    plain = [_OPTION_MARKER.sub('', v) for v in values]
    if len(set(plain)) != len(items):
        return None
    colors = [v.partition(' ') for v in plain]
    if (all(_COLOR.fullmatch(color) for color, _, _ in colors)
            and len({part for _, _, part in colors}) == 1
            and colors[0][2] in ('', 'платье', 'наряд', 'волосы', 'одежда', 'костюм', 'dress', 'outfit')):
        reason = 'Расцветки одной модели'
    elif set(plain) == set('abcd'[:len(items)]):
        reason = 'Версии одной модели'
    elif len(items) == 2 and all(v in _TIERS for v in plain) and len({_TIERS[v] for v in plain}) == 2:
        reason = 'Комплектации одной модели'
    elif set(values) in ({'одна фигурка', 'парный набор'}, {'одиночная фигурка', 'парный набор'}):
        single, pair = sorted(items, key=lambda d: norm(labels[d['key']]) == 'парный набор')
        if not single.get('price') or not pair.get('price') or not single['price'] < pair['price'] <= 2*single['price']:
            return None
        reason = 'Одна фигурка и парный набор'
    elif set(values) == {'с подсветкой', 'без подсветки'} or gallery.paid_appearance_options(items, values):
        reason = 'Комплектации одной модели'
    else:
        return None
    return dict(title=titles[0], labels=labels, reason=reason)


def _compatible(items):
    first = items[0]
    fields = ('source_fingerprint', 'source_url', 'shop_id', 'vendor', 'date', 'currency', 'status',
              'condition', 'production', 'scale', 'franchise', 'model_family', 'source_photo_count',
              'deadline', 'expected_by', 'released_on', 'days', 'rate', 'fee', 'shipping')
    if not first.get('source_fingerprint') or not first.get('currency') or not _known(first.get('maker')):
        return False
    if not first.get('scale') and not first.get('height_cm'):
        return False
    if any(any(d.get(k) != first.get(k) for k in fields) or edition_checks.category_differs(first, d)
           or families.producer_identity(d) != families.producer_identity(first)
           or dispatch_origin(d) != dispatch_origin(first) for d in items):
        return False
    if any(d.get('photo_scope') != 'shared' or not _known(d.get('character')) or not _known(d.get('name'))
           or d.get('status') not in sale_policy.LIVE or edition_checks.availability(d)['code'] not in sale_policy.LIVE
           or d.get('identity_ambiguous') or d.get('identity_issue') or d.get('source_superseded')
           or d.get('source_text') and digest(d['source_text']) != d['source_fingerprint']
           or d.get('gallery_source') not in (None, '', d['url']) or d.get('defects')
           or preorder_bonus(d) or storage._raw_route_conflict(d)
           or any(_SEPARATE.search(norm(line)) for field in ('evidence', 'source_text')
                  for line in (d.get(field) or '').splitlines())
           or d.get('deposit') and (not d.get('price') or d['deposit'] > d['price'])
           or any(canonical_scale(v) != d.get('scale') for v in _SCALE.findall(d['name']))
           for d in items):
        return False
    for d in items:
        amounts = _amounts(d)
        if amounts is None or d.get('price') and any(p not in (d['price'], d.get('deposit')) for p in amounts):
            return False
    return True


def _matched_products(report, items):
    """Different seller articles are allowed only for independently matched product rows."""
    products = report.get('products', [])
    blocks = report.get('blocks', [])
    if (len(products) != 2 or any(p.get('state') != 'matched' or p.get('ambiguous_metadata')
                                 or not p.get('article') for p in products)
            or len({p['article'] for p in products}) != 2
            or any(b.get('status') not in ('matched', 'ignored') for b in blocks)):
        return False
    if report.get('price_scope') != ('mixed' if len(items) == 3 else 'unit'):
        return False
    singles = [d for d in items if not _PAIR.fullmatch(norm(d.get('variant') or ''))]
    if len(singles) != len(products):
        return False
    for product in products:
        matches = [d for d in singles if local_extract._same_character(product['character'], d['character'])]
        if len(matches) != 1 or local_extract.article_codes(matches[0]) - {product['article']}:
            return False
        indices = product.get('quote_indices', [])
        if any(not isinstance(i, int) or not 0 <= i < len(blocks) for i in indices):
            return False
        quotes = [blocks[i] for i in indices if blocks[i].get('kind') == 'unit']
        if len(quotes) != 1 or any(quotes[0].get(k) != matches[0].get(k) for k in ('price', 'deposit', 'currency')):
            return False
    sets = [b for b in blocks if b.get('kind') == 'set']
    if len(items) == 2:
        return not sets
    bundle = next(d for d in items if d not in singles)
    return (len(sets) == 1 and all(sets[0].get(k) == bundle.get(k) for k in ('price', 'deposit', 'currency'))
            and not local_extract.article_codes(bundle) - {p['article'] for p in products})


def _source_report(c, items):
    """Check the current composition if available. An incomplete post can hide another product."""
    first = items[0]
    url = first['url']
    latest = storage.meta(c, feed_queue.latest_key(dict(url=url, source=first.get('source_url'))))
    reports = [json.loads(r[0]) for r in c.execute("""SELECT value FROM metadata
        WHERE key GLOB 'feed-composition:*' AND json_extract(value,'$.url')=?""", (url,))]
    mixed = feed_composition.mixed_media(c, first)
    context_key = storage.meta(c, feed_composition._context_key(url))
    if not reports:
        # Historical imports have a post observation but no composition report.
        # The observation hashes the whole post, while source_fingerprint hashes only the text.
        if mixed or context_key:
            return None
        return latest, None
    active = [r for r in reports if latest is None or r.get('fingerprint') == latest]
    if len(active) != 1:
        return None
    report = active[0]
    if (report.get('source_fingerprint') != first['source_fingerprint'] or report.get('complete') is not True
            or report.get('unresolved_revision') or report.get('last_attempt') or report.get('separate_products')
            or feed_composition.has_category_restriction(report)
            or any(p.get('state') == 'restricted' for p in report.get('products', ()))):
        return None
    if report.get('mixed_reason'):
        if (report['mixed_reason'] != 'multiple_products' or not mixed
                or not context_key or storage.meta(c, context_key) != report
                or not feed_composition.review_context(c, url, source_fingerprint=first['source_fingerprint'])
                or not _matched_products(report, items)):
            return None
    elif context_key or mixed or report.get('products'):
        return None
    quotes = [feed_composition._quote(d) for d in report.get('offers', ())]
    if len(quotes) != len(items) or set(quotes) != {feed_composition._quote(d) for d in items}:
        return None
    return latest, report


def _protected(c, items, keys, family_ids, *, carry_photos, bound_heading=None):
    url = items[0]['url']
    if identity_merge._blocked_offers(c, items, set(keys), bound_heading=bound_heading) or families.separation_reason(c, family_ids):
        return True
    if storage.meta(c, 'shared-gallery-owner:'+digest(url)):
        return True
    if any(photo_clarification._blocked(c, d, None) for d in items):
        return True
    identities = sorted(nsfw_policy.identity(d) for d in items)
    revisions = {(nsfw_policy.identity(d), d.get('source_fingerprint') or '') for d in items}
    for raw, in c.execute("""SELECT value FROM records WHERE kind='nsfw_reviews' AND
            (json_extract(value,'$.item.url')=? OR EXISTS (
             SELECT 1 FROM json_each(json_extract(records.value,'$.items')) AS offer
             WHERE json_extract(offer.value,'$.url')=?))""", (url, url)):
        row = json.loads(raw)
        if row.get('state') in ('pending', 'family-resolved', 'excluded') or photo_clarification._review_age(c, row):
            return True
        for offer in [row['item'], *row.get('items', [])]:
            if offer.get('url') == url and (
                    (nsfw_policy.identity(offer), offer.get('source_fingerprint') or '') not in revisions
                    or photo_clarification._blocked(c, offer, None, category=True)):
                return True
    if any(families.resolve(c, family) != family for family in family_ids):
        return True
    if c.execute("""SELECT 1 FROM family_redirects WHERE family IN (SELECT value FROM json_each(?))""",
                 (json.dumps(sorted(family_ids)),)).fetchone():
        return True
    if sum(families.resolve(c, r[0]) in family_ids for r in c.execute('SELECT family FROM collection_items')) > 1:
        return True
    if any(storage.meta(c, prefix+family) for family in family_ids for prefix in
           ('family-category-owner:', 'owner-family-presentation:', 'owner-legacy-family-evidence:',
            'publication-family:')):
        return True
    if any(storage.meta(c, prefix+digest(url, items[0]['source_fingerprint'])) for prefix in
           ('photo-history-warning:', 'bookari-live-photo:')):
        return True
    if any(storage.meta(c, prefix+d['lot']) for d in items for prefix in
           ('owner-photo-scope:', 'owner-gallery-order:', 'photo-assignment:', 'photo-assignment-proof:',
            'owner-shared-quote:', 'verified-source-edition:')):
        return True
    if any(storage.meta(c, 'owner-variant-label:'+key) for key in keys):
        return True
    cases = ['F-'+f for f in family_ids] + ['PF-'+digest(url, *identities)]
    if any(storage.meta(c, prefix+case) for case in cases
           for prefix in ('owner-separated-source-family:', 'pending-family-application:')):
        return True
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='family_review_answers'").fetchone():
        if c.execute("""SELECT 1 FROM family_review_answers WHERE case_id IN (SELECT value FROM json_each(?))""",
                     (json.dumps(cases),)).fetchone():
            return True
    if c.execute("""SELECT 1 FROM duplicate_feedback WHERE left_key IN (SELECT value FROM json_each(?))
                    OR right_key IN (SELECT value FROM json_each(?))""", (json.dumps(keys),)*2).fetchone():
        return True
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone():
        if c.execute("""SELECT 1 FROM duplicate_review_answers a, json_each(a.keys_json) k
                        WHERE k.value IN (SELECT value FROM json_each(?))""", (json.dumps(keys),)).fetchone():
            return True
    if not carry_photos and c.execute("""SELECT 1 FROM metadata WHERE key GLOB 'photo-clarification:*'
                    AND json_extract(value,'$.source')=?""", (url,)).fetchone():
        return True
    for row in c.execute("SELECT value FROM metadata WHERE key GLOB 'owner-quote-group:*'"):
        if any(d['lot'] in json.loads(row[0])['quotes'] for d in items):
            return True
    return False


def _category_evidence(c, items, family_ids):
    """Allow consistent existing per-offer decisions without turning them into family approval."""
    decisions = {}
    for d in items:
        identity = nsfw_policy.identity(d)
        if any(storage.meta(c, prefix+identity) for prefix in
               ('nsfw:conflict:', 'nsfw:veto:', 'nsfw:model-feedback:')):
            return None
        feedback = storage.meta(c, 'nsfw:feedback:'+identity, {})
        if feedback and (feedback.get('scope') or feedback.get('saved_case') or feedback.get('sale_unverified')
                         or feedback.get('decision') != d.get('nsfw_status')):
            return None
        decisions[identity] = feedback
    status = items[0].get('nsfw_status') or ''
    if status not in ('', 'adult', 'excluded') or bool(items[0].get('nsfw')) != (status == 'adult'):
        return None
    categories = family_category.project(c, family_ids=family_ids)
    if set(categories.values()) != {status or 'review'}:
        return None
    return decisions


def plan(c, url, *, carry_photos=False):
    """Return an exact, read-only proposal or None if any part of the post is uncertain."""
    if not (albums.POST.fullmatch(url) or re.fullmatch(r'https://vk\.(?:ru|com)/wall-?\d+_\d+', url)):
        return None
    rows = [dict(r) for r in c.execute("""SELECT l.lot,l.edition,l.value,m.family,m.variant,m.option,m.manual,
            e.manual AS manual_edition,e.favorite,a.files,i.confirmed
        FROM listings l LEFT JOIN family_members m ON m.edition=l.edition
        LEFT JOIN editions e ON e.key=l.edition LEFT JOIN albums a ON a.lot=l.lot
        LEFT JOIN duplicate_identity i ON i.edition=l.edition
        WHERE json_extract(l.value,'$.url')=? ORDER BY l.edition,l.lot""", (url,))]
    family_ids = {r['family'] for r in rows}
    if len(family_ids) < 2 or len({r['variant'] for r in rows}) != len(rows):
        return None
    if any(not r['family'] or not r['variant'] or r['manual'] or r['manual_edition'] != 0
           or r['confirmed'] is not None for r in rows):
        return None
    keys = [r['edition'] for r in rows]
    if len(set(keys)) != len(rows):
        return None
    members = c.execute("""SELECT m.edition,l.lot FROM family_members m LEFT JOIN listings l ON l.edition=m.edition
        WHERE m.family IN (SELECT value FROM json_each(?)) ORDER BY m.edition,l.lot""", (json.dumps(sorted(family_ids)),))
    if [tuple(r) for r in members] != [(r['edition'], r['lot']) for r in rows]:
        return None
    items = [json.loads(r['value']) for r in rows]
    if any((d.get('key'), d.get('lot')) != (r['edition'], r['lot']) for d, r in zip(items, rows)):
        return None
    if not _compatible(items):
        return None
    proposal = _pair(items) or _series(items, rows) or _options(items)
    if not proposal or _protected(c, items, keys, family_ids, carry_photos=carry_photos):
        return None
    source = _source_report(c, items)
    decisions = _category_evidence(c, items, family_ids)
    if source is None or decisions is None:
        return None
    if gallery.conflicting_product_codes(items):
        if (not source[1] or source[1].get('mixed_reason') != 'multiple_products'
                or any(edition_checks.barcode(d) for d in items)
                or items[0].get('nsfw_status') and families.has_sku_conflict(
                    [(d, row['variant']) for d, row in zip(items, rows)])):
            return None
        # Older reports never checked the unabridged text for separate products.
        if source[1].get('separate_products') is not False and not _named_series(
                items, proposal['title'], explicit=True):
            return None
    revision = digest('publication-family-v1', json.dumps(
        [rows, source, decisions, proposal], sort_keys=True, ensure_ascii=False))
    return dict(proposal, keys=keys, lots=sorted(d['lot'] for d in items), latest=source[0],
                fingerprint=items[0]['source_fingerprint'], revision=revision,
                items={d['lot']: publication_gallery.item_proof(d) for d in items})


def apply(c, url, revision, *, carry_photos=False):
    """Apply under the caller's transaction. Roll back even if the caller catches a failed write."""
    if not c.in_transaction:
        raise ValueError('Нужна транзакция для объединения публикации.')
    c.execute('SAVEPOINT publication_family')
    try:
        proposal = plan(c, url, carry_photos=carry_photos)
        if not proposal or proposal['revision'] != revision:
            raise ValueError('Публикация или состав карточек изменились.')
        keys = proposal['keys']
        category = family_category.project(c, family_ids={families.membership(c, k)['family'] for k in keys})
        family = identity_merge.merge(c, keys, preserve_variants=True)
        # merge pins editions in duplicate_identity. Here only the publication provides a grouping.
        c.executemany('DELETE FROM duplicate_identity WHERE edition=?', [(key,) for key in keys])
        c.execute('UPDATE figure_families SET name=? WHERE id=?', (proposal['title'], family))
        if family_category.project(c, family_ids={family}) != category:
            raise ValueError('Изменилась категория предложений.')
        storage.remember(c, 'publication-family:'+family, dict(proposal, family=family, source=url))
    except Exception:
        c.execute('ROLLBACK TO publication_family')
        raise
    finally:
        c.execute('RELEASE publication_family')
    return family
