"""Frozen packages with independent owner checks before any bulk application."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import json
import math
import os
import random
import re
import secrets
import sqlite3
import time

import albums
import duplicate_review_learning
import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import edition_checks
from duplicate_review_live import Review
import identity_merge
import nsfw_policy
import nsfw_shadow
import nsfw_visual_learning as visual
import storage
from domain import digest, now


ROUND='batch-round1-v2'
GROUPS=5
SIZE=50
SAMPLE=5
PLAN='duplicate-review-batches.json'
CONTROL='duplicate-review-batches.html'
REPAIR='duplicate-review-batches-full.html'
STATUS='duplicate-review-batches-status.json'
TRAINING='batch-round1-dataset.json'
CURRENT='batch-round1-current.json'
PREDICTIONS='batch-round1-predictions.json'
EVALUATION='comment-batch-evaluation.json'
GALLERY='gallery-batch-evaluation.json'
LOCK='batch-review.lock'


def configure_nightly_round(plan_id):
    global ROUND,SIZE,SAMPLE,PLAN,CONTROL,REPAIR,STATUS,LOCK
    if not re.fullmatch(r'night-[a-zA-Z0-9_-]+',plan_id):
        raise ValueError('Invalid nightly plan ID')
    ROUND=plan_id;SIZE=200;SAMPLE=15
    PLAN=f'{plan_id}.json';CONTROL=f'{plan_id}-control.html'
    REPAIR=f'{plan_id}-full.html';STATUS=f'{plan_id}-status.json';LOCK=f'{plan_id}.lock'


def configure_round(number):
    global ROUND,SIZE,SAMPLE,PLAN,CONTROL,REPAIR,STATUS,TRAINING,CURRENT,PREDICTIONS,EVALUATION,GALLERY,LOCK
    if number==1:
        ROUND='batch-round1-v2';SIZE=50;SAMPLE=5
        PLAN='duplicate-review-batches.json';CONTROL='duplicate-review-batches.html';REPAIR='duplicate-review-batches-full.html';STATUS='duplicate-review-batches-status.json'
        TRAINING='batch-round1-dataset.json';CURRENT='batch-round1-current.json';PREDICTIONS='batch-round1-predictions.json'
        EVALUATION='comment-batch-evaluation.json';GALLERY='gallery-batch-evaluation.json';LOCK='batch-review.lock'
        return
    if number==3 or number==4:
        ROUND=f'batch-round{number}-'+('v3' if number==3 else 'v2');SIZE=100;SAMPLE=8
        PLAN=f'duplicate-review-batches-round{number}.json';CONTROL=f'duplicate-review-batches-round{number}.html'
        REPAIR=f'duplicate-review-batches-round{number}-full.html';STATUS=f'duplicate-review-batches-round{number}-status.json'
        if number==3:
            TRAINING='post-family-control-complete-owner-training.json';PREDICTIONS='pending-final-model-predictions.json'
            EVALUATION='comment-post-family-control-complete-evaluation.json';GALLERY='gallery-post-family-control-complete-evaluation.json'
        else:
            TRAINING='post-round3-family-pilot-owner-training.json';PREDICTIONS='pending-round4-forecasts.json'
            EVALUATION='comment-post-round3-family-pilot-evaluation.json';GALLERY='gallery-post-round3-family-pilot-evaluation.json'
        CURRENT=TRAINING;LOCK=f'batch-review-round{number}.lock'
        return
    ROUND='batch-round2-v1';SIZE=100;SAMPLE=8
    PLAN='duplicate-review-batches-round2.json';CONTROL='duplicate-review-batches-round2.html'
    REPAIR='duplicate-review-batches-round2-full.html';STATUS='duplicate-review-batches-round2-status.json'
    TRAINING='batch-round2-dataset.json';CURRENT='batch-round2-current.json';PREDICTIONS='batch-round2-predictions.json'
    EVALUATION='comment-batch2-evaluation.json';GALLERY='gallery-batch2-evaluation.json';LOCK='batch-review-round2.lock'


def category_proposal(scores,required,strict=True):
    values=[scores[mode]['score'] for mode in required]
    adult=min(values);excluded=1-max(values)
    if adult>=.8:return 'adult',adult,'strict'
    if excluded>=.7:return 'excluded',excluded,'strict'
    if strict:return None
    if adult>=.5:return 'adult',adult,'unanimous'
    if excluded>.5:return 'excluded',excluded,'unanimous'
    average=sum(values)/len(values)
    return ('adult',average,'mixed') if average>=.5 else ('excluded',1-average,'mixed')


def night_category_proposal(scores,required):
    """Four independent visual heads must agree, and text must agree with their label."""
    required=set(required)
    if len(required)!=4 or 'text' in required or not required|{'text'}<=scores.keys():return None
    values=[scores[mode]['score'] for mode in required]
    text=scores['text']['score']
    if any(not math.isfinite(value) or not 0<=value<=1 for value in [*values,text]):return None
    adult=min(values);excluded=1-max(values)
    if adult>=.6 and text>=.5:return 'adult',adult,'night-unanimous'
    if excluded>=.6 and text<.5:return 'excluded',excluded,'night-unanimous'
    return None


CALIBRATED_POLICY = 'gallery-consensus-v1'


def calibrated_proposal(scores, required):
    """Keep the adult and ordinary decisions separate. A missing head abstains."""
    required = set(required)
    if len(required) != 4 or 'text' in required or set(scores) != required | {'text'}:
        return None
    values = [scores[mode]['score'] for mode in required]
    text = scores['text']['score']
    if any(not math.isfinite(value) or not 0 <= value <= 1 for value in [*values, text]):
        return None
    visual = sorted(values)
    if visual[1] >= .60 and visual[0] >= .40:
        return 'adult', visual[1], 'gallery-adult'
    ordinary = sorted([*visual, text])[3]
    if ordinary <= .35:
        return 'excluded', 1 - ordinary, 'gallery-ordinary'
    return None


def night_category_eligible(plan,item):
    modes=plan.get('models',{})
    if len(modes)!=5 or len(set(modes.values()))!=5 or 'text' not in modes.values():return False
    forecasts=item.get('forecasts',[])
    if len(forecasts)!=5 or {f.get('model') for f in forecasts}!=set(modes):return False
    scores={modes[f['model']]:f for f in forecasts}
    if any((f.get('id'),f.get('cycle'),f.get('evidence'),f.get('media'))!=tuple(item.get(k) for k in ('review_id','cycle','evidence','media'))
           or mode!='text' and f.get('input')!=item.get('input') for mode,f in scores.items()):return False
    if plan.get('policy') == CALIBRATED_POLICY:
        result = calibrated_proposal(scores, set(modes.values()) - {'text'})
        return bool(result and (item.get('decision'), item.get('confidence'), item.get('method')) == result)
    result=night_category_proposal(scores,set(modes.values())-{'text'})
    return bool(result and item.get('method')==result[2] and item.get('text_agreement') is True
                and item.get('decision')==result[0] and math.isclose(item.get('confidence',-1),result[1]))


def load_plan(folder):
    with closing(sqlite3.connect((folder/'personal.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as c:
        registered=storage.meta(c,'review-batch-plan:'+ROUND,{})
    if registered.get('authorized') is not True or not registered.get('plan'):raise ValueError('No approved frozen package')
    plan=registered['plan']
    if registered['signature']!=pilot.pilot_signature(plan):raise ValueError('Frozen package was changed')
    path=folder/PLAN
    try:disk=json.loads(path.read_text('utf-8')) if path.is_file() else None
    except ValueError:disk=None
    if disk!=plan:visual.atomic_json(path,plan)
    return plan


def identity_revision(groups,keys):
    values=[]
    offers_all=[d for key in keys for d in groups[key].offers]
    mixed=any(edition_checks.category_differs(offers_all[0], d) for d in offers_all[1:])
    for key in keys:
        group=groups[key];offers=[]
        for d in group.offers:
            offer={field:d.get(field) for field in ('lot','url','name','character','franchise','maker','variant','scale','height_cm','price','currency','evidence','source_fingerprint','photo_scope')}
            if mixed:
                offer.update({field:d.get(field) for field in ('nsfw','nsfw_status','nsfw_reason','jan',
                              'model_family','shop_id','source_photo_count','gallery_urls','gallery_cache')})
                offer['media_state']=group.media_state.get(d['lot'])
            offers.append(offer)
        values.append(dict(key=key,family=group.family,variant=group.variant,manual=group.manual,offers=sorted(offers,key=lambda d:d['lot']),photos=sorted(group.photos),trusted=sorted(group.trusted)))
    return pilot.pilot_signature(values)


def dispatch_revision(c,a,b):
    """Require both current album bindings and freeze the exact source revision."""
    import dispatch_routes
    if not pilot.dispatch_pair(a.offers,b.offers):return None
    entries=[]
    for group in (a,b):
        item=group.offers[0]
        media=group.media_state.get(item['lot'])
        if not media:return None
        entries.append(dict(item=item,files=media[0]))
    if not dispatch_routes._same_album(c,entries):return None
    return digest(*(nsfw_policy.model_signature(c,e['item']) for e in entries))


def group_batches(proposals,seed,groups=GROUPS,size=None,sample=None):
    size=SIZE if size is None else size;sample=SAMPLE if sample is None else sample
    if len(proposals)!=groups*size or len({p['case_id'] for p in proposals})!=len(proposals):raise ValueError('Unexpected batch size or duplicate case')
    rng=random.Random(seed);result=[]
    for index in range(groups):
        items=proposals[index*size:(index+1)*size];sample_ids=rng.sample([p['case_id'] for p in items],sample)
        result.append(dict(id=f'{ROUND}-{index+1}',number=index+1,proposals=items,sample=sample_ids))
    return result


def control_ids(items,rng):
    """Sample without replacement, representing each kind and decision even in a small tail."""
    ids=[p['case_id'] for p in items]
    if not 1<=len(ids)<=200 or len(set(ids))!=len(ids):
        raise ValueError('Invalid control population')
    strata={}
    for p in items:
        strata.setdefault((p.get('kind'),p.get('decision')),[]).append(p['case_id'])
    if len(strata)>15:raise ValueError('Too many control strata')
    selected=[rng.choice(bucket) for bucket in strata.values()]
    seen=set(selected)
    selected.extend(rng.sample([cid for cid in ids if cid not in seen],min(len(ids),15)-len(selected)))
    return selected


def identity_support(item,groups,c):
    """Two forecasts alone cannot authorize a merge outside the owner sample."""
    if len(item.get('keys',[]))!=2 or any(key not in groups for key in item['keys']):return None
    a,b=(groups[k] for k in item['keys'])
    proof=pilot.propose(a,b,groups)
    if proof['decision']!=item['decision']:return None
    if (proof['rule'],proof['decision']) not in {
            ('seller-dispatch','same'),('cross-seller-exact-model','same'),
            ('seller-social-cross-source-photos','same'),('cross-seller-full-gallery','same')}:
        return None
    if not a.offers or not b.offers or any(not d.get('price') or not d.get('currency') or not d.get('shop_id')
                                         for d in a.offers+b.offers):return None
    if proof['rule']!='seller-dispatch' and any(
            not pilot.equal_dimensions(x,y) for x in a.offers for y in b.offers):return None
    if item['decision']=='same' and proof['rule']!='seller-dispatch' and (
            identity_merge.pair_evidence(a,b).get('warnings')
            or len({tuple((d.get(k) or '').strip().casefold() for k in ('name','variant','model_family'))
                    for d in a.offers+b.offers})!=1
            or len({pilot.commercial_option(d) for d in a.offers+b.offers})!=1
            or any(pilot.explicit_figure_bundle(d) for d in a.offers+b.offers)):return None
    import manual_review
    from verified_source_family_link import _complete_gallery
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if any(not _complete_gallery(folder,d,set(g.media_state[d['lot']][0])) for g in (a,b) for d in g.offers):
        return None
    frozen=manual_review._identity_proof(c,item['keys'])
    if not frozen or any(storage.meta(c,prefix+nsfw_policy.identity(d)) for g in (a,b) for d in g.offers
                         for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):return None
    if len({d.get('nsfw_status') for g in (a,b) for d in g.offers})!=1:return None
    if proof['rule']=='seller-dispatch':
        revision=dispatch_revision(c,a,b)
        if not revision:return None
        proof['dispatch_revision']=revision
    return dict(proof,offers=frozen)


def nightly_groups(proposals,seed,*,review_all=False):
    if len({p['case_id'] for p in proposals})!=len(proposals):raise ValueError('Duplicate nightly case')
    rng=random.Random(seed);result=[]
    for start in range(0,len(proposals),200):
        items=proposals[start:start+200]
        number=len(result)+1
        sample=[p['case_id'] for p in items] if review_all else control_ids(items,rng)
        result.append(dict(id=f'{ROUND}-{number}',number=number,proposals=items,sample=sample))
    return result


def night_identity_eligible(c,manifest,groups,item,plan,answered=None,archived=None):
    """Revalidate independent model-only comparisons against the live catalogue."""
    if item.get('method')!='night-consensus' or item.get('decision') not in ('same','variants'):return False
    identity_scope=plan.get('identity_scope') or plan.get('model_scope')
    if not identity_scope or item.get('model_scope')!=identity_scope:return False
    predictions=item.get('predictions',[])
    if (len(predictions)!=2 or {p.get('model') for p in predictions}!={'logistic','forest'}
            or any(p.get('decision')!=item['decision'] or not math.isfinite(p['confidence']) or not .8<=p['confidence']<=1 for p in predictions)):return False
    keys=item.get('keys',[])
    if len(keys)!=2 or keys!=sorted(set(keys)) or not all(k in groups for k in keys):return False
    a,b=(groups[k] for k in keys)
    if a.family==b.family or identity_revision(groups,keys)!=item.get('revision'):return False
    if any(pilot.protected_model(c,g) for g in (a,b)):return False
    offers = a.offers + b.offers
    if any(edition_checks.category_differs(offers[0], d) for d in offers[1:]):
        # The model-only path cannot authorize newly eligible mixed pairs.
        # Route them through the independently verified component proof.
        return False
    skus=[{sku for offer in g.offers if (sku:=pilot.catalog_offer(offer))} for g in (a,b)]
    if any(len(values)>1 for values in skus):return False
    if item['decision']=='same' and all(skus) and skus[0]!=skus[1]:return False
    scope,features=duplicate_review_learning.review_pair_features(a,b)
    if features!=item.get('source_features') or not features['maker'] or not features['character']:return False
    capture=c.execute('SELECT scope,features FROM duplicate_review_features WHERE case_id=? AND left_key=? AND right_key=? AND reconstructed=0',(item['case_id'],*keys)).fetchone()
    if not capture or (capture[0],json.loads(capture[1]))!=(scope,features):return False
    if item['decision']=='same' and any(features[field]=='different' for field in ('jan','scale')):return False
    if item['decision']=='same' and (features['option']=='different' or
            features['same_url'] and pilot.parallel_routes(a.offers,b.offers)):
        if features['photos']<2 or not dispatch_revision(c,a,b):return False
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if not all(queue.valid_files(folder,g.photos) for g in (a,b)):return False
    members={r[0]:(r[1],r[2]) for r in c.execute('SELECT edition,family,variant FROM family_members')}
    families={a.family,b.family}
    if any(members.get(g.key)!=(g.family,g.variant) for g in (a,b)) or sum(family in families for family,variant in members.values())!=2:return False
    if c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=?',keys).fetchone():return False
    cases=manifest['cases'] if isinstance(manifest,dict) else list(manifest)
    if archived is None:archived=queue.archived_cases(c,cases)
    unresolved_replacements=queue.unpublished_identity_replacements(c,{spec['id'] for spec in cases})
    if answered is None:answered={r[0] for r in c.execute("SELECT case_id FROM duplicate_review_answers WHERE status='applied'")}
    target=item['case_id']
    if target in archived or target in answered:return False
    for spec in cases:
        cid=spec['id']
        if cid==target:
            if spec['kind']=='nsfw' or sorted(spec['keys'])!=keys:return False
        elif spec['kind']!='nsfw' and (cid not in archived or cid in unresolved_replacements) and cid not in answered:
            if any(k in members and members[k][0] in families for k in spec.get('keys',[])):return False
    return any(spec['id']==target for spec in cases)


def stable_category(c,row,proposal,folder,identities,input_ids,source_items):
    return (nsfw_policy.model_review_eligible(c,row) and row['key']==proposal['key'] and
            not ((proposal.get('text_agreement') or proposal.get('method')=='gallery-adult')
                 and proposal['decision']=='adult' and adult_age_conflict(row)) and
            sorted({nsfw_policy.model_signature(c,d) for d in row.get('items',[row['item']])})==proposal['source_signatures'] and
            nsfw_shadow.current_revision(c,row,folder,identities,input_ids,source_items)==tuple(proposal[k] for k in ('cycle','evidence','media','input'))
            and nsfw_shadow.current_frame_guard(c,row,folder,proposal.get('forecasts',()),
                                                proposal['decision'],input_ids,source_items))


def independent_identity(c,manifest,groups,old):
    plan=pilot.validated_proposals(c,old,manifest['cases'],groups);result=[]
    for component,items in pilot.proposal_components(plan,groups):
        if len(items)!=1 or sum(g.family in component for g in groups.values())!=2:continue
        item=items[0];keys=item['keys'];a,b=(groups[key] for key in keys)
        if not all(queue.valid_files(Path(c.execute('PRAGMA database_list').fetchone()[2]).parent,g.photos) for g in (a,b)):continue
        if item['algorithm']['rule']=='seller-dispatch':
            revision=dispatch_revision(c,a,b)
            if not revision:continue
            item=dict(item,dispatch_revision=revision)
        result.append(dict(item,kind='identity',decision=item['algorithm']['decision'],revision=identity_revision(groups,keys)))
    return result


def prepare(folder):
    if ROUND=='batch-round3-v3' or ROUND.startswith('batch-round4-'):
        return prepare_pending_round(folder)
    workspace=folder/'nsfw-vision';database=folder/'personal.sqlite';manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        existing=storage.meta(c,'review-batch-plan:'+ROUND,{})
    if existing:
        plan=load_plan(folder);render(folder,plan);return
    training=json.loads((workspace/TRAINING).read_text('utf-8'));dataset=json.loads((workspace/CURRENT).read_text('utf-8'));evaluation=json.loads((workspace/EVALUATION).read_text('utf-8'))
    gallery=json.loads((workspace/GALLERY).read_text('utf-8'))
    if evaluation['captured']!=training['captured'] or gallery['captured']!=training['captured']:raise ValueError('Training snapshot does not match the models')
    modes={model['model']:model['mode'] for model in evaluation['candidates']};modes[gallery['shadow_candidate']['model']]='clip-per-frame'
    required=set(modes.values())-{'text'};predictions={}
    for prediction in json.loads((workspace/PREDICTIONS).read_text('utf-8')):
        if prediction['model'] in modes:predictions.setdefault(prediction['id'],{})[modes[prediction['model']]]=prediction
    groups,_=identity_merge.read_snapshot(database);next_pilot=json.loads((folder/'duplicate-review-next-pilot.json').read_text('utf-8'))
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;archive=queue.archived_cases(c,manifest['cases']);answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')};excluded_media=albums.promotional_frames(folder)
        earlier=storage.meta(c,'review-batch-plan:batch-round1-v2',{}).get('plan',{}) if SIZE!=50 else {}
        reserved=[p for b in earlier.get('groups',[]) for p in b['proposals']]
        reserved_cases={p['case_id'] for p in reserved};reserved_reviews={p['review_id'] for p in reserved if p['kind']=='nsfw'};reserved_keys={p['key'] for p in reserved if p['kind']=='nsfw'}
        reserved_pairs={tuple(sorted(p['keys'])) for p in reserved if p['kind']=='identity'}
        priorities=queue.ReviewPriorities(c)
        identity=[p for p in independent_identity(c,manifest,groups,next_pilot['identity']) if p['case_id'] not in reserved_cases and tuple(sorted(p['keys'])) not in reserved_pairs]
        identity=sorted(identity,key=priorities.proposal)[:SIZE]
        active={(spec['review_id'],spec.get('cycle'),spec.get('evidence_revision'),spec.get('media_revision')):spec for spec in manifest['cases']
                if spec['kind']=='nsfw' and spec['id'] not in archive|answered|reserved_cases and spec['review_id'] not in reserved_reviews and spec['review_key'] not in reserved_keys}
        candidates=[]
        for row in dataset['rows']:
            if row['label']!='pending' or not row['files'] or row.get('source_prior'):continue
            scores=predictions.get(row['id'],{})
            if not required<=scores.keys() or 'text' not in scores:continue
            if any((v['cycle'],v['evidence'],v['media'],v['input'])!=(row['cycle'],row['evidence'],row['media'],row['text_input'] if mode=='text' else row['input']) for mode,v in scores.items()):continue
            spec=active.get((row['id'],row['cycle'],row['evidence'],row['media']))
            if spec is None or 'class="preview empty"' in queue.strip_promotional_galleries(spec['html'],excluded_media):continue
            result=category_proposal(scores,required,strict=SIZE==50)
            if result is None:continue
            decision,confidence,method=result
            candidates.append(dict(case_id=spec['id'],kind='nsfw',review_id=row['id'],key=row['key'],decision=decision,confidence=confidence,
                 method=method,forecasts=list(scores.values()),cycle=row['cycle'],evidence=row['evidence'],media=row['media'],input=row['input']))
        identities=nsfw_shadow.source_identities(c);input_ids=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
        # Confirm fresh evidence only for candidates we will actually consider.
        selected=[];needed=GROUPS*SIZE-len(identity)
        tiers={'strict':0,'unanimous':1,'mixed':2}
        for row in sorted(candidates,key=lambda x:(priorities.proposal(x),tiers[x['method']],x['decision']!='adult' if SIZE==50 else False,-x['confidence'],x['review_id'])):
            actual=storage.get(c,nsfw_policy.REVIEW_KIND,row['review_id'])
            row['source_signatures']=sorted({nsfw_policy.model_signature(c,d) for d in actual.get('items',[actual['item']])})
            if not stable_category(c,actual,row,folder,identities,input_ids,source_items):continue
            selected.append(row)
            if len(selected)==needed:break
        proposals=sorted([*identity,*selected],key=priorities.proposal)
    if len(selected)+len(identity)!=GROUPS*SIZE:raise ValueError(f'Only {len(selected)+len(identity)} eligible fresh decisions for {GROUPS*SIZE} slots')
    seed=secrets.randbits(64);batches=group_batches(proposals,seed,groups=GROUPS,size=SIZE,sample=SAMPLE)
    plan=dict(id=ROUND,created=now(),seed=seed,models=modes,groups=batches)
    with storage.db(database) as c:
        registered=storage.meta(c,'review-batch-plan:'+ROUND,{})
        if registered:raise ValueError('This review batch is already frozen')
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        identifiers=nsfw_shadow.source_identities(c);input_ids=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
        for item in selected:
            if item['case_id'] in answered or not stable_category(c,storage.get(c,nsfw_policy.REVIEW_KIND,item['review_id']),item,folder,identifiers,input_ids,source_items):
                raise ValueError('Evidence changed during batch preparation')
        for item in identity:
            if item['case_id'] in answered or not identity_merge.snapshot_unchanged(c,groups,[groups[k] for k in item['keys']]):raise ValueError('Identity changed during batch preparation')
            if item.get('dispatch_revision') and dispatch_revision(c,*(groups[k] for k in item['keys']))!=item['dispatch_revision']:
                raise ValueError('Dispatch album changed during batch preparation')
        forecasts=[forecast for item in selected for forecast in item['forecasts']]
        nsfw_shadow.record_predictions(c,forecasts,folder)
        for f in forecasts:
            stored=c.execute('''SELECT score FROM nsfw_shadow_predictions WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND input_revision=? AND model=?''',
                     (f['id'],f['cycle'],f['evidence'],f['media'],f['input'],f['model'])).fetchone()
            if not stored or abs(stored[0]-f['score'])>1e-8:raise ValueError('A batch prediction was not committed')
            f['score']=stored[0]
        storage.remember(c,'review-batch-plan:'+ROUND,dict(signature=pilot.pilot_signature(plan),authorized=True,plan=plan))
    visual.atomic_json(folder/PLAN,plan);render(folder,plan)
    print('Frozen proposals',sum(len(b['proposals']) for b in batches),'identity',len(identity),'NSFW',len(selected),'samples',sum(len(b['sample']) for b in batches),flush=True)


def adult_age_conflict(row):
    """An absent age in a seller caption is covered by the owner's adult-catalogue confirmation."""
    return any(nsfw_policy.explicit_age_conflict(item) for item in row.get('items',[row['item']]))


