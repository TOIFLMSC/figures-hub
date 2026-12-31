"""One signed category control covering both single listings and shared galleries."""
from contextlib import closing
from pathlib import Path
import random
import secrets
import sqlite3
from subprocess import CalledProcessError

import batch_review as batch
import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import family_category
import family_live_review
import nightly_review as nightly
import pending_family_resolution as pending
import storage
from domain import now


def family_proposal(row, modes):
    if row.get('scope') != 'pending-source-family' or row.get('previous') != 'pending':
        return None
    forecasts = row['forecasts']
    if len(forecasts) != 5 or {f['model'] for f in forecasts} != set(modes):
        return None
    scores = {}
    for forecast in forecasts:
        mode = modes[forecast['model']]
        expected = row['text_input'] if mode == 'text' else (
            row.get('fusion_input', row['input']) if forecast['model'].startswith('dinov2-fusion-') else row['input'])
        if (forecast['id'], forecast['cycle'], forecast['evidence'], forecast['media'], forecast['input']) != (
                row['id'], row['cycle'], row['evidence'], row['media'], expected):
            return None
        scores[mode] = forecast
    return batch.calibrated_proposal(scores, set(scores) - {'text'})


def valid_family(plan, item, folder):
    import nsfw_shadow
    row = item['row']
    return (plan.get('policy') == batch.CALIBRATED_POLICY and item['case_id'] == row['id']
            and item['decision'] == row['decision'] and not row.get('owner_category')
            and family_proposal(row, plan['models']) == (row['decision'], row['confidence'], row['method'])
            and nsfw_shadow.frame_guard(folder, row['forecasts'], row['decision'], row['files']))


def make_group(items, seed, group_id):
    """Freeze all proposals and expose only their reproducible owner sample."""
    selected = list(items)
    rng=random.Random(seed)
    rng.shuffle(selected)
    ids = [item['case_id'] for item in selected]
    if not ids or len(ids) > 200 or len(set(ids)) != len(ids):
        raise ValueError('Неверный состав контрольного пакета.')
    return dict(id=group_id, number=1, proposals=selected, sample=batch.control_ids(selected,rng), policy=batch.CALIBRATED_POLICY)


def family_rows(group):
    return [dict(item['row'], needs_review=True, pilot_group='1/1',
                 pilot_position=index, pilot_total=len(group['proposals']))
            for index, item in enumerate(group['proposals'], 1)
            if item['kind'] == 'family' and item['case_id'] in group['sample']]


def family_controls(c):
    """Identify older frozen rows by the signed nightly plan, without rewriting the journal."""
    return {row['id'] for plan in nightly.active_plans(c) if plan.get('policy') == batch.CALIBRATED_POLICY
            for group in plan['groups'] for row in family_rows(group)}


def journal(folder):
    path = Path(folder) / 'nsfw-retrained-audit.sqlite'
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=10)) as c:
        c.row_factory = sqlite3.Row
        c.execute('BEGIN')
        frozen = family_live_review.frozen_family_plan(c)
        return ({row['id']: row for row in frozen['rows']},
                {row['case_id']: dict(row) for row in c.execute('SELECT * FROM family_review_answers')})


def publish_sample(folder, plan):
    rows = family_rows(plan['groups'][0])
    if not rows:
        return
    frozen, _ = journal(folder)
    if all(row['id'] in frozen for row in rows):
        return
    import nsfw_retrained_audit as audit
    audit.configure()
    review = family_live_review.FamilyReview(audit.RetrainedAudit(folder))
    review.append_followup(dict(rows=[dict(row, blind_control=True) for row in rows],
                                created=plan['created'], dataset_captured=plan['category_captured']),
                           {row['id'] for row in rows})


