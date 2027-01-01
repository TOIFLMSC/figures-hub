"""Read-only proof that the complete set of rows from a post is one seller offer."""
from itertools import combinations
import json
from pathlib import Path
import re

import albums
import collection_sources
from domain import canonical_scale, digest, dispatch_origin, norm, preorder_bonus
import edition_checks
import families
import feed_composition
import feed_queue
import local_extract
import nsfw_policy
import photo_clarification
import review_media
import sale_policy
import storage
import vk_dataset


_SCALE = re.compile(r'(?<!\d)1\s*[/∶:⁄：]\s*[1-9]\d*(?![\d.])')
_POST = re.compile(r'https://vk\.(?:ru|com)/wall-[1-9]\d*_[1-9]\d*')
_HEADER = re.compile(r'^(?:предзаказ открыт|открыт предзаказ|фигурка|статуя|figure|statue)\b')
_OPTION = re.compile(r'\b(?:верси\w*|вариант\w*|комплектаци\w*|набор\w*|комплект\w*|'
                     r'парн\w*|пара|бюст|подставк\w*|бонус\w*|эксклюзив\w*|'
                     r'обычная|расширенная|стандартная|делюкс|красн\w*|черн\w*|бел\w*|'
                     r'син\w*|розов\w*|цвет\w*|version|ver|edition|type|deluxe|standard|'
                     r'regular|bonus|exclusive|dx|ex|summer|winter|red|blue|black|white|'
                     r'pink|green|bundle|set|bust|dress|outfit|variant|color)\b')
_APPEARANCE = re.compile(
    r'\b(?:подсвет\w*|светодиод\w*|глаз\w*|декал\w*|челк\w*|волос\w*|связыван\w*|'
    r'связанн\w* рук\w*|бос\w*|чулк\w*|колгот\w*|гобелен\w*|открытк\w*|'
    r'сидя|стоя|сидящ\w*|стоящ\w*|поз[аыауе]|плать\w*|наряд\w*|накидк\w*|облик\w*|'
    r'белье|купальник\w*|костюм\w*|пеньюар\w*|шикиши|рубашк\w*|'
    r'transparent|electroplating|eyes?|hair|led|lighting|light up|sitting|seated|standing|'
    r'pose|stockings?|pantyhose|shirt|legs?|base)\b')
_RELEASE = re.compile(r'\b(?:'+vk_dataset._RELEASE_Q+r'\s*[-–—]\s*)?'+vk_dataset._RELEASE_Q+
                      r'\s*(?:квартал(?:ах|е)?|кв\.?|quarter|q)\s*20\d{2}\b', re.I)
_MONEY = re.compile(r'(?<!\d)(\d+(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})?)\s*'
                    r'(₽|руб(?:лей|ля|ль)?|RUB|CNY|JPY|USD|EUR)(?!\w)', re.I)
_TERMS = ('shop_id', 'date', 'status', 'currency', 'price', 'deposit', 'height_cm',
          'rate', 'fee', 'shipping', 'total', 'total_range', 'raw_costs', 'days')


def _aliases(text):
    return {norm(part) for part in re.split(r'[/()]', text or '') if norm(part)}


def _heading(item):
    """Remove only the stated maker, the sale header and scale from the title."""
    name = _SCALE.sub(' ', item['name'])
    if re.search(r'[+&,;|]', name):
        return ''
    words = _HEADER.sub('', norm(name)).strip()
    maker = norm(item['maker'])
    if words.startswith(maker+' '):
        words = words[len(maker):].strip()
    elif words.endswith(' '+maker):
        words = words[:-len(maker)].removesuffix(' от').removesuffix(' by').strip()
    return words


