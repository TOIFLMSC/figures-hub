"""ML23-FIG. Only complete, read-only inputs qualify for concurrent inference."""
from contextlib import contextmanager
from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json

import albums
import mlhub_release as rel
import nsfw_visual_learning as visual
from mlhub_diagnostics import Diagnostics, Stopped
from nightly_regression import artifact, capture_cache, payload, stamp


FAMILY_SOURCE = 'nightly-family-candidates.json'
FAMILY_OUTPUT = 'nightly-family-forecast.json'
SHADOW_OUTPUT = 'shadow-forecast.json'


class SerialRequired(Exception):
    """A missing cache entry may need a write or a fresh encoder session."""


def check(diagnostics):
    if diagnostics.stopped():
        raise Stopped('Category inference admission withdrawn')


def required_encoders(records, *, full=False):
    needed = set(visual.ENCODERS) if full else {m['encoder'] for m in records.values()} - {'text'}
    if not needed <= visual.ENCODERS.keys():
        raise ValueError('Unknown forecast encoder')
    return {name: config for name, config in visual.ENCODERS.items() if name in needed}


def capture(data, source, output, ids, *, family=False, paired=False, serial=False):
    root = data / 'nsfw-vision'
    stamps = {}

    def track(path):
        if path.is_symlink():
            raise ValueError('Unsafe forecast path')
        stamps[path] = stamp(path)
        return path

    snapshot = json.loads(payload(track(source)))
    roster_path = track(root / rel.ROSTER)
    roster = rel.read(roster_path)['models'] if stamps[roster_path] else []
    if family:
        wanted = roster
    elif paired:
        wanted = ids
    else:
        policy = track(root / 'consensus-policy.json')
        extra = rel.read(policy)['models'] if stamps[policy] else []
        wanted = ids
        if ids is None and roster:
            wanted = sorted(set(roster) | set(extra))
    if (family or paired) and not wanted:
        raise ValueError('Missing prediction roster')
    if not wanted and not serial:
        raise SerialRequired()
    manifest = track(root / rel.MANIFEST)
    models = rel.selected(root, wanted) if wanted else {m['model']: m for m in rel.read(manifest)}
    if wanted and (len(wanted) != len(set(wanted)) or set(models) != set(wanted)):
        raise ValueError('Incomplete prediction manifest')
    heads = {}
    for key, model in models.items():
        track(root / model['file'])
        heads[key] = artifact(root, model['file'], '.npz')
    if roster and set(roster) <= models.keys():
        history = track(root / rel.HISTORY / (rel.version(roster) + '.json'))
        if stamps[history]:
            expected = rel.read(history)['checks']
            actual = {key: sha256(heads[key] + json.dumps(models[key], sort_keys=True).encode()).hexdigest()
                      for key in roster}
            if actual != expected:
                raise ValueError('Active heads differ from the released version')

    rows = snapshot['rows']
    if family:
        order = {key: i for i, key in enumerate(snapshot.pop('execution_order', []))}
        rows = sorted(rows, key=lambda r: order.get(r['id'], len(order)))
    rows = [r for r in rows if r['label'] == 'pending' and r.get('media') and r.get('input') and r['files']]
    # A family's explicit execution order only selects which images to encode
    # first. Its model order still follows the standard stable priority sort.
    if not family:
        rows.sort(key=lambda r: r.get('priority', 3))
    if len({r['id'] for r in rows}) != len(rows):
        raise ValueError('Duplicate prediction rows')
    for name in {name for row in rows for name in row['files']}:
        if not albums.FILE.fullmatch(name):
            raise ValueError('Unsafe forecast media')
        media = data / 'media'
        for path in (media / name, media / '.fingerprints' / (name + '.json'), media / '.detail-v1' / name):
            track(path)
        if stamps[media / name] is None or not albums.cached(data, name):
            raise ValueError('Changed or missing forecast media')
    rows = [dict(r, files=albums.distinct_files(data, r['files'], build=True, readonly=True)) for r in rows]
    names = list(dict.fromkeys(name for row in rows for name in row['files']))
    configs = json.loads(json.dumps(required_encoders(models, full=family or paired)))
    vectors = {}
    for encoder, config in configs.items():
        model = track(root / config['file'])
        with rel.open_snapshot(model) as stream:
            if file_digest(stream, 'sha256').hexdigest() != config['sha']:
                raise ValueError('Unexpected forecast encoder')
        cache = track(root / (encoder + '-embeddings.npz'))
        found = capture_cache(cache, config, names)[1] if stamps[cache] else {}
        if family:
            private = track(root / 'nightly-family-cache' / cache.name)
            if stamps[private]:
                found.update(capture_cache(private, config, names)[1])
        if not serial and not found.keys() >= set(names):
            raise SerialRequired()
        vectors[encoder] = found
    track(output)
    if any(stamp(path) != generation for path, generation in stamps.items()):
        raise ValueError('Changed forecast inputs during capture')
    return snapshot, rows, models, heads, configs, vectors, stamps


