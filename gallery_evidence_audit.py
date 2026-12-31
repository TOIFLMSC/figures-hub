"""Read-only gallery attribution audit. All assignments are proposals, never writes.

Run on a frozen SQLite copy. The cohort is a JSON array of review IDs or
{"id": ..., "key": ...} entries. The report is local and contains source URLs.
"""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3

from PIL import Image, ImageChops, ImageOps, ImageStat

import albums
import batch_review
from domain import digest, norm
import edition_checks
import family_category
import families
import nsfw_policy
import nsfw_shadow
import review_media
import sale_policy
import shared_gallery_resolution as shared
import storage


FOCUS = ('K061', 'K084', 'K109', 'K086', 'K094', 'K113')
RESULTS = ('восстановлено автоматически', 'требуется одно уточнение', 'нет доказательств',
           'уже подтверждено')


def _name(value):
    return value.removeprefix('/api/media/').removeprefix('file:')


@dataclass
class Offer:
    item: dict
    edition: str
    family: str
    variant: str
    files: tuple
    selected: frozenset
    common: frozenset
    problem: str = ''

    @property
    def identity(self):
        return self.family, self.variant, norm(self.item.get('character') or '')

    def source(self):
        d = self.item
        return dict(url=d['url'], fingerprint=d.get('source_fingerprint'), shop=d.get('shop_id'),
                    seller=d.get('vendor'), lot=d.get('lot'), edition=self.edition,
                    family=self.family, variant=self.variant, character=d.get('character'),
                    option=d.get('variant'), article=nsfw_policy.article_number(d),
                    original_urls=sorted(d.get('gallery_urls') or []),
                    gallery_cache=d.get('gallery_cache') or {})


def _offer(c, entry, hidden, metadata):
    d = entry['item']
    lot = d['lot']
    cache = d.get('gallery_cache') or {}
    local = ['/api/media/' + name for name in entry['files']]
    files = tuple(dict.fromkeys(_name(v) for v in [*local, *cache.values(),
                  *review_media.cached_files(c, d), d.get('image') or '', *(d.get('gallery_urls') or [])]
                  if albums.FILE.fullmatch(_name(v))))
    assigned = storage.meta(c, 'photo-assignment:' + lot, [])
    order = storage.meta(c, 'owner-gallery-order:' + lot, {})
    display = storage.meta(c, 'owner-family-presentation:' + entry['family'], {})
    if d['url'] in hidden:
        assigned, order, display = [], {}, {}
    current = storage.assignment_frames(d, local, assigned)
    selected = frozenset(_name(cache.get(v, v)) for v in assigned)
    common = {_name(cache.get(v, v)) for v in order.get('shared', [])}
    cover = order.get('cover')
    if cover and not assigned:
        selected = frozenset([_name(cache.get(cover, cover))])
    if display.get('cover_kind') != 'composite' and display.get('cover') in files:
        # A selected cover need not be a solo portrait. Keep it out of individual examples.
        common.add(display['cover'])
    problem = ''
    if not d.get('source_fingerprint') or not entry['family'] or not entry['variant']:
        problem = 'unverified_identity'
    elif (not family_category._eligible_source(c, d, metadata)
          or any(d.get(k) for k in ('identity_ambiguous', 'source_superseded', 'source_replaced',
                                    'source_disabled', 'source_non_sale', 'source_bulk_unattributed'))):
        problem = 'protected_source'
    elif (not set(assigned) <= set(current) or not selected <= set(files)
          or order and order.get('url') != d['url'] or not common <= set(files)
          or cover and cover not in (d.get('gallery_urls') or [])
          or selected & common):
        problem = 'conflicting_assignment'
    elif any(storage.meta(c, prefix + nsfw_policy.identity(d))
             for prefix in ('nsfw:veto:', 'nsfw:conflict:')):
        problem = 'owner_protection'
    return Offer(d, entry['edition'], entry['family'], entry['variant'], files,
                 selected, frozenset(common), problem)