def prepare_pending_round(folder):
    """Use the latest strict forecasts, separating novel and familiar cases."""
    database=folder/'personal.sqlite';workspace=folder/'nsfw-vision'
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        if storage.meta(c,'review-batch-plan:'+ROUND,{}):
            plan=load_plan(folder);render(folder,plan);return
    manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))
    prefix='pending-final-model' if ROUND=='batch-round3-v3' else 'pending-round4'
    eligible=json.loads((workspace/(prefix+'-eligible.json')).read_text('utf-8'))['eligible']
    models=json.loads((workspace/(prefix+'-analysis.json')).read_text('utf-8'))['models'];required=set(models.values())-{'text'}
    if len(models)!=5 or required!={'clip-image','dinov2-image','dinov2-fusion','clip-per-frame'} or 'text' not in models.values():
        raise ValueError('Expected four visual models and one text classifier')
    deferred=[];groups=[];seed=secrets.randbits(64);rng=random.Random(seed)
    with storage.db(database) as c:
        if storage.meta(c,'review-batch-plan:'+ROUND,{}):raise ValueError('Review batch already frozen')
        archived=queue.archived_cases(c,manifest['cases']);answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        reserved=set();reserved_reviews=set();reserved_keys=set()
        for spec in manifest['cases']:
            if spec['kind']=='nsfw' and spec['id'] in answered:
                reserved_reviews.add(spec.get('review_id'));reserved_keys.add(spec.get('review_key'))
        previous_rounds=['batch-round1-v2','batch-round2-v1']
        if ROUND.startswith('batch-round4-'):previous_rounds.append('batch-round3-v3')
        for name in previous_rounds:
            earlier=storage.meta(c,'review-batch-plan:'+name,{}) or {}
            for group in earlier.get('plan',{}).get('groups',[]):
                for proposal in group['proposals']:
                    reserved.add(proposal['case_id'])
                    if proposal['kind']=='nsfw':
                        reserved_reviews.add(proposal['review_id']);reserved_keys.add(proposal['key'])
        specs={spec['id']:spec for spec in manifest['cases'] if spec['kind']=='nsfw' and not spec.get('superseded') and spec['id'] not in archived|answered|reserved
               and spec['review_id'] not in reserved_reviews and spec['review_key'] not in reserved_keys}
        identifiers=nsfw_shadow.source_identities(c);input_ids=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
        selected=[];used_cases=set();used_reviews=set();used_keys=set()
        priorities=queue.ReviewPriorities(c)
        for original in sorted(eligible,key=lambda row:priorities.category(row['review_id'],row['key'])):
            item=dict(original,kind='nsfw');cid=item['case_id']
            try:row=storage.get(c,nsfw_policy.REVIEW_KIND,item['review_id'])
            except LookupError:deferred.append(dict(case_id=cid,reason='missing'));continue
            if cid not in specs or not stable_category(c,row,item,folder,identifiers,input_ids,source_items):
                deferred.append(dict(case_id=cid,reason='changed_or_reserved'));continue
            if cid in used_cases or item['review_id'] in used_reviews or item['key'] in used_keys:
                deferred.append(dict(case_id=cid,reason='duplicate_candidate'));continue
            spec=specs[cid]
            if (spec['review_id'],spec.get('cycle'),spec.get('evidence_revision'),spec.get('media_revision'))!=(item['review_id'],item['cycle'],item['evidence'],item['media']):
                deferred.append(dict(case_id=cid,reason='changed_spec'));continue
            scores={models[f['model']]:f for f in item['forecasts'] if f['model'] in models}
            if len(item['forecasts'])!=5 or set(scores)!=set(models.values()):raise ValueError('Incomplete latest model predictions')
            for mode,forecast in scores.items():
                expected=(item['review_id'],item['cycle'],item['evidence'],item['media'],nsfw_shadow.text_revision(row) if mode=='text' else item['input'])
                if (forecast['id'],forecast['cycle'],forecast['evidence'],forecast['media'],forecast['input'])!=expected or not math.isfinite(forecast['score']) or not 0<=forecast['score']<=1:
                    raise ValueError('Forecast does not match the current pending case')
            # The actual stored scores are the immutable source for the sampled decisions.
            for forecast in item['forecasts']:
                stored=c.execute('''SELECT score,familiar FROM nsfw_shadow_predictions WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND input_revision=? AND model=?''',
                    (forecast['id'],forecast['cycle'],forecast['evidence'],forecast['media'],forecast['input'],forecast['model'])).fetchone()
                if not stored or abs(stored[0]-forecast['score'])>1e-8 or bool(stored[1])!=forecast['familiar']:raise ValueError('A latest forecast was not frozen')
                forecast['score']=stored[0];forecast['familiar']=bool(stored[1])
            if any(f['familiar'] for f in item['forecasts'])!=item['familiar']:raise ValueError('Forecast cohort does not match the frozen predictions')
            result=category_proposal(scores,required,strict=True)
            if not result or result[0]!=item['decision'] or (result[0]=='adult')!=(scores['text']['score']>=.5):
                raise ValueError('Prediction does not meet the agreed confidence gate')
            if item['decision']=='adult' and adult_age_conflict(row):
                deferred.append(dict(case_id=cid,reason='explicit_age_conflict'));continue
            item.update(confidence=result[1],method='strict',text_agreement=True)
            selected.append(item)
            used_cases.add(cid);used_reviews.add(item['review_id']);used_keys.add(item['key'])
        for familiar in (False,True):
            candidates=[p for p in selected if p['familiar']==familiar]
            if not candidates:continue
            number=len(groups)+1
            positive=[p['case_id'] for p in candidates if p['decision']=='adult'];ordinary=[p['case_id'] for p in candidates if p['decision']=='excluded']
            count=min(SAMPLE,len(candidates));positive_count=min(len(positive),max(0,min(3,count-1))) if ordinary else count
            ordinary_count=min(len(ordinary),count-positive_count)
            positive_count=min(len(positive),count-ordinary_count)
            sampled=rng.sample(positive,positive_count)+rng.sample(ordinary,ordinary_count);rng.shuffle(sampled)
            groups.append(dict(id=f'{ROUND}-{number}',number=number,proposals=candidates,
                               sample=sampled,random_sample=sampled,sampling='stratified-category',familiar=familiar))
        if not groups:raise ValueError('No current eligible proposals')
        groups.sort(key=priorities.group)
        plan=dict(id=ROUND,created=now(),seed=seed,models=models,groups=groups,deferred=deferred)
        superseded_rounds=('batch-round3-v1','batch-round3-v2') if ROUND=='batch-round3-v3' else ()
        for previous_id in superseded_rounds:
            previous=storage.meta(c,'review-batch-plan:'+previous_id,{}) or {}
            if previous.get('authorized'):
                prior_groups=previous['plan']['groups']
                prior_cases={p['case_id'] for g in prior_groups for p in g['proposals']}
                if answered&prior_cases or any(storage.meta(c,'review-batch-result:'+g['id'],{}) for g in prior_groups):
                    raise ValueError('Previous pending pilot already has review results')
                storage.remember(c,'review-batch-plan:'+previous_id,dict(previous,authorized=False,superseded_by=ROUND))
        storage.remember(c,'review-batch-plan:'+ROUND,dict(signature=pilot.pilot_signature(plan),authorized=True,plan=plan))
    visual.atomic_json(folder/PLAN,plan);render(folder,plan)
    print('Frozen proposals',sum(len(g['proposals']) for g in groups),'samples',sum(len(g['sample']) for g in groups),'deferred',len(deferred),flush=True)