def sample_state(c, group, folder, specs, identity_index):
    families = family_rows(group)
    ids = {row['id'] for row in families}
    solo = dict(proposals=[p for p in group['proposals'] if p['kind']=='nsfw'],
                sample=[cid for cid in group['sample'] if cid not in ids])
    state = batch.sample_state(c, solo, folder, specs, identity_index)
    if not families:
        return state
    frozen, answers = journal(folder)
    for expected in families:
        cid = expected['id']
        if cid not in frozen or any(frozen[cid].get(k) != v for k,v in expected.items()):
            state['stale'].append(cid)
            continue
        answer = answers.get(cid)
        if not answer:
            continue
        state['answered'] += 1
        if answer['decision'] != expected['decision']:
            state['wrong'].append(cid)
            continue
        applied = storage.meta(c, 'pending-family-application:'+cid, {})
        if not applied:
            state['waiting'].append(cid)
            continue
        owner = family_category.confirmed_owner(c, applied['family'])
        if (applied.get('source') != 'pending-family-review' or applied.get('decision') != expected['decision']
                or applied.get('input') != expected['input'] or not owner
                or owner.get('category') != expected['decision'] or owner.get('source') != 'pending-family-review'
                or owner.get('original_review', {}).get('id') != cid):
            state['stale'].append(cid)
    state['state'] = ('failed' if state['wrong'] else 'stale' if state['stale'] else
                      'passed' if state['answered'] == len(group['sample']) and not state['waiting'] else 'checking')
    return state