def _same_identity(items):
    first = items[0]
    if not first.get('maker') or not first.get('franchise') or not first.get('character'):
        return False
    if any(edition_checks.manufacturer(d) != edition_checks.manufacturer(first) for d in items):
        return False
    titles = [{norm(part) for part in d.get('franchise', '').split(' / ') if norm(part)} for d in items]
    if not set.intersection(*titles) or any(t & {'unknown', 'неизвестно', 'оригинал', 'original'} for t in titles):
        return False
    if any(not edition_checks.same_post_characters(a.get('character'), b.get('character'))
           for a, b in combinations(items, 2)):
        return False
    aliases = [_aliases(d.get('character')) for d in items]
    # A legacy bilingual heading can contain the localized spelling missing from
    # the other rows. It must join two independently attested names in this cast.
    for d, names in zip(items, aliases):
        supported = set.union(*(other for other in aliases if other is not names))
        extra = names - supported
        if extra and (len(extra) != 1 or len(names & supported) != 2
                      or not extra <= _aliases(d['name']) or not re.fullmatch(r'[а-я ]+', next(iter(extra)))):
            return False
    if any(re.search(r'[+&,;|]|\s+(?:and|и)\s+', d['character'], re.I) for d in items):
        return False
    headings = [_heading(d) for d in items]
    if not all(headings):
        return False
    if len(set(headings)) == 1:
        # A complete repeated heading can contain a descriptor before the character.
        if not any(headings[0] == alias or headings[0].endswith(' '+alias) for alias in set.intersection(*aliases)):
            return False
    else:
        names = set.union(*aliases)
        if not all(heading in names or _aliases(_SCALE.sub(' ', d['name'])) <= names
                   for d, heading in zip(items, headings)):
            return False
    scales = {canonical_scale(d['scale']) for d in items if d.get('scale')}
    scales.update(canonical_scale(v) for d in items for v in _SCALE.findall(d['name']))
    return len(scales) == 1 and all(re.fullmatch(r'1/[1-9]\d*', v) for v in scales)


def _one_option(items):
    if any(d.get('variant') or d.get('model_family') or d.get('photo_scope') or d.get('defects')
           or preorder_bonus(d) for d in items):
        return False
    for d in items:
        text = '\n'.join((sale_policy.text_of(d), d.get('source_text') or ''))
        words = norm(text)
        if (_OPTION.search(words) or _APPEARANCE.search(words) or sale_policy.FIGURE_SET.search(text)
                or any(feed_composition.SEPARATE_PRODUCTS.search(norm(line)) for line in text.splitlines())):
            return False
        if any(re.fullmatch(r'[a-dа-г]', norm(tag)) for tag in d.get('tags', ())):
            return False
    codes = [local_extract.article_codes(d) | ({d['sku']} if d.get('sku') else set()) for d in items]
    if any(len(code) > 1 or code != codes[0] for code in codes):
        return False
    return len({edition_checks.barcode(d) for d in items}) == 1


def _release(d):
    """Normalize a stated quarter range to the seller's last possible release day."""
    values = {d['expected_by']} if d.get('expected_by') else set()
    for match in _RELEASE.findall(d.get('evidence') or ''):
        value = vk_dataset.release_end(re.sub(r'квартал(?:ах|е)', 'квартал', match, flags=re.I))
        if value:
            values.add(value)
    return values


def _seller(c, items):
    """Different vendor labels must be the registered shop and its exact Telegram handle."""
    names = {norm(d.get('vendor') or '') for d in items}
    if len(names) == 1:
        return bool(next(iter(names)))
    url = items[0]['url']
    if len(names) != 2 or not albums.POST.fullmatch(url):
        return False
    source = url.rsplit('/', 1)[0]
    owners = [shop for shop in collection_sources.shops(c)
              if any(src['url'] == source and src['role'] not in ('Правила', 'Отзывы')
                     for src in shop['sources'])]
    if len(owners) != 1 or owners[0]['id'] != items[0].get('shop_id'):
        return False
    shop_name = norm(owners[0].get('name') or '')
    other = names - {shop_name}
    return bool(shop_name) and len(other) == 1 and other.pop().replace(' ', '') == source.rsplit('/', 1)[1].casefold()