def owner_review_media_matches(c,row,folder,identity_index,frozen):
    files,shared,media=queue.category_media(c,row,folder,identity_index)
    # An actual owner decision can materialize the same album as an individual
    # listing. That improves attribution without changing the reviewed photos.
    return media==frozen or not shared and digest('True',*sorted(files))==frozen


def sample_state(c,batch,folder=None,specs=None,identity_index=None):
    if batch.get('policy') == CALIBRATED_POLICY:
        import calibrated_review
        return calibrated_review.sample_state(c, batch, folder, specs, identity_index)
    samples={case_id for case_id in batch['sample']};proposals={p['case_id']:p for p in batch['proposals']}
    answers={r['case_id']:dict(r) for r in c.execute('''SELECT a.*,d.case_id AS derived FROM duplicate_review_answers a
                                                    LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id''') if r['case_id'] in samples and not r['derived']}
    wrong=[case_id for case_id,row in answers.items() if row['decision']!=proposals[case_id]['decision']]
    waiting=[];stale=[]
    if folder is not None and specs is not None:
        if identity_index is None:identity_index=nsfw_shadow.source_identities(c)
        archived=queue.archived_cases(c,[specs[cid] for cid in samples if cid in specs])
        for cid in samples:
            item=proposals[cid];answer=answers.get(cid);spec=specs.get(cid)
            if cid in wrong:continue
            if spec is None or cid in archived and (not answer or ROUND.startswith('night-')):stale.append(cid);continue
            if answer is None:
                if item['kind']=='nsfw':
                    try:row=storage.get(c,nsfw_policy.REVIEW_KIND,item['review_id'])
                    except LookupError:stale.append(cid);continue
                    if row['state']!='pending' or queue.nsfw_evidence(row)!=item['evidence'] or queue.category_media(c,row,folder,identity_index)[2]!=item['media'] or sorted({nsfw_policy.model_signature(c,d) for d in row.get('items',[row['item']])})!=item['source_signatures']:stale.append(cid)
                continue
            expected=sorted(item.get('keys',[]))
            if sorted(json.loads(answer['keys_json']))!=expected:stale.append(cid);continue
            if answer['status']!='applied':
                if answer['status']=='review' or answer['status']=='waiting' and answer.get('detail'):stale.append(cid)
                else:waiting.append(cid)
                continue
            if item['kind']=='nsfw':
                try:row=storage.get(c,nsfw_policy.REVIEW_KIND,item['review_id'])
                except LookupError:stale.append(cid);continue
                feedback=storage.meta(c,'nsfw:feedback:'+item['key'],{}) or {}
                if row['state']!=item['decision'] or feedback.get('decision')!=item['decision'] or queue.nsfw_evidence(row)!=item['evidence'] or not owner_review_media_matches(c,row,folder,identity_index,item['media']) or sorted({nsfw_policy.model_signature(c,d) for d in row.get('items',[row['item']])})!=item['source_signatures']:stale.append(cid)
            else:
                feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',expected).fetchone()
                members=[c.execute('SELECT family,variant FROM family_members WHERE edition=?',(key,)).fetchone() for key in expected]
                actual=('same' if tuple(members[0])==tuple(members[1]) else 'variants' if members[0][0]==members[1][0] else 'distinct') if all(members) else None
                if not feedback or feedback[0]!=item['decision'] or actual!=item['decision']:stale.append(cid)
    else:waiting=[cid for cid,row in answers.items() if row['status']!='applied']
    state='failed' if wrong else 'stale' if stale else 'passed' if len(answers)==len(samples) and not waiting else 'checking'
    return dict(state=state,answered=len(answers),wrong=wrong,waiting=waiting,stale=stale)


