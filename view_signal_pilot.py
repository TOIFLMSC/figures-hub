"""Offline comparison of gallery decisions. Use a frozen dataset and a new private output file.

Run in the admitted Figures vision environment with application dependencies available.
No database, live forecast, media sidecar or embedding cache is written.
"""
from argparse import ArgumentParser
from bisect import bisect_left
from collections import defaultdict
from hashlib import file_digest, sha256
from io import BytesIO
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
import json
import math
import os

import albums
import mlhub_link
import mlhub_release as releases
import nsfw_visual_learning as visual
import view_signal_metrics
from mlhub_diagnostics import Diagnostics, Stopped
from nightly_regression import artifact, capture_cache, digest, payload, stamp
from nsfw_gallery_learning import POOLING


VISUAL = {'clip-image', 'clip-per-frame', 'dinov2-image', 'dinov2-fusion'}
SCOPE = ('key', 'characters', 'families', 'files')


def check(diagnostics):
    if not getattr(diagnostics.grant, 'probe', None) or diagnostics.stopped():
        raise Stopped('Figures category admission withdrawn')


def roster(root, ids):
    if len(ids) != 5 or len(set(ids)) != 5:
        raise ValueError('Expected five distinct active heads')
    records = releases.selected(root, ids)
    if set(records) != set(ids):
        raise ValueError('Incomplete active manifest')
    models, heads, checks = {}, {}, {}
    for ident in ids:
        item = records[ident]
        encoder = item['encoder']
        pooling = item.get('pooling', 'mean')
        if pooling not in ('mean', POOLING) or encoder not in {*visual.ENCODERS, 'text'}:
            raise ValueError('Unexpected classifier')
        uses_text = 'vocabulary' in item
        if uses_text != ('idf' in item) or (encoder == 'text' and not uses_text):
            raise ValueError('Incomplete text parameters')
        mode = 'text' if encoder == 'text' else encoder + '-' + (
            'per-frame' if pooling == POOLING else 'fusion' if uses_text else 'image')
        if (mode in models or not ident.startswith((mode + '@', mode + '-'))
                or pooling == POOLING and uses_text or set(item['scope']) != set(SCOPE)
                or any(not isinstance(item['scope'][k], list) for k in SCOPE)
                or not item['scope']['key']):
            raise ValueError('Invalid head identity or training scope')
        models[mode] = item
        raw = artifact(root, item['file'], '.npz')
        heads[ident] = raw
        checks[ident] = sha256(raw + json.dumps(item, sort_keys=True).encode()).hexdigest()
    if set(models) != VISUAL | {'text'}:
        raise ValueError('Unexpected classifier roster')
    history = root / releases.HISTORY / (releases.version(ids) + '.json')
    if history.exists() and json.loads(payload(history))['checks'] != checks:
        raise ValueError('Active heads differ from the archived release')
    return models, heads, checks


def vectors_for(root, names, diagnostics):
    import numpy as np
    vectors, hashes = {}, {}
    for encoder, config in visual.ENCODERS.items():
        check(diagnostics)
        with (root / config['file']).open('rb') as stream:
            if file_digest(stream, 'sha256').hexdigest() != config['sha']:
                raise ValueError('Unexpected encoder version')
        path = root / (encoder + '-embeddings.npz')
        hashes[encoder], vectors[encoder] = capture_cache(path, config, names)
        for value in vectors[encoder].values():
            if (value.ndim != 1 or not np.isfinite(value).all()
                    or not math.isclose(np.linalg.norm(value), 1, abs_tol=1e-4)):
                raise ValueError('Invalid cached embedding')
    return vectors, hashes


def cohort(rows):
    result = []
    seen = set()
    for row in rows:
        if row['origin'] not in ('owner', 'pending'):
            continue
        if (row['id'] in seen or not row['key'] or not isinstance(row['text'], str)
                or any(not isinstance(row[k], list) for k in ('files', 'families', 'characters'))
                or any(not albums.FILE.fullmatch(f) for f in row['files'])
                or (row['origin'] == 'owner' and row['label'] not in visual.LABELS)
                or (row['origin'] == 'pending' and row['label'] != 'pending')):
            raise ValueError('Invalid frozen pilot row')
        seen.add(row['id'])
        result.append(row)
    if not result:
        raise ValueError('Empty pilot cohort')
    return result


