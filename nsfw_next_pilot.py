"""Small follow-up pilot, frozen before the owner evaluates the new recommendations."""
from argparse import ArgumentParser
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import json
import sqlite3

import duplicate_review_pilot as identity_pilot
import duplicate_review_queue as queue
import identity_merge
import nsfw_policy
import nsfw_visual_learning as visual
import storage
from domain import now


REPORT_ID='comment-gallery-pilot-v3'
CATEGORY_COUNT=20
IDENTITY_COUNT=10


def read_state(folder):
    manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))
    return manifest,{case['id']:case for case in manifest['cases']}


def select_categories(c,rows,cases):
    owner=[row for row in rows if row['origin']=='owner'];scope=visual.training_scope(owner)
    scores=defaultdict(list)
    for rid,score in c.execute("SELECT review_id,score FROM nsfw_shadow_predictions WHERE model LIKE 'clip-per-frame-gallery@%' OR model LIKE 'dinov2-fusion-comments@%'"):
        scores[rid].append(score)
    candidates=[]
    for row in rows:
        if row['label']!='pending' or row.get('source_prior') or not row.get('files'):continue
        spec=cases.get((row['id'],row['cycle'],row['evidence'],row['media']))
        if spec is None:continue
        value=sum(scores[row['id']])/len(scores[row['id']]) if scores[row['id']] else .5
        candidates.append((row,spec,value,visual.is_familiar(row,scope)))
    selected=[];characters=set();file_names=set();used=set()
    def add(items,count):
        for row,spec,score,familiar in items:
            if count<=0 or len(selected)>=CATEGORY_COUNT:break
            if row['id'] in used or characters.intersection(row['characters']) or file_names.intersection(row['files']):continue
            selected.append(dict(id=row['id'],key=row['key'],case_id=spec['id'],previous_score=score,familiar=familiar))
            characters.update(row['characters']);file_names.update(row['files']);used.add(row['id']);count-=1
    # The exact postcard-only sibling is a regression example; evaluate it
    # separately from unrelated, previously unseen figures.
    target=[x for x in candidates if x[0]['id']==3427]
    add(target,1)
    independent=[x for x in candidates if not x[3]]
    add(sorted(independent,key=lambda x:x[2]),5)
    add(sorted(independent,key=lambda x:x[2],reverse=True),5)
    add(sorted(independent,key=lambda x:(abs(x[2]-.5),-len(x[0]['files']))),CATEGORY_COUNT)
    add(sorted(candidates,key=lambda x:(x[3],-len(x[0]['files']))),CATEGORY_COUNT)
    if len(selected)!=CATEGORY_COUNT:raise ValueError('Insufficient independent pending review cards')
    return selected


def select_identity(c,manifest,groups,archived,answered):
    buckets=defaultdict(list)
    for spec in manifest['cases']:
        keys=spec.get('keys',[])
        if spec['kind']=='nsfw' or spec['id'] in archived|answered or len(keys)!=2 or not all(k in groups for k in keys):continue
        a,b=(groups[k] for k in keys)
        if a.family==b.family or a.manual or b.manual:continue
        algorithm=identity_pilot.propose(a,b,groups)
        buckets[algorithm['rule']].append(dict(case_id=spec['id'],keys=keys,algorithm=algorithm))
    result=[];used=set()
    def take(rows,count):
        for row in rows:
            if count<=0 or len(result)>=IDENTITY_COUNT:break
            if any(k in used for k in row['keys']):continue
            result.append(row);used.update(row['keys']);count-=1
    for rule in ('explicit-multi-character-bundle','cross-seller-full-gallery'):take(buckets[rule],3)
    for rule,rows in buckets.items():
        if rows and rows[0]['algorithm']['decision']!='uncertain':take(rows,2)
    for rule,rows in buckets.items():take(rows,IDENTITY_COUNT)
    if len(result)!=IDENTITY_COUNT:raise ValueError('Insufficient identity review cases')
    return result


def prepare(folder):
    workspace=folder/'nsfw-vision';database=folder/'personal.sqlite';base=workspace/'next-selection-dataset.json'
    visual.build_dataset(database,base,channel_weak=False)
    manifest,_=read_state(folder);rows=json.loads(base.read_text('utf-8'))['rows'];groups,_=identity_merge.read_snapshot(database)
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;archived=queue.archived_cases(c,manifest['cases']);answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        eligible={(spec['review_id'],spec.get('cycle'),spec.get('evidence_revision'),spec.get('media_revision')):spec for spec in manifest['cases']
                  if spec['kind']=='nsfw' and spec['id'] not in archived|answered}
        categories=select_categories(c,rows,eligible);identity=select_identity(c,manifest,groups,archived,answered)
    visual.atomic_json(workspace/'next-pilot-selection.json',dict(id=REPORT_ID,created=now(),categories=categories,identity=identity))
    visual.build_dataset(database,workspace/'comment-next-dataset.json',channel_weak=True,held_keys={row['key'] for row in categories})
    print('Prepared',len(categories),'category cases and',len(identity),'identity cases',flush=True)


