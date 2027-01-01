"""Manual grouping of one choice quote and one separately sold character."""
import json
import re

import edition_checks
import families
import identity_merge
import nsfw_policy
import sale_policy
import storage
from domain import compatible_title, digest, norm
from duplicate_review_pilot import pilot_signature


# Match inflected set nouns, keeping "в комплекте" and "в наборе" for the
# separate contents check. Those phrases may describe just a stand.
_BUNDLE = re.compile(
    r'\b(?:набор|комплект)(?:а|у|ом|ы|ов|ам|ами|ах)?\b'
    r'|\b(?:сет|пара|парн\w*|вместе|bundle|set|pair|duo|both|together|'
    r'за\s+(?:обоих|обеих|обе|оба|двоих|двух|две|два|всех|пару)|обе\s+фигурки|2\s+in\s+1)\b'
    r'|\b(?:за|for)\s+(?:[2-9]|[1-9]\d+)\s*(?:шт(?:ук[аи]?)?|фигур\w*|стату\w*|figures|statues|pcs)\b'
    r'|\b(?:цена|стоимость|сумма)\s+(?:двух|обеих|обоих|2(?:-х)?)\s*(?:фигур\w*|стату\w*|шт\w*|персонажей)\b'
    r'|\b(?:цена|стоимость|сумма|итого)\s+(?:за|на)\s+2(?=\s*[:—,;.]|$)'
    r'|\b(?:в комплекте|в наборе|комплектация)\s*:?\s*(?:из\s+)?'
    r'(?:две|два|двух|обе|оба|2)\s*(?:фигур\w*|стату\w*|персонаж\w*)\b'
    r'|\bне прода\w*\s+(?:по отдельности|отдельно|поштучно)\b'
    r'|\b(?:по отдельности|отдельно|поштучно)\s+(?:не прода\w*|(?:купить\s+)?нельзя)\b', re.I)
_PREFIX = re.compile(r'^(?:предзаказ\s+открыт|открыт\s+предзаказ|pre-?order|фигурка|figure)\b', re.I)
_SEPARATOR = re.compile(r'\s*(?:,|&)\s*|\s+(?:и|или|либо|and|or)\s+', re.I)


def _cast(value):
    """A slash inside a bilingual name separates aliases, not two characters."""
    parts = _SEPARATOR.split(value)
    if len(parts) == 1 and '/' in value:
        names = [name.strip() for name in value.split('/')]
        if len(names) == 2 and all(name.isascii() for name in names):
            parts = names
    result = []
    for person in parts:
        aliases = [name.strip() for name in person.split('/')]
        if not all(norm(name) for name in aliases):
            return []
        # Multiple unrelated names in the same script cannot establish an alias.
        if len(aliases) > 1 and len({name.isascii() for name in aliases}) != len(aliases):
            return []
        keys = {name.isascii(): ' '.join(sorted(norm(name).split())) for name in aliases}
        if any(set(keys.values()) & set(other.values()) for other, _ in result):
            return []
        result.append((keys, aliases))
    return result


def _series(item, cast):
    """Require the same release heading after removing only declared names and credits."""
    heading = item['name']
    for _, aliases in cast:
        matched = False
        for name in aliases:
            for label in (name, ' '.join(reversed(name.split()))):
                heading, count = re.subn(r'(?<!\w)' + re.escape(label) + r'(?!\w)', ' ', heading, flags=re.I)
                matched |= bool(count)
        if not matched:
            return ''
    for label in [item['maker'], *item['franchise'].split('/')]:
        if label.strip():
            heading = re.sub(r'(?<!\w)' + re.escape(label.strip()) + r'(?!\w)', ' ', heading, flags=re.I)
    heading = heading.strip(' /-—·:()')
    # Some catalogues list the franchise without its "Rebuild of" prefix.
    if re.search(r'\brebuild of\b', item['name'], re.I) and 'rebuild of' not in norm(item['franchise']):
        heading = re.sub(r'\brebuild of\s*$', '', heading, flags=re.I)
    return _PREFIX.sub('', heading).strip(' /-—·:()')


def _labels(multiple, single):
    cast = _cast(multiple.get('character') or '')
    other = _cast(single.get('character') or '')
    if len(cast) != 2 or len(other) != 1:
        return
    single_names = other[0][0]
    matches = [i for i, (names, _) in enumerate(cast)
               if names.keys() & single_names.keys()
               and all(names[k] == single_names[k] for k in names.keys() & single_names.keys())]
    if len(matches) != 1:
        return
    series = _series(single, other)
    full = _series(multiple, cast)
    if not norm(series) or not norm(full):
        return
    if norm(series) != norm(full):
        # A shortened heading must be corroborated by the same seller's full series.
        evidence = ' ' + norm(single.get('evidence') or '') + ' '
        if not norm(full).startswith(norm(series) + ' ') or ' '+norm(full)+' ' not in evidence:
            return
        series = full
    names = [next((alias for alias in aliases if re.search('[а-яё]', alias, re.I)), aliases[0])
             for _, aliases in cast]
    short = [name.split()[0] for name in names]
    if len(set(map(norm, short))) != 2:
        short = names
    joined = ' / '.join(short)
    return dict(title=f'{series} · {joined}', multiple=multiple['key'], single=single['key'],
                labels={multiple['key']: f'На выбор · {joined}', single['key']: short[matches[0]]})