def photo_links(fingerprints, diagnostics=None):
    """Apply albums.same_fingerprint after necessary, inexpensive bounds on size and colour.

    An average difference of at most 2.5 bounds the difference of the sums as well.
    This avoids decoding and comparing hundreds of millions of unrelated photo pairs.
    """
    entries = []
    for name, fp in fingerprints.items():
        if fp:
            pixels = bytes.fromhex(fp[1])
            entries.append((sum(pixels), fp[0], pixels, name))
    entries.sort()
    totals = [entry[0] for entry in entries]
    links = {name: {name} for name in fingerprints}
    for i, (total, ratio, pixels, name) in enumerate(entries):
        if diagnostics and not i % 500:
            check(diagnostics)
        start = bisect_left(totals, total - len(pixels) * 2.5, 0, i)
        for j in range(start, i):
            _, other_ratio, other, previous = entries[j]
            if (links[name] is links[previous] or abs(ratio-other_ratio) > max(5, min(ratio, other_ratio) * .015)
                    or abs(pixels[0]-other[0]) > 18 or abs(pixels[96]-other[96]) > 18
                    or abs(pixels[-1]-other[-1]) > 18):
                continue
            if albums.same_fingerprint(fingerprints[name], fingerprints[previous]):
                merged = links[name] | links[previous]
                for file in merged:
                    links[file] = merged
    return {name: min(group) for name, group in links.items()}


def candidate_pairs(media, names, diagnostics=None):
    """Shortlist originals and possible crops. Only Media.compare can confirm a match.

    The large-cohort search is approximate, particularly for off-centre crops.
    Never use thumbnail distance as proof of attribution or as a classification score.
    """
    names = sorted(names)
    if len(names) <= 32:
        yield from combinations(names, 2)
        return
    import numpy as np
    from PIL import Image
    from scipy.spatial import cKDTree

    def signature(im):
        return np.asarray(im.resize((32, 32), Image.Resampling.BOX), dtype=np.uint8)

    # Index full views once. Retain compact crop descriptors, not all decoded images.
    profiles = np.empty((len(names), 6, 32, 32, 3), dtype=np.uint8)
    for i, name in enumerate(names):
        if diagnostics and not i % 100:
            check(diagnostics)
        _, preview, image = media.image(name)
        profiles[i, 0] = signature(preview)
        for j, fraction in enumerate((.9, .8, .75, .7, .6), 1):
            width, height = round(image.width * fraction), round(image.height * fraction)
            x, y = (image.width - width) // 2, (image.height - height) // 2
            crop = image.crop((x, y, x + width, y + height))
            profiles[i, j] = signature(crop.resize((64, 64), Image.Resampling.LANCZOS))
    # Mean colour per tile is a coarse index. Check detailed tile differences before
    # running PIL registration, especially for similar backgrounds or flat photos.
    coarse = profiles.reshape(len(names), 6, 4, 8, 4, 8, 3).mean(axis=(3, 5)).reshape(len(names), 6, 48)
    originals = coarse[:, 0]
    # Using the nearest views at several scales keeps the expensive registration bounded.
    tree = cKDTree(originals)
    seen = set()
    for start in range(0, len(names), 128):
        if diagnostics:
            check(diagnostics)
        block = coarse[start:start + 128]
        _, indices = tree.query(block, k=5, eps=.2)
        for offset, neighbors in enumerate(indices):
            i = start + offset
            for j in np.unique(neighbors):
                if i == j or (min(i, j), max(i, j)) in seen:
                    continue
                delta = np.abs(profiles[i].astype(np.int16) - profiles[j, 0])
                tiles = delta.reshape(6, 4, 8, 4, 8, 3).mean(axis=(2, 4))
                matching = (tiles.max(axis=3) <= 11).sum(axis=(1, 2))
                if matching.max() < 10:
                    continue
                seen.add((min(i, j), max(i, j)))
                yield names[min(i, j)], names[max(i, j)]


