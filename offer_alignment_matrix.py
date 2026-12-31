"""Read-only, per-offer alignment and comparison of frozen catalogue snapshots.

Every row retains the original lots. A positive comparison is evidence for review,
never permission to merge or replace a recorded decision.
"""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
import json
from pathlib import Path
import re
import sqlite3

import albums
import collection_sources
import dispatch_routes
from domain import canonical_scale, digest, dispatch_label, dispatch_origin, norm, preorder_bonus
import duplicate_review_pilot as pilot
import edition_checks
import families
import history_coverage
import model_family_link
import nsfw_policy
import sale_policy
import shared_gallery_resolution as shared
import source_alignment
import storage
from verified_source_family_link import _platform, _source_owner


TERMS = ('url', 'source_url', 'source_fingerprint', 'shop_id', 'vendor', 'price',
         'currency', 'deposit', 'status', 'date', 'expected_by', 'deadline', 'released_on',
         'rate', 'fee', 'shipping', 'total', 'total_range', 'raw_costs', 'days', 'defects',
         'source_superseded', 'source_replaced', 'source_disabled', 'source_non_sale',
         'source_bulk_unattributed', 'identity_ambiguous')
PRODUCT = ('name', 'character', 'maker', 'franchise', 'scale', 'height_cm', 'variant',
           'model_family', 'jan', 'article', 'production', 'condition', 'tags', 'evidence', 'preorder_bonus')
MEDIA = ('source_photo_count', 'photo_scope', 'gallery_source', 'gallery_urls', 'gallery_cache', 'image')
CATEGORY = ('nsfw', 'nsfw_status', 'nsfw_reason')
SAVED = TERMS + PRODUCT + MEDIA + CATEGORY
IDENTITY_DECISIONS = {'same', 'variants', 'distinct', 'uncertain'}


def _snapshot(path):
    path = Path(path).resolve(strict=True)
    wal = path.with_name(path.name + '-wal')
    if wal.exists() and wal.stat().st_size:
        raise ValueError('Freeze the snapshot with an empty WAL first')
    c = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA query_only=ON')
    return c


def _decisions(c):
    """Keep all direct answers, including pending ones and derived decisions, separate."""
    result = defaultdict(list)
    for left, right, decision in c.execute(
            'SELECT left_key,right_key,decision FROM duplicate_feedback ORDER BY left_key,right_key'):
        result[tuple(sorted((left, right)))].append(dict(decision=decision, source='feedback'))
    tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'duplicate_review_answers' not in tables:
        return result
    derived = set()
    if 'duplicate_review_derived' in tables:
        derived = {r[0] for r in c.execute('SELECT case_id FROM duplicate_review_derived')}
    for case, raw, decision, status in c.execute(
            'SELECT case_id,keys_json,decision,status FROM duplicate_review_answers ORDER BY case_id'):
        if decision not in IDENTITY_DECISIONS:
            continue
        keys = sorted(set(json.loads(raw)))
        for pair in combinations(keys, 2):
            result[pair].append(dict(case=case, decision=decision, status=status,
                                     source='derived' if case in derived else 'owner'))
    return result


def _catalogue(c, captions=None):
    for row in c.execute('''SELECT l.lot,l.edition,l.value,a.files,a.caption,m.family,m.variant,m.manual
                            FROM listings l LEFT JOIN albums a ON a.lot=l.lot
                            LEFT JOIN family_members m ON m.edition=l.edition ORDER BY l.lot'''):
        item = json.loads(row['value'])
        if item.get('lot') != row['lot'] or item.get('key') != row['edition']:
            raise ValueError('Listing identity differs from its stored keys')
        texts = (captions or {}).get(item['url'], ())
        revisions = {digest(text if isinstance(text, str) else text['text']) for text in texts}
        if not revisions:
            text_state = 'unavailable'
        elif revisions == {item.get('source_fingerprint')}:
            text_state = 'matched'
        else:
            text_state = 'multiple' if item.get('source_fingerprint') in revisions else 'mismatch'
        yield dict(item=item, files=json.loads(row['files'] or '[]'), caption=row['caption'] or '',
                   source_text_state=text_state,
                   edition=row['edition'],
                   family=row['family'], variant=row['variant'], manual=row['manual'])


def _complete(entry):
    """Check declared album bindings. The frozen database contains no original image bytes."""
    d, files = entry['item'], entry['files']
    urls = d.get('gallery_urls') or []
    cache = d.get('gallery_cache') or {}
    count = max(d.get('source_photo_count') or 0, len(urls))
    return (count > 0 and len(files) == len(set(files)) == count and len(set(urls)) == len(urls)
            and all(albums.FILE.fullmatch(name) for name in files)
            and set(cache) <= set(urls) and set(cache.values()) <= set(files)
            and d.get('gallery_source') in (None, '', d['url']))