def transient_batch_lock(result):
    return (result.get('state')=='stale' and not result.get('stale') and not result.get('wrong')
            and any(message in str(result.get('error','')).lower() for message in ('database is locked','database table is locked')))


def active_versions_match(folder,plan,pending):
    """An owner control must not release invisible work from a superseded model."""
    kinds={p['kind'] for p in pending}
    workspace=folder/'nsfw-vision'
    if kinds & {'nsfw','family'}:
        roster=json.loads((workspace/'active-shadow-models.json').read_text('utf-8'))['models']
        if len(roster)!=5 or set(roster)!=set(plan['models']):return False
    if 'identity' in kinds:
        scope=json.loads((workspace/'auto-identity-learning-report.json').read_text('utf-8'))['scope']
        if not scope or scope!=plan.get('identity_scope'):return False
    return True


def apply_group(folder,batch,*,revalidated=False):
    database=folder/'personal.sqlite';manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'));review=Review(database,manifest);groups,_=identity_merge.read_snapshot(database)
    with review.lock,storage.db(database) as c:
        registered=storage.meta(c,'review-batch-plan:'+ROUND,{})
        plan=registered.get('plan',{});original=next((b for b in plan.get('groups',[]) if b['id']==batch['id']),None)
        sample=batch['sample'];case_ids={p['case_id'] for p in batch['proposals']}
        nightly=ROUND.startswith('night-')
        if nightly and revalidated:raise ValueError('Nightly retries require a fresh independent sample')
        variable_size=ROUND=='batch-round3-v3' or ROUND.startswith('batch-round4-') or nightly
        expected_sample=len(original['sample']) if original and variable_size else SAMPLE
        expected_size=len(original['proposals']) if original and variable_size else SIZE
        if not original or registered.get('authorized') is not True or registered.get('signature')!=pilot.pilot_signature(plan) or len(sample)!=expected_sample or len(set(sample))!=expected_sample or len(case_ids)!=expected_size or len(batch['proposals'])!=expected_size or not set(sample)<=case_ids:
            raise ValueError('Batch does not match an authorized review plan')
        if nightly and (not 1<=expected_size<=200 or expected_sample not in (min(15,expected_size),expected_size)):
            raise ValueError('Invalid nightly review coverage')
        proof=storage.meta(c,'review-batch-revalidation:'+batch['id'],{}) if revalidated else {}
        if batch!=original and not (proof.get('original')==pilot.pilot_signature(original) and proof.get('signature')==pilot.pilot_signature(batch)):
            raise ValueError('Batch differs from the authorized frozen proposals')
        existing_result=storage.meta(c,'review-batch-result:'+batch['id'],{})
        if existing_result and not transient_batch_lock(existing_result):
            if existing_result['state']!='stale' or proof.get('signature')!=pilot.pilot_signature(batch):return existing_result
        state=sample_state(c,batch,folder,review.specs)
        if state['state']!='passed':
            if transient_batch_lock(existing_result) and state['state'] in ('failed','stale'):
                storage.remember(c,'review-batch-result:'+batch['id'],state)
            return state
        answered={r['case_id']:dict(r) for r in c.execute('SELECT * FROM duplicate_review_answers')}
        identifiers=nsfw_shadow.source_identities(c);input_ids=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
        archived=queue.archived_cases(c,manifest['cases']) if nightly else set()
        applied={cid for cid,row in answered.items() if row['status']=='applied'}
        pending=[];stale=[]
        priorities=queue.ReviewPriorities(c)
        for item in sorted(batch['proposals'],key=priorities.proposal):
            cid=item['case_id']
            if cid in answered:
                existing=answered[cid]
                if existing['decision']!=item['decision'] or existing['status']!='applied':stale.append(cid)
                continue
            if item['kind'] == 'family':
                import calibrated_review
                if not calibrated_review.valid_family(plan, item, folder):
                    stale.append(cid)
                elif cid not in sample:
                    pending.append(item)
                continue
            if cid in archived:stale.append(cid);continue
            if item['kind']=='nsfw':
                row=storage.get(c,nsfw_policy.REVIEW_KIND,item['review_id'])
                if nightly and not night_category_eligible(plan,item):stale.append(cid);continue
                if nightly and any(f['input']!=nsfw_shadow.text_revision(row) for f in item['forecasts'] if plan['models'][f['model']]=='text'):stale.append(cid);continue
                if not stable_category(c,row,item,folder,identifiers,input_ids,source_items):stale.append(cid);continue
                if any(not c.execute('''SELECT 1 FROM nsfw_shadow_predictions WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND input_revision=? AND model=? AND score=?''',
                     (f['id'],f['cycle'],f['evidence'],f['media'],f['input'],f['model'],f['score'])).fetchone() for f in item['forecasts']):stale.append(cid);continue
            else:
                keys=item['keys'];affected=[groups[key] for key in keys if key in groups]
                if len(affected)!=2 or identity_revision(groups,keys)!=item['revision'] or not identity_merge.snapshot_unchanged(c,groups,affected):stale.append(cid);continue
                if nightly and item.get('method')=='night-consensus':
                    if not night_identity_eligible(c,manifest,groups,item,plan,answered=applied,archived=archived):stale.append(cid);continue
                    if not item.get('support') or identity_support(item,groups,c)!=item['support']:
                        stale.append(cid);continue
                else:
                    families={g.family for g in affected};feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',sorted(keys)).fetchone()
                    if sum(g.family in families for g in groups.values())!=2 or feedback and feedback[0]!=item['decision'] or any(pilot.protected_model(c,g) for g in affected) or pilot.propose(*affected,groups)!=item['algorithm']:stale.append(cid);continue
                    if item['algorithm']['rule']=='seller-dispatch' and (not item.get('dispatch_revision') or
                            dispatch_revision(c,*affected)!=item['dispatch_revision']):stale.append(cid);continue
            pending.append(item)
        if nightly and not active_versions_match(folder,plan,pending):
            stale.extend(item['case_id'] for item in pending)
        if stale:
            state.update(state='stale',stale=stale);storage.remember(c,'review-batch-result:'+batch['id'],state);return state
        storage.remember(c,'nsfw:model-batch-approved:'+batch['id'],dict(decisions={str(p['review_id']):p['decision'] for p in pending if p['kind']=='nsfw'},sample=batch['sample'],approved_at=now()))
        family_pending = [item for item in pending if item['kind'] == 'family']
        if family_pending:
            import pending_family_resolution
            cases = {item['case_id']:dict(input=item['row']['input'], decision=item['decision']) for item in family_pending}
            storage.remember(c, 'pending-family-batch-approved:'+batch['id'],
                             dict(sample=sample, cases=cases, approved_at=now()))
            for item in family_pending:
                pending_family_resolution.materialize(c, folder, item['row'],
                    dict(decision=item['decision'], note='Подтверждено общей контрольной выборкой.'), model_batch=batch['id'])
        for item in pending:
            if item['kind'] == 'family':
                continue
            cid=item['case_id'];decision=item['decision'];proof=f'Автоматическая сверка: все {len(batch["sample"])} контрольных ответов совпали в пакете {batch["id"]}.'
            if item['kind']=='nsfw':nsfw_policy.decide(c,item['review_id'],decision,proof,model_batch=batch['id'])
            else:
                identity_merge.merge(c,set(item['keys']),preserve_variants=decision=='variants',owner_confirmed=True)
            review.save_derived(c,cid,review.cases[cid],proof,'batch-validated',decision)
            c.execute("UPDATE duplicate_review_answers SET status='applied',detail=? WHERE case_id=?",(proof,cid))
        if nightly and pending and (not active_versions_match(folder,plan,pending) or
                manifest!=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))):
            raise ValueError('Модели или очередь обновились во время записи.')
        state.update(state='applied',automatic=len(pending),completed=now());storage.remember(c,'review-batch-result:'+batch['id'],state)
        return state