def _terms(c, items):
    first = items[0]
    if not all(first.get(k) for k in ('shop_id', 'date', 'price', 'currency', 'vendor')):
        return False
    if first.get('status') not in sale_policy.LIVE or not 0 <= (first.get('deposit') or 0) <= first['price']:
        return False
    if any(any(d.get(field) != first.get(field) for field in _TERMS)
           or any((d.get(field) or '') != (first.get(field) or '') for field in ('deadline', 'released_on'))
           or edition_checks.availability(d)['code'] not in sale_policy.LIVE
           or storage._raw_route_conflict(d) for d in items):
        return False
    if not _seller(c, items):
        return False
    sources = {d['source_url'] for d in items if d.get('source_url')}
    if len(sources) > 1 or albums.POST.fullmatch(first['url']) and sources - {first['url'].rsplit('/', 1)[0]}:
        return False
    releases = [_release(d) for d in items]
    if len(set.union(*releases)) > 1:
        return False
    if not first.get('height_cm'):
        if (not all(d.get('source_fingerprint') for d in items) or not all(releases)
                or len({_heading(d) for d in items}) != 1 or not any(d.get('source_photo_count') for d in items)):
            return False
    if len({d.get('production') for d in items} - {None, '', 'unknown'}) > 1:
        return False
    if any(d.get('production') == 'replica' or d.get('condition') not in (None, '', 'unknown', 'new')
           for d in items):
        return False
    routes = {dispatch_origin(d) for d in items} - {''}
    if len(routes) > 1 or any(len(set(re.findall(r'\bиз\s+(китая|тайваня)\b', sale_policy.text_of(d), re.I))) > 1
                              for d in items):
        return False
    for d in items:
        for amount, currency in _MONEY.findall(d.get('evidence') or ''):
            currency = 'RUB' if currency.upper().startswith('РУБ') or currency == '₽' else currency.upper()
            value = float(amount.replace(' ', '').replace('\u00a0', '').replace(',', '.'))
            if currency != d['currency'] or value not in (d['price'], d.get('deposit')):
                return False
    return True


def _album(c, items, rows):
    files = json.loads(rows[0]['files'] or '[]')
    if (not isinstance(files, list) or len(files) < 2
            or any(not isinstance(name, str) or not albums.FILE.fullmatch(name) for name in files)
            or len({name.split('.')[0] for name in files}) != len(files)):
        return None
    current = [d for d in items if d.get('source_fingerprint') and d.get('source_photo_count') == len(files)]
    if not current:
        return None
    url = items[0]['url']
    original = storage.meta(c, 'review-original-album:'+digest(url))
    if original is not None:
        # The original record stores sorted names, while every attached album must retain its order.
        if (original.get('fingerprint') != current[0]['source_fingerprint']
                or original.get('version') != review_media.feed_version(c, current[0])
                or sorted(original.get('files') or []) != sorted(files)):
            return None
    for d, row in zip(items, rows):
        if (json.loads(row['files'] or '[]') != files or d.get('source_photo_count') not in (None, 0, len(files))
                or d.get('gallery_source') not in (None, '', url)
                or storage.meta(c, 'photo-history-warning:'+digest(url, d.get('source_fingerprint')))):
            return None
        remote = d.get('gallery_urls') or []
        cache = d.get('gallery_cache') or {}
        if remote and (len(remote) != len(files) or [cache.get(u) for u in remote] != files):
            return None
        if set(cache) != set(remote) or d.get('image') and d['image'] not in remote:
            return None
    database = c.execute('PRAGMA database_list').fetchone()[2]
    if not database:
        return None
    folder = Path(database).parent
    if set(files) & albums.promotional_frames(folder):
        return None
    if any(not albums.cached(folder, name) or not albums.usable(folder, name) for name in files):
        return None
    return files


def _source(c, items, fingerprint):
    url = items[0]['url']
    source = next((d['source_url'] for d in items if d.get('source_url')), '')
    latest = storage.meta(c, feed_queue.latest_key(dict(url=url, source=source)))
    reports = [json.loads(r[0]) for r in c.execute("""SELECT value FROM metadata
        WHERE key GLOB 'feed-composition:*' AND json_extract(value,'$.url')=?""", (url,))]
    if (storage.meta(c, 'feed-composition-current:'+digest(url))
            or storage.meta(c, 'feed-composition-mixed:'+digest(url, fingerprint))):
        return None
    if not reports:
        return latest, None
    current = [r for r in reports if latest is None or r.get('fingerprint') == latest]
    if len(current) != 1:
        return None
    report = current[0]
    if (report.get('source_fingerprint') != fingerprint or report.get('complete') is False
            or report.get('last_attempt') or report.get('unresolved_revision') or report.get('products')
            or report.get('mixed_reason') or report.get('separate_products') or report.get('verified_variants')
            or feed_composition.has_category_restriction(report)):
        return None
    offers = report.get('offers', [])
    if len(offers) != 1 or not any(feed_composition._quote(d) == feed_composition._quote(offers[0]) for d in items):
        return None
    return latest, report