def tick(folder, plan):
    group = plan['groups'][0]
    key = 'review-batch-result:'+group['id']
    with nightly.reader(folder) as c:
        previous = storage.meta(c, key, {})
        family = family_rows(group)
        if family:family.sort(key=queue.ReviewPriorities(c).family)
    if previous.get('state') in nightly.TERMINAL:
        return
    publish_sample(folder, plan)
    if family:
        frozen, answers = journal(folder)
        for row in family:
            cid = row['id']
            if answers.get(cid, {}).get('decision') not in ('adult', 'excluded'):
                continue
            if cid not in frozen or any(frozen[cid].get(k) != v for k,v in row.items()):
                continue
            with nightly.reader(folder) as c:
                if storage.meta(c, 'pending-family-application:'+cid) or cid in previous.get('stale',[]):
                    continue
            try:
                with storage.db(folder/'personal.sqlite') as c:
                    pending.apply_saved_answer(c, folder, cid)
            except (ValueError, LookupError) as exc:
                with storage.db(folder/'personal.sqlite') as c:
                    result = batch.sample_state(c,group,folder,{
                        spec['id']:spec for spec in nightly.read_json(folder/'duplicate-review-current.json')['cases']})
                    prior=storage.meta(c,key,{})
                    result.update(state='failed' if result['wrong'] or prior.get('state')=='failed' else 'stale',
                                  stale=sorted(set(prior.get('stale',[])) | set(result['stale']) | {cid}),
                                  error=str(exc),observed_at=prior.get('observed_at') or now())
                    storage.remember(c,key,result)
                continue
    batch.configure_nightly_round(plan['id'])
    batch.tick(folder)
    with nightly.reader(folder) as c:
        result = storage.meta(c, key, {})
        if result.get('state') not in ('failed','stale'):
            return
        specs = {spec['id']:spec for spec in nightly.read_json(folder/'duplicate-review-current.json')['cases']}
        current = batch.sample_state(c,group,folder,specs)
        answered = {r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        if family:
            answered.update(answers)
        current['stale'] = sorted(set(current['stale']) | set(result['stale']))
        stale=set(current['stale'])
        if not set(group['sample']) <= answered | stale or set(current['waiting'])-stale:
            return
        latest = max((r[0] for r in c.execute(
            'SELECT updated FROM duplicate_review_answers WHERE case_id IN ('+
            ','.join('?' for _ in group['sample'])+')', group['sample'])), default='')
        if family:
            latest = max([latest, *(answers[cid]['updated'] for cid in group['sample'] if cid in answers)])
    workspace = folder/'nsfw-vision'
    state = nightly.read_json(workspace/'learning-refresh-state.json')
    if result['state']=='failed' and state.get('nsfw_trained_at','') < latest:
        return
    if result['state']=='stale' and nightly.read_json(workspace/'dataset.json')['captured'] <= result.get('observed_at',plan['category_captured']):
        return
    with storage.db(folder/'personal.sqlite') as c:
        if storage.meta(c,key,{}) == result:
            if result['state']=='failed':
                result.update(current)
            storage.remember(c,key,dict(result,state='rechecked',prior_state=result['state'],retrained_at=now()))
            state = nightly.registry(c)
            if result['state']=='failed':
                # A failed control cannot be recycled as a new vote for the same roster.
                # Let ordinary manual preflight handle the remainder until a new release.
                quarantine_remainder(state, plan, group)
            state['retry_category'] = group['id']
            storage.remember(c,nightly.REGISTRY,state)


def quarantine_remainder(state, plan, group):
    from mlhub_release import version
    blocked = state.setdefault('rejected_category', {})
    key = version(plan['models'])
    ids = set(blocked.get(key, []))
    for p in group['proposals']:
        if p['case_id'] not in group['sample']:
            ids.update(p['row']['review_ids'] if p['kind']=='family' else [p['review_id']])
    blocked[key] = sorted(ids)


def rejected_ids(c, models):
    from mlhub_release import version
    return set(nightly.registry(c).get('rejected_category', {}).get(version(models), []))


def ready_families(folder, report, modes):
    import nightly_family_forecasts as families
    import nsfw_visual_learning as visual
    import nsfw_shadow
    candidates=[]
    with nightly.reader(folder) as c:
        rejected = rejected_ids(c, modes)
    for row in report['rows']:
        if rejected.intersection(row['review_ids']):
            continue
        verdict=family_proposal(row,modes)
        if verdict and nsfw_shadow.frame_guard(folder,row['forecasts'],verdict[0],row['files']):
            candidates.append(dict(row,decision=verdict[0],confidence=verdict[1],method=verdict[2]))
    rows,outcomes=families.preflight(folder,candidates,calibrated=True)
    ready=dict(captured=report['dataset_captured'],rows=rows,preflight=outcomes)
    visual.atomic_json(folder/'nsfw-vision'/'calibrated-family-ready.json',ready)
    return ready


def refresh(folder):
    """Produce a new signed sample only after current galleries have been verified."""
    import nightly_family_forecasts as families
    import verified_source_family_link
    from background_python import run_python
    workspace=folder/'nsfw-vision'
    category=nightly.current_category_forecasts(folder)
    with nightly.reader(folder) as c:
        if nightly.registry(c).get('category_policy')!=batch.CALIBRATED_POLICY:
            return None
    snapshot=families.capture(folder)
    if verified_source_family_link.reconcile_before_scoring(folder,snapshot['rows']):
        snapshot=families.capture(folder)
    if snapshot['rows']:
        try:
            from review_inference_cache import cached_run
            cached_run(folder,lambda:run_python([str(workspace/'venv'/'Scripts'/'python.exe'),str(Path(__file__).with_name('nightly_family_forecasts.py')),
                        'score','--data',str(folder)]),family=True)
        except CalledProcessError:
            # A busy model must not hold up complete, independently verified galleries.
            families.register_unscored(folder,snapshot)
            raise
        report=families.report(folder)
        if report['dataset_captured']!=snapshot['captured']:
            raise ValueError('Снимок галерей изменился во время прогноза.')
        source=ready_families(folder,report,category['modes'])
    else:
        source=dict(captured=snapshot['captured'],rows=[])
    plan = prepare(folder,source=source,allow_empty=True)
    if snapshot['rows']:
        families.register_controls(folder,manual=True,report=report,ready_ids={row['id'] for row in source['rows']})
    return plan


def prepare(folder, *, seed=None,source=None,allow_empty=False):
    folder = Path(folder).resolve()
    workspace = folder/'nsfw-vision'
    category = nightly.current_category_forecasts(folder)
    if source is None:
        source = nightly.read_json(workspace/'calibrated-family-ready.json')
    manifest = nightly.read_json(folder/'duplicate-review-current.json')
    seed = secrets.randbits(64) if seed is None else seed
    plan_id = 'night-gallery-'+secrets.token_hex(6)
    db = folder/'personal.sqlite'
    with nightly.reader(folder) as c:
        c.execute('BEGIN')
        individual, _, counts = nightly.candidates(
            c, folder, manifest, {}, {'rows': [], 'model_scope': ''}, category, calibrated=True)
        _, blocked, _ = nightly.reserved(c)
        from nightly_family_forecasts import reserved_family_reviews
        used, reserved = reserved_family_reviews(folder)
        blocked.update(reserved)
        blocked.update(rejected_ids(c, category['modes']))
        family = []
        for row in source['rows']:
            if row['id'] in used or blocked.intersection(row['review_ids']):
                continue
            verdict = family_proposal(row, category['modes'])
            if not verdict or verdict[:2] != (row['decision'], row['confidence']):
                raise ValueError('Версия модели семейства изменилась. Обновите прогнозы.')
            row = dict(row, method=verdict[2])
            item = dict(kind='family', case_id=row['id'], decision=row['decision'], row=row)
            if not valid_family(dict(policy=batch.CALIBRATED_POLICY, models=category['modes']), item, folder):
                raise ValueError('Версия модели семейства изменилась. Обновите прогнозы.')
            if any(storage.get(c, 'nsfw_reviews', rid)['state'] != 'pending' for rid in row['review_ids']):
                continue
            family.append(item)
            blocked.update(row['review_ids'])
        individual = [x for x in individual if x['review_id'] not in blocked]
        if not individual and not family:
            if allow_empty:return None
            raise ValueError('Нет готовых карточек для сверки.')
        priorities=queue.ReviewPriorities(c)
        selected = sorted(individual + family,key=priorities.proposal)
        plans=[]
        for start in range(0,len(selected),200):
            identifier = plan_id if not start else 'night-gallery-'+secrets.token_hex(6)
            group = make_group(selected[start:start+200], seed+start, identifier+'-1')
            plans.append(dict(id=identifier, policy=batch.CALIBRATED_POLICY, seed=seed+start, created=now(),
                              models=category['modes'], category_captured=category['captured'],
                              family_captured=source['captured'], groups=[group], manual=counts))
    with storage.db(db) as c:
        state = nightly.registry(c)
        active, reserved, _ = nightly.reserved(c)
        used, family_reserved = reserved_family_reviews(folder)
        reserved.update(family_reserved)
        for item in selected:
            ids = item['row']['review_ids'] if item['kind']=='family' else [item['review_id']]
            if item['case_id'] in active or item['case_id'] in used or reserved.intersection(ids) or any(
                    storage.get(c, 'nsfw_reviews', rid)['state'] != 'pending' for rid in ids):
                raise ValueError('Состав очереди изменился во время подготовки.')
            if item['kind']=='family':
                pending.verify(c,folder,item['row'],automatic=True)
            reserved.update(ids)
        if set(nightly.read_json(workspace/'active-shadow-models.json')['models']) != set(category['modes']):
            raise ValueError('Состав моделей изменился во время подготовки.')
        if not state.get('anchors'):
            state['anchors'] = nightly.owner_anchors(c)
        for plan in plans:
            storage.remember(c, 'review-batch-plan:'+plan['id'],
                             dict(plan=plan, signature=pilot.pilot_signature(plan), authorized=True))
            state['plans'].append(plan['id'])
        state['category_policy'] = batch.CALIBRATED_POLICY
        state.pop('retry_category',None)
        storage.remember(c, nightly.REGISTRY, state)
    for plan in plans:
        publish_sample(folder, plan)
    return plans[0]
