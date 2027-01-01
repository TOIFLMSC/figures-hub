"""Live, frozen control samples and model-versioned rechecks of failed packages."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path
import json
import re
import secrets
import sqlite3
import subprocess
import sys
import time

from background_python import run_python
import batch_review as batch
import duplicate_review_queue as queue
import duplicate_review_pilot as pilot
import identity_merge
import manual_review
import night_identity_forecasts as identity_forecasts
import nsfw_policy
import nsfw_shadow
import review_priority
import storage as storage
from domain import digest, now


REGISTRY='night-review:registry'
CONTROL='nightly-review-control.html'
STATUS='nightly-review-status.json'
IDENTITY_CANDIDATES='nightly-identity-candidates.json'
IDENTITY_PREDICTIONS='nightly-identity-predictions.json'
TERMINAL={'applied','manual-complete','rechecked'}


def read_json(path):
    return json.loads(Path(path).read_text('utf-8'))


def reader(data):
    connection=sqlite3.connect((data/'personal.sqlite').resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
    connection.row_factory=sqlite3.Row
    return closing(connection)


def registry(c):
    return storage.meta(c,REGISTRY,{'plans':[]})


def owner_anchors(c):
    labels={r['case_id']:r['decision'] for r in c.execute('''SELECT a.case_id,a.decision FROM duplicate_review_answers a
        LEFT JOIN duplicate_review_derived d ON d.case_id=a.case_id WHERE a.status='applied' AND d.case_id IS NULL''')}
    labels.update({r[0]:json.loads(r[1]).get('decision') for r in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'nsfw:feedback:%'")})
    labels.update({r[0]:json.loads(r[1]).get('category') for r in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'family-category-owner:%'")
                   if json.loads(r[1]).get('source') not in ('pending-family-batch','verified-model-link','verified-seller-version')})
    return labels


def fresh_identity(data, groups=None):
    workspace=data/'nsfw-vision'
    candidate_path=workspace/IDENTITY_CANDIDATES
    predictions=workspace/IDENTITY_PREDICTIONS
    snapshot=identity_forecasts.capture(data,candidate_path,groups=groups)
    def run():
        run_python([str(workspace/'venv'/'Scripts'/'python.exe'),str(Path(__file__).with_name('night_identity_forecasts.py')),
                        'score','--data',str(data),'--input',str(candidate_path),'--output',str(predictions)])
    result,reused=identity_forecasts.reuse_or_score(snapshot,workspace,predictions,run)
    return dict(result,reused=reused)


def update_regression(data):
    workspace=data/'nsfw-vision';path=workspace/'nightly-owner-regression.json'
    current_scope=read_json(workspace/'auto-identity-learning-report.json')['scope']
    roster=sorted(read_json(workspace/'active-shadow-models.json')['models'])
    previous=read_json(path) if path.exists() else {}
    if previous.get('schema')!=2 or previous.get('identity_scope')!=current_scope or previous.get('category_roster')!=roster:
        run_python([str(workspace/'venv'/'Scripts'/'python.exe'),str(Path(__file__).with_name('nightly_regression.py')),
                        '--data',str(data)])
    report=read_json(path)
    return dict(captured=report['captured'],category_owners=report['category_owners'],unavailable_category_images=report['unavailable_category_images'],
                category={name:{key:value for key,value in result.items() if key!='outcomes' and key!='regressions'}|{'regressions':len(result['regressions'])}
                          for name,result in report['category'].items()},
                identity={name:{key:value for key,value in result.items() if key!='outcomes' and key!='regressions'}|{'regressions':len(result['regressions'])}
                          for name,result in report['identity'].items()})


def current_category_forecasts(data):
    workspace=data/'nsfw-vision'
    roster=read_json(workspace/'active-shadow-models.json')['models']
    modes={model:('text' if model.startswith('text-') else f'visual-{i}') for i,model in enumerate(roster)}
    if len(modes)!=5 or list(modes.values()).count('text')!=1:
        raise ValueError('Нужно четыре визуальные модели и текстовый классификатор.')
    snapshot=read_json(workspace/'dataset.json')
    pending={row['id']:row for row in snapshot['rows'] if row['origin']=='pending'}
    predictions=defaultdict(dict)
    from review_inference_cache import read_shadow, shadow_path
    path=shadow_path(workspace)
    prediction_revision=path.stat().st_mtime_ns
    for forecast in read_shadow(path):
        row=pending.get(forecast['id']);mode=modes.get(forecast['model'])
        if not row or not mode:continue
        expected=row['text_input'] if mode=='text' else row['input']
        if (forecast['cycle'],forecast['evidence'],forecast['media'],forecast['input'])==(row['cycle'],row['evidence'],row['media'],expected):
            predictions[row['id']][mode]=forecast
    if any(row['files'] for row in pending.values()) and not any('text' in values for values in predictions.values()):
        raise ValueError('Ожидаются прогнозы новой версии моделей.')
    if path!=shadow_path(workspace) or path.stat().st_mtime_ns!=prediction_revision:
        raise ValueError('Прогнозы обновились во время чтения.')
    return dict(modes=modes,captured=snapshot['captured'],pending=pending,predictions=predictions,
                prediction_revision=prediction_revision)


def active_plans(c):
    for plan_id in registry(c).get('plans', ()):
        frozen=storage.meta(c,'review-batch-plan:'+plan_id,{})
        if frozen.get('authorized') and frozen.get('plan') and frozen['signature']==pilot.pilot_signature(frozen['plan']):
            yield frozen['plan']


def reserved(c,skip_batch=None,*,include_sample=True):
    cases=set();reviews=set();pairs=set()
    for plan in active_plans(c):
        for group in plan['groups']:
            state=storage.meta(c,'review-batch-result:'+group['id'],{}).get('state')
            if group['id']==skip_batch or state in TERMINAL:continue
            cases.update(p['case_id'] for p in group['proposals'])
            reviews.update(p['review_id'] for p in group['proposals'] if p['kind']=='nsfw')
            reviews.update(rid for p in group['proposals'] if p['kind']=='family' for rid in p['row']['review_ids'])
            pairs.update(tuple(p['keys']) for p in group['proposals'] if p['kind']=='identity')
    if include_sample:
        import category_sample
        sample_cases,sample_reviews=category_sample.reserved(c)
        cases.update(sample_cases)
        reviews.update(sample_reviews)
    return cases,reviews,pairs


def previous_selection(previous):
    if previous is None:return None,None
    return ({p['review_id'] for p in previous['proposals'] if p['kind']=='nsfw'},
            {tuple(p['keys']) for p in previous['proposals'] if p['kind']=='identity'})


def candidates(c,data,manifest,groups,identity,category,previous=None,*,calibrated=False,manual_queue=None):
    priorities=queue.ReviewPriorities(c)
    archived=queue.archived_cases(c,manifest['cases'],priorities)
    answers={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
    specs={spec['id']:spec for spec in manifest['cases'] if spec['id'] not in archived|answers}
    cases,reviews,pairs=reserved(c,previous['id'] if previous else None)
    if (data/'nsfw-retrained-audit.sqlite').is_file():
        import nightly_family_forecasts
        _,family_reviews=nightly_family_forecasts.reserved_family_reviews(data)
        reviews.update(family_reviews)
    allowed_reviews,allowed_pairs=previous_selection(previous)
    counts=Counter();selected_nsfw=[];selected_identity=[]
    category_specs={(spec['review_id'],spec.get('cycle'),spec.get('evidence_revision'),spec.get('media_revision')):spec
                    for spec in specs.values() if spec['kind']=='nsfw'}
    visual_modes=set(category['modes'].values())-{'text'}
    manual_calibrated=manual_queue is not None and registry(c).get('category_policy')==batch.CALIBRATED_POLICY
    rejected=set()
    if calibrated or manual_calibrated:
        import calibrated_review
        rejected=calibrated_review.rejected_ids(c,category['modes'])
    identities=nsfw_shadow.source_identities(c);inputs=nsfw_shadow.source_identities(c,include_non_sale=True);sources=nsfw_shadow.source_items(c)
    for rid,row in sorted(category['pending'].items(),key=lambda pair:priorities.reviews.get(pair[0],3)):
        if allowed_reviews is not None and rid not in allowed_reviews:continue
        spec=category_specs.get((rid,row['cycle'],row['evidence'],row['media']))
        if rid in reviews or spec and spec['id'] in cases:continue
        if spec is None:counts['category_unavailable']+=1;continue
        if not row['files']:counts['category_unattributed']+=1;continue
        scores=category['predictions'].get(rid,{})
        verdict=(batch.calibrated_proposal if calibrated else batch.night_category_proposal)(scores,visual_modes)
        manual_verdict=verdict
        if manual_calibrated:
            manual_verdict=batch.calibrated_proposal(scores,visual_modes)
        if verdict and not nsfw_shadow.frame_guard(data, scores.values(), verdict[0], row['files']):
            verdict=manual_verdict=None
            counts['category_frame_review']+=1
        if rid in rejected:
            verdict=manual_verdict=None
        if manual_queue is not None and not manual_verdict:
            entry=manual_review.category_candidate(c,data,spec,row,scores)
            if entry:manual_queue[spec['id']]=entry
        if not verdict:
            counts['category_uncertain']+=1
            continue
        actual=storage.get(c,nsfw_policy.REVIEW_KIND,rid)
        decision,confidence,method=verdict
        item=dict(case_id=spec['id'],kind='nsfw',review_id=rid,key=row['key'],decision=decision,confidence=confidence,method=method,
                  forecasts=list(scores.values()),cycle=row['cycle'],evidence=row['evidence'],media=row['media'],input=row['input'],text_agreement=(scores['text']['score']>=.5)==(decision=='adult'),
                  familiar=any(f.get('familiar') for f in scores.values()),
                  source_signatures=sorted({nsfw_policy.model_signature(c,d) for d in actual.get('items',[actual['item']])}))
        if not batch.stable_category(c,actual,item,data,identities,inputs,sources):counts['category_protected_or_changed']+=1;continue
        selected_nsfw.append(item)
    provisional=dict(identity_scope=identity['model_scope'])
    for row in sorted(identity['rows'],key=lambda row:review_priority.rank(priorities.editions,row['keys'])):
        pair=tuple(row['keys']);cid=row['case_id']
        if allowed_pairs is not None and pair not in allowed_pairs:continue
        if cid in cases or pair in pairs:continue
        if cid not in specs:counts['identity_unavailable']+=1;continue
        if row['mixed']:counts['identity_mixed']+=1;continue
        predictions=row['predictions'];decisions={f['decision'] for f in predictions}
        if len(decisions)!=1 or not all(f['confidence']>=.8 for f in predictions):
            counts['identity_uncertain']+=1
            if manual_queue is not None:
                entry=manual_review.identity_candidate(c,data,specs[cid],row,groups,sources=sources)
                if entry:manual_queue[cid]=entry
            continue
        if row.get('family_sizes')!=[1,1] or any(set(related)!={cid} for related in row.get('related_cases',[])):
            counts['identity_related_or_protected']+=1;continue
        decision=next(iter(decisions))
        item=dict(case_id=cid,kind='identity',keys=list(pair),decision=decision,method='night-consensus',revision=row['revision'],
                  source_features=row['features'],model_scope=identity['model_scope'],predictions=predictions,
                  confidence=min(f['confidence'] for f in predictions),algorithm=dict(decision=decision,rule='night-consensus',
                  reason='Обе обученные модели предложили это решение. Пакет проверяется случайной выборкой.'))
        if not row['stable'] or row['case_size']!=2 or not batch.night_identity_eligible(c,manifest,groups,item,provisional,answered=answers,archived=archived):
            if manual_queue is not None:
                entry=manual_review.identity_candidate(c,data,specs[cid],row,groups,sources=sources)
                if entry:manual_queue[cid]=entry
            counts['identity_related_or_protected']+=1;continue
        selected_identity.append(item)
    return selected_nsfw,selected_identity,dict(counts)


def old_rounds_to_retire(c):
    """The user requested larger packages. Only an unstarted previous package may be superseded."""
    old='batch-round4-v2';stored=storage.meta(c,'review-batch-plan:'+old,{})
    if not stored.get('authorized'):return []
    groups=stored['plan']['groups'];answers={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
    if any(storage.meta(c,'review-batch-result:'+group['id']) or answers.intersection(p['case_id'] for p in group['proposals']) for group in groups):return []
    return [old]


def reconcile_catalogue(data,manifest,groups):
    """Apply only complete catalogue relationships before generating review candidates."""
    from duplicate_review_live import Review
    from itertools import combinations
    by_sku=defaultdict(dict)
    for group in groups.values():
        for d in group.offers:
            sku=pilot.catalog_offer(d)
            if '-' in sku:by_sku[pilot.root(sku)][group.key]=group.family
    with reader(data) as c:
        archived=queue.archived_cases(c,manifest['cases'])
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        active,_,_=reserved(c)
        priorities=review_priority.ranks(c)
        pending={tuple(sorted(row['keys'])) for row in manifest['cases']
                 if row['kind']!='nsfw' and row['id'] not in archived|answered|active}
    articles=[sku for sku,keys in by_sku.items() if len(set(keys.values()))>1 and
              any(pair in pending for pair in combinations(sorted(keys),2))]
    if not articles:return []
    review=Review(data/'personal.sqlite',manifest)
    closed=[]
    for sku in sorted(articles,key=lambda sku:review_priority.rank(priorities,by_sku[sku])):
        with storage.db(data/'personal.sqlite') as c:
            try:
                closed.extend(review.apply_catalog_siblings(c,groups,sku))
            except ValueError:
                # A failed attempt must roll back the whole component.
                c.rollback()
    return closed


def prepare(data,previous=None,refresh=True,min_candidates=1):
    data=Path(data).resolve();workspace=data/'nsfw-vision';database=data/'personal.sqlite'
    if refresh and previous is None:
        import sale_policy
        with storage.db(database) as c:
            blocked=reserved(c)[1]
            if (data/'nsfw-retrained-audit.sqlite').is_file():
                import nightly_family_forecasts
                blocked.update(nightly_family_forecasts.reserved_family_reviews(data)[1])
            if not storage.meta(c,'roundup-photo-policy-v1'):
                sale_policy.reopen_unverified_roundups(c,blocked)
                storage.remember(c,'roundup-photo-policy-v1',now())
            sale_policy.reconcile_pending_roundups(c,blocked)
            import dispatch_routes
            dispatch_routes.reconcile(c,data)
    category=current_category_forecasts(data)
    manifest=read_json(data/'duplicate-review-current.json');groups,_=identity_merge.read_snapshot(database)
    if refresh and previous is None and reconcile_catalogue(data,manifest,groups):
        groups,_=identity_merge.read_snapshot(database)
    if refresh and previous is None:
        import related_review
        if related_review.reconcile(data,manifest,groups):
            groups,_=identity_merge.read_snapshot(database)
    identity=fresh_identity(data,groups) if refresh else read_json(workspace/IDENTITY_PREDICTIONS)
    if refresh and previous is None and (workspace/'comparison-advice').is_dir():
        import verified_components
        closed,blocked=verified_components.run(data,manifest,groups,identity)
        if closed:
            print('Verified component comparisons',len(closed),flush=True)
            groups,_=identity_merge.read_snapshot(database)
            identity=fresh_identity(data,groups)
    manual_queue={} if previous is None else None
    with reader(data) as c:
        calibrated=previous is None and registry(c).get('category_policy')==batch.CALIBRATED_POLICY
        nsfw,identities,manual=candidates(c,data,manifest,groups,identity,category,previous,
                                          calibrated=calibrated,manual_queue=manual_queue)
    seed=secrets.randbits(64);plan_id='night-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(2)
    batch.configure_nightly_round(plan_id)
    plan=dict(id=plan_id,created=now(),seed=seed,models=category['modes'],identity_scope=identity['model_scope'],
              identity_training=identity['owner'],identity_metrics=identity['metrics'],identity_captured=identity['captured'],
              category_captured=category['captured'],category_forecasted=len(category['predictions']),identity_forecasted=identity['active_cases'],
              manual=manual,previous_batch=previous['id'] if previous else None,groups=[])
    with storage.db(database) as c:
        if identity['model_scope']!=read_json(workspace/'auto-identity-learning-report.json')['scope']:
            raise ValueError('Сменились модели сравнения. Нужен новый снимок.')
        archived=queue.archived_cases(c,manifest['cases']);answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        r_cases,r_reviews,r_pairs=reserved(c,previous['id'] if previous else None)
        source_index=nsfw_shadow.source_identities(c);input_index=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
        safe_nsfw=[item for item in nsfw if item['case_id'] not in archived|answered|r_cases and item['review_id'] not in r_reviews
                   and batch.stable_category(c,storage.get(c,nsfw_policy.REVIEW_KIND,item['review_id']),item,data,source_index,input_index,source_items)]
        identity_keys={key for item in identities for key in item['keys']}
        unchanged=queue.current_identity_keys(c,groups,identity_keys) if identity_keys else set()
        safe_identity=[item for item in identities if item['case_id'] not in archived|answered|r_cases and tuple(item['keys']) not in r_pairs
                       and batch.night_identity_eligible(c,manifest,groups,item,plan,answered=answered,archived=archived)
                       and set(item['keys'])<=unchanged]
        if registry(c).get('category_policy') == batch.CALIBRATED_POLICY and previous is None:
            safe_nsfw=[]
        priorities=queue.ReviewPriorities(c)
        safe_nsfw.sort(key=priorities.proposal)
        safe_identity.sort(key=priorities.proposal)
        corroborated=[];owner_only=[]
        for item in safe_identity:
            proof=batch.identity_support(item,groups,c)
            if proof:corroborated.append(dict(item,support=proof))
            else:owner_only.append(item)
        selected=[*batch.nightly_groups(safe_nsfw,seed),
                  *batch.nightly_groups(corroborated,seed^0x5A5A),
                  *batch.nightly_groups(owner_only,seed^0xA5A5,review_all=True)]
        selected.sort(key=priorities.group)
        available=len(safe_nsfw)+len(safe_identity)
        if available<min_candidates and previous is None:selected=[]
        plan['groups']=[dict(group,id=f'{plan_id}-{index}',number=index) for index,group in enumerate(selected,1)]
        state=registry(c)
        state.setdefault('anchors',owner_anchors(c))
        if manual_queue is not None:
            specs={spec['id']:spec for spec in manifest['cases']}
            # An independent question can be frozen between the read and write phases.
            manual_queue={cid:item for cid,item in manual_queue.items()
                          if cid not in r_cases and item.get('review_id') not in r_reviews}
            state['manual_queue']=dict(sorted(manual_queue.items(),
                key=lambda pair:(priorities.case(specs[pair[0]]),-pair[1]['priority'])))
        if plan['groups']:
            nsfw_shadow.record_predictions(c,[forecast for item in safe_nsfw for forecast in item['forecasts']],data)
            storage.remember(c,'review-batch-plan:'+plan_id,dict(plan=plan,signature=pilot.pilot_signature(plan),authorized=True))
            state['plans'].append(plan_id)
            if previous is None:
                for old_id in old_rounds_to_retire(c):
                    old=storage.meta(c,'review-batch-plan:'+old_id);storage.remember(c,'review-batch-plan:'+old_id,dict(old,authorized=False,superseded_by=plan_id))
        if previous:
            prior=storage.meta(c,'review-batch-result:'+previous['id'],{})
            storage.remember(c,'review-batch-result:'+previous['id'],dict(prior,state='rechecked',replacement=plan_id if plan['groups'] else None,
                             retrained_at=now(),remaining_automatic=sum(len(g['proposals']) for g in plan['groups']),manual=manual))
        state['last_forecast']=dict(time=now(),identity=identity['active_cases'],category=len(category['pending']),
                                    category_captured=category['captured'],
                                    prediction_revision=category['prediction_revision'],
                                    identity_reused=identity.get('reused',False),identity_scored=identity.get('scored'),
                                    category_with_photo=sum(bool(r['files']) for r in category['pending'].values()),
                                    identity_scope=identity['model_scope'],category_models=sorted(category['modes']),manual=manual,
                                    eligible=available,awaiting_package=available if not plan['groups'] else 0)
        storage.remember(c,REGISTRY,state)
    if plan['groups']:
        queue.replace_report(data/(plan_id+'.json'),json.dumps(plan,ensure_ascii=False,indent=2))
    if plan['groups'] or not identity.get('reused'):
        print('Nightly package',plan_id,'candidates',sum(len(g['proposals']) for g in plan['groups']),
              'sample',sum(len(g['sample']) for g in plan['groups']),'manual',manual,flush=True)
    return plan


def retry_ready(c,data,plan,group,result):
    if result.get('state')=='stale' and not result.get('wrong'):
        if group['proposals'][0]['kind']=='identity':return True
        marker=storage.meta(c,'night-stale-observed:'+group['id'])
        return bool(marker and read_json(data/'nsfw-vision'/'dataset.json')['captured']>marker)
    if result.get('state')!='failed':return False
    answers=[c.execute('SELECT updated FROM duplicate_review_answers WHERE case_id=?',(case,)).fetchone() for case in group['sample']]
    remaining=sum(1 for case,row in zip(group['sample'],answers) if row is None and case not in result.get('stale',[]))
    if remaining or not any(answers):return False
    latest=max(row[0] for row in answers if row)
    state=read_json(data/'nsfw-vision'/'learning-refresh-state.json')
    if group['proposals'][0]['kind']=='identity':
        return state.get('identity_scope')!=plan['identity_scope'] and state.get('identity_trained_at','')>=latest
    roster=read_json(data/'nsfw-vision'/'active-shadow-models.json')['models']
    return set(roster)!=set(plan['models']) and state.get('nsfw_trained_at','')>=latest


def blind_card(spec, banner=''):
    """Keep the source evidence and the owner's choices, replacing previous advice."""
    reason = 'Контрольная выборка.'
    html = re.sub(r'<p class="reason">.*?</p>', f'<p class="reason">{reason}</p>', spec['html'],
                  count=1, flags=re.S)
    html = re.sub(r'<div class="pilot-proposal">.*?</div>|<p class="photo-advice"[^>]*>.*?</p>',
                  '', html, flags=re.S)
    return dict(spec, reason=reason, html=html.replace('<div class="cards">',banner+'<div class="cards">',1))


