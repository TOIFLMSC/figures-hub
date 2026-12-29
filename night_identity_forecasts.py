"""Freeze open identity comparisons and score them with the current local models.

Capture uses the application's Python environment; score uses the model environment.
Neither operation applies decisions or changes the catalogue.
"""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile
import json
import math
import sqlite3


def _write_json(path, value):
    path = Path(path)
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, suffix='.tmp', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _timestamp():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def capture(data, output, *, groups=None):
    """Capture all open comparisons, including those not eligible for automatic application."""
    import batch_review
    import duplicate_review_learning as learning
    import duplicate_review_pilot as pilot
    import duplicate_review_queue as queue
    import identity_merge as identity

    data = Path(data).resolve()
    database = data / 'personal.sqlite'
    if groups is None:
        groups, _ = identity.read_snapshot(database)
    manifest = json.loads((data / 'duplicate-review-current.json').read_text('utf-8'))

    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=10)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('BEGIN')
        priorities = queue.ReviewPriorities(connection)
        archived = queue.archived_cases(connection, manifest['cases'], priorities)
        answers = {r[0]: r[1] for r in connection.execute('SELECT case_id,status FROM duplicate_review_answers')}
        frozen = {(r[0], r[1], r[2]): (r[3], json.loads(r[4])) for r in connection.execute('''
            SELECT case_id,left_key,right_key,scope,features
            FROM duplicate_review_features WHERE reconstructed=0''')}
        members = {r['edition']: (r['family'], r['variant']) for r in connection.execute('SELECT * FROM family_members')}
        family_sizes = Counter(family for family, _ in members.values())
        import related_review
        retired=related_review.retired_members(connection,members.keys()-groups.keys())
        live_sizes=Counter(f for k,(f,v) in members.items() if k not in retired)
        feedback = {(r[0], r[1]): r[2] for r in connection.execute('SELECT left_key,right_key,decision FROM duplicate_feedback')}
        unresolved = [s for s in manifest['cases'] if s['kind'] != 'nsfw' and s['id'] not in archived
                      and answers.get(s['id']) != 'applied']
        active = [s for s in unresolved if s['id'] not in answers]

        # A family may be involved in comparisons against other families, even
        # if one of those comparisons currently has no readable photo snapshot.
        adjacency = defaultdict(set)
        for spec in unresolved:
            for key in set(spec.get('keys', [])):
                if key in members:
                    adjacency[members[key][0]].add(spec['id'])

        rows = []
        deferred = []
        positions = {spec['id']: i for i, spec in enumerate(active)}
        for spec in sorted(active, key=priorities.case):
            keys = sorted(set(spec.get('keys', [])))
            if len(keys) < 2 or not all(k in groups and k in members for k in keys):
                deferred.append(dict(case_id=spec['id'], keys=keys, reason='Missing current edition'))
                continue
            for left, right in combinations(keys, 2):
                pair = [left, right]
                a, b = (groups[key] for key in pair)
                scope, features = learning.pair_features(a, b)
                if frozen.get((spec['id'],left,right),('',{}))[1].get('dispatch_pair') and pilot.dispatch_pair(a.offers,b.offers):
                    features['dispatch_pair']=True
                membership_matches = all(members[group.key] == (group.family, group.variant) for group in (a, b))
                families = [members[key][0] for key in pair]
                mixed = any(len({sku for item in group.offers if (sku := pilot.catalog_offer(item))}) > 1 for group in (a, b))
                existing = 'same' if members[left] == members[right] else 'variants' if families[0] == families[1] else ''
                algorithm=pilot.propose(a,b,groups)
                rows.append(dict(
                    case_id=spec['id'], keys=pair, case_size=len(keys), scope=scope, features=features,
                    revision=batch_review.identity_revision(groups, pair),
                    stable=membership_matches and frozen.get((spec['id'], left, right)) == (scope, features),
                    families=families, family_sizes=[family_sizes[family] for family in families],
                    commercial_sizes=[live_sizes[family] for family in families],
                    related_cases=[sorted(adjacency[family]) for family in families],
                    mixed=mixed, existing=existing,
                    owner_feedback=feedback.get((left, right), ''),
                    protected=any(pilot.protected_model(connection, group) for group in (a, b)),
                    algorithm=algorithm,dispatch_pair=algorithm['rule']=='seller-dispatch',
                    photos_available=all(queue.valid_files(data, group.photos) for group in (a, b)),
                ))

    # The scoring features alone omit changes such as a new price, a reassigned
    # image, or a change in a neighbouring offer with the same producer.
    keys = {key for row in rows for key in row['keys']}
    relevant={family for row in rows for family in row['families']}
    evidence = {key: vars(g) for key,g in groups.items() if g.family in relevant}
    evidence['retired']={k:(members[k],sig) for k,sig in retired.items() if members[k][0] in relevant}
    # Keep the evidence snapshot canonical. The scoring environment only needs
    # the execution order, independent of the owner's changing preferences.
    execution_order = list(dict.fromkeys(row['case_id'] for row in rows))
    rows.sort(key=lambda row: positions[row['case_id']])
    deferred.sort(key=lambda row: positions[row['case_id']])
    result = dict(captured=_timestamp(), active_cases=len(active), deferred=deferred, rows=rows,
                  execution_order=execution_order,
                  evidence_sha256=sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode()).hexdigest())
    _write_json(output, result)
    return result