def group_rows(rows, scope, fingerprints, diagnostics=None, *, media=None):
    """Link all neighbours, including pending rows, before choosing held examples."""
    photos = photo_links(fingerprints, diagnostics)
    if media is not None:
        # Include every training image, even if it is absent from the current dataset.
        links = defaultdict(set)
        for name, component in photos.items():
            links[component].add(name)
        valid = [name for name, fp in fingerprints.items() if fp]
        for i, (a, b) in enumerate(candidate_pairs(media, valid, diagnostics)):
            if diagnostics and not i % 32:
                check(diagnostics)
            if photos[a] != photos[b] and media.compare(a, b):
                source, target = sorted((photos[a], photos[b]))
                for name in links.pop(target):
                    photos[name] = source
                    links[source].add(name)
    linked = []
    for row in rows:
        keys = [row['key'], *row.get('member_keys', [])]
        families = [*row['families'], *('key:' + k for k in keys),
                    *('review:' + str(i) for i in [row['id'], *row.get('review_ids', [])]),
                    *('url:' + u for u in row.get('source_urls', [])),
                    *('photo:' + photos[name] for name in row['files'])]
        linked.append(dict(row, families=families))
    groups = visual.connected_groups(linked, {r['id']: r.get('group', r['id']) for r in rows},
                                     {}, albums.same_fingerprint)
    trained = {photos[f] for f in scope['files']}
    missing = any(not fingerprints[f] for f in scope['files'])
    familiar = set()
    for row in rows:
        if (visual.is_familiar(row, scope) or scope['key'].intersection(row.get('member_keys', []))
                or any(photos[f] in trained for f in row['files'])):
            familiar.add(groups[row['id']])
    return groups, familiar, missing


def attribution(rows, fingerprints, media, vectors, diagnostics=None):
    """A frozen model gallery is the upper bound on what can be used as evidence."""
    owners = defaultdict(set)
    for row in rows:
        for name in row['files']:
            owners[name].add(row['key'])
    problems = {}
    for index, row in enumerate(rows):
        if diagnostics and not index % 100:
            check(diagnostics)
        names = row['files']
        if not names:
            problem = 'no_files'
        elif (row.get('problem') or row.get('incomplete') or row.get('identity_ambiguous')
              or row.get('unattributed') or row.get('conflicting_assignment')
              or row.get('source_non_sale') or row.get('source_replaced')
              or row.get('source_superseded') or row.get('source_disabled')
              or row.get('source_bulk_unattributed') or row.get('source_conflicts')
              or len(row['families']) > 1
              or (row.get('family_scope') and len(row['families']) != 1)
              or (row.get('shared') or row.get('photo_scope') == 'shared') and not row.get('family_scope')
              or any(len(owners[name]) > 1 for name in names)):
            problem = 'ambiguous_attribution'
        elif any(name in media.excluded for name in names):
            problem = 'promotional'
        elif any(not fingerprints[name] or not media.usable(name) for name in names):
            problem = 'missing_media'
        elif any(name not in cache for cache in vectors.values() for name in names):
            problem = 'incomplete_cache'
        else:
            continue
        problems[row['id']] = problem
    return problems


def views(media, names, diagnostics):
    """Merge transitive matches, including crops and overlays, independently of file order."""
    groups = {name: {name} for name in names}
    for number, (a, b) in enumerate(combinations(sorted(groups), 2)):
        if number and not number % 32:
            check(diagnostics)
        if groups[a] is not groups[b] and media.compare(a, b):
            merged = groups[a] | groups[b]
            for name in merged:
                groups[name] = merged
    # Prefer the most detailed original. A tied choice must not depend on the seller or ordering.
    from PIL import Image
    def priority(name):
        with Image.open(media.root / 'media' / name) as im:
            return (-im.width * im.height, name)
    result = {}
    for name, members in groups.items():
        if name == min(members):
            result[min(members, key=priority)] = sorted(members)
    return dict(sorted(result.items()))