def sample_cards(group,specs,number):
    sample=set(group['sample'])
    for index,item in enumerate(group['proposals'],1):
        if item['kind']=='family':continue
        spec=specs.get(item['case_id'])
        if not spec or not spec.get('html') or item['case_id'] not in sample:continue
        if item['kind']=='nsfw':
            if spec.get('kind')!='nsfw' or any(spec.get(field)!=item.get(source) for field,source in (
                    ('review_id','review_id'),('review_key','key'),('cycle','cycle'),
                    ('evidence_revision','evidence'),('media_revision','media'))):continue
        elif spec.get('kind')=='nsfw' or sorted(spec.get('keys',[]))!=sorted(item['keys']):continue
        name='Категория' if item['kind']=='nsfw' else 'Сравнение фигурок'
        label = 'Проверка всех карточек' if len(sample)==len(group['proposals']) else 'Случайная контрольная выборка'
        banner=(f'<div class="pilot-proposal"><strong>{name} · пакет {number} · позиция '
                f'{index}/{len(group["proposals"])}</strong><br>{label}: {len(sample)} из {len(group["proposals"])}.</div>')
        yield blind_card(spec, banner)


def control_sections(data):
    import review_questions
    manifest=read_json(data/'duplicate-review-current.json')
    specs={case['id']:case for case in manifest['cases']}
    batches=[]
    family_reserved=set()
    if (data/'nsfw-retrained-audit.sqlite').is_file():
        import nightly_family_forecasts
        family_reserved=nightly_family_forecasts.reserved_family_reviews(data)[1]
    with reader(data) as c:
        c.execute('BEGIN')
        current_registry=registry(c);anchors=current_registry.get('anchors',{});current=owner_anchors(c)
        integrity=dict(original=len(anchors),preserved=sum(current.get(key)==value for key,value in anchors.items()),
                       changed=[key for key,value in anchors.items() if current.get(key)!=value])
        for plan in active_plans(c):
            for group in plan['groups']:
                result=storage.meta(c,'review-batch-result:'+group['id'],{}) or batch.sample_state(c,group,data,specs)
                batches.append(dict(id=group['id'],total=len(group['proposals']),sample=len(group['sample']),**result))
        index=review_questions.build(c,manifest,family_reserved=family_reserved)
        sections=[card for cid,card in index.cards.items() if index.questions[cid]['route']=='control']
        sections.sort(key=lambda card:index.questions[card['id']]['priority'])
    return sections,set(),batches,integrity,current_registry