def encode_missing(data, root, rows, vectors, *, family):
    """The serial route alone can fill caches. Keep family encodings private."""
    names = list(dict.fromkeys(name for row in rows for name in row['files']))
    workspace = root / 'nightly-family-cache' if family else root
    for encoder in vectors:
        config = visual.ENCODERS[encoder]
        if vectors[encoder].keys() >= set(names):
            continue
        if family:
            import shutil
            workspace.mkdir(exist_ok=True)
            model = workspace / config['file']
            if not model.exists():
                shutil.copyfile(root / model.name, model)
            if vectors[encoder]:
                rel.merge_vectors(workspace, encoder, config['sha'], vectors[encoder])
        visual.encode_images(data, workspace, encoder, names)


@contextmanager
def commit_lock(root):
    with rel.lock(root, 'publish', wait=True), rel.lock(root, 'owner-inputs', wait=True), \
            rel.lock(root, 'forecast', wait=True):
        yield


def publish(root, output, result, stamps, diagnostics, *, cache_key=None):
    # The input key, checksum and scores have a single commit point. Private
    # paired scores retain the plain list consumed by category_race.forecast.
    with TemporaryDirectory(dir=root, prefix='forecast-') as tmp:
        staged = Path(tmp) / output.name
        if output.parent == root:
            from review_inference_cache import publication
            result = publication(result, cache_key)
        raw = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False).encode('utf8')
        staged.write_bytes(raw)
        with commit_lock(root):
            check(diagnostics)
            if any(stamp(item) != generation for item, generation in stamps.items()):
                raise ValueError('Stale category forecast')
            rel.replace_snapshot(staged, output)


def run(data, *, family=False, ids=None, paired_work=None):
    from mlhub_link import gate
    root = data / 'nsfw-vision'
    paired = paired_work is not None
    source = paired_work / 'input.json' if paired else root / (FAMILY_SOURCE if family else 'dataset.json')
    output = paired_work / 'scores.json' if paired else root / (FAMILY_OUTPUT if family else SHADOW_OUTPUT)
    if paired:
        ids = sorted(set().union(*rel.read(source)['models']))
    options = dict(family=family, paired=paired)
    try:
        frozen = capture(data, source, output, ids, **options)
    except SerialRequired:
        frozen = None
    version = rel.version(frozen[2]) if frozen else 'current'
    with gate('figures.category', 'inference', version=version, wait=not paired, until_exit=True) as grant:
        diagnostics = Diagnostics(grant)
        with diagnostics.errors():
            check(diagnostics)
            diagnostics.stage = 4
            if frozen is None:
                frozen = capture(data, source, output, ids, serial=True, **options)
                _, rows, _, _, _, vectors, _ = frozen
                if any(not set(row['files']) <= values.keys() for row in rows for values in vectors.values()):
                    encode_missing(data, root, rows, vectors, family=family)
                    refreshed = capture(data, source, output, ids, serial=True, **options)
                    # Only the caches written by the serial encoder may change.
                    previous = frozen[-1]
                    changed = {p for p in previous if previous[p] != refreshed[-1].get(p)}
                    allowed = {(root / 'nightly-family-cache' if family else root) / (name + '-embeddings.npz')
                               for name in vectors}
                    if refreshed[:5] != frozen[:5] or changed - allowed:
                        raise ValueError('Changed forecast during encoding')
                    frozen = refreshed
            snapshot, rows, models, heads, configs, vectors, stamps = frozen
            if paired and sorted(set().union(*snapshot['models'])) != ids:
                raise ValueError('Changed paired roster')
            ready = {r['id'] for r in rows if all(set(r['files']) <= v.keys() for v in vectors.values())}
            if paired and len(ready) != len(snapshot['rows']):
                raise ValueError('Incomplete paired gallery')
            if family:
                rows = sorted((r for r in rows if r['id'] in ready), key=lambda r: r.get('priority', 3))
            check(diagnostics)
            diagnostics.stage = 5
            predictions = visual.score_rows(rows, list(models.values()), lambda m: BytesIO(heads[m['model']]),
                                            vectors.__getitem__, encoders=configs, diagnostics=diagnostics)
            result = predictions
            candidates = [r for r in snapshot['rows'] if r['label']=='pending' and r['files']]
            if family:
                original = snapshot['rows']
                snapshot['rows'] = [r for r in original if r['id'] in ready]
                snapshot['coverage']['waiting_for_embeddings'] = len(original) - len(ready)
                result = dict(snapshot=snapshot, models=rel.read(root / rel.ROSTER)['models'],
                              predictions=predictions)
            diagnostics.stage = 6
            check(diagnostics)
            if configs != json.loads(json.dumps({k: visual.ENCODERS[k] for k in configs})):
                raise ValueError('Changed forecast configuration')
            diagnostics.stage = 7
            cache_key = None
            if not paired and models:
                from review_inference_cache import signature
                cache_key = signature(data, candidates, models, records=models, family=family)
            publish(root, output, result, stamps, diagnostics, cache_key=cache_key)
    print('Prospective predictions', len(predictions), 'cases', len({r['id'] for r in predictions}), flush=True)
    if family:
        print('Family predictions:', len(ready), 'waiting for cached gallery',
              snapshot['coverage']['waiting_for_embeddings'], flush=True)
