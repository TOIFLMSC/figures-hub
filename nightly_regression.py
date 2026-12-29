"""Retrospective scoring on frozen owner-approved examples. No live inference outputs."""
from argparse import ArgumentParser
from collections import defaultdict
from dataclasses import dataclass
from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
import json
import os

import mlhub_release as releases
from mlhub_diagnostics import Diagnostics, Stopped
import nsfw_visual_learning as visual


SCHEMA_VERSION = 2
TARGET = 'nightly-owner-regression.json'
OWNER_FILES = releases.OWNER_SOURCES


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def payload(path, *, optional=False):
    before = stamp(path)
    if optional and before is None:
        return None
    with releases.open_snapshot(path) as file:
        raw = file.read()
    if stamp(path) != before:
        raise ValueError('Input changed while capturing regression')
    return raw


def artifact(root, name, suffix):
    path = root / name
    if (path.name != name or ':' in name or path.suffix != suffix or path.is_symlink()
            or path.resolve().parent != root.resolve()):
        raise ValueError('Invalid frozen model path')
    return payload(path)


def owner_snapshot(workspace, sources=None):
    owners = {}
    for filename in OWNER_FILES:
        raw = payload(workspace / filename, optional=True)
        rows = None if raw is None else [row for row in json.loads(raw)['rows']
                                         if row.get('origin') == 'owner' and row.get('label') in ('adult', 'excluded')]
        if sources is not None:
            sources[filename] = rows
        for row in rows or ():
            key = str(row['id'])
            previous = owners.get(key)
            if previous is None or row.get('answered_at', '') >= previous.get('answered_at', ''):
                owners[key] = row
    return owners


def capture_cache(path, config, names):
    # Only data arrays are decoded here. Heads and joblib stay opaque until admission.
    import numpy as np
    raw = payload(path)
    with np.load(BytesIO(raw), allow_pickle=False) as stored:
        if str(stored['model']) != config['sha']:
            raise ValueError('Unexpected encoder cache version')
        keys = stored['names'].tolist()
        vectors = stored['vectors']
        if len(keys) != len(vectors) or len(set(keys)) != len(keys):
            raise ValueError('Invalid encoder cache index')
        selected = {key: vectors[i].copy() for i, key in enumerate(keys) if key in names}
    return sha256(raw).hexdigest(), selected


def vector_digest(vectors):
    return digest({name: (v.dtype.str, v.shape, sha256(v.tobytes()).hexdigest())
                   for name, v in vectors.items()})


@dataclass(frozen=True)
class Snapshot:
    version: str
    proof: dict
    previous: dict
    roster: list
    models: dict
    heads: dict
    owners: dict
    audit: list
    unavailable: int
    vectors: dict
    identity_report: dict
    identity_rows: list
    artifacts: dict
    manifest_stamp: tuple
    cache_stamps: dict
    cache_hashes: dict
    stamps: dict
    media_stamps: dict