def render_control(data,regression=None):
    sections,archived,batches,integrity,current_registry=control_sections(data)
    token=(data/'duplicate-review-live.key').read_text('ascii').strip()
    queue.assemble(data/CONTROL,dict(cases=sections),token,8792,archived,pilot=True)
    result=dict(updated=now(),forecast=current_registry.get('last_forecast',{}),batches=batches,owner_integrity=integrity,control_cases=len(sections))
    if regression is not None:result['regression']=regression
    queue.replace_report(data/STATUS,json.dumps(result,ensure_ascii=False,indent=2))
    return result


def tick(data,*,advice_ready=False):
    regression=update_regression(data)
    with reader(data) as c:
        plans=[plan for plan in active_plans(c) if any(
            storage.meta(c,'review-batch-result:'+group['id'],{}).get('state') not in TERMINAL
            for group in plan['groups'])]
        priorities=queue.ReviewPriorities(c)
        plans.sort(key=lambda plan:min(priorities.group(group) for group in plan['groups']
            if storage.meta(c,'review-batch-result:'+group['id'],{}).get('state') not in TERMINAL))
    for plan in plans:
        if plan.get('policy') == batch.CALIBRATED_POLICY:
            import calibrated_review
            calibrated_review.tick(data,plan)
            continue
        batch.configure_nightly_round(plan['id']);batch.tick(data)
        with reader(data) as c:
            stale=[]
            for group in plan['groups']:
                status=storage.meta(c,'review-batch-result:'+group['id'],{})
                if status.get('state')=='stale' and not status.get('wrong') and not storage.meta(c,'night-stale-observed:'+group['id']):
                    stale.append(group['id'])
        if stale:
            with storage.db(data/'personal.sqlite') as c:
                for group_id in stale:
                    marker='night-stale-observed:'+group_id
                    if not storage.meta(c,marker):storage.remember(c,marker,now())
        with reader(data) as c:
            retries=[group for group in plan['groups'] if retry_ready(c,data,plan,group,storage.meta(c,'review-batch-result:'+group['id'],{}))]
        for group in retries:prepare(data,previous=group,refresh=True)
    result=render_control(data,regression)
    forecast=result['forecast'];workspace=data/'nsfw-vision'
    age=(datetime.now().astimezone()-datetime.fromisoformat(forecast['time'])).total_seconds() if forecast.get('time') else 99999
    identity_scope=read_json(workspace/'auto-identity-learning-report.json')['scope']
    category_models=sorted(read_json(workspace/'active-shadow-models.json')['models'])
    changed=identity_scope!=forecast.get('identity_scope') or category_models!=forecast.get('category_models')
    from review_inference_cache import shadow_path
    fresh_predictions=shadow_path(workspace).stat().st_mtime_ns!=forecast.get('prediction_revision')
    if age>=600 or changed or fresh_predictions or advice_ready:
        prepare(data,refresh=True,min_candidates=1)
        result=render_control(data,regression)
        with reader(data) as c:
            calibrated=registry(c).get('category_policy')==batch.CALIBRATED_POLICY
        if calibrated:
            import calibrated_review
            if calibrated_review.refresh(data):
                result=render_control(data,regression)
    return result


