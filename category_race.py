"""Prospective comparison of two pinned gallery ensembles on signed owner controls."""
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import logging
import math
from pathlib import Path
import subprocess
import tempfile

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


def begin(root):
    """Never repoint a running comparison or undo a manual selection."""
    with rel.lock(root, 'publish'):
        active = rel.active(root)
        if not active:
            return None
        revision = stamp(root)
        if (root / STATE).exists():
            trial = rel.read(root / STATE)
            if trial.get('final') and (trial['candidate'] == active or trial['final']['state'] == 'rejected'):
                persist_final(root,trial)
            if trial['previous'] == active and trial['revision'] == revision and not trial.get('closed'):
                return trial
            if not trial.get('closed'):
                trial['closed'] = 'superseded'
                rel.save(root / STATE, trial)
            floor = trial['created']
        else:
            floor = -1
        options = []
        for path in (root / rel.HISTORY).glob('shadow-*.json'):
            info = rel.read(path)
            if info['baseline'] or info['key'] == active or info['created'] <= floor:
                continue
            m = info['metrics']
            if m.get('against') != active or m.get('revision') != revision:
                if (floor != -1 or (active, info['key']) != BOOTSTRAP or
                        revision[1] > path.stat().st_mtime_ns):
                    continue
            if m.get('regression_failed'):
                continue
            options.append(info)
        if not options:
            return None
        info = max(options, key=lambda r: r['created'])
        trial = dict(previous=active, candidate=info['key'], revision=revision,
                     created=info['created'], entries={})
        rel.save(root / STATE, trial)
        return trial


def ensembles(root, trial):
    infos = [rel.read(root / rel.HISTORY / (trial[s] + '.json')) for s in ('previous', 'candidate')]
    models = [info['roster']['models'] for info in infos]
    names = set().union(*models)
    # Separate slice to avoid evicting the live prediction cache.
    catalog = root / rel.MANIFEST
    stat = catalog.stat()
    key = [stat.st_ino, stat.st_size, stat.st_mtime_ns, sorted(names)]
    path = root / 'comparison-index.json'
    cached = rel.read(path) if path.exists() else {}
    if cached.get('stamp') == key:
        records = cached['records']
    else:
        records = rel.selected(root, names)
        rel.save(path, dict(stamp=key, records=records))
    for side, info, ids in zip(('previous','candidate'), infos, models, strict=True):
        if (len(set(ids)) != 5 or len(ids) != 5 or rel.version(ids) != trial[side] or
                rel.heads(root, ids, records) != info['checks']):
            raise ValueError('Invalid paired ensemble')
    scope = {k: set() for k in ('key', 'characters', 'files', 'families')}
    for record in records.values():
        for k in scope:
            scope[k].update(record['scope'][k])
    return models, scope


def evidence(row):
    return {k: row[k] for k in ('id', 'key', *REV, 'text_input', 'files', 'families',
            'characters', 'review_ids', 'member_keys', 'fusion_input') if k in row}


def token(row):
    return hashlib.sha256(json.dumps(evidence(row), sort_keys=True).encode()).hexdigest()


def independent(data, rows, scope, reviews):
    """Keep relatives, shared sources and near duplicates together, including training neighbours."""
    import albums
    import nsfw_review_learning as learning
    if not rows:
        return {}
    raw_groups = learning.groups(list(reviews.values()))
    blocked = {raw_groups[rid] for rid, r in reviews.items() if r['key'] in scope['key']}
    blocked.update(raw_groups[rid] for rid, r in reviews.items() if 'F-'+str(r.get('family_category')) in scope['key'])
    linked = []
    unsafe = set()
    for key, r in rows.items():
        ids = r.get('review_ids', [r['id']])
        groups = {raw_groups[i] for i in ids if i in raw_groups}
        keys = {r['key'], *r.get('member_keys', []), *(reviews[i]['key'] for i in ids if i in reviews)}
        families = set(r['families']) | {reviews[i]['family_category'] for i in ids
                                         if i in reviews and reviews[i].get('family_category')}
        if (not ids or not set(ids) <= reviews.keys() or groups & blocked or keys & scope['key']
                or families & scope['families'] or visual.is_familiar(r, scope)):
            unsafe.add(key)
        links = [*('r:'+str(i) for i in groups), *('k:'+str(k) for k in keys)]
        linked.append(dict(r, id=key, families=[*families, *links]))
    # Compare each distinct candidate frame against the union of both training scopes.
    old = [albums.stored_fingerprint(data, f) or albums.file_fingerprint(data, f) for f in scope['files']]
    if not all(old):
        raise ValueError('Unable to verify the training gallery')
    prints = {}
    seen = set()
    for name in {f for r in linked for f in r['files']}:
        payload = albums.cached(data, name)
        fp = (albums.stored_fingerprint(data, name) or albums.fingerprint(payload)) if payload else None
        if not fp or any(albums.same_fingerprint(fp, other) for other in old):
            seen.add(name)
        prints[name] = fp
    unsafe.update(r['id'] for r in linked if seen.intersection(r['files']))
    components = visual.connected_groups(linked, {k:k for k in rows}, prints, albums.same_fingerprint)
    prohibited = {components[k] for k in unsafe}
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


