"""Prospective comparison of pinned gallery ensembles on signed owner controls."""
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import logging
import math
from pathlib import Path
import tempfile

import category_contenders as pool
import mlhub_release as rel
import nsfw_visual_learning as visual

MINIMUM = 10
STATUS = 'category-comparison.json'
STATE = 'category-trial.json'
REV = ('cycle', 'evidence', 'media', 'input')
# The candidate already staged before prospective evaluation was introduced.
BOOTSTRAP = ('shadow-2759d374dd9ff412d5b6', 'shadow-f7255fb2672e60d33302')


def metrics(pairs):
    """One vote per connected group. Keys 0 and 1 mean ordinary and adult."""
    result = dict(samples=len(pairs), minimum=MINIMUM)
    for label, name in enumerate(('ordinary', 'adult')):
        subset = [p for p in pairs if p[0] == label]
        result[name] = len(subset)
        for index, side in enumerate(('previous', 'candidate'), 1):
            correct = sum((p[index] >= .5) == label for p in subset)
            if subset:
                result[side + '_' + name] = correct / len(subset)
                if label:
                    result[side + '_misses'] = len(subset) - correct
    if min(result['adult'], result['ordinary']) >= MINIMUM:
        for side in ('previous', 'candidate'):
            result[side] = (result[side + '_adult'] + result[side + '_ordinary']) / 2
    return result


def verdict(m):
    if min(m['adult'], m['ordinary']) < MINIMUM:
        return 'collecting'
    return ('passed' if m['candidate'] >= m['previous'] and
            m['candidate_misses'] <= m['previous_misses'] else 'rejected')


def stamp(root):
    st = (root / rel.ROSTER).stat()
    return [st.st_ino, st.st_mtime_ns]


def _start(info, active, revision, started):
    return dict(previous=active, candidate=info['key'], revision=revision,
                created=info['created'], started=started, entries={})


def _previous_progress(root, trial):
    """Import the old public summary for display only. A decision always uses fresh owner checks."""
    if not trial['entries'] or not (root / STATUS).exists():
        return None
    try:
        report = rel.read(root / STATUS)
        if (report['state'] != 'collecting' or report['incumbent'] != trial['previous']
                or report['challenger'] != trial['candidate']):
            return None
        m = report['metrics']
        counts = ('samples', 'adult', 'ordinary', 'minimum', 'predicted', 'pending',
                  'eligible', 'individual', 'families', 'members')
        if not all(type(m[key]) is int and m[key] >= 0 for key in counts):
            return None
        if (m['minimum'] != MINIMUM or m['samples'] != m['adult'] + m['ordinary']
                or not m['samples'] <= m['predicted'] <= len(trial['entries'])
                or min(m['adult'], m['ordinary']) >= MINIMUM):
            return None
        progress = {key: m[key] for key in counts}
        for side in ('previous', 'candidate'):
            for label in ('adult', 'ordinary'):
                if m[label]:
                    key = side + '_' + label
                    if type(m[key]) not in (int, float) or not 0 <= m[key] <= 1:
                        return None
                    progress[key] = m[key]
            if m['adult']:
                key = side + '_misses'
                if type(m[key]) is not int or not 0 <= m[key] <= m['adult']:
                    return None
                progress[key] = m[key]
        return dict(progress, first_answer=None, last_answer=None, answer_days={})
    except (OSError, TypeError, KeyError, ValueError):
        return None


def begin(root):
    """Keep the old ledger as the first slot and fill vacancies under the release lock."""
    from domain import MOSCOW, now
    with rel.lock(root, 'publish'):
        active = rel.active(root)
        if not active:
            return None
        revision = stamp(root)
        trial = rel.read(root / STATE) if (root / STATE).exists() else None
        changed = False
        if trial:
            final = trial.get('final')
            if final and (final['challenger'] == active or final['state'] == 'rejected'):
                persist_final(root, trial)
            if trial['previous'] != active or trial['revision'] != revision or trial.get('closed'):
                if not trial.get('closed'):
                    trial['closed'] = 'superseded'
                    rel.save(root / STATE, trial)
                trial = None
            else:
                # A failed roster write leaves a proposal, never permission to replay it.
                changed = trial.pop('final', None) is not None
                if 'last_metrics' not in trial:
                    previous = _previous_progress(root, trial)
                    if previous is not None:
                        trial['last_metrics'] = previous
                        changed = True
                if 'started' not in trial:
                    changed = True
                    trial['started'] = datetime.fromtimestamp(trial['created'], MOSCOW).isoformat()
        choices = pool.options(root, active, revision, trial, BOOTSTRAP)
        if not trial:
            if not choices:
                return None
            trial = _start(choices.pop(0), active, revision, now())
            changed = True
        if choices:
            trial.setdefault('others', []).extend(_start(info, active, revision, now()) for info in choices)
        if changed or choices:
            rel.save(root / STATE, trial)
        return trial