def _compatible(a, b):
    """An album match cannot establish the commercial identity of either offer."""
    x, y = a.item, b.item
    if not a.family or not a.variant or a.identity != b.identity or not a.identity[2]:
        return False
    if not all(x.get(k) and y.get(k) for k in ('maker', 'franchise', 'scale', 'name')):
        return False
    if any(norm(x[k]) != norm(y[k]) for k in ('name', 'franchise', 'scale')):
        return False
    if families.producer_identity(x) != families.producer_identity(y) or edition_checks.incompatible(x, y):
        return False
    if x.get('model_family') and y.get('model_family') and norm(x['model_family']) != norm(y['model_family']):
        return False
    if x.get('variant') and y.get('variant'):
        return norm(x['variant']) == norm(y['variant']) and families.option(x) == families.option(y)
    # A shared gallery with an unspecified option needs a stronger independent identifier.
    return bool(not x.get('variant') and not y.get('variant') and
                edition_checks.barcode(x) and edition_checks.barcode(x) == edition_checks.barcode(y))


def _different_shop(a, b):
    x, y = a.item, b.item
    return (x['url'] != y['url'] and x.get('source_fingerprint') != y.get('source_fingerprint')
            and x.get('shop_id') and y.get('shop_id') and str(x['shop_id']) != str(y['shop_id'])
            and x.get('vendor') and y.get('vendor') and norm(x['vendor']) != norm(y['vendor']))


def _thumbnail(data):
    with Image.open(BytesIO(data)) as image:
        image.draft('RGB', (256, 256))
        image = ImageOps.exif_transpose(image).convert('RGB')
        image.thumbnail((192, 192), Image.Resampling.LANCZOS)
        return image