def render(folder):
    workspace=folder/'nsfw-vision';database=folder/'personal.sqlite';_,specs=read_state(folder);groups,_=identity_merge.read_snapshot(database)
    selection=json.loads((workspace/'next-pilot-selection.json').read_text('utf-8'));categories=selection['categories'];identity=selection['identity']
    if selection['id']!=REPORT_ID or len(categories)!=CATEGORY_COUNT or len(identity)!=IDENTITY_COUNT or len({x['case_id'] for x in [*categories,*identity]})!=CATEGORY_COUNT+IDENTITY_COUNT or len({x['key'] for x in categories})!=CATEGORY_COUNT:
        raise ValueError('Unexpected pilot size or duplicate cards')
    evaluation=json.loads((workspace/'comment-next-evaluation.json').read_text('utf-8'));modes={model['model']:model['mode'] for model in evaluation['candidates']}
    frame_report=json.loads((workspace/'gallery-next-evaluation.json').read_text('utf-8'))
    modes[frame_report['shadow_candidate']['model']]='clip-per-frame'
    dataset=json.loads((workspace/'comment-next-dataset.json').read_text('utf-8'));rows={row['id']:row for row in dataset['rows'] if row['label']=='pending'}
    if evaluation['captured']!=dataset['captured'] or frame_report['captured']!=dataset['captured']:raise ValueError('Model training did not use the frozen pilot dataset')
    if any(not rows.get(chosen['id'],{}).get('pilot_held') or rows[chosen['id']]['key']!=chosen['key'] for chosen in categories):raise ValueError('Pilot examples were not held out of training')
    held={row['key'] for row in dataset['rows'] if row.get('pilot_held')}
    models={model['model']:model for model in json.loads((workspace/'trained-models.json').read_text('utf-8'))}
    if any(held.intersection(models[model]['scope']['key']) for model in modes):raise ValueError('Pilot identities leaked into model training')
    forecasts=defaultdict(dict)
    selected_predictions=[]
    for prediction in json.loads((workspace/'next-pilot-predictions.json').read_text('utf-8')):
        model=prediction['model']
        if model not in modes or prediction['id'] not in {item['id'] for item in categories}:continue
        row=rows[prediction['id']];expected=row['text_input'] if modes[model]=='text' else row['input']
        if (prediction['cycle'],prediction['evidence'],prediction['media'],prediction['input'])!=(row['cycle'],row['evidence'],row['media'],expected):raise ValueError('Stale pilot prediction')
        forecasts[prediction['id']][modes[model]]=dict(model=model,score=prediction['score']);selected_predictions.append(prediction)
    sections=[];proposals=[]
    def add(spec,proposal,reason):
        labels=queue.CATEGORY_OPTIONS if spec['kind']=='nsfw' else queue.IDENTITY_OPTIONS
        banner=f'<div class="pilot-proposal"><strong>№{len(sections)+1} · Предложение алгоритма: {queue.esc(labels[proposal["decision"]])}</strong><br>{queue.esc(reason)}</div>'
        revised=dict(spec);revised['html']=spec['html'].replace('<div class="cards">',banner+'<div class="cards">',1)
        sections.append(revised);proposals.append(proposal)
    with storage.db(database) as c:
        import nsfw_shadow
        identities=nsfw_shadow.source_identities(c);input_identities=nsfw_shadow.source_identities(c,include_non_sale=True);source_items=nsfw_shadow.source_items(c)
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        for chosen in categories:
            row=rows[chosen['id']];spec=specs[chosen['case_id']];current=storage.get(c,nsfw_policy.REVIEW_KIND,row['id'])
            if spec['id'] in answered or current['state']!='pending' or not queue.matches_category(c,current,spec):raise ValueError('Category case changed before rendering')
            revision=nsfw_shadow.current_revision(c,current,folder,identities,input_identities,source_items)
            if revision!=(row['cycle'],row['evidence'],row['media'],row['input']) or spec['media_revision']!=row['media']:raise ValueError('Category evidence changed before rendering')
            values=forecasts[row['id']];photos=[item['score'] for mode,item in values.items() if mode!='text']
            if not photos or 'text' not in values:raise ValueError('Missing category forecasts')
            score=sum(photos)/len(photos);decision='adult' if score>=.5 else 'excluded'
            description='Оценка галереи и текста после новых решений владельца. '+' · '.join(f'{mode}: {value["score"]:.2f}' for mode,value in sorted(values.items()))
            add(spec,dict(case_id=spec['id'],kind='nsfw',review_id=row['id'],key=row['key'],decision=decision,score=score,forecasts=values,
                cycle=row['cycle'],evidence=row['evidence'],media=row['media'],familiar=chosen['familiar']),description)
        identity_pilot.freeze_pilot(c,REPORT_ID+'-identity',identity)
        for item in identity:
            if item['case_id'] in answered:raise ValueError('Identity case was answered before rendering')
            spec=dict(specs[item['case_id']]);cards=[queue.identity_card(groups[key],folder,chr(65+i)) for i,key in enumerate(item['keys'])]
            if any('class="preview empty"' in card for card in cards):raise ValueError('Identity card has no product photograph')
            spec['html']=queue.section(spec,cards)
            add(spec,dict(item,kind='identity',decision=item['algorithm']['decision']),item['algorithm']['reason'])
        identity_pilot.freeze_pilot(c,REPORT_ID,proposals)
        nsfw_shadow.record_predictions(c,selected_predictions,folder)
    token=(folder/'duplicate-review-live.key').read_text('ascii').strip();output=folder/'duplicate-review-next-pilot.html'
    visual.atomic_json(output.with_suffix('.json'),dict(id=REPORT_ID,created=now(),identity=identity,proposals=proposals))
    queue.assemble(output,dict(cases=sections),token,8792,set(),pilot=True)
    print('New pilot:',len(proposals),'cases',flush=True)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=['prepare','render']);parser.add_argument('--data',type=Path,default=Path('data'));args=parser.parse_args()
    (prepare if args.action=='prepare' else render)(args.data.resolve())