def predict(row, bags, models, heads, vectors, diagnostics):
    """Every counterfactual uses the same text and its own visual revision."""
    from batch_review import calibrated_proposal
    from shared_gallery_resolution import family_category_proposal
    revision = digest(row)
    text_revision = digest(row['text'])
    samples = []
    for index, bag in enumerate(bags):
        sample = dict(row, id=index, files=list(bag), cycle=revision, evidence=revision,
                      media=digest(bag), input=digest([revision, bag]), text_input=text_revision)
        sample['fusion_input'] = digest([sample['input'], text_revision])
        samples.append(sample)
    outputs = visual.score_rows(samples, list(models.values()),
                                lambda m: BytesIO(heads[m['model']]), vectors.__getitem__,
                                diagnostics=diagnostics)
    modes = {m['model']: mode for mode, m in models.items()}
    scores = defaultdict(dict)
    for item in outputs:
        mode = modes[item['model']]
        sample = samples[item['id']]
        field = 'text_input' if mode == 'text' else 'fusion_input' if mode == 'dinov2-fusion' else 'input'
        if (mode in scores[item['id']] or item['input'] != sample[field]
                or any(item[k] != sample[k] for k in ('cycle', 'media', 'evidence'))
                or not 0 <= item['score'] <= 1):
            raise ValueError('Invalid counterfactual prediction')
        scores[item['id']][mode] = item
    if len(scores) != len(bags) or any(set(p) != set(models) for p in scores.values()):
        raise ValueError('Incomplete counterfactual scores')
    if len({p['text']['score'] for p in scores.values()}) != 1:
        raise ValueError('Text score changed across views')
    results = {}
    for index, bag in enumerate(bags):
        values = scores[index]
        proposal = calibrated_proposal(values, VISUAL)
        decision = proposal[0] if proposal else None
        family = None
        if row.get('family_scope'):
            family = family_category_proposal(values, VISUAL)['decision']
            if decision != family:
                decision = None
        results[bag] = dict(decision=decision, calibrated=proposal[0] if proposal else None,
                            family=family, scores={k: v['score'] for k, v in values.items()})
    return results


def compare(row, baseline_files, copies, score):
    """The second-lowest visual score is the adult threshold statistic, not a frame probability."""
    original = tuple(baseline_files)
    unique = tuple(copies)
    singles = [(f,) for f in sorted(set(row['files']))]
    predictions = score(list(dict.fromkeys([original, unique, *singles])))
    baseline, dedup = predictions[original], predictions[unique]
    frames = {f: predictions[f,] for f, in singles}
    support = [f for f in unique if frames[f]['decision'] == 'adult']
    def strength(name):
        values = sorted(frames[name]['scores'][k] for k in VISUAL)
        return values[1], values[0], name
    strongest = max(support or unique, key=strength)
    remainder = tuple(f for f in unique if f != strongest)
    reduced = score([remainder])[remainder] if remainder else None
    decision = baseline['decision']
    guarded = None
    if not decision:
        reason = 'uncertain_gallery'
    elif decision != dedup['decision']:
        reason = 'dedup_disagreement'
    elif any(frames[f]['decision'] != frames[name]['decision']
             for name, members in copies.items() for f in members):
        reason = 'copy_disagreement'
    elif decision == 'excluded':
        if all(frame['decision'] == 'excluded' for frame in frames.values()):
            guarded, reason = 'excluded', 'ordinary_agreement'
        else:
            reason = 'conflicting_or_uncertain_views'
    elif len(support) < 2:
        reason = 'single_signal' if support else 'no_signal'
    elif reduced['decision'] != 'adult':
        reason = 'strongest_dependency'
    else:
        guarded, reason = 'adult', 'independent_support'
    return dict(baseline=decision, deduplicated=dedup['decision'], guarded=guarded, reason=reason,
                baseline_files=baseline_files, copies=copies, supporting_files=support,
                strongest=strongest, without_strongest=reduced['decision'] if reduced else None,
                gallery=baseline, unique_gallery=dedup, remaining_gallery=reduced, frames=frames)