def capture(data, prior=None):
    """Bind the exact inputs and the output generation, ignoring unrelated append-only data."""
    import albums
    root = data / 'nsfw-vision'
    target = root / TARGET
    inputs = (TARGET, releases.ROSTER, releases.MANIFEST, 'auto-identity-learning-report.json',
              'auto-identity-owner-training.json', *OWNER_FILES)
    stamps = {root / name: stamp(root / name) for name in inputs}
    previous_stamp = stamps[target]
    previous_raw = payload(target, optional=True)
    roster_stamp = stamps[root / releases.ROSTER]
    roster_raw = payload(root / releases.ROSTER)
    roster = json.loads(roster_raw)['models']
    if len(roster) != 5 or len(set(roster)) != 5:
        raise ValueError('Incomplete regression roster')
    manifest_stamp = stamps[root / releases.MANIFEST]
    if prior and manifest_stamp == prior.manifest_stamp and roster == prior.roster:
        models = prior.models
    else:
        models = releases.selected(root, roster)
        if stamp(root / releases.MANIFEST) != manifest_stamp or set(models) != set(roster):
            raise ValueError('Incomplete or changing regression manifest')
    heads = {}
    for name, model in models.items():
        path = root / model['file']
        stamps[path] = stamp(path)
        heads[name] = artifact(root, model['file'], '.npz')
        if prior and prior.stamps.get(path) != stamps[path]:
            raise ValueError('Changed frozen regression head')
    report_raw = payload(root / 'auto-identity-learning-report.json')
    report = json.loads(report_raw)
    identity_rows = json.loads(payload(root / 'auto-identity-owner-training.json'))['owner']
    if not report['models'] or digest(identity_rows) != report['scope']:
        raise ValueError('Identity training is being refreshed; wait for the matching report')
    artifacts = {}
    for name, model in report['models'].items():
        path = root / model['artifact']
        stamps[path] = stamp(path)
        raw = artifact(root, model['artifact'], '.joblib')
        if sha256(raw).hexdigest() != model['sha256']:
            raise ValueError('Unexpected identity artifact hash')
        artifacts[name] = raw

    sources = {}
    owners = owner_snapshot(root, sources)
    names = {name for row in owners.values() for name in row['files']}
    configs = json.loads(json.dumps(visual.ENCODERS))
    sources_hash = digest(sources)
    cache_hashes, vectors, cache_stamps = {}, {}, {}
    for encoder, config in configs.items():
        model = root / config['file']
        stamps[model] = stamp(model)
        with model.open('rb') as file:
            actual = file_digest(file, 'sha256').hexdigest()
        if actual != config['sha']:
            raise ValueError('Unexpected encoder hash')
        path = root / (encoder + '-embeddings.npz')
        cache_stamps[encoder] = stamps[path] = stamp(path)
        if (prior and prior.cache_stamps.get(encoder) == cache_stamps[encoder]
                and prior.proof['sources'] == sources_hash and prior.proof['encoders'] == configs):
            cache_hashes[encoder] = prior.cache_hashes[encoder]
            vectors[encoder] = prior.vectors[encoder]
        else:
            cache_hashes[encoder], vectors[encoder] = capture_cache(path, config, names)

    cached = set.intersection(*(set(v) for v in vectors.values()))
    media_stamps = {}
    for name in cached:
        if albums.FILE.fullmatch(name):
            media = data / 'media'
            for path in (media / name, media / '.fingerprints' / (name + '.json'), media / '.detail-v1' / name):
                media_stamps[path] = stamp(path)
    audit = []
    unavailable = 0
    for key, row in owners.items():
        revision = digest(row)
        files = [name for name in row['files'] if name in cached]
        unavailable += bool(row['files'] and not files)
        files = albums.distinct_files(data, files, build=True, readonly=True)
        audit.append(dict(row, id=key, label='pending', files=files, cycle='retrospective',
                          evidence=revision, media=revision, input=revision, text_input='text:'+revision))

    proof = dict(schema=SCHEMA_VERSION, roster=sha256(roster_raw).hexdigest(), revision=roster_stamp,
                 manifest=list(models.values()), heads={k: sha256(v).hexdigest() for k, v in heads.items()},
                 sources=sources_hash, gallery=digest(audit), encoders=configs,
                 vectors={k: vector_digest(v) for k, v in vectors.items()},
                 identity=sha256(report_raw).hexdigest(), scope=digest(identity_rows),
                 previous=sha256(previous_raw).hexdigest() if previous_raw is not None else None,
                 generation=previous_stamp)
    version = 'eval-' + digest(dict(inputs=proof, caches=cache_hashes))
    return Snapshot(version, proof, json.loads(previous_raw) if previous_raw is not None else {},
                    roster, models, heads, owners, audit, unavailable, vectors, report, identity_rows,
                    artifacts, manifest_stamp, cache_stamps, cache_hashes, stamps, media_stamps)


def identity_outcomes(rows,predictions,classes):
    """A review case may contain several independently labelled comparisons."""
    outcomes={}
    for row,probability in zip(rows,predictions,strict=True):
        key=json.dumps([row['case_id'],row['left_key'],row['right_key']],separators=(',',':'))
        if key in outcomes:raise ValueError('Duplicate frozen identity comparison')
        outcomes[key]=dict(case_id=row['case_id'],left_key=row['left_key'],right_key=row['right_key'],
                           label=row['decision'],prediction=str(classes[probability.argmax()]))
    return outcomes