def _catalog(root, names):
    # Separate slice to avoid evicting the live prediction cache.
    catalog = root / rel.MANIFEST
    stat = catalog.stat()
    key = [stat.st_ino, stat.st_size, stat.st_mtime_ns, sorted(names)]
    path = root / 'comparison-index.json'
    cached = rel.read(path) if path.exists() else {}
    if cached.get('stamp') == key:
        return cached['records']
    records = rel.selected(root, names)
    rel.save(path, dict(stamp=key, records=records))
    return records


def _release(root, key):
    info = rel.read(root / rel.HISTORY / (key + '.json'))
    ids = info['roster']['models']
    if (info['key'] != key or len(ids) != 5 or len(set(ids)) != 5 or rel.version(ids) != key):
        raise ValueError('Invalid paired ensemble')
    return info


def _pair(root, trial, infos, records):
    models = []
    scope = {k: set() for k in ('key', 'characters', 'files', 'families')}
    for side in ('previous', 'candidate'):
        info = infos[trial[side]]
        ids = info['roster']['models']
        if rel.heads(root, ids, records) != info['checks']:
            raise ValueError('Invalid paired ensemble')
        models.append(ids)
        for name in ids:
            for field in scope:
                scope[field].update(records[name]['scope'][field])
    checks = [infos[trial[side]]['checks'] for side in ('previous', 'candidate')]
    if trial.setdefault('checks', checks) != checks:
        raise ValueError('Changed pinned ensemble')
    return models, scope


def ensembles(root, trial):
    infos = {trial[side]: _release(root, trial[side]) for side in ('previous', 'candidate')}
    names = {name for info in infos.values() for name in info['roster']['models']}
    return _pair(root, trial, infos, _catalog(root, names))


def _material(root, trial):
    """Read one catalogue slice for all slots. A damaged challenger cannot veto its peers."""
    infos = {trial['previous']: _release(root, trial['previous'])}
    for pair in pool.members(trial):
        try:
            infos[pair['candidate']] = _release(root, pair['candidate'])
        except pool.DEFERRED:
            logging.warning('Category release unavailable')
    names = {name for info in infos.values() for name in info['roster']['models']}
    records = _catalog(root, names)
    result = {}
    for pair in pool.members(trial):
        try:
            result[pair['candidate']] = _pair(root, pair, infos, records)
        except pool.DEFERRED:
            logging.warning('Category release validation deferred')
    return result


def evidence(row):
    return {k: row[k] for k in ('id', 'key', *REV, 'text_input', 'files', 'families',
            'characters', 'review_ids', 'member_keys', 'fusion_input') if k in row}


def token(row):
    return hashlib.sha256(json.dumps(evidence(row), sort_keys=True).encode()).hexdigest()


def _connected(data, rows, reviews):
    """Build the same graph for every pair, including rows frozen by just one challenger."""
    import albums
    import nsfw_review_learning as learning
    raw_groups = learning.groups(list(reviews.values()))
    linked = []
    links = {}
    unsafe = set()
    for key, r in rows.items():
        ids = r.get('review_ids', [r['id']])
        groups = {raw_groups[i] for i in ids if i in raw_groups}
        keys = {r['key'], *r.get('member_keys', []), *(reviews[i]['key'] for i in ids if i in reviews)}
        families = set(r['families']) | {reviews[i]['family_category'] for i in ids
                                         if i in reviews and reviews[i].get('family_category')}
        if not ids or not set(ids) <= reviews.keys():
            unsafe.add(key)
        links[key] = groups, keys, families
        aliases = [*('r:'+str(i) for i in groups), *('k:'+str(k) for k in keys)]
        linked.append(dict(r, id=key, families=[*families, *aliases]))
    prints = {}
    for name in {f for r in linked for f in r['files']}:
        payload = albums.cached(data, name)
        prints[name] = (albums.stored_fingerprint(data, name) or albums.fingerprint(payload)) if payload else None
    components = visual.connected_groups(linked, {k:k for k in rows}, prints, albums.same_fingerprint)
    return raw_groups, links, unsafe, prints, components


