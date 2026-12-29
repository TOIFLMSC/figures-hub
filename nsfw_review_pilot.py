"""Create a frozen mixed review pilot using the live owner-decision service."""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from argparse import ArgumentParser
import json
import sqlite3

from domain import now
import duplicate_review_pilot as identity_pilot
import duplicate_review_queue as queue
import identity_merge
import nsfw_policy
import nsfw_visual_learning as visual
import storage


def generate(data=Path('data')):
    workspace=data/'nsfw-vision';database=data/'personal.sqlite';manifest=json.loads((data/'duplicate-review-current.json').read_text('utf-8'))
    selection=json.loads((workspace/'comment-pilot-selection.json').read_text('utf-8'));experiment=json.loads((workspace/'comment-source-evaluation.json').read_text('utf-8'))
    frozen=json.loads((workspace/'comment-experiment-dataset.json').read_text('utf-8'));held={r['id']:r['key'] for r in frozen['rows'] if r['origin']=='pending' and r.get('pilot_held')}
    selected_keys={r['id']:r['key'] for r in selection['cases']}
    if len(selection['cases'])!=50 or len(selected_keys)!=50 or len(set(selected_keys.values()))!=50 or any(held.get(i)!=key for i,key in selected_keys.items()):
        raise ValueError('Pilot must contain exactly 50 unique held-out identities')
    dataset=json.loads((workspace/'dataset.json').read_text('utf-8'));rows={r['id']:r for r in dataset['rows'] if r['origin']=='pending'}
    candidates={x['model']:x['mode'] for x in experiment['candidates']};groups,_=identity_merge.read_snapshot(database)
    report_id='comment-source-pilot-v2';results=[];sections=[];by_case={s['id']:s for s in manifest['cases']}
    def make_section(spec,decision,reason):
        labels=queue.CATEGORY_OPTIONS if spec['kind']=='nsfw' else queue.IDENTITY_OPTIONS
        banner=f'<div class="pilot-proposal"><strong>№{len(sections)+1} · Предложение алгоритма: {queue.esc(labels[decision])}</strong><br>{queue.esc(reason)}</div>'
        copy=dict(spec);copy['html']=copy['html'].replace('<div class="cards">',banner+'<div class="cards">',1);return copy
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;archived=queue.archived_cases(c,manifest['cases']);answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')};current={r['id']:r for r in storage.rows(c,nsfw_policy.REVIEW_KIND)}
        cases={(s['review_id'],s.get('cycle'),s.get('evidence_revision'),s.get('media_revision')):s for s in manifest['cases'] if s['kind']=='nsfw' and s['id'] not in archived|answered}
        for chosen in selection['cases']:
            row=rows.get(chosen['id']);actual=current.get(chosen['id'])
            if not row or not actual or actual['state']!='pending' or row['key']!=chosen['key'] or actual['key']!=chosen['key']:raise ValueError('Pilot card was answered or changed; regenerate the holdout')
            key=(row['id'],row['cycle'],row['evidence'],row['media']);spec=cases.get(key)
            if not spec:raise ValueError('The live manifest does not yet contain the selected revision')
            forecasts={}
            for model,score,familiar,revision in c.execute('''SELECT model,score,familiar,input_revision FROM nsfw_shadow_predictions
                WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND owner_decision IS NULL''',key):
                if model not in candidates or familiar:continue
                expected=row['text_input'] if candidates[model]=='text' else row['input']
                if revision!=expected:continue
                forecasts[candidates[model]]=dict(model=model,score=score)
            if 'text' not in forecasts or bool(row['files']) and len(forecasts)<2:raise ValueError('Missing independent challenger forecasts for selected card')
            default=any(nsfw_policy.source_default(item) for item in actual.get('items',[actual['item']]))
            photo_scores=[f['score'] for mode,f in forecasts.items() if mode!='text']
            score=sum(photo_scores)/len(photo_scores) if photo_scores else forecasts['text']['score']
            prediction='adult' if default or score>=.5 else 'excluded'
            explanation=('Специализированный Telegram-канал, положительная метка по источнику. ' if default else 'Фото и признаки из комментариев. ' if photo_scores else 'Текст и признаки из комментариев. ')
            explanation+=' · '.join(f'{mode}: {f["score"]:.2f}' for mode,f in sorted(forecasts.items()))
            results.append(dict(case_id=spec['id'],kind='nsfw',review_id=row['id'],key=row['key'],decision=prediction,source_prior=default,score=score,forecasts=forecasts,cycle=row['cycle'],evidence=row['evidence'],media=row['media']))
            sections.append(make_section(spec,prediction,explanation))
        old=json.loads((data/'duplicate-pilot-round-3.json').read_text('utf-8'))['proposals'];identity_proposals=[]
        for old_case in old:
            cid=old_case['case_id'];spec=by_case.get(cid);keys=old_case['keys']
            if not spec or cid in archived|answered or len(keys)!=2 or not all(k in groups for k in keys):continue
            algorithm=identity_pilot.propose(groups[keys[0]],groups[keys[1]],groups)
            proposal=dict(case_id=cid,keys=keys,algorithm=algorithm);identity_proposals.append(proposal)
            results.append(dict(case_id=cid,kind='identity',keys=keys,decision=algorithm['decision'],algorithm=algorithm))
            sections.append(make_section(spec,algorithm['decision'],algorithm['reason']))
    if len(identity_proposals)<20 or not 50<=len(sections)<=100:raise ValueError('Pilot outside the requested size')
    with storage.db(database) as c:
        if identity_proposals:identity_pilot.freeze_pilot(c,report_id+'-identity',identity_proposals)
    token=(data/'duplicate-review-live.key').read_text('ascii').strip();output=data/'duplicate-review-comment-pilot.html'
    visual.atomic_json(data/'duplicate-review-comment-pilot.json',dict(id=report_id,created=now(),identity=identity_proposals,proposals=results))
    queue.assemble(output,dict(cases=sections),token,8792,set(),pilot=True)
    print('Pilot',len(sections),'NSFW',sum(r['kind']=='nsfw' for r in results),'identity',len(identity_proposals),output,flush=True)