def score(snapshot, diagnostics=None):
    import joblib
    from identity_feature_learning import features
    previous = snapshot.previous
    roster = snapshot.roster
    owners = snapshot.owners
    model_manifest = snapshot.models
    if diagnostics:diagnostics.stage = 5
    outputs = visual.score_rows(snapshot.audit, list(model_manifest.values()),
                                lambda model: BytesIO(snapshot.heads[model['model']]), snapshot.vectors.__getitem__,
                                encoders=snapshot.proof['encoders'], diagnostics=diagnostics)
    modes={name:('text' if model_manifest[name]['encoder']=='text' else model_manifest[name]['encoder']+'-'+
                 ('gallery' if model_manifest[name].get('pooling')=='per-frame' or 'per-frame' in name else 'fusion' if 'vocabulary' in model_manifest[name] else 'image')) for name in roster}
    predictions=defaultdict(dict)
    for row in outputs:
        if not 0 <= row['score'] <= 1:raise ValueError('Invalid regression score')
        key=str(row['id']);label='adult' if row['score']>=.5 else 'excluded'
        predictions[modes[row['model']]][key]=dict(label=owners[key]['label'],prediction=label,score=row['score'])
    categories={}
    for mode,values in predictions.items():
        old=previous.get('category',{}).get(mode,{}).get('outcomes',{})
        shared={key for key in values.keys()&old.keys() if values[key]['label']==old[key]['label']}
        categories[mode]=dict(total=len(values),correct=sum(v['label']==v['prediction'] for v in values.values()),
                              previous_correct=sum(old[key]['label']==old[key]['prediction'] for key in shared),
                              comparable=len(shared),regressions=sorted(key for key in shared if old[key]['prediction']==old[key]['label'] and values[key]['prediction']!=values[key]['label']),
                              outcomes=values)
    identity_report = snapshot.identity_report
    identity_rows = snapshot.identity_rows
    identities = {}
    for name,model_report in identity_report['models'].items():
        if diagnostics:diagnostics.stage = 3
        raw = snapshot.artifacts[name]
        if sha256(raw).hexdigest() != model_report['sha256']:
            raise ValueError('Unexpected identity artifact hash')
        model = joblib.load(BytesIO(raw))
        if model['scope']!=identity_report['scope']:raise ValueError('Unexpected identity model scope')
        if diagnostics:diagnostics.stage = 5
        probabilities=model['model'].predict_proba(model['vectorizer'].transform([features(row) for row in identity_rows]))
        if not ((probabilities >= 0) & (probabilities <= 1)).all():
            raise ValueError('Invalid identity probability')
        outcomes=identity_outcomes(identity_rows,probabilities,model['model'].classes_)
        before=previous.get('identity',{}).get(name,{}).get('outcomes',{});shared={key for key in outcomes.keys()&before.keys() if outcomes[key]['label']==before[key]['label']}
        identities[name]=dict(total=len(outcomes),correct=sum(v['label']==v['prediction'] for v in outcomes.values()),
                              grouped_total=model_report['total'],grouped_correct=model_report['correct'],comparable=len(shared),
                              regressions=sorted(key for key in shared if before[key]['prediction']==before[key]['label'] and outcomes[key]['prediction']!=outcomes[key]['label']),outcomes=outcomes)
    from datetime import datetime
    result=dict(schema=SCHEMA_VERSION,captured=datetime.now().astimezone().isoformat(timespec='seconds'),category_roster=sorted(roster),category_owners=len(owners),unavailable_category_images=snapshot.unavailable,
                category=categories,identity_scope=identity_report['scope'],identity=identities)
    return result


def check(diagnostics):
    if diagnostics.stopped():
        raise Stopped('Regression admission withdrawn')


def publish(data, snapshot, result, diagnostics):
    diagnostics.stage = 7
    root = data / 'nsfw-vision'
    target = root / TARGET
    with NamedTemporaryFile('w', encoding='utf-8', dir=root, delete=False) as file:
        temporary = Path(file.name)
    try:
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), 'utf-8')
        diagnostics.stage = 6
        current = capture(data, prior=snapshot)
        if current.proof != snapshot.proof:
            raise ValueError('Stale regression snapshot')
        check(diagnostics)
        with releases.lock(root, 'publish', wait=True), releases.lock(root, 'owner-inputs', wait=True):
            check(diagnostics)
            # Only stat calls here. Decoding media, comparing signatures and
            # computing the semantic proof happen before taking either lock.
            if any(stamp(path) != version for path, version in current.media_stamps.items()):
                raise ValueError('Stale regression generation')
            if any(stamp(path) != version for path, version in current.stamps.items()):
                raise ValueError('Stale regression generation')
            diagnostics.stage = 7
            releases.replace_snapshot(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def regression(data):
    from mlhub_link import gate
    snapshot = capture(data)
    with gate('figures.category', 'evaluate', version=snapshot.version, until_exit=True) as grant:
        diagnostics = Diagnostics(grant)
        with diagnostics.errors():
            check(diagnostics)
            result = score(snapshot, diagnostics)
            publish(data, snapshot, result, diagnostics)
    print('Owner regression:',len(snapshot.owners),'category labels,',len(snapshot.identity_rows),'identity labels',flush=True)
    return result


if __name__ == '__main__':
    parser = ArgumentParser()
    parser.add_argument('--data', type=Path, default=Path('data'))
    regression(parser.parse_args().data.resolve())