def independent(data, rows, scope, reviews, graph=None):
    """Exclude entire components touching either training set, separately for each pair."""
    import albums
    if not rows:
        return {}
    if graph is None:
        graph = {}
    if 'connected' not in graph:
        graph['connected'] = _connected(data, rows, reviews)
    raw_groups, links, unsafe, prints, components = graph['connected']
    blocked = {raw_groups[rid] for rid, r in reviews.items() if r['key'] in scope['key']
               or 'F-'+str(r.get('family_category')) in scope['key']}
    old = [albums.stored_fingerprint(data, f) or albums.file_fingerprint(data, f) for f in scope['files']]
    if not all(old):
        raise ValueError('Unable to verify the training gallery')
    seen = {name for name, fp in prints.items() if not fp or any(albums.same_fingerprint(fp, other) for other in old)}
    prohibited = {components[k] for k in unsafe}
    for key, (groups, keys, families) in links.items():
        row = rows[key]
        if (groups & blocked or keys & scope['key'] or families & scope['families']
                or seen.intersection(row['files']) or visual.is_familiar(row, scope)):
            prohibited.add(components[key])
    return {k:g for k,g in components.items() if g not in prohibited}


def infer(data, work):
    """Run in the vision environment. Never write into the working forecast files."""
    from mlhub_link import configured, gate
    if configured('figures') is None:
        raise RuntimeError('Figures ML Hub admission required')
    source = work/'input.json'
    payload = rel.read(source)
    ids = set().union(*payload['models'])
    with gate('figures.category', 'inference', version=rel.version(ids), until_exit=True, wait=False):
        visual.predict_pending(source, data/'nsfw-vision', data, output=work/'scores.json',
                               model_ids=ids, require_gallery=True)
        # predict_pending can score a partial bag. Reject it for validation.
        import numpy as np
        for encoder, config in visual.ENCODERS.items():
            with np.load(data/'nsfw-vision'/(encoder+'-embeddings.npz'), allow_pickle=False) as cache:
                if str(cache['model']) != config['sha']:
                    raise ValueError('Gallery encoder changed')
                available = set(cache['names'].tolist())
                if any(not set(r['files']) <= available for r in visual.model_rows(data,payload['rows'],build=True)):
                    raise ValueError('Incomplete paired gallery')


def forecast(data, rows, models):
    from background_python import run_python
    from review_inference_cache import complete
    root = data/'nsfw-vision'
    with tempfile.TemporaryDirectory(prefix='paired-', dir=root) as temp:
        work = Path(temp)
        rel.save(work/'input.json', dict(rows=rows, models=models))
        run_python([str(root/'venv'/'Scripts'/'python.exe'), str(Path(__file__).resolve()), str(data), str(work)])
        scores = rel.read(work/'scores.json')
    if not complete(rows, set().union(*models), scores):
        raise ValueError('Incomplete paired predictions')
    result = defaultdict(dict)
    for p in scores:
        if p['familiar'] or not 0 <= p['score'] <= 1 or not math.isfinite(p['score']):
            raise ValueError('Ineligible paired prediction')
        result[p['id']][p['model']] = p['score']
    return {rid:[sum(s[m] for m in ids)/len(ids) for ids in models] for rid,s in result.items()}


def controls(c, trial, models):
    """Only the frozen random audit is eligible, never the targeted disagreement queue."""
    import nightly_review as nightly
    import batch_review as batch
    result = {}
    for plan in nightly.active_plans(c):
        if plan.get('policy') != batch.CALIBRATED_POLICY or set(plan['models']) != set(models[0]):
            continue
        if datetime.fromisoformat(plan['created']).timestamp() < trial['created']:
            continue
        for group in plan['groups']:
            for p in group['proposals']:
                if p['case_id'] in group['sample'] and p['kind'] in ('nsfw', 'family'):
                    result[p['case_id']] = p
    return result


