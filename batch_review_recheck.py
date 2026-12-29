"""Freeze fresh forecasts for manual review of a rejected NSFW package."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import json
import sqlite3

import albums
import batch_review as batches
from domain import now
import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import nsfw_policy
import nsfw_shadow
import nsfw_visual_learning as visual
import storage


def model_predictions(workspace, training):
    evaluation=json.loads((workspace/'comment-round2-repair-evaluation.json').read_text('utf-8'))
    gallery=json.loads((workspace/'gallery-round2-repair-evaluation.json').read_text('utf-8'))
    if evaluation['captured']!=training['captured'] or gallery['captured']!=training['captured']:
        raise ValueError('Training report and frozen heads use different snapshots')
    modes={candidate['model']:candidate['mode'] for candidate in evaluation['candidates']}
    modes[gallery['shadow_candidate']['model']]='clip-per-frame'
    if set(modes.values())!={'clip-image','dinov2-image','dinov2-fusion','clip-per-frame','text'}:
        raise ValueError('Missing expected classifier')
    predictions={}
    for forecast in json.loads((workspace/'round2-repair-predictions.json').read_text('utf-8')):
        if forecast['model'] in modes:
            predictions.setdefault(forecast['id'],{})[modes[forecast['model']]]=forecast
    return modes,predictions


def prepare(folder,number=5):
    batches.configure_round(2)
    plan=batches.load_plan(folder)
    if not 1<=number<=len(plan['groups']):raise ValueError('Unknown package')
    batch=plan['groups'][number-1];database=folder/'personal.sqlite';workspace=folder/'nsfw-vision'
    identifier=batch['id']+'-manual-recheck-v1';key='review-batch-recheck:'+identifier
    sample=set(batch['sample'])
    original=[(index,item) for index,item in enumerate(batch['proposals'],1) if item['case_id'] not in sample]
    all_ids={item['case_id'] for item in batch['proposals']}
    if len(batch['proposals'])!=100 or len(all_ids)!=100 or len(batch['sample'])!=8 or len(sample)!=8 or not sample<=all_ids or len(original)!=92:
        raise ValueError('Unexpected original package or control size')
    if any(item['kind']!='nsfw' for _,item in original):raise ValueError('Recheck requires an NSFW package')
    proposals=[]
    with storage.db(database) as c:
        registered=storage.meta(c,key,{})
        if registered:
            frozen=registered['plan']
            if registered['signature']!=pilot.pilot_signature(frozen) or frozen['source_signature']!=pilot.pilot_signature(batch) or frozen.get('review_only') is not True:
                raise ValueError('Recheck plan changed')
        else:
            status=storage.meta(c,'review-batch-result:'+batch['id'],{})
            answers={r['case_id']:dict(r) for r in c.execute('''SELECT a.case_id,a.decision,a.status FROM duplicate_review_answers a
                LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id WHERE d.case_id IS NULL''') if r['case_id'] in sample}
            wrong=any(answers.get(item['case_id'],{}).get('decision')!=item['decision'] for item in batch['proposals'] if item['case_id'] in sample)
            if status.get('state')!='failed' or set(answers)!=sample or not all(a['status']=='applied' for a in answers.values()) or not wrong:
                raise ValueError('Package has no completed failed sample')
            training=json.loads((workspace/'round2-repair-training.json').read_text('utf-8'))
            current=json.loads((workspace/'round2-repair-current.json').read_text('utf-8'))
            modes,predictions=model_predictions(workspace,training);required=set(modes.values())-{'text'}
            manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))
            rows={row['id']:row for row in current['rows'] if row['label']=='pending'}
            archive=queue.archived_cases(c,manifest['cases'])
            answered={row[0] for row in c.execute('SELECT case_id FROM duplicate_review_answers')}
            specs={(spec['review_id'],spec.get('cycle'),spec.get('evidence_revision'),spec.get('media_revision')):spec
                   for spec in manifest['cases'] if spec['kind']=='nsfw' and spec['id'] not in archive|answered}
            identities=nsfw_shadow.source_identities(c);input_ids=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
            excluded_media=albums.promotional_frames(folder)
            for index,item in original:
                rid=item['review_id'];row=rows.get(rid);scores=predictions.get(rid,{})
                if row is None or set(scores)!=set(modes.values()):raise ValueError(f'Missing fresh forecasts for review {rid}')
                if any((f['cycle'],f['evidence'],f['media'],f['input'])!=(row['cycle'],row['evidence'],row['media'],row['text_input'] if mode=='text' else row['input']) for mode,f in scores.items()):
                    raise ValueError(f'Forecast revision changed for review {rid}')
                spec=specs.get((rid,row['cycle'],row['evidence'],row['media']))
                if spec is None or 'class="preview empty"' in queue.strip_promotional_galleries(spec['html'],excluded_media):
                    raise ValueError(f'No current visible gallery for review {rid}')
                actual=storage.get(c,nsfw_policy.REVIEW_KIND,rid)
                decision,confidence,method=batches.category_proposal(scores,required,strict=False)
                proposal=dict(case_id=spec['id'],original_case_id=item['case_id'],original_index=index,review_id=rid,key=row['key'],
                              previous=item['decision'],decision=decision,confidence=confidence,method=method,forecasts=list(scores.values()),
                              cycle=row['cycle'],evidence=row['evidence'],media=row['media'],input=row['input'],
                              source_signatures=sorted({nsfw_policy.model_signature(c,d) for d in actual.get('items',[actual['item']])}))
                if not batches.stable_category(c,actual,proposal,folder,identities,input_ids,source_items):raise ValueError(f'Review {rid} is stale')
                proposals.append(proposal)
            if len(proposals)!=len(original) or len({p['case_id'] for p in proposals})!=len(original):raise ValueError('Incomplete recheck')
            forecasts=[f for p in proposals for f in p['forecasts']]
            nsfw_shadow.record_predictions(c,forecasts,folder)
            for f in forecasts:
                stored=c.execute('''SELECT score FROM nsfw_shadow_predictions WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND input_revision=? AND model=?''',
                                 (f['id'],f['cycle'],f['evidence'],f['media'],f['input'],f['model'])).fetchone()
                if not stored or abs(stored[0]-f['score'])>1e-8:raise ValueError('Forecast was not committed')
                f['score']=stored[0]
            for proposal in proposals:
                scores={modes[f['model']]:f for f in proposal['forecasts']}
                decision,confidence,method=batches.category_proposal(scores,required,strict=False)
                proposal.update(decision=decision,confidence=confidence,method=method)
            frozen=dict(id=identifier,created=now(),source_batch=batch['id'],source_signature=pilot.pilot_signature(batch),
                        training_captured=training['captured'],models=modes,review_only=True,proposals=proposals)
            storage.remember(c,key,dict(signature=pilot.pilot_signature(frozen),plan=frozen))
    render(folder,number,frozen)
    return frozen


def render(folder,number,plan):
    manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))
    specs={spec['id']:spec for spec in manifest['cases']};sections=[]
    labels=queue.CATEGORY_OPTIONS
    for index,item in enumerate(plan['proposals'],1):
        spec=specs.get(item['case_id'])
        if spec is None:raise ValueError('Recheck card is absent from the live manifest')
        scores={plan['models'][forecast['model']]:forecast['score'] for forecast in item['forecasts']}
        support=sum(('adult' if score>=.5 else 'excluded')==item['decision'] for mode,score in scores.items() if mode!='text')
        description=f'Согласны {support} из 4 моделей с фото. Оценка решения {item["confidence"]:.2f}. Текст отдельно: {scores["text"]:.2f} (оценка NSFW).'
        if item['method']=='mixed':description+=' Модели с фото расходятся.'
        previous=f'Прежний прогноз: {labels[item["previous"]]}.'
        banner=(f'<div class="pilot-proposal"><strong>Повторная сверка · {index}/{len(plan["proposals"])} · '
                f'Карточка {item["original_index"]}/100 · Новый прогноз: {queue.esc(labels[item["decision"]])}</strong><br>'
                f'{queue.esc(previous)} {queue.esc(description)}</div>')
        sections.append(dict(spec,html=spec['html'].replace('<div class="cards">',banner+'<div class="cards">',1)))
    with closing(sqlite3.connect((folder/'personal.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;archive=queue.archived_cases(c,sections)
    token=(folder/'duplicate-review-live.key').read_text('ascii').strip()
    prefix=f'duplicate-review-batches-round2-recheck-{number}'
    visual.atomic_json(folder/(prefix+'.json'),plan)
    queue.assemble(folder/(prefix+'.html'),dict(cases=sections),token,8792,archive,pilot=True)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('--data',type=Path,default=Path('data'));parser.add_argument('--group',type=int,default=5)
    args=parser.parse_args();plan=prepare(args.data.resolve(),args.group)
    print('Manual recheck proposals:',len(plan['proposals']),flush=True)