def watch(data):
    import msvcrt,threading
    import comparison_advice
    changed=threading.Event()
    def advise():
        try:
            if comparison_advice.next_batch(data):changed.set()
        except Exception as exc:
            print('Comparison advice deferred',type(exc).__name__,flush=True)
    thread=None;last=None
    with (data/'nightly-review.lock').open('a+b') as lock:
        lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        while True:
            result={}
            try:
                refresh=changed.is_set()
                if refresh:changed.clear()
                result=tick(data,advice_ready=refresh)
                stamp=result.get('forecast',{}).get('time')
                if stamp and stamp!=last and (thread is None or not thread.is_alive()):
                    last=stamp
                    thread=threading.Thread(target=advise,name='comparison-advice',daemon=True)
                    thread.start()
            except (OSError,ValueError,sqlite3.Error,subprocess.CalledProcessError) as exc:print('Nightly review retry:',exc,flush=True)
            changed.wait(10 if result.get('control_cases') else 30)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=('prepare','tick','watch'));parser.add_argument('--data',type=Path,default=Path('data'));args=parser.parse_args();data=args.data.resolve()
    if args.action=='prepare':
        with reader(data) as c:exists=bool(registry(c)['plans'])
        if not exists:prepare(data)
        render_control(data)
    elif args.action=='tick':tick(data)
    else:watch(data)