def _issues(c, entry, shops, rule, revisions=None):
    d = entry['item']
    issues = []
    if (not _platform(d['url']) or not d.get('shop_id') or _source_owner(d, shops) != d['shop_id']
            or not collection_sources.allows(rule, d) or not sale_policy.active_result(c, d)):
        issues.append('unverified_source')
    if (not d.get('source_fingerprint') or not d.get('currency') or not d.get('date')
            or d.get('identity_ambiguous') or d.get('source_superseded')):
        issues.append('incomplete_revision')
    if d.get('status') not in sale_policy.LIVE or edition_checks.availability(d)['code'] not in sale_policy.LIVE:
        issues.append('inactive_quote')
    if storage.meta(c, 'post-identity-review:' + digest(d['url'], d.get('source_fingerprint'))):
        issues.append('pending_source_review')
    latest = (revisions or {}).get(d['url'])
    if latest is not None and latest != {d.get('source_fingerprint')}:
        issues.append('stale_revision')
    if (entry.get('source_text_state') in ('mismatch', 'multiple')
            or d.get('source_text') and digest(d['source_text']) != d.get('source_fingerprint')):
        issues.append('source_text_conflict')
    if not d.get('price') or d['price'] < 0 or not 0 <= (d.get('deposit') or 0) <= d['price']:
        issues.append('invalid_quote')
    if not _complete(entry):
        issues.append('incomplete_gallery')
    if d.get('nsfw_status') == 'excluded' or nsfw_policy.explicit_age_conflict(d):
        issues.append('category_conflict')
    elif (d.get('nsfw_status') == 'review'
          or bool(d.get('nsfw')) != (d.get('nsfw_status') == 'adult')):
        issues.append('category_review')
    key = nsfw_policy.identity(d)
    if (any(storage.meta(c, prefix + key) for prefix in ('nsfw:veto:', 'nsfw:conflict:'))
            or storage.meta(c, 'edition:ambiguous:' + d['key'])):
        issues.append('protected_identity')
    feedback = storage.meta(c, 'nsfw:feedback:' + key, {})
    if (feedback and 'category_conflict' not in issues
            and (feedback.get('sale_unverified') or feedback.get('decision') != d.get('nsfw_status'))):
        issues.append('category_conflict')
    return issues