def later(answer, entry):
    # Answer timestamps have one-second resolution. A tie is not proof of ordering.
    return bool(answer and answer['decision'] in visual.LABELS and
                datetime.fromisoformat(answer['updated']) > datetime.fromisoformat(entry['at']))


def votes(c, data, trial, selected, reviews, dates=None):
    import batch_review as batch
    import calibrated_review
    import nsfw_policy
    import nsfw_shadow
    import storage
    import family_category
    import duplicate_review_queue as queue
    lookup = {(e['row']['id'], *(e['row'][f] for f in REV)):k for k,e in trial['entries'].items()}
    results = {}
    journal = identities = inventory = None
    for cid, item in selected.items():
        if item['kind'] == 'family':
            r = item['row']
            k = token(r)
            if k not in trial['entries']:
                continue
            if journal is None:
                journal = calibrated_review.journal(data)
            frozen, answers = journal
            ans = answers.get(cid)
            if not later(ans, trial['entries'][k]) or cid not in frozen or token(frozen[cid]) != k:
                continue
            applied = storage.meta(c, 'pending-family-application:'+cid, {})
            if (applied.get('source') != 'pending-family-review' or applied.get('input') != r['input']
                    or applied.get('decision') != ans['decision']):
                continue
            if inventory is None:
                inventory = family_category._source_inventory(c)
            owner = family_category.confirmed_owner(c, applied['family'],inventory)
            original = owner.get('original_review', {})
            if (owner.get('category') != ans['decision'] or owner.get('source') != 'pending-family-review'
                    or owner.get('ordinary_only') or any(original.get(f) != r.get(f)
                    for f in ('id','input','text_input','media','evidence','files','review_ids'))):
                continue
        else:
            rid = item['review_id']
            k = lookup.get((rid, *(item[f] for f in REV)))
            if not k or rid not in reviews:
                continue
            ans = c.execute("""SELECT a.* FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d
                ON a.case_id=d.case_id WHERE a.case_id=? AND d.case_id IS NULL AND a.status='applied'""", (cid,)).fetchone()
            if not later(ans, trial['entries'][k]):
                continue
            row = reviews[rid]
            feedback = storage.meta(c,'nsfw:feedback:'+item['key'],{}) or {}
            if identities is None:
                identities = nsfw_shadow.source_identities(c)
            if (row['key'] != item['key'] or row.get('decision_origin') != 'owner'
                    or row['state'] != ans['decision'] or feedback.get('decision') != ans['decision']
                    or feedback.get('sale_unverified') or feedback.get('review_invalidated')
                    or queue.nsfw_evidence(row) != item['evidence']
                    or nsfw_shadow.text_revision(row) != trial['entries'][k]['row']['text_input']
                    or not batch.owner_review_media_matches(c,row,data,identities,item['media'])
                    or sorted({nsfw_policy.model_signature(c,d) for d in row.get('items',[row['item']])})
                        != item['source_signatures']):
                continue
            if item.get('independent_sample'):
                import category_sample
                if not category_sample.confirmed(c, data, item, trial['entries'][k], row, ans):
                    continue
        results[k] = visual.LABELS[ans['decision']]
        if dates is not None:
            dates[k] = ans['updated']
    return results


def tally(entries, groups, labels):
    first = pool.first(entries, groups, labels)
    return metrics([(labels[k], *entries[k]['scores']) for k in first.values()])


def pending_rows(root, selected):
    pending = {r['id']:r for r in rel.read(root/'dataset.json')['rows'] if r['origin']=='pending'}
    families = root/'nightly-family-candidates.json'
    candidates = rel.read(families)['rows'] if families.exists() else []
    # Reserved families disappear from the next capture but the signed sample stays valid.
    indexed = {r['id']:r for r in candidates}
    indexed.update({p['row']['id']:p['row'] for p in selected.values() if p['kind']=='family'})
    combined = [r for r in indexed.values() if r['files'] and set(r['review_ids']) <= pending.keys()]
    singles = [r for r in pending.values() if r['files']]
    return singles + combined, dict(pending=len(pending), individual=len(singles),
                                    families=len(combined), members=len({rid for r in combined for rid in r['review_ids']}))