def group_evidence(data, rows, models, diagnostics=None):
    from gallery_evidence_audit import Media
    media = Media(data)
    if not media.crop_available:
        raise ValueError('Crop registration unavailable')
    scope = {k: set().union(*(m['scope'][k] for m in models.values())) for k in SCOPE}
    fingerprints = {}
    names = sorted(scope['files'] | {f for r in rows for f in r['files']})
    media_stamps = {name: stamp(data / 'media' / name) for name in names}
    last = monotonic()
    for index, name in enumerate(names):
        if not index % 100:
            if diagnostics:
                check(diagnostics)
            if monotonic() - last >= 30:
                print(json.dumps(dict(stage='fingerprints', done=index, total=len(names))), flush=True)
                last = monotonic()
        raw = albums.cached(data, name)
        fingerprints[name] = albums.fingerprint(raw) if raw else None
    groups, familiar, missing = group_rows(rows, scope, fingerprints, diagnostics, media=media)
    def verify():
        if (any(stamp(data / 'media' / name) != before for name, before in media_stamps.items())
                or set(names).intersection(albums.promotional_frames(data) ^ media.excluded)):
            raise ValueError('Media changed during the pilot')
    return media, fingerprints, groups, familiar, missing, verify


def select_independent(results, missing):
    # A linked group contributes at most one evaluation unit. Never select by its forecast.
    members = defaultdict(list)
    for item in results:
        item['independent'] = False
        members[item['group']].append(item)
    for linked in members.values():
        owners = [r for r in linked if r['label'] in visual.LABELS]
        if (not missing and owners and all(r['pilot_held'] and r['source_group'] is not None
                                           and not r['familiar'] and 'copies' in r for r in owners)
                and len({r['label'] for r in owners}) == 1):
            min(owners, key=lambda r: str(r['id']))['independent'] = True


def evaluate(data, rows, models, heads, vectors, diagnostics):
    media, fingerprints, groups, familiar, missing, verify = group_evidence(data, rows, models, diagnostics)
    problems = attribution(rows, fingerprints, media, vectors, diagnostics)
    results = []
    last = monotonic()
    for index, row in enumerate(rows):
        check(diagnostics)
        if monotonic() - last >= 30:
            print(json.dumps(dict(stage='galleries', done=index, total=len(rows))), flush=True)
            last = monotonic()
        rid = row['id']
        group = groups[rid]
        item = dict(id=rid, group=group, source_group=row.get('group'), label=row['label'],
                    familiar=group in familiar, pilot_held=row.get('pilot_held') is True,
                    family_scope=bool(row.get('family_scope')), variants=row.get('variants'),
                    files=row['files'], supporting_files=[], baseline=None, deduplicated=None,
                    guarded=None, strongest=None, without_strongest=None, independent=False)
        if rid in problems:
            item.update(reason=problems[rid])
        else:
            original = albums.distinct_files(data, row['files'], build=True, readonly=True)
            copies = views(media, row['files'], diagnostics)
            def score(bags):
                check(diagnostics)
                return predict(row, bags, models, heads, vectors, diagnostics)
            item.update(compare(row, original, copies, score))
        results.append(item)
    select_independent(results, missing)
    verify()
    return results, missing