def _decision_digest(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')))


def _protection(c, entry, quote_groups):
    """Compare each saved decision separately, preserving list order and ignoring dict order."""
    d = entry['item']
    keys = {kind: d['lot'] for kind in ('manual-edition', 'owner-photo-scope', 'photo-assignment',
                                        'owner-gallery-order', 'owner-shared-quote', 'preorder-bonus')}
    keys.update({'owner-variant-label': d['key'], 'edition:ambiguous': d['key'],
                 'shared-gallery-owner': digest(d['url'])})
    identity = nsfw_policy.identity(d)
    for kind in ('nsfw:feedback', 'nsfw:veto', 'nsfw:conflict', 'nsfw:model-feedback'):
        keys[kind] = identity
    if entry['family']:
        keys.update({'owner-family-presentation': entry['family'], 'family-category-owner': entry['family']})
    sku = edition_checks.seller_catalog_sku(d)
    if '-' in sku:
        keys['owner-separated-catalog-parent'] = pilot.root(sku)
    decisions = {}
    for kind, suffix in keys.items():
        value = storage.meta(c, kind + ':' + suffix)
        if value is not None:
            decisions[kind] = _decision_digest(value)
    if entry['manual']:
        decisions['family-member-manual'] = _decision_digest(entry['manual'])
    if d['lot'] in quote_groups:
        decisions['owner-quote-group'] = _decision_digest(sorted(quote_groups[d['lot']]))
    return decisions


def _repeat(a, b):
    """A missing quote is an incomplete reimport, never a free item or a second offer."""
    x, y = a['item'], b['item']
    if (not x.get('source_fingerprint') or not x.get('shop_id') or not x.get('currency')
            or not x.get('date') or not x.get('maker') or not x.get('character')
            or not x.get('franchise') or not (x.get('height_cm') or x.get('scale'))
            or a['files'] != b['files'] or dispatch_label(x) != dispatch_label(y)
            or a.get('caption') != b.get('caption') or x.get('source_text') != y.get('source_text')):
        return ''
    if edition_checks.repeated_import(x, y):
        return 'exact_reimport'
    # Unlabelled products are deliberately outside repeated_import's scope.
    # Allow only a literal case change, with every other extracted fact equal.
    if x['name'].casefold() != y['name'].casefold() or any(
            x.get(field) != y.get(field) for field in SAVED if field not in ('name', 'price')):
        return ''
    if edition_checks.incompatible(x, y):
        return ''
    if x.get('price') == y.get('price') and x.get('price'):
        return 'exact_reimport'
    if (x.get('price') is None) != (y.get('price') is None):
        return 'missing_price'
    return ''


def _option(d):
    option = source_alignment.option(d)
    if norm(d.get('variant') or '') == 'обе версии в костюме и в белье':
        return 'outfit:both'
    return option


def _release_heading(d):
    """Remove only the declared scale and the exact paid option from a heading."""
    scale = canonical_scale(d.get('scale') or '')
    model = d.get('model_family') or ''
    if not model or not re.fullmatch(r'1/[1-9]\d*', scale):
        return ''
    pattern = r'(?<!\d)1\s*[/：:]\s*' + scale.split('/')[1] + r'(?![\d.])'
    title, heading = (re.sub(pattern, '', text).strip(' -—·:').casefold()
                      for text in (model, d['name']))
    variant = (d.get('variant') or '').casefold()
    if variant and heading.endswith(variant) and heading != title:
        heading = heading[:-len(variant)].strip(' -—·:')
    return title if title == heading else ''


def _same_release(x, y):
    """An explicit shared model must explain both complete titles."""
    title = _release_heading(x)
    return bool(title and title == _release_heading(y)
                and all(d.get('franchise') and d.get('height_cm') for d in (x, y))
                and norm(x['franchise']) == norm(y['franchise'])
                and edition_checks.same_post_characters(x.get('character'), y.get('character'))
                and shared.same_model_entities((x, y))
                and not shared.conflicting_product_codes((x, y))
                and len({x.get('production'), y.get('production')} - {None, '', 'unknown'}) <= 1)


def _scale_witness(x, y, posts):
    """Require a priced sibling of the other scale in this exact publication."""
    rows = posts[x['url']]
    if (not shared.verified_source_options(rows)
            or any(d.get('shop_id') != x['shop_id'] or not d.get('price')
                   or d.get('status') not in sale_policy.LIVE or d.get('identity_ambiguous')
                   or d.get('source_superseded') or d.get('source_replaced') or d.get('source_disabled')
                   or not _same_release(x, d) for d in rows)):
        return ''
    matches = [d for d in rows if d['scale'] == y['scale'] and d['height_cm'] == y['height_cm']
               and (d.get('variant') or '').casefold() == (y.get('variant') or '').casefold()
               and _option(d) == _option(y) and _same_release(d, y)]
    return matches[0]['lot'] if len(matches) == 1 else ''


def _verify_scale_links(links):
    """Only a direct, unblocked match to a priced sibling can corroborate the other scale."""
    pairs = {frozenset((p['left'], p['right'])): p for p in links}
    for link in links:
        if link['reason'] != 'verified_scale_options':
            continue
        confirmed = []
        for lot in link['witnesses']:
            left = pairs.get(frozenset((lot, link['left'])))
            right = pairs.get(frozenset((lot, link['right'])))
            if (left and right and {left['result'], right['result']} == {'same', 'variants'}
                    and all(p['evidence'] == p['result'] and not p['protected'] for p in (left, right))):
                confirmed.append(lot)
        link['witnesses'] = confirmed
        if not confirmed:
            link.update(result='review', basis='unverified_scale_options')
            link['issues'].append('unverified_scale_options')


def _solo_statue(d, posts):
    """Require the explicit single, the set and the other member in the same publication."""
    label = norm(d.get('variant') or '')
    if not re.fullmatch(r'(?:[abаб] )?отдельная статуя(?: [^ ]+)?', label):
        return False
    siblings = posts[d['url']]
    bundles = [p for p in siblings if pilot.explicit_figure_bundle(p)]
    if len(siblings) != 3 or len(bundles) != 1 or not pilot.bundle_contains_single(bundles[0], d):
        return False
    singles = [p for p in siblings if p is not bundles[0]]
    if edition_checks.same_post_characters(singles[0].get('character'), singles[1].get('character')):
        return False
    return all(p.get('price') and p.get('source_fingerprint') == d.get('source_fingerprint')
               and p.get('shop_id') == d.get('shop_id') for p in siblings)


def _unknown_route(x, y, posts):
    """The seller may have repeated an offer without stating its dispatch origin."""
    if (len({dispatch_origin(x), dispatch_origin(y)}) != 2 or all(map(dispatch_origin, (x, y)))
            or source_alignment.quote(x)[1:] != source_alignment.quote(y)[1:]
            or not all(x.get(k) for k in ('price', 'currency', 'deposit'))
            or {_platform(x['url']), _platform(y['url'])} != {'VK', 'Telegram'}):
        return False
    if (x.get('status') != 'preorder' or y.get('status') != 'preorder'
            or x.get('expected_by') != y.get('expected_by') or preorder_bonus(x) != preorder_bonus(y)):
        return False
    for d in (x, y):
        rows = posts[d['url']]
        if (not d.get('model_family') or not d.get('source_fingerprint')
                or not shared.verified_source_options(rows)
                or sum(_option(p) == _option(d) for p in rows) != 1):
            return False
    return x['variant'].casefold() == y['variant'].casefold() or _option(x).startswith('outfit:')


def _evidence(c, a, b, shops, posts):
    x, y = a['item'], b['item']
    if x['url'] == y['url']:
        if x.get('source_fingerprint') != y.get('source_fingerprint'):
            return 'review', 'different_revisions'
        repeat = _repeat(a, b)
        if repeat:
            return ('same' if repeat == 'exact_reimport' else 'review'), repeat
        if pilot.parallel_routes([x], [y]) and x.get('character') == y.get('character'):
            if (dispatch_routes._commercial_pair(c, x, y, shops)
                    and dispatch_routes._same_album(c, [a, b])):
                return 'same', 'verified_dispatch'
            return 'review', 'unverified_dispatch'
        if (x.get('shop_id') == y.get('shop_id') and (_option(x) != _option(y) or x.get('scale') != y.get('scale'))
                and shared.verified_source_options(posts[x['url']])
                and (_same_release(x, y) or shared.complete_character_set(posts[x['url']]))):
            return 'variants', 'separately_priced_options'
        return 'review', 'same_post_insufficient'
    if not edition_checks.same_post_characters(x.get('character'), y.get('character')):
        return 'review', 'different_cast'
    if x.get('scale') and y.get('scale') and x['scale'] != y['scale']:
        if (_same_release(x, y) and x.get('shop_id') and y.get('shop_id')
                and x.get('source_fingerprint') != y.get('source_fingerprint')
                and (_scale_witness(x, y, posts) or _scale_witness(y, x, posts))):
            return 'variants', 'verified_scale_options'
        return 'review', 'different_scales'
    if not shared.same_model_entities([x, y]) or not all(
            x.get(k) and x.get(k) == y.get(k) for k in ('scale', 'height_cm')):
        return 'review', 'different_or_missing_dimensions_or_model'
    if not x.get('franchise') or not y.get('franchise') or not shared.base_title(x):
        return 'review', 'incomplete_product'
    if (shared.base_title(x) != shared.base_title(y) or shared.conflicting_product_codes([x, y])
            or len({x.get('production'), y.get('production')} - {None, '', 'unknown'}) > 1):
        return 'review', 'different_title_code_or_details'
    if not x.get('shop_id') or not y.get('shop_id'):
        return 'review', 'unknown_seller'
    if x['shop_id'] == y['shop_id']:
        if x.get('date') != y.get('date'):
            return 'review', 'different_seller_terms'
    elif x.get('source_fingerprint') == y.get('source_fingerprint'):
        return 'review', 'copied_source'
    if not x.get('variant') and not y.get('variant') and _same_release(x, y):
        if (x.get('shop_id') != y.get('shop_id') and source_alignment.compatible(x, y)
                and any(len(posts[d['url']]) > 1 and shared.verified_source_options(posts[d['url']])
                        and any(p.get('scale') != d['scale'] and _same_release(d, p) for p in posts[d['url']])
                        for d in (x, y))):
            return 'same', 'explicit_scale'
    if not x.get('variant') or not y.get('variant'):
        return 'review', 'unspecified_option'
    if _option(x) != _option(y):
        if model_family_link.compatible_edition(x, y) and all(_solo_statue(d, posts) for d in (x, y)):
            return 'same', 'separately_sold_statue'
        if _same_release(x, y) and all(
                shared.verified_source_options(posts[d['url']]) for d in (x, y)):
            return 'variants', 'different_explicit_options'
        return 'review', 'different_option'
    if not model_family_link.compatible_edition(x, y):
        return 'review', 'different_title_code_or_details'
    # Shared gallery files prove the publication, not a specific version.
    # Only complete, independently named compositions can bridge two such lists.
    if any(d.get('photo_scope') == 'shared' for d in (x, y)):
        if not all(shared.verified_source_options(posts[d['url']]) for d in (x, y)):
            return 'review', 'ambiguous_shared_gallery'
    if x['shop_id'] == y['shop_id'] and source_alignment.quote(x) != source_alignment.quote(y):
        if _unknown_route(x, y, posts):
            return 'review', 'same_seller_matching_option_route_unknown'
        return 'review', 'different_seller_terms'
    if (x['variant'].casefold() == y['variant'].casefold()
            and (source_alignment.compatible(x, y) or edition_checks.same_variant(x, y))):
        return 'same', 'explicit_composition'
    if (_option(x).startswith('outfit:') and _same_release(x, y)
            and all(shared.verified_source_options(posts[d['url']]) for d in (x, y))):
        return 'same', 'explicit_outfit'
    return 'review', 'different_labels'


def _previous(a, b):
    if not a['family'] or not b['family'] or a['family'] != b['family']:
        return 'unlinked'
    return 'same' if a['variant'] == b['variant'] else 'variants'


def _short_title(d):
    """A missing option is compatible with a reviewed label only for a bare character title."""
    if d.get('variant') or not d.get('character'):
        return False
    heading = norm(re.sub(r'(?<!\d)1\s*[/：:]\s*\d+(?![\d.])', '', d['name']))
    return heading in {norm(part) for part in d['character'].split(' / ')}


def _separations(c):
    """Resolve the two sets of separation constraints once per frozen snapshot."""
    result = {}
    for key, value in c.execute("""SELECT key,value FROM metadata
                                   WHERE key GLOB 'owner-separated-families:*'
                                      OR key GLOB 'verified-separated-families:*'"""):
        keys = sorted({families.resolve(c, k) for k in json.loads(value)['families']})
        for pair in combinations(keys, 2):
            result[pair] = key.split(':')[0]
    return result


def _pair(c, a, b, shops, posts, decisions, separations):
    x, y = a['item'], b['item']
    pair = tuple(sorted((x['key'], y['key'])))
    previous = _previous(a, b)
    answers = decisions.get(pair, [])
    evidence, reason = _evidence(c, a, b, shops, posts)
    constraints = {r['decision'] for r in answers}
    family_pair = tuple(sorted((a['resolved_family'], b['resolved_family'])))
    separation = separations.get(family_pair) or separations.get(tuple(sorted(
        (a['resolved_key'], b['resolved_key']))))
    if separation:
        constraints.add('distinct')
    protected = bool(constraints or a['protected'] or b['protected'])
    issues = sorted(set(a['issues'] + b['issues']))
    if edition_checks.category_differs(x, y):
        issues.append('different_category')
    if len(constraints) > 1 or any(r.get('status', 'applied') != 'applied' for r in answers):
        issues.append('conflicting_or_pending_answer')
    if constraints and constraints != {previous} and not (previous == 'unlinked' and constraints == {'distinct'}):
        issues.append('inconsistent_with_answer')
    if evidence != 'review' and (constraints - {evidence} or previous not in ('unlinked', evidence)):
        issues.append('conflicting_partition')
    same_label = a.get('owner_label') and a['owner_label'] == b.get('owner_label')
    confirmed = (previous == 'same' and same_label and x.get('maker') and x.get('maker') == y.get('maker')
                 and edition_checks.same_post_characters(x.get('character'), y.get('character'))
                 and shared.same_model_entities((x, y))
                 and (not all(d.get('model_family') for d in (x, y))
                      or shared.base_title(x) == shared.base_title(y))
                 and len({x.get('production'), y.get('production')} - {None, '', 'unknown'}) <= 1
                 and x.get('height_cm') and x.get('height_cm') == y.get('height_cm')
                 and x.get('scale') and x.get('scale') == y.get('scale')
                 and not shared.conflicting_product_codes((x, y))
                 and model_family_link.compatible_edition(x, y))
    if previous == 'same' and any(d.get('variant') for d in (x, y)) and not all(
            d.get('variant') or _short_title(d) for d in (x, y)):
        issues.append('existing_link_needs_review')
    disputed = reason in ('different_cast', 'different_scales', 'different_or_missing_dimensions_or_model',
                          'different_title_code_or_details', 'different_revisions',
                          'different_option', 'different_labels')
    if previous == 'same' and disputed and not (
            confirmed and reason == 'different_title_code_or_details' and x['url'] != y['url']):
        issues.append('existing_link_needs_review')
    if previous == 'same' and reason == 'unverified_dispatch' and x['key'] != y['key']:
        issues.append('existing_link_needs_review')
    if previous == 'same' and x['url'] == y['url'] and reason == 'same_post_insufficient':
        issues.append('same_post_needs_review')
    if protected and evidence != previous and evidence != 'review':
        issues.append('protected_change')
    result = evidence
    if issues:
        result = 'review'
    elif previous != 'unlinked':
        result = previous
    elif constraints == {'distinct'}:
        result = 'distinct'
    basis = reason
    if result == previous and evidence != previous:
        basis = 'recorded_label' if confirmed else 'stored_membership'
    link = dict(left=x['lot'], right=y['lot'], previous=previous, result=result,
                evidence=evidence, reason=reason, basis=basis, answers=answers, separation=separation,
                protected=protected, issues=issues, matching_files=sorted(set(a['files']) & set(b['files'])))
    if reason == 'verified_scale_options':
        link['witnesses'] = sorted({_scale_witness(x, y, posts), _scale_witness(y, x, posts)} - {''})
    return link


def _partition(lots, links, allowed):
    """A connected chain without direct proof of every edge remains unresolved."""
    neighbours = {lot: set() for lot in lots}
    for link in links:
        if link['result'] in allowed:
            x, y = link['left'], link['right']
            neighbours[x].add(y)
            neighbours[y].add(x)
    pending = set(lots)
    parts, ambiguous = [], []
    while pending:
        component = {min(pending)}
        todo = list(component)
        while todo:
            more = neighbours[todo.pop()] - component
            component.update(more)
            todo.extend(more)
        pending.difference_update(component)
        if any(len(neighbours[lot]) != len(component) - 1 for lot in component):
            ambiguous.append(sorted(component))
            parts.extend([lot] for lot in sorted(component))
        else:
            parts.append(sorted(component))
    return parts, ambiguous


def _rows(offers, parts):
    rows = []
    for part in parts:
        cells = defaultdict(list)
        for lot in part:
            cells[offers[lot]['column']].append(lot)
        current = [lot for lot in part if offers[lot]['current'] and not offers[lot].get('repeated_offer_of')]
        rows.append(dict(lots=part, cells=dict(cells), current_lots=current))
    return rows


def _quote_groups(c):
    groups = defaultdict(list)
    for row in c.execute("SELECT value FROM metadata WHERE key GLOB 'owner-quote-group:*'"):
        record = json.loads(row[0])
        fingerprint = _decision_digest(record)
        for lot in record['quotes']:
            groups[lot].append(fingerprint)
    return groups


def _matrix(c, entries, catalogue, decisions, separations=None, quote_groups=None, revisions=None):
    if separations is None:
        separations = _separations(c)
    if quote_groups is None:
        quote_groups = _quote_groups(c)
    if revisions is None:
        revisions = edition_checks.source_revisions(c)
    shops = storage.rows(c, 'shops')
    rule = collection_sources.policy(c)
    posts = defaultdict(list)
    urls = {e['item']['url'] for e in entries}
    for e in catalogue:
        if e['item']['url'] in urls:
            posts[e['item']['url']].append(e['item'])
    columns, offers, observed = [], {}, defaultdict(list)
    for entry in entries:
        d = entry['item']
        lot = d['lot']
        if not lot or lot in offers:
            raise ValueError('Each offer needs a unique, non-empty lot')
        if not d.get('key'):
            raise ValueError('Missing edition key')
        if not posts[d['url']] or not any(row.get('lot') == lot for row in posts[d['url']]):
            posts[d['url']].append(d)
        protection = _protection(c, entry, quote_groups)
        entry['protected'] = bool(protection)
        entry['owner_label'] = protection.get('owner-variant-label')
        entry['issues'] = _issues(c, entry, shops, rule, revisions)
        entry['resolved_key'] = families.resolve(c, d['key'])
        entry['resolved_family'] = families.resolve(c, entry['family'] or d['key'])
        column = dict(shop_id=d.get('shop_id'), route=dispatch_origin(d))
        if not column['shop_id']:
            column['vendor'] = d.get('vendor')
            column['source'] = d['url']
        if column not in columns:
            columns.append(column)
        offers[lot] = dict({key: d.get(key) for key in SAVED}, column=columns.index(column),
                           edition=entry['edition'], family=entry['family'], variant_id=entry['variant'],
                           owner_label=entry['owner_label'], protection_digests=protection,
                           source_text_state=entry.get('source_text_state', 'unavailable'),
                           option=_option(d), route=dispatch_label(d), bonus=preorder_bonus(d),
                           files=entry['files'], issues=entry['issues'], protected=entry['protected'],
                           current=not bool(set(entry['issues']) - {'category_review', 'incomplete_gallery'}))
        observed[(entry['family'], entry['variant']) if entry['variant'] else (None, lot)].append(lot)
    links = [_pair(c, a, b, shops, posts, decisions, separations) for a, b in combinations(entries, 2)]
    _verify_scale_links(links)
    rows, ambiguous = _partition(offers, links, {'same'})
    models, model_ambiguity = _partition(offers, links, {'same', 'variants'})
    repeated, _ = _partition(offers, [p for p in links if p['reason'] == 'exact_reimport'], {'same'})
    for part in repeated:
        for lot in part[1:]:
            offers[lot]['repeated_offer_of'] = part[0]
    for d in offers.values():
        d.setdefault('repeated_offer_of', '')
    unmatched = sorted(lot for part in rows if len(part) == 1 for lot in part)
    conflicts = [link for link in links if link['issues'] and (link['answers'] or link['separation']
                or link['previous'] != 'unlinked' or link['evidence'] != 'review')]
    explicit = defaultdict(list)
    for lot, d in offers.items():
        if d['option'].startswith('outfit:'):
            explicit[(d['family'] or d['edition'], d['option'])].append(lot)
    return dict(columns=columns, offers=offers, existing_rows=_rows(offers, observed.values()),
                rows=_rows(offers, rows), models=models, links=links, unmatched=unmatched,
                review_candidates=[p for p in links if p['reason'] == 'same_seller_matching_option_route_unknown'
                                   and p['previous'] != 'same' and not p['answers'] and not p['separation']
                                   and set(p['issues']) <= {'category_review', 'different_category'}],
                label_candidates=_rows(offers, explicit.values()),
                conflicts=conflicts, ambiguous=ambiguous, model_ambiguity=model_ambiguity,
                repeats=[(p['left'], p['right']) for p in links if p['result'] == 'same'
                         and p['reason'] == 'exact_reimport'],
                incomplete_repeats=[(p['left'], p['right']) for p in links if p['reason'] == 'missing_price'])


def build_matrix(c, offers):
    """Audit an arbitrary set of listings or synthetic offers with lot/key and optional files.

    The supplied connection uses sqlite3.Row. Stored lots always use the database's
    current evidence. Reject stale inputs instead of mixing different revisions.
    """
    catalogue = list(_catalogue(c))
    by_lot = {e['item']['lot']: e for e in catalogue}
    entries = []
    for item in sorted(offers, key=lambda d: d['lot']):
        lot = item['lot']
        if lot in by_lot:
            entry = by_lot[lot]
            if any(item[k] != entry['item'].get(k) for k in (*SAVED, 'key') if k in item):
                raise ValueError('Stale offer')
            if 'files' in item and item['files'] != entry['files']:
                raise ValueError('Stale album')
        else:
            member = families.membership(c, item['key'])
            entry = dict(item=dict(item), files=list(item.get('files', [])), edition=item['key'],
                         family=member['family'], variant=member['variant'], manual=member['manual'])
        entries.append(entry)
    return _matrix(c, entries, catalogue, _decisions(c))


def _scope(group, catalogue):
    labels = group.get('labels', {})
    lots = {d['lot'] for d in labels.values() if d.get('lot')} | set(group.get('lots', ()))
    keys = set(group.get('job', {}).get('keys', ()))
    urls = set(group.get('sources', ()))
    seeds = [e for e in catalogue if e['item']['lot'] in lots or e['edition'] in keys
             or e['item']['url'] in urls]
    families_found = {e['family'] for e in seeds if e['family']}
    entries = [e for e in catalogue if e in seeds or e['family'] in families_found]
    present = {e['item']['lot'] for e in entries}
    urls = {e['item']['url'] for e in entries}
    siblings = [e for e in catalogue if e['item']['url'] in urls and e['item']['lot'] not in present]
    return entries, siblings, sorted(lots - present)


def _audit_group(c, group, catalogue, decisions, separations, quote_groups, revisions):
    entries, siblings, missing = _scope(group, catalogue)
    matrix = _matrix(c, entries, catalogue, decisions, separations, quote_groups, revisions)
    matrix['missing'] = missing
    matrix['other_publication_offers'] = {
        e['item']['lot']: dict({k: e['item'].get(k) for k in SAVED}, files=e['files'],
                             family=e['family'], variant_id=e['variant'],
                             protection_digests=_protection(c, e, quote_groups)) for e in siblings}
    return matrix


def _conservation(group, before, after):
    """Compare each lot rather than totals, so swaps and loss of one route are visible."""
    errors = []
    old, new = before['offers'], after['offers']
    related = after['other_publication_offers'] | new
    for lot, d in before['other_publication_offers'].items():
        if lot not in related or any(d[k] != related[lot][k] for k in SAVED) or not set(d['files']) <= set(
                related[lot]['files']):
            errors.append(dict(lot=lot, reason='changed_publication_sibling'))
    for lot, d in old.items():
        if lot not in new:
            errors.append(dict(lot=lot, reason='missing_lot'))
            continue
        changed = [k for k in (*SAVED, 'edition', 'route', 'bonus') if d[k] != new[lot][k]]
        if not set(d['files']) <= set(new[lot]['files']):
            changed.append('files')
        if changed:
            errors.append(dict(lot=lot, reason='changed_offer', fields=changed))
    for label, d in group.get('labels', {}).items():
        lot = d['lot']
        if not lot:
            matches = [key for key, item in new.items() if item['url'] == d['url']
                       and nsfw_policy.identity(item) == d.get('identity')]
            lot = matches[0] if len(matches) == 1 else None
        if lot not in new:
            errors.append(dict(lot=lot, label=label, reason='missing_label'))
            continue
        changed = [k for k in SAVED if k in d and d[k] != new[lot][k]]
        if not set(d.get('files', [])) <= set(new[lot]['files']):
            changed.append('files')
        if changed:
            errors.append(dict(lot=lot, label=label, reason='changed_label', fields=changed))
    for lot in after['missing']:
        if not any(row.get('lot') == lot for row in errors):
            errors.append(dict(lot=lot, reason='missing_requested_lot'))
    pairs = {(p['left'], p['right']): p for p in after['links']}
    for p in before['links']:
        pair = (p['left'], p['right'])
        if pair not in pairs:
            continue
        current = pairs[pair]
        if (p['previous'] != 'unlinked' and p['previous'] != current['previous']
                or any(answer not in current['answers'] for answer in p['answers'])
                or p['separation'] and not current['separation']):
            errors.append(dict(left=pair[0], right=pair[1], reason='changed_partition_or_answer'))
    added_protection = {}
    for lot, d in (before['other_publication_offers'] | old).items():
        if lot not in related:
            continue
        current = related[lot]['protection_digests']
        added = sorted(current.keys() - d['protection_digests'].keys())
        if added:
            added_protection[lot] = added
        changed = sorted(kind for kind, value in d['protection_digests'].items() if current.get(kind) != value)
        if changed:
            errors.append(dict(lot=lot, reason='changed_protection', fields=changed))
    return dict(errors=errors, added_protection=added_protection, added=sorted(new.keys() - old.keys()),
                retained=len(new.keys() & old.keys()))


def compare_snapshots(before_path, after_path, groups, *, captions=None):
    """Compare two frozen catalogues, returning proposals separately from stored partitions."""
    with closing(_snapshot(before_path)) as old, closing(_snapshot(after_path)) as new:
        snapshots = [(c, list(_catalogue(c, captions)), _decisions(c), _separations(c),
                      _quote_groups(c), edition_checks.source_revisions(c))
                     for c in (old, new)]
        result = {}
        for name, group in sorted(groups.items()):
            before, after = [_audit_group(c, group, *context)
                             for c, *context in snapshots]
            result[name] = dict(labels=group.get('labels', {}), before=before, after=after,
                                conservation=_conservation(group, before, after))
    return dict(schema=1, applied=False, groups=result,
                summary=dict(groups=len(result),
                             errors=sum(len(g['conservation']['errors']) for g in result.values()),
                             conflicts=sum(len(g['after']['conflicts']) for g in result.values()),
                             unmatched=sum(len(g['after']['unmatched']) for g in result.values()),
                             reasons=dict(Counter(p['reason'] for g in result.values()
                                                  for p in g['after']['links']))))


def _read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--before', type=Path, required=True, help='Directory with original.sqlite and group maps')
    parser.add_argument('--after', type=Path, required=True, help='Directory with personal.sqlite')
    parser.add_argument('--output', type=Path, help='New report file, otherwise JSON is printed to stdout')
    parser.add_argument('--captions', type=Path, help='Optional frozen mapping of publication URLs to original text')
    parser.add_argument('--focus', type=Path, help='Additional groups as a JSON object mapping names to lot lists')
    parser.add_argument('--group', nargs='+', help='Only the indicated groups')
    args = parser.parse_args()
    source = _read(args.before / '94.json')['groups']
    groups = {key: g for key, g in source.items() if 'job' in g}
    if len(groups) != 94 or 'G119' in groups:
        raise ValueError('Expected the original 94 identity groups')
    groups['G119'] = _read(args.before / 'second31.json')['groups']['G119']
    for name in args.group or []:
        if name in source and name not in groups:
            groups[name] = source[name]
    if args.focus:
        for name, lots in _read(args.focus).items():
            if name in groups or not isinstance(lots, list) or not lots or len(set(lots)) != len(lots):
                raise ValueError('Expected unique, non-empty sets of lots under new group names')
            groups[name] = dict(lots=lots)
    if args.group:
        groups = {name: groups[name] for name in args.group}
    report = compare_snapshots(args.before / 'original.sqlite', args.after / 'personal.sqlite', groups,
                               captions=history_coverage._texts(args.captions))
    if args.output:
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
        print(json.dumps(report['summary'], ensure_ascii=False))
    else:
        print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