def _archive(root, status):
    for report in status.get('contenders', [status]):
        if report['state'] in ('passed', 'rejected'):
            path = root / rel.HISTORY / ('trial-' + report['challenger'] + '.json')
            if not path.exists():
                rel.save(path, report)


def persist_final(root, trial):
    status = trial['final']
    if not trial.get('closed'):
        trial['closed'] = status['state']
        rel.save(root / STATE, trial)
    _archive(root, status)
    if not (root / STATUS).exists() or rel.read(root / STATUS) != status:
        rel.save(root / STATUS, status)


def _controls(c, pair, models):
    import category_sample
    selected = controls(c, pair, models)
    for cid, item in category_sample.controls(c, pair, models).items():
        if cid in selected or not item.get('independent_sample'):
            raise ValueError('Conflicting category controls')
        selected[cid] = item
    return selected


def _prepare(data, root, trial, material):
    import nightly_review as nightly
    import storage
    runs = [pool.Run(pair) for pair in pool.members(trial)]
    selected = {}
    with nightly.reader(data) as c:
        c.execute('BEGIN')
        reviews = {r['id']: r for r in storage.rows(c, 'nsfw_reviews')}
        for run in runs:
            if run.pair['candidate'] in material:
                run.models = material[run.pair['candidate']][0]
                selected.update(_controls(c, run.pair, run.models))
    rows, coverage = pending_rows(root, selected)
    queue = {token(r): r for r in rows}
    all_rows = {k: v['row'] for run in runs for k, v in run.entries.items()}
    all_rows.update(queue)
    pending = {k: r for k, r in queue.items()
               if all(rid in reviews and reviews[rid]['state'] == 'pending'
                      for rid in r.get('review_ids', [r['id']]))}
    graph = {}
    review_ids = {k: r.get('review_ids', [r['id']]) for k, r in all_rows.items() if 'id' in r}
    for run in runs:
        run.review_ids = review_ids
        if not run.models:
            run.reason = 'validation_deferred'
            continue
        try:
            scope = material[run.pair['candidate']][1]
            run.groups = independent(data, all_rows, scope, reviews, graph)
        except pool.DEFERRED:
            run.reason = 'validation_deferred'
            logging.warning('Category training scope unavailable')
            continue
        run.fresh = {k: r for k, r in pending.items() if k in run.groups and k not in run.entries}
    return runs, reviews, coverage, pending.keys()


def _reports(runs, coverage, pending, updated):
    shared = pool.shared_metrics(runs, metrics)
    reports = []
    for run in runs:
        pair = run.pair
        voted = pool.first(run.entries, run.groups, run.labels)
        eligible = {run.groups[k] for k in pending if k in run.groups} - voted.keys()
        m = tally(run.entries, run.groups, run.labels)
        m.update(coverage, predicted=len(run.entries), eligible=len(eligible))
        m.update(pool.answer_dates(voted.values(), run.labels, run.dates))
        m['common'] = shared[pair['candidate']]
        state = verdict(m)
        if run.reason == 'validation_deferred' and 'last_metrics' in pair:
            # Preserve the last verified progress while the weights or gallery are unavailable.
            m = dict(pair['last_metrics'], common=metrics([]))
            state = 'collecting'
        else:
            pair['last_metrics'] = m
        report = dict(incumbent=pair['previous'], challenger=pair['candidate'], state=state,
                      metrics=m, started=pair['started'], updated=updated)
        if run.reason:
            report['reason'] = run.reason
        reports.append(report)
    return reports