def _protected(c, items, rows, fingerprint):
    url = items[0]['url']
    keys = [d['key'] for d in items]
    families_ids = {r['family'] for r in rows}
    if any(r['manual'] or r['saved'] or r['confirmed'] for r in rows) or families.separation_reason(c, families_ids):
        return True
    if any(storage.meta(c, prefix+family) for family in families_ids for prefix in
           ('owner-family-presentation:', 'family-category-owner:', 'publication-family:')):
        return True
    if any(storage.meta(c, prefix+digest(url, fingerprint)) for prefix in
           ('post-identity-review:', 'bookari-live-photo:')):
        return True
    if storage.meta(c, 'shared-gallery-owner:'+digest(url)):
        return True
    rule = collection_sources.policy(c)
    for d in items:
        if (photo_clarification._blocked(c, d, rule) or d.get('identity_issue')
                or storage.meta(c, 'owner-variant-label:'+d['key'])
                or storage.meta(c, 'edition:ambiguous:'+d['key'])
                or storage.meta(c, 'manual-edition:'+d['lot'])):
            return True
        feedback = storage.meta(c, 'nsfw:feedback:'+nsfw_policy.identity(d), {})
        if feedback and (feedback.get('decision') != d.get('nsfw_status') or feedback.get('sale_unverified')):
            return True
    if c.execute("""SELECT 1 FROM duplicate_feedback WHERE decision!='same'
                    AND left_key IN (SELECT value FROM json_each(?))
                    AND right_key IN (SELECT value FROM json_each(?))""", (json.dumps(keys),)*2).fetchone():
        return True
    return False


def inspect(c, url):
    """Return (plan, 'ok') or (None, stable rejection code). No writes or network I/O."""
    if not (albums.POST.fullmatch(url) or _POST.fullmatch(url)):
        return None, 'url'
    rows = [dict(r) for r in c.execute("""SELECT l.lot,l.edition,l.value,a.files,m.family,m.variant,
            m.manual,e.manual AS saved,e.favorite,i.confirmed
        FROM listings l LEFT JOIN albums a ON a.lot=l.lot
        LEFT JOIN family_members m ON m.edition=l.edition LEFT JOIN editions e ON e.key=l.edition
        LEFT JOIN duplicate_identity i ON i.edition=l.edition
        WHERE json_extract(l.value,'$.url')=? ORDER BY l.edition,l.lot""", (url,))]
    if len({r['edition'] for r in rows}) < 2:
        return None, 'single'
    if any(not r['family'] or not r['variant'] or r['saved'] is None for r in rows):
        return None, 'membership'
    items = [json.loads(r['value']) for r in rows]
    if any((d.get('key'), d.get('lot')) != (r['edition'], r['lot']) for d, r in zip(items, rows)):
        return None, 'membership'
    fingerprints = {d.get('source_fingerprint') for d in items} - {None, ''}
    if len(fingerprints) != 1:
        return None, 'fingerprint'
    fingerprint = fingerprints.pop()
    if any(d.get('source_text') and digest(d['source_text']) != fingerprint for d in items):
        return None, 'fingerprint'
    if any(edition_checks.category_differs(items[0], d) or (d.get('nsfw_status') or '') not in ('', 'adult', 'excluded')
           or bool(d.get('nsfw')) != (d.get('nsfw_status') == 'adult') for d in items):
        return None, 'category'
    if not _one_option(items):
        return None, 'option'
    if not _same_identity(items):
        return None, 'identity'
    if not _terms(c, items):
        return None, 'terms'
    if _protected(c, items, rows, fingerprint):
        return None, 'protected'
    source = _source(c, items, fingerprint)
    if source is None:
        return None, 'composition'
    files = _album(c, items, rows)
    if not files:
        return None, 'album'
    revision = digest('same-post-identity-v1', json.dumps([rows, source], ensure_ascii=False, sort_keys=True))
    return dict(keys=sorted({d['key'] for d in items}), lots=sorted(d['lot'] for d in items),
                revision=revision, fingerprint=fingerprint, files=files), 'ok'


def plan(c, url):
    return inspect(c, url)[0]