def publish(report, output, stamps, before_commit=None):
    tmp = None
    try:
        with NamedTemporaryFile(dir=output.parent, delete=False, mode='w', encoding='utf-8') as temp:
            tmp = Path(temp.name)
            json.dump(report, temp, allow_nan=False, ensure_ascii=False)
        if any(stamp(path) != before for path, before in stamps.items()):
            raise ValueError('Inputs changed during the pilot')
        if before_commit:
            before_commit()
        if os.name == 'nt':
            tmp.rename(output)  # On Windows rename fails if the destination already exists.
        else:
            os.link(tmp, output)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def recheck(data, dataset, output, workspace, previous):
    """Recompute only group links and metrics from a pinned pilot. No inference or telemetry."""
    start = monotonic()
    paths = [dataset, previous, workspace / releases.ROSTER, workspace / releases.MANIFEST]
    stamps = {path: stamp(path) for path in paths}
    raw = payload(dataset)
    saved = payload(previous)
    report = json.loads(saved)
    ids = json.loads(payload(workspace / releases.ROSTER))['models']
    if (report['schema'] != 1 or report['dataset_sha256'] != sha256(raw).hexdigest()
            or report['roster'] != ids or report['version'] != releases.version(ids)):
        raise ValueError('The saved scores do not match this dataset or roster')
    models, _, checks = roster(workspace, ids)
    if report['heads'] != checks:
        raise ValueError('The saved scores use different classifier heads')
    rows = cohort(json.loads(raw)['rows'])
    results = report['rows']
    if len(rows) != len(results) or any(
            any(row[k] != item[k] for k in ('id', 'files', 'label'))
            or row.get('group') != item['source_group']
            or (row.get('pilot_held') is True) != item['pilot_held']
            for row, item in zip(rows, results)):
        raise ValueError('The saved scores do not match the frozen rows')
    media, fingerprints, groups, familiar, missing, verify = group_evidence(data, rows, models)
    for item in results:
        if 'copies' in item and any(not fingerprints[f] or not media.usable(f) for f in item['files']):
            raise ValueError('Scored media is no longer available')
        item['group'] = groups[item['id']]
        item['familiar'] = item['group'] in familiar
    select_independent(results, missing)
    report.update(summary=view_signal_metrics.summarize(results), missing_training_media=missing,
                  recheck_seconds=monotonic()-start, previous_report_sha256=sha256(saved).hexdigest())
    publish(report, output, stamps, verify)
    return report


def run(data, dataset, output, workspace=None, *, previous=None):
    start = monotonic()
    data, dataset, output = Path(data).resolve(), Path(dataset).resolve(), Path(output).resolve()
    root = Path(workspace).resolve() if workspace else data / 'nsfw-vision'
    if output.exists() or output.is_relative_to(root) or output.is_relative_to(data / 'media'):
        raise ValueError('Use a new private report path outside the model and media directories')
    if previous:
        return recheck(data, dataset, output, root, Path(previous).resolve())
    if mlhub_link.configured('figures') is None:
        raise RuntimeError('Figures ML Hub admission required')
    paths = [dataset, root / releases.ROSTER, root / releases.MANIFEST]
    stamps = {path: stamp(path) for path in paths}
    ids = json.loads(payload(root / releases.ROSTER))['models']
    version = releases.version(ids)
    with mlhub_link.gate('figures.category', 'inference', version=version, until_exit=True,
                         wait=False) as grant:
        diagnostics = Diagnostics(grant)
        with diagnostics.errors():
            check(diagnostics)
            raw = payload(dataset)
            rows = cohort(json.loads(raw)['rows'])
            models, heads, hashes = roster(root, ids)
            for model in models.values():
                path = root / model['file']
                stamps[path] = stamp(path)
            names = {name for row in rows for name in row['files']}
            vectors, caches = vectors_for(root, names, diagnostics)
            loaded = monotonic()
            results, missing = evaluate(data, rows, models, heads, vectors, diagnostics)
            summary = view_signal_metrics.summarize(results)
            trial = int.from_bytes(os.urandom(6), 'big')
            report = dict(schema=1, version=version, roster=ids, heads=hashes, caches=caches,
                          trial=trial, summary=summary,
                          dataset_sha256=sha256(raw).hexdigest(), rows=results,
                          missing_training_media=missing, load_seconds=loaded-start,
                          evaluation_seconds=monotonic()-loaded, elapsed_seconds=monotonic()-start)
            def before_commit():
                check(diagnostics)
                grant.update(view_signal_metrics.telemetry(results, summary, report['evaluation_seconds'], trial))
            publish(report, output, stamps, before_commit)
            return report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--data', required=True, type=Path)
    parser.add_argument('--dataset', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--workspace', type=Path)
    parser.add_argument('--recheck', type=Path, help='Rebuild links and metrics from a saved pilot without inference')
    args = parser.parse_args()
    report = run(args.data, args.dataset, args.output, args.workspace, previous=args.recheck)
    print(json.dumps(dict(rows=len(report['rows']),
                          elapsed_seconds=report.get('recheck_seconds', report['elapsed_seconds']))))


if __name__ == '__main__':
    main()