def votes(c, data, trial, selected, reviews):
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
        results[k] = visual.LABELS[ans['decision']]
    return results


def tally(entries, groups, labels):
    # Choose the earliest frozen forecast without inspecting its outcome.
    first = {}
    for k in sorted(labels, key=lambda key: (entries[key]['at'], key)):
        if k in groups:
            first.setdefault(groups[k], k)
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


def persist_final(root, trial):
    status = trial['final']
    if not trial.get('closed'):
        trial['closed'] = status['state']
        rel.save(root / STATE,trial)
    archive = root / rel.HISTORY / ('trial-'+trial['candidate']+'.json')
    if not archive.exists():
        rel.save(archive,status)
    if not (root / STATUS).exists() or rel.read(root / STATUS) != status:
        rel.save(root / STATUS,status)


def finish(data, trial, models, status, reviews, labels):
    """Pin the release under the same lock as manual rollback, before taking a short DB barrier."""
    import storage
    root = data/'nsfw-vision'
    with rel.lock(root, 'publish'):
        if stamp(root) != trial['revision'] or rel.active(root) != trial['previous']:
            return False
        # Recheck all weights and the catalogue stamp outside the SQLite transaction.
        if ensembles(root,trial)[0] != models:
            return False
        target = rel.read(root / rel.HISTORY / (trial['candidate']+'.json'))['roster']
        if target['models'] != models[1]:
            return False
        with storage.db(data/'personal.sqlite') as c:
            live = {r['id']:r for r in storage.rows(c,'nsfw_reviews')}
            if live != reviews or votes(c,data,trial,controls(c,trial,models),live) != labels:
                return False
            trial['final'] = status
            rel.save(root / STATE, trial)
            if status['state'] == 'passed':
                rel.save(root / rel.ROSTER, target)
            persist_final(root, trial)
        return True


def check(data):
    """Run in the application worker without consuming the owner queue."""
    import storage
    import nightly_review as nightly
    from domain import now
    root = data/'nsfw-vision'
    with rel.lock(root, 'comparison'):
        trial = begin(root)
        if not trial:
            return
        models,scope = ensembles(root,trial)
        with nightly.reader(data) as c:
            c.execute('BEGIN')
            reviews = {r['id']:r for r in storage.rows(c,'nsfw_reviews')}
            selected = controls(c,trial,models)
        rows,coverage = pending_rows(root, selected)
        entries = trial['entries']
        queue = {token(r):r for r in rows}
        all_rows = {**{k:v['row'] for k,v in entries.items()}, **queue}
        groups = independent(data, all_rows, scope, reviews)
        fresh = {k:r for k,r in queue.items() if k in groups and k not in entries and
                 all(reviews[rid]['state']=='pending' for rid in r.get('review_ids',[r['id']]))}
        if fresh:
            try:
                forecasts = forecast(data, list(fresh.values()), models)
            except (OSError, subprocess.CalledProcessError, ValueError):
                logging.exception('New paired forecasts deferred')
            else:
                at = now()
                for k,r in fresh.items():
                    entries[k] = dict(row=evidence(r), scores=forecasts[r['id']], at=at)
                rel.save(root / STATE, trial)
        with nightly.reader(data) as c:
            c.execute('BEGIN')
            live = {r['id']:r for r in storage.rows(c,'nsfw_reviews')}
            if live != reviews:
                return  # Next pass rebuilds groups after a concurrent answer or merge.
            labels = votes(c,data,trial,controls(c,trial,models),live)
            m = tally(entries, groups, labels)
        m.update(coverage, eligible=len({groups[k] for k in queue if k in groups}), predicted=len(entries))
        outcome = verdict(m)
        status = dict(incumbent=trial['previous'], challenger=trial['candidate'], state=outcome,
                      metrics=m, updated=now())
        if outcome != 'collecting':
            if not finish(data, trial, models, status, reviews, labels):
                return
        elif stamp(root) == trial['revision']:
            rel.save(root / STATUS,status)
        return status


if __name__ == '__main__':
    import sys
    infer(Path(sys.argv[1]), Path(sys.argv[2]))