def pilot_results(c,pilot):
    """Compare only actual owner answers with the frozen recommendations."""
    def counters():return dict(total=0,answered=0,compared=0,correct=0,wrong=0,model_abstained=0,owner_abstained=0,derived=0,media_changed=0)
    total=counters();scopes=defaultdict(counters);outcomes=[]
    for proposal in pilot['proposals']:
        scope='identity' if proposal['kind']=='identity' else 'nsfw-source-prior' if proposal.get('source_prior') else 'nsfw-familiar' if proposal.get('familiar') else 'nsfw-other'
        counts=scopes[scope];total['total']+=1;counts['total']+=1
        answer=c.execute('''SELECT a.decision,a.note,a.status,a.updated,d.case_id FROM duplicate_review_answers a
            LEFT JOIN duplicate_review_derived d ON d.case_id=a.case_id WHERE a.case_id=?''',(proposal['case_id'],)).fetchone()
        if not answer:continue
        if answer[4]:total['derived']+=1;counts['derived']+=1;continue
        decision,note,status,updated=answer[:4];predicted=proposal['decision'];total['answered']+=1;counts['answered']+=1
        if proposal.get('gallery_cleaned'):outcome='media_changed'
        elif decision=='uncertain':outcome='owner_abstained'
        elif predicted=='uncertain':outcome='model_abstained'
        else:
            total['compared']+=1;counts['compared']+=1;outcome='correct' if decision==predicted else 'wrong'
        total[outcome]+=1;counts[outcome]+=1
        outcomes.append(dict(case_id=proposal['case_id'],kind=proposal['kind'],scope=scope,prediction=predicted,owner_decision=decision,
                             owner_note=note,application_status=status,answered_at=updated,outcome=outcome))
    return dict(id=pilot['id'],captured=now(),total=total,scopes=dict(scopes),outcomes=outcomes)


def write_results(data=Path('data')):
    for stem in ('duplicate-review-comment-pilot','duplicate-review-next-pilot'):
        path=data/(stem+'.json')
        if not path.exists():continue
        pilot=json.loads(path.read_text('utf-8'))
        with closing(sqlite3.connect((data/'personal.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as c:
            report=pilot_results(c,pilot)
        visual.atomic_json(data/(stem+'-results.json'),report)
        print('Owner pilot validation',pilot['id'],report['total'],flush=True)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',nargs='?',choices=['generate','results'],default='generate');args=parser.parse_args()
    if args.action=='generate':generate()
    else:write_results()