def scoring_signature(snapshot, workspace):
    """Bind reuse to the exact captured evidence, executable rules and model bytes."""
    payload = {key: value for key, value in snapshot.items() if key not in ('captured','execution_order')}
    digest = sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode())
    root = Path(__file__).resolve().parent
    for name in ('night_identity_forecasts.py', 'identity_feature_learning.py', 'duplicate_review_learning.py',
                 'duplicate_review_pilot.py', 'duplicate_review_queue.py', 'identity_merge.py', 'families.py',
                 'edition_checks.py', 'batch_review.py', 'nightly_review.py', 'albums.py', 'domain.py', 'sale_policy.py'):
        digest.update(sha256((root / name).read_bytes()).digest())
    report = (workspace / 'auto-identity-learning-report.json').read_bytes()
    digest.update(sha256(report).digest())
    models = json.loads(report)['models']
    if not models:
        raise ValueError('No frozen identity models in the training report')
    for model in models.values():
        artifact = workspace / model['artifact']
        if artifact.resolve().parent != workspace.resolve():
            raise ValueError('Identity artifact outside model workspace')
        actual = sha256(artifact.read_bytes()).hexdigest()
        if actual != model['sha256']:
            raise ValueError('Identity artifact hash mismatch')
        digest.update(actual.encode())
    return digest.hexdigest()


def reuse_or_score(snapshot, workspace, output, run):
    """Only reuse a complete result from a successful local run on this input."""
    signature = scoring_signature(snapshot, workspace)
    seal = output.with_suffix('.cache.json')
    try:
        cached = json.loads(seal.read_text('utf-8'))
        raw = output.read_bytes()
        if cached == dict(input=signature, output=sha256(raw).hexdigest()):
            return json.loads(raw), True
    except (OSError, ValueError):
        pass
    run()
    raw = output.read_bytes()
    result = json.loads(raw)
    if result['captured'] != snapshot['captured'] or scoring_signature(snapshot,workspace) != signature:
        raise ValueError('Данные или модели изменились во время расчёта. Нужен новый снимок.')
    _write_json(seal, dict(input=signature, output=sha256(raw).hexdigest()))
    return result, False


def score(data, input, output, *, workspace=None, report_name='auto-identity-learning-report.json'):
    """Predict every captured pair using the exact artifacts in the current training report."""
    import joblib
    from identity_feature_learning import LABELS, features

    workspace = workspace or Path(data).resolve() / 'nsfw-vision'
    snapshot = json.loads(Path(input).read_text('utf-8'))
    report = json.loads((workspace / report_name).read_text('utf-8'))
    positions = {cid: index for index, cid in enumerate(snapshot.pop('execution_order', []))}
    rows = sorted(snapshot['rows'], key=lambda row: positions.get(row['case_id'], len(positions)))
    vectors = [features(row) for row in rows]
    for row in rows:
        row['predictions'] = []

    if not report['models'] or not report['scope']:
        raise ValueError('No frozen identity models in the training report')
    metrics = {}
    for name, model_report in report['models'].items():
        artifact = workspace / model_report['artifact']
        if artifact.resolve().parent != workspace.resolve():
            raise ValueError(f'Identity artifact outside model workspace: {name}')
        payload = artifact.read_bytes()
        if sha256(payload).hexdigest() != model_report['sha256']:
            raise ValueError(f'Identity artifact hash mismatch: {name}')
        frozen = joblib.load(BytesIO(payload))
        if frozen['scope'] != report['scope']:
            raise ValueError(f'Identity artifact training scope mismatch: {name}')
        model = frozen['model']
        if not set(model.classes_) <= set(LABELS):
            raise ValueError(f'Unknown identity classes: {name}')
        probabilities = model.predict_proba(frozen['vectorizer'].transform(vectors)) if rows else []
        if len(probabilities) != len(rows):
            raise ValueError(f'Identity prediction count mismatch: {name}')
        for row, values in zip(rows, probabilities):
            position = int(values.argmax())
            confidence = float(values[position])
            if not math.isfinite(confidence) or not 0 <= confidence <= 1:
                raise ValueError(f'Invalid identity model confidence: {name}')
            row['predictions'].append(dict(model=name, decision=str(model.classes_[position]), confidence=confidence))
        metrics[name] = {key: model_report[key] for key in (
            'total', 'correct', 'balanced_accuracy', 'thresholds', 'artifact', 'sha256'
        ) if key in model_report}

    result = dict(snapshot, scored=_timestamp(), model_scope=report['scope'], owner=report['owner'],
                  metrics=metrics, model_created=report.get('created'), owner_groups=report.get('groups'))
    _write_json(output, result)
    return result


def main():
    parser = ArgumentParser()
    parser.add_argument('action', choices=('capture', 'score'))
    parser.add_argument('--data', default=Path('data'), type=Path)
    parser.add_argument('--input', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'score':
        if args.input is None:
            parser.error('score requires --input')
        from mlhub_link import gate
        with gate("figures.identity", "evaluate", until_exit=True):
            report = score(args.data, args.input, args.output)
        print(f"Scored {len(report['rows'])} pairs, scope {report['model_scope']}", flush=True)
    else:
        report = capture(args.data, args.output)
        print(f"Captured {len(report['rows'])} pairs from {report['active_cases']} open cases", flush=True)


if __name__ == '__main__':
    main()