def revalidate_stale(folder,number,prediction_file):
    """Retry a passed batch only when its stale inputs yield the same strict proposals."""
    if ROUND.startswith('night-'):raise ValueError('Nightly retries require a fresh independent sample')
    plan=load_plan(folder)
    if not 1<=number<=len(plan['groups']):raise ValueError('Unknown batch number')
    batch=plan['groups'][number-1];database=folder/'personal.sqlite'
    forecasts=json.loads(prediction_file.read_text('utf-8'));by_id={}
    for forecast in forecasts:by_id.setdefault(forecast['id'],[]).append(forecast)
    with storage.db(database) as c:
        status=storage.meta(c,'review-batch-result:'+batch['id'],{})
        if status.get('state')!='stale' or not status.get('stale') or status.get('wrong') or status.get('answered')!=len(batch['sample']):raise ValueError('Batch is not an input-stale passed batch')
        stale=set(status['stale']);revised=[]
        identities=nsfw_shadow.source_identities(c);input_ids=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
        for item in batch['proposals']:
            if item['case_id'] not in stale:revised.append(item);continue
            if item['kind']!='nsfw' or item['case_id'] in batch['sample']:raise ValueError('Stale case requires owner review')
            row=storage.get(c,nsfw_policy.REVIEW_KIND,item['review_id']);cycle,evidence,media,revision=nsfw_shadow.current_revision(c,row,folder,identities,input_ids,source_items)
            if (cycle,evidence,media)!=tuple(item[k] for k in ('cycle','evidence','media')):raise ValueError('Visible evidence changed')
            fresh=by_id.get(item['review_id'],[]);scores={plan['models'][f['model']]:f for f in fresh if f['model'] in plan['models']}
            if set(scores)!=set(plan['models'].values()):raise ValueError('Missing frozen model forecasts')
            if any((f['cycle'],f['evidence'],f['media'],f['input'])!=(cycle,evidence,media,nsfw_shadow.text_revision(row) if mode=='text' else revision) for mode,f in scores.items()):raise ValueError('Forecast revision does not match fresh inputs')
            result=category_proposal(scores,set(scores)-{'text'})
            if result is None or result[0]!=item['decision']:raise ValueError('Decision changed on fresh inputs')
            if item.get('text_agreement') and ((result[0]=='adult')!=(scores['text']['score']>=.5) or
                    result[0]=='adult' and adult_age_conflict(row) or any(f.get('familiar') for f in scores.values())!=item['familiar']):
                raise ValueError('Updated prediction needs individual review')
            fresh=list(scores.values())
            updated=dict(item,input=revision,forecasts=fresh,confidence=result[1])
            if not stable_category(c,row,updated,folder,identities,input_ids,source_items):raise ValueError('Source changed')
            nsfw_shadow.record_predictions(c,fresh,folder)
            revised.append(updated)
        updated_batch=dict(batch,proposals=revised)
        storage.remember(c,'review-batch-revalidation:'+batch['id'],dict(original=pilot.pilot_signature(batch),signature=pilot.pilot_signature(updated_batch),cases=sorted(stale),at=now(),proposals=[p for p in revised if p['case_id'] in stale]))
    result=apply_group(folder,updated_batch,revalidated=True);render(folder,plan);return result