def _compatible(a, b):
    if not all(d.get('maker') and d.get('franchise') and d.get('url') and d.get('price') for d in (a, b)):
        return False
    if (a['url'] == b['url'] or a.get('shop_id') and a['shop_id'] == b.get('shop_id')
            or a.get('source_fingerprint') and a['source_fingerprint'] == b.get('source_fingerprint')):
        return False
    if not compatible_title(a['franchise'], b['franchise']) or edition_checks.category_differs(a, b):
        return False
    if any(d.get('nsfw_status') == 'review' or nsfw_policy.explicit_age_conflict(d)
           or any(d.get(field) for field in ('identity_ambiguous', 'identity_issue', 'source_superseded',
                                            'private', 'restricted', 'source_private', 'source_restricted'))
           or _BUNDLE.search(sale_policy.text_of(d) + ' ' + (d.get('variant') or ''))
           or '+' in d['name'] for d in (a, b)):
        return False
    if any(a.get(k) and b.get(k) and a[k] != b[k] for k in
           ('jan', 'released_on', 'expected_by', 'category', 'family_nsfw_status')):
        return False
    if norm(a.get('model_family') or '') != norm(b.get('model_family') or ''):
        return False
    if len({a.get('production'), b.get('production')} - {None, '', 'unknown'}) > 1:
        return False
    # Only the cast may differ. All other normal edition conflicts still apply.
    if identity_merge.conflicts(dict(a, character=b['character']), b):
        return False
    from shared_gallery_resolution import conflicting_product_codes
    return not conflicting_product_codes([a, b])


def _protected(c, item, family):
    get = storage.meta
    if get(c, 'family-category-owner:'+family) or get(c, 'owner-legacy-family-evidence:'+family):
        return True
    if get(c, 'shared-gallery-owner:'+digest(item['url'])) or get(c, 'owner-shared-quote:'+item['lot']):
        return True
    sku = edition_checks.seller_catalog_sku(item)
    if sku and get(c, 'owner-separated-catalog-parent:'+sku.split('-')[0]):
        return True
    key = nsfw_policy.identity(item)
    return any(get(c, prefix+key) for prefix in ('nsfw:veto:', 'nsfw:conflict:', 'nsfw:feedback:', 'nsfw:model-feedback:'))


def candidate(c, keys, *, separations=None):
    """Read-only proposal for a review action, bound to the current two saved lots."""
    keys = list(keys)
    if len(keys) != 2 or not all(isinstance(k, str) and k for k in keys) or keys[0] == keys[1]:
        return
    keys.sort()
    rows = c.execute('''SELECT m.*, f.name, l.lot, l.value, l.checked, a.files
                         FROM family_members m JOIN figure_families f ON f.id=m.family
                         LEFT JOIN listings l ON l.edition=m.edition LEFT JOIN albums a ON a.lot=l.lot
                         WHERE m.family IN (SELECT family FROM family_members WHERE edition IN (?,?))
                         ORDER BY m.edition''', keys).fetchall()
    if len(rows) != 2 or [row['edition'] for row in rows] != keys:
        return
    roots = {row['family'] for row in rows}
    if (len(roots) != 2 or len({row['variant'] for row in rows}) != 2
            or any(row['manual'] or not row['lot'] or families.resolve(c, row['family']) != row['family']
                   for row in rows)):
        return
    items = [json.loads(row['value']) for row in rows]
    if any(d.get('key') != row['edition'] or d.get('lot') != row['lot'] or not d.get('character')
           for row, d in zip(rows, items)):
        return
    if not _compatible(*items):
        return
    result = _labels(*items) or _labels(*reversed(items))
    if not result or families.separation_reason(c, roots, snapshot=separations):
        return
    if c.execute('''SELECT 1 FROM duplicate_feedback WHERE left_key IN (?,?) AND right_key IN (?,?)''',
                 keys+keys).fetchone():
        return
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone() and c.execute(
            '''SELECT 1 FROM duplicate_review_answers
               WHERE ? IN (SELECT value FROM json_each(keys_json))
                 AND ? IN (SELECT value FROM json_each(keys_json))''', keys).fetchone():
        return
    if identity_merge._blocked_offers(c, items, set(keys)):
        return
    if any(_protected(c, d, row['family']) for d, row in zip(items, rows)):
        return
    displays = [storage.meta(c, 'owner-family-presentation:'+r['family']) for r in rows]
    if all(displays) and displays[0] != displays[1]:
        return
    labels = {key: storage.meta(c, 'owner-variant-label:'+key) for key in keys}
    result['labels'].update({key: value for key, value in labels.items() if value})
    preferences = [[storage.meta(c, prefix+row['lot']) for prefix in
                    ('photo-assignment:', 'owner-gallery-order:', 'owner-photo-scope:', 'preorder-bonus:')]
                   for row in rows]
    result['revision'] = pilot_signature([list(map(dict, rows)), displays, labels, preferences, result])
    return result


def apply(c, keys, revision):
    """Apply only the owner's current choice inside the caller's write transaction."""
    if not c.in_transaction:
        raise ValueError('Для объединения предложений нужна транзакция записи.')
    current = candidate(c, keys)
    if not current or current['revision'] != revision:
        raise ValueError('Предложения или решения по ним изменились. Обновите сверку.')
    c.execute('SAVEPOINT choice_offers')
    try:
        family = identity_merge.merge(c, current['labels'], preserve_variants=True, owner_confirmed=True)
        if not storage.meta(c, 'owner-family-presentation:'+family):
            c.execute('UPDATE figure_families SET name=? WHERE id=?', (current['title'], family))
        labels = {key: label for key, label in current['labels'].items()
                  if not storage.meta(c, 'owner-variant-label:'+key)}
        families.set_variant_labels(c, family, labels)
    except Exception:
        c.execute('ROLLBACK TO choice_offers')
        raise
    finally:
        c.execute('RELEASE choice_offers')