def _similar_tiles(left, right):
    """Allow a localized overlay. Reject flat backgrounds and one-region matches."""
    delta = ImageChops.difference(left, right)
    matches = set()
    for y in range(4):
        for x in range(4):
            box = (x * 16, y * 16, x * 16 + 16, y * 16 + 16)
            if (max(ImageStat.Stat(left.crop(box)).stddev) >= 12 and
                    max(ImageStat.Stat(delta.crop(box)).mean) <= 10):
                matches.add((x, y))
    return len(matches) >= 10 and len({(x // 2, y // 2) for x, y in matches}) == 4


def _near(left, right):
    """Return a candidate reason, never an attribution. Use originals, not mutable sidecars."""
    fp1, first = left
    fp2, second = right
    if albums.same_fingerprint(fp1, fp2) and albums._same_details(first.tobytes(), second.tobytes()):
        return 'near_encoding'
    if abs(fp1[0] - fp2[0]) <= max(5, min(fp1[0], fp2[0]) * .015) and _similar_tiles(first, second):
        return 'near_overlay'
    return None


def _center_crop(first, second):
    """Compare common centered crops when the optional registration backend is unavailable."""
    for small, full in ((first, second), (second, first)):
        preview = small.resize((64, 64), Image.Resampling.LANCZOS)
        for fraction in (.9, .8, .75, .7, .6):
            width, height = round(full.width * fraction), round(full.height * fraction)
            x, y = (full.width - width) // 2, (full.height - height) // 2
            region = full.crop((x, y, x + width, y + height)).resize((64, 64), Image.Resampling.LANCZOS)
            difference = ImageChops.difference(preview, region)
            if max(ImageStat.Stat(difference).mean) <= 12 and _similar_tiles(preview, region):
                return True
    return False


class Media:
    def __init__(self, root):
        self.root = root
        self.excluded = albums.promotional_frames(root)
        self.valid = {}

    def usable(self, name):
        if name not in self.valid:
            self.valid[name] = (name not in self.excluded and albums.usable(self.root, name))
        return self.valid[name]

    @lru_cache(maxsize=2048)
    def image(self, name):
        data = albums.cached(self.root, name)
        if data is None:
            raise ValueError('Media changed during validation')
        image = _thumbnail(data)
        return albums.fingerprint(data), image.resize((64, 64), Image.Resampling.LANCZOS), image

    @lru_cache(maxsize=4096)
    def compare(self, left, right):
        if left == right:
            return 'exact'
        a, b = self.image(left), self.image(right)
        result = _near(a[:2], b[:2])
        if result:
            return result
        if _center_crop(a[2], b[2]):
            return 'near_crop'
        # The optional vision environment provides the existing multi-scale registration.
        # Its absence in the application environment is reported, never treated as a match.
        if self.crop_available:
            import crop_proof
            small, full = sorted((a[2], b[2]), key=lambda image: image.width * image.height)
            if crop_proof.register(small.convert('L'), full.convert('L')):
                return 'near_crop'
        return None

    @property
    @lru_cache(maxsize=1)
    def crop_available(self):
        try:
            import scipy.signal
        except ImportError:
            return False
        return True


def _originals(c, item):
    cached = review_media.cached_files(c, item)
    return tuple(dict.fromkeys(_name(v) for v in [
        *cached, *(item.get('gallery_cache') or {}).values(),
        item.get('image') or '', *(item.get('gallery_urls') or [])
    ] if albums.FILE.fullmatch(_name(v))))


def _review_source(c, item, row, offers):
    """Match current listings by the whole publication and identity, never by position."""
    url = item['url']
    fingerprint = item.get('source_fingerprint')
    same = [o for o in offers[url] if o.item.get('source_fingerprint') == fingerprint]
    matches = [o for o in same if nsfw_policy.identity(o.item) == row['key']]
    if item.get('lot'):
        matches = [o for o in matches if item['lot'] == o.item['lot']]
    files = set(_originals(c, item))
    for offer in same:
        files.update(offer.files)
    if not fingerprint or nsfw_policy.identity(item) != row['key']:
        return None, files, 'unverified_identity'
    if len(matches) != 1:
        return None, files, 'ambiguous_listing' if matches else 'listing_missing'
    return matches[0], files, ''


def _individual(c, offer, siblings, related):
    item = offer.item
    if offer.problem or offer.selected or offer.common or item.get('photo_scope'):
        return False
    if len(siblings) != 1 or not sale_policy.supported(item):
        return False
    if any(d.get('source_fingerprint') != item['source_fingerprint']
           or nsfw_policy.identity(d) != nsfw_policy.identity(item)
           or d.get('photo_scope') == 'shared' for d in related):
        return False
    scope = storage.meta(c, 'owner-photo-scope:' + item['lot'], {})
    if scope and (scope.get('scope') != 'individual' or scope.get('url') != item['url']
                  or scope.get('fingerprint') != item['source_fingerprint']
                  or not scope.get('feed_version') or scope.get('feed_version') != review_media.feed_version(c, item)
                  or scope.get('photo_count') != item.get('source_photo_count')):
        return False
    return bool(item.get('source_photo_count') and len(offer.files) == item['source_photo_count'])


def _inventory(c, hidden):
    reviews = storage.rows(c, nsfw_policy.REVIEW_KIND)
    rows, related, _, entries = shared.inventory(c, reviews=reviews)
    source_items = nsfw_shadow.source_items(c, reviews=reviews)
    metadata = family_category._metadata(c)
    vetoes = {frozenset((left, right)) for left, right in c.execute(
        "SELECT left_key,right_key FROM duplicate_feedback WHERE decision IN ('distinct','variants','uncertain')")}
    offers = defaultdict(list)
    for url, group in entries.items():
        offers[url] = [_offer(c, entry, hidden, metadata) for entry in group
                       if not entry['item'].get('source_superseded')]
    anchors = defaultdict(list)
    common = defaultdict(set)
    candidates = defaultdict(list)
    for url, siblings in offers.items():
        owner = storage.meta(c, 'shared-gallery-owner:' + digest(url), {})
        if owner.get('outside_interest'):
            for offer in siblings:
                offer.problem = 'outside_interest'
        for offer in siblings:
            if any(o.item.get('source_fingerprint') != offer.item.get('source_fingerprint')
                   for o in siblings):
                offer.problem = 'changed_source'
            if any(d.get('source_fingerprint') and d['source_fingerprint'] != offer.item.get('source_fingerprint')
                   for d in source_items[url]):
                offer.problem = 'changed_source'
            for name in offer.common:
                common[name].add(offer.family)
            if _individual(c, offer, siblings, source_items[url]):
                trusted = offer.files
            else:
                trusted = offer.selected
            for name in trusted:
                anchors[name].append(offer)
                if not offer.problem:
                    candidates[offer.identity].append((name, offer))
    return rows, related, entries, offers, anchors, common, candidates, vetoes


def _frame(media, name, target, problem, anchors, common, candidates, vetoes):
    evidence = anchors.get(name, [])
    if name in media.excluded:
        return dict(file=name, status='promotional')
    if not media.usable(name):
        return dict(file=name, status='missing_or_damaged')
    if not target or problem:
        return dict(file=name, status=problem or 'unverified_identity')
    if name in common:
        if common[name] != {target.family} or evidence:
            return dict(file=name, status='conflicting_assignment')
        return dict(file=name, status='common')
    if len({o.identity for o in evidence}) > 1 or any(o.problem for o in evidence):
        return dict(file=name, status='conflicting_assignment',
                    references=[o.source() for o in evidence])
    if evidence and evidence[0].identity != target.identity:
        # The other character's confirmed portrait belongs to the same source album.
        # An unrelated seller using that file is a conflict, not a sibling attribution.
        sister = any(o.item['url'] == target.item['url'] and name in o.selected for o in evidence)
        return dict(file=name, status='assigned_elsewhere' if sister else 'conflicting_assignment',
                    references=[o.source() for o in evidence])
    if target in evidence:
        return dict(file=name, status='assigned', method='selection' if target.selected else 'individual')
    if target.selected:
        return dict(file=name, status='outside_selection')
    refs = []
    for ref, donor in candidates.get(target.identity, []):
        if not _different_shop(target, donor) or not _compatible(target, donor):
            continue
        if frozenset((target.edition, donor.edition)) in vetoes:
            continue
        if ref in common or any(o.problem or o.identity != target.identity for o in anchors[ref]):
            continue
        if not media.usable(ref):
            continue
        match = media.compare(name, ref)
        if match:
            refs.append(dict(method=match, file=ref, source=donor.source()))
    refs.sort(key=lambda ref: (ref['method'], ref['file'], ref['source']['lot']))
    if any(ref['method'] == 'exact' for ref in refs):
        status = 'proposed'
    elif refs:
        status = 'similar_requires_review'
    else:
        status = 'unattributed'
    return dict(file=name, status=status, references=refs)


def _source(c, item, row, inventory, media):
    _, related, entries, offers, anchors, common, candidates, vetoes = inventory
    url = item['url']
    target, files, problem = _review_source(c, item, row, offers)
    owner = storage.meta(c, 'shared-gallery-owner:' + digest(url), {})
    scope, family = shared.source_scope(c, url, entries[url], related[url], owner)
    if target:
        problem = target.problem
        if not sale_policy.supported(item) or item.get('identity_ambiguous'):
            problem = 'protected_source'
        if scope in ('changed-source', 'outside-interest', 'conflicting-owner-choice',
                     'protected-model', 'metadata-conflict', 'non-product-source'):
            problem = scope
        if any(o.item.get('source_fingerprint') != item['source_fingerprint'] for o in offers[url]):
            problem = 'changed_source'
    names = sorted(files)
    frames = [_frame(media, name, target, problem, anchors, common, candidates, vetoes) for name in names]
    expected = item.get('source_photo_count') or (target.item.get('source_photo_count') if target else None)
    present = sum(frame['status'] not in ('missing_or_damaged', 'promotional') for frame in frames)
    incomplete = bool(expected and expected != present)
    if incomplete:
        for frame in frames:
            if frame['status'] == 'proposed':
                frame['status'] = 'incomplete_gallery'
    individual = [f['file'] for f in frames if f['status'] == 'assigned']
    proposals = [f['file'] for f in frames if f['status'] == 'proposed']
    common_files = [f['file'] for f in frames if f['status'] == 'common']
    confirmed_family = bool(target and not problem and family == target.family and scope == 'family-gallery')
    selected = bool(target and target.selected)
    valid_selection = bool(selected and set(individual) == target.selected and not problem)
    eligible = (not incomplete and not problem and (not selected or valid_selection)
                and not any(f['status'] == 'conflicting_assignment' for f in frames))
    return dict(url=url, fingerprint=item.get('source_fingerprint'), target=target.source() if target else None,
                scope=scope, problem=problem, expected=expected, incomplete=incomplete,
                originals=names, frames=frames, assigned=individual, proposed=proposals,
                selection_confirmed=valid_selection,
                common=common_files, family_only=common_files if confirmed_family else [],
                individual_training_candidates=individual if eligible else [])


def _forecast(c, row, root, roster, changed):
    if not nsfw_shadow.exists(c):
        return dict(status='not_run')
    previous = list(c.execute('SELECT * FROM nsfw_shadow_predictions WHERE review_id=?', (row['id'],)))
    if not previous:
        return dict(status='not_run')
    if changed:
        return dict(status='stale', reason='attribution_changed')
    if not roster:
        return dict(status='unknown', reason='no_model_roster')
    if len(roster) != 5 or len(set(roster)) != 5 or sum(m.startswith('text-') for m in roster) != 1:
        return dict(status='unknown', reason='invalid_model_roster')
    cycle, evidence, media, revision = nsfw_shadow.current_revision(c, row, root)
    text_input = nsfw_shadow.text_revision(row)
    scores = {}
    outdated = False
    for prediction in previous:
        model = prediction['model']
        if model not in roster or (prediction['cycle'], prediction['evidence'], prediction['media']) != (cycle, evidence, media):
            continue
        expected = text_input if model.startswith('text-') else revision
        if prediction['input_revision'] == expected:
            scores['text' if model.startswith('text-') else model] = dict(score=prediction['score'])
        else:
            outdated = True
    if not scores:
        return dict(status='stale', reason='different_revision_or_models')
    required = {m for m in roster if not m.startswith('text-')}
    if len(scores) < 5:
        if outdated:
            return dict(status='stale', reason='different_input_revision')
        return dict(status='incomplete', available=len(scores))
    proposal = batch_review.calibrated_proposal(scores, required)
    if not proposal:
        return dict(status='uncertain')
    return dict(status='threshold_passed', decision=proposal[0], confidence=proposal[1])


def _cohort(cohort):
    if not isinstance(cohort, list) or not cohort:
        raise ValueError('Expected a non-empty array of review IDs')
    result = {}
    for entry in cohort:
        item = entry if isinstance(entry, dict) else {'id': entry}
        ident = item.get('id')
        if type(ident) is not int or ident < 1 or ident in result:
            raise ValueError('Review IDs must be unique positive integers')
        result[ident] = item.get('key')
    return result


def _group_ids(mapping):
    groups = mapping.get('groups', {})
    return {key: groups[key]['reviews'] for key in FOCUS if key in groups}


def _row(c, ident, key, inventory, media, roster, hidden):
    row = inventory[0].get(ident)
    if not row or key and key != row['key']:
        return dict(id=ident, key=key, result=RESULTS[2], sources=[],
                    diagnosis='review_missing' if not row else 'changed_identity',
                    forecast=dict(status='unknown'))
    sources = [_source(c, d, row, inventory, media) for d in row.get('items', [row['item']])]
    counts = Counter(frame['status'] for source in sources for frame in source['frames'])
    assigned = {f for s in sources for f in s['assigned']}
    proposed = {f for s in sources for f in s['proposed']}
    available = sum(n for status, n in counts.items() if status not in ('promotional', 'missing_or_damaged'))
    if not available:
        diagnosis, result = 'no_files', RESULTS[2]
    elif not any(s['target'] and not s['problem'] and not s['incomplete'] for s in sources):
        diagnosis, result = 'recovery_required', RESULTS[2]
    elif assigned and not counts['conflicting_assignment'] and all(
            s['selection_confirmed'] or not s['assigned'] or
            all(f.get('method') == 'individual' for f in s['frames'] if f['status'] == 'assigned')
            for s in sources):
        # A confirmed selection already resolves the attribution question. Report
        # gaps in the gallery separately rather than asking the owner twice.
        diagnosis, result = 'assigned', RESULTS[3]
    elif proposed and not counts['conflicting_assignment']:
        diagnosis, result = 'proposed', RESULTS[0]
    elif available == counts['common']:
        diagnosis, result = 'common_only', RESULTS[1]
    else:
        diagnosis, result = 'unknown_attribution', RESULTS[1]
        if not any(s['target'] for s in sources):
            result = RESULTS[2]
    changed = bool(proposed or any(s['url'] in hidden for s in sources))
    forecast = _forecast(c, row, media.root, roster, changed)
    return dict(id=ident, key=row['key'], result=result, diagnosis=diagnosis, sources=sources,
                frame_counts=dict(counts), forecast=forecast,
                unresolved_sources=[s['url'] for s in sources if s['problem'] or s['incomplete']
                                    or not (s['assigned'] or s['proposed'])
                                    or any(f['status'] == 'conflicting_assignment' for f in s['frames'])])


def audit(folder, cohort, *, media_root=None, mapping=None, without_assignments=(), roster=None):
    """Read a frozen database and original files. Never write an album, sidecar or model."""
    folder = Path(folder).resolve()
    media = Media(Path(media_root).resolve() if media_root else folder)
    if not (media.root / 'media').is_dir():
        raise ValueError('Missing media directory')
    requested = _cohort(cohort)
    groups = _group_ids(mapping or {})
    if not set(without_assignments) <= groups.keys():
        raise ValueError('Unknown focus group')
    path = folder / 'personal.sqlite'
    wal = path.with_name(path.name + '-wal')
    if wal.exists() and wal.stat().st_size:
        raise ValueError('Freeze the SQLite snapshot before using immutable mode')
    uri = path.as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA query_only=ON')
        hidden = set()
        for group in without_assignments:
            hidden.update(mapping['groups'][group]['sources'])
        inventory = _inventory(c, hidden)
        ids = set(requested)
        ids.update(ident for members in groups.values() for ident in members)
        rows = {ident: _row(c, ident, requested.get(ident), inventory, media, roster, hidden)
                for ident in sorted(ids)}
    cases = [rows[k] for k in requested]
    return dict(schema=1, cohort_size=len(cases), cases=cases,
                counts=dict(Counter(r['result'] for r in cases)),
                diagnosis=dict(Counter(r['diagnosis'] for r in cases)),
                forecasts=dict(Counter(r['forecast']['status'] for r in cases)),
                focus={key: [rows[ident] for ident in members] for key, members in groups.items()},
                without_assignments=sorted(without_assignments), crop_registration=media.crop_available,
                applied=False)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('cohort', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--media-root', type=Path)
    parser.add_argument('--mapping', type=Path)
    parser.add_argument('--without-assignments', nargs='+', default=[])
    parser.add_argument('--roster', type=Path, help='Frozen active-shadow-models.json')
    args = parser.parse_args()
    def read(path):
        return json.loads(path.read_text('utf-8'))
    report = audit(args.snapshot, read(args.cohort), media_root=args.media_root,
                   mapping=read(args.mapping) if args.mapping else None,
                   without_assignments=args.without_assignments,
                   roster=read(args.roster)['models'] if args.roster else None)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({k: report[k] for k in ('cohort_size', 'counts', 'diagnosis', 'forecasts')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