def render(folder,plan):
    manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'));specs={s['id']:s for s in manifest['cases']};token=(folder/'duplicate-review-live.key').read_text('ascii').strip()
    with closing(sqlite3.connect((folder/'personal.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;status=[];sample_sections=[];repair_sections=[];identity_index=nsfw_shadow.source_identities(c)
        for batch in plan['groups']:
            state=storage.meta(c,'review-batch-result:'+batch['id'],{}) or sample_state(c,batch,folder,specs,identity_index);status.append(dict(number=batch['number'],**state));failed=state['state'] in ('failed','stale') and not ROUND.startswith('night-')
            if ROUND.startswith('night-'):
                import nightly_review
                sample_sections.extend(nightly_review.sample_cards(batch, specs, f'{batch["number"]}/{len(plan["groups"])}'))
                continue
            for index,item in enumerate(batch['proposals'],1):
                cid=item['case_id'];spec=specs.get(cid)
                if spec is None:continue
                labels=queue.CATEGORY_OPTIONS if item['kind']=='nsfw' else queue.IDENTITY_OPTIONS
                if item['kind']=='identity' and item.get('method')=='night-consensus':description=f'Согласие двух локальных моделей, минимальная оценка решения {min(p["confidence"] for p in item["predictions"]):.2f}.'
                elif item['kind']=='identity':description=item['algorithm']['reason']
                elif item.get('method') in ('gallery-adult', 'gallery-ordinary'):
                    description = 'Согласие трёх визуальных моделей.' if item['decision']=='adult' else 'Согласие четырёх из пяти моделей.'
                elif item.get('method')=='mixed':description=f'Визуальные модели расходятся, средняя оценка решения {item["confidence"]:.2f}.'
                else:description=f'Согласие четырёх визуальных моделей'+(' и текста' if item.get('text_agreement') else '')+f', минимальная оценка решения {item["confidence"]:.2f}.'
                banner=f'<div class="pilot-proposal"><strong>Пакет {batch["number"]}/{len(plan["groups"])} · Карточка {index}/{len(batch["proposals"])} · Предложение алгоритма: {queue.esc(labels[item["decision"]])}</strong><br>{queue.esc(description)}</div>'
                copy=dict(spec);copy['html']=spec['html'].replace('<div class="cards">',banner+'<div class="cards">',1)
                if cid in batch['sample']:sample_sections.append(copy)
                if failed:repair_sections.append(copy)
        archived=queue.archived_cases(c,[*sample_sections,*repair_sections])
    queue.assemble(folder/CONTROL,dict(cases=sample_sections),token,8792,archived,pilot=True)
    queue.assemble(folder/REPAIR,dict(cases=repair_sections),token,8792,archived,pilot=True)
    visual.atomic_json(folder/STATUS,dict(id=ROUND,updated=now(),groups=status))
    return status


def tick(folder):
    plan=load_plan(folder);db=folder/'personal.sqlite';work=[];updates=[];specs={s['id']:s for s in json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))['cases']}
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;identity_index=nsfw_shadow.source_identities(c)
        registered=storage.meta(c,'review-batch-plan:'+ROUND,{})
        if registered.get('authorized') is not True or registered.get('signature')!=pilot.pilot_signature(plan):raise ValueError('Review plan is not approved and frozen')
        priorities=queue.ReviewPriorities(c)
        for batch in sorted(plan['groups'],key=priorities.group):
            prior=storage.meta(c,'review-batch-result:'+batch['id'],{})
            if prior:
                if transient_batch_lock(prior):work.append(batch)
                elif prior['state']=='failed':
                    if ROUND.startswith('night-'):
                        refreshed=sample_state(c,batch,folder,specs,identity_index)
                        if refreshed['answered']!=prior.get('answered') or refreshed['wrong']!=prior.get('wrong'):
                            updates.append((batch,dict(prior,answered=refreshed['answered'],wrong=refreshed['wrong'])))
                        continue
                    answers={r[0]:r[1] for r in c.execute('SELECT a.case_id,a.status FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id WHERE d.case_id IS NULL')}
                    recheck=storage.meta(c,'review-batch-recheck:'+batch['id']+'-manual-recheck-v1',{})
                    replacement={}
                    if recheck:
                        frozen=recheck['plan']
                        if frozen.get('review_only') is True and frozen.get('source_signature')==pilot.pilot_signature(batch) and recheck.get('signature')==pilot.pilot_signature(frozen):
                            replacement={p['original_case_id']:p['case_id'] for p in frozen['proposals']}
                    if all(answers.get(replacement.get(p['case_id'],p['case_id']))=='applied' for p in batch['proposals']):
                        updates.append((batch,dict(prior,state='manual-complete',answered=len(batch['proposals']),completed=now())))
                    else:
                        refreshed=sample_state(c,batch,folder,specs,identity_index)
                        if refreshed['answered']!=prior.get('answered') or refreshed['wrong']!=prior.get('wrong'):
                            updates.append((batch,dict(prior,answered=refreshed['answered'],wrong=refreshed['wrong'])))
                continue
            state=sample_state(c,batch,folder,specs,identity_index)
            if state['state'] in ('failed','stale'):updates.append((batch,state))
            elif state['state']=='passed':work.append(batch)
    for batch,state in updates:
        with storage.db(db) as c:
            if state['state']=='manual-complete':
                prior=storage.meta(c,'review-batch-result:'+batch['id'],{})
                if prior.get('state')=='failed':storage.remember(c,'review-batch-result:'+batch['id'],state)
            elif state['state']=='failed' and storage.meta(c,'review-batch-result:'+batch['id'],{}).get('state')=='failed':
                storage.remember(c,'review-batch-result:'+batch['id'],state)
            elif not storage.meta(c,'review-batch-result:'+batch['id']):
                current=sample_state(c,batch,folder,specs)
                if current['state'] in ('failed','stale'):storage.remember(c,'review-batch-result:'+batch['id'],current)
    for batch in work:
        try:apply_group(folder,batch)
        except (ValueError,LookupError,sqlite3.Error) as exc:
            if isinstance(exc,sqlite3.Error) and transient_batch_lock(dict(state='stale',error=str(exc))):
                print('Batch review retry:',exc,flush=True);continue
            with storage.db(db) as c:
                storage.remember(c,'review-batch-result:'+batch['id'],dict(state='stale',answered=len(batch['sample']),wrong=[],stale=[],error=str(exc)))
    return render(folder,plan)


def watch(folder):
    with (folder/LOCK).open('a+b') as lock:
        if os.name=='nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        while True:
            try:
                status=tick(folder)
                if status and all(row['state'] in ('applied','manual-complete','rechecked') for row in status):return
            except (OSError,ValueError,sqlite3.Error) as exc:print('Batch review retry:',exc,flush=True)
            time.sleep(10)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=['prepare','tick','watch']);parser.add_argument('--data',type=Path,default=Path('data'));parser.add_argument('--round',type=int,choices=[1,2,3,4],default=1);parser.add_argument('--nightly-plan');a=parser.parse_args()
    if a.nightly_plan:
        if a.action=='prepare':parser.error('Nightly packages are prepared by the nightly orchestrator')
        configure_nightly_round(a.nightly_plan)
    else:configure_round(a.round)
    {'prepare':prepare,'tick':tick,'watch':watch}[a.action](a.data.resolve())