def _sample(c, data, runs, reports, selected, live):
    import category_sample
    waiting = [run for run, report in zip(runs, reports, strict=True) if report['state'] == 'collecting']
    if not waiting:
        category_sample.clear(c)
        return
    reserved = {rid for rid, row in live.items() if row['state'] != 'pending'}
    for item in selected.values():
        if item.get('independent_sample'):
            continue
        if item['kind'] == 'family':
            reserved.update(item['row']['review_ids'])
        else:
            reserved.add(item['review_id'])
    _, open_ids = category_sample.reserved(c)
    available = []
    keep = set()
    priority = []
    for run in waiting:
        if run.reason == 'validation_deferred':
            continue
        voted = pool.first(run.entries, run.groups, run.labels)
        free = set()
        held = set()
        for k in run.entries.keys() & run.groups.keys():
            row = run.entries[k]['row']
            rid = row['id']
            if (run.groups[k] in voted or row.get('review_ids') or rid in reserved
                    or rid not in live or live[rid]['state'] != 'pending'):
                continue
            keep.add(k)
            if rid in open_ids:
                held.add(run.groups[k])
            else:
                free.add(k)
        available.append(free)
        m = run.pair['last_metrics']
        deficit = (MINIMUM - min(MINIMUM, m['ordinary'])) + (MINIMUM - min(MINIMUM, m['adult']))
        if free or held:
            priority.append((bool(free) and len(held) < deficit, run))
    if not any(run.reason == 'validation_deferred' for run in waiting):
        category_sample.prune(c, keep)
    if not priority:
        return
    # A slot may have no suitable cards after the class, manual queue and gallery checks.
    preferred = set.intersection(*available)
    for _, run in sorted(priority, key=lambda item: item[0], reverse=True):
        category_sample.sync(c, data, run.pair, run.groups, run.labels, minimum=MINIMUM,
                             preferred=preferred, models=run.models, reserved=reserved,
                             review_ids=run.review_ids)
        if len(category_sample.reserved(c)[0]) >= category_sample.MAX_OPEN:
            break


def _commit(root, trial, runs, reports, winner):
    """One durable decision before changing the roster. Recover a missing summary on restart."""
    if winner:
        for report in reports:
            if report is not winner and report['state'] == 'collecting':
                report['state'] = 'superseded'
        current = winner
    else:
        current = next((report for report in reports if report['state'] == 'collecting'), reports[0])
    status = dict(current, contenders=reports)
    if current['state'] == 'collecting':
        survivors = [run.pair for run, report in zip(runs, reports, strict=True)
                     if report['state'] == 'collecting']
        active = dict(survivors[0], others=survivors[1:])
        _archive(root, status)
        rel.save(root / STATE, active)
        rel.save(root / STATUS, status)
    else:
        trial['final'] = status
        rel.save(root / STATE, trial)
        if winner:
            target = _release(root, winner['challenger'])['roster']
            rel.save(root / rel.ROSTER, target)
        persist_final(root, trial)
    return status


def finish(data, trial, runs, material, reviews, coverage, pending):
    """Validate the pinned release outside the short SQLite write barrier."""
    import category_sample
    import storage
    from domain import now
    root = data / 'nsfw-vision'
    with rel.lock(root, 'publish'):
        if stamp(root) != trial['revision'] or rel.active(root) != trial['previous']:
            return
        current = _material(root, trial)
        for run in runs:
            key = run.pair['candidate']
            if material.get(key) != current.get(key):
                # A changed head after inference invalidates only its own new forecasts.
                for token_key in run.fresh:
                    run.entries.pop(token_key, None)
                run.reason = 'validation_deferred'
                run.groups = {}
        # Forecasts are useful even when a concurrent owner answer invalidates this pass.
        rel.save(root / STATE, trial)
        with storage.db(data / 'personal.sqlite') as c:
            live = {r['id']: r for r in storage.rows(c, 'nsfw_reviews')}
            if live != reviews:
                return
            selected = {}
            for run in runs:
                if run.reason == 'validation_deferred':
                    continue
                controls_for_pair = _controls(c, run.pair, run.models)
                selected.update(controls_for_pair)
                run.labels = votes(c, data, run.pair, controls_for_pair, live, run.dates)
            reports = _reports(runs, coverage, pending, now())
            winner = pool.winner(runs, reports, metrics)
            if winner:
                category_sample.clear(c)
            else:
                _sample(c, data, runs, reports, selected, live)
            return _commit(root, trial, runs, reports, winner)


def check(data):
    """Run in the application worker without consuming the owner queue."""
    import category_sample
    import storage
    from domain import now
    root = data / 'nsfw-vision'
    with rel.lock(root, 'comparison'):
        trial = begin(root)
        if not trial:
            with storage.db(data / 'personal.sqlite') as c:
                category_sample.clear(c)
            return
        material = _material(root, trial)
        runs, reviews, coverage, pending = _prepare(data, root, trial, material)
        pool.freeze(data, runs, forecast, evidence, now)
        return finish(data, trial, runs, material, reviews, coverage, pending)


if __name__ == '__main__':
    import sys
    infer(Path(sys.argv[1]), Path(sys.argv[2]))
