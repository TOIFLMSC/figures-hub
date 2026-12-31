"""Persist owner samples and apply the remaining family forecasts only after a passed check."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import family_category
import nsfw_visual_learning as visual
import pending_family_resolution as pending
import storage as s
from domain import now


def _groups(plan):
    identities=set()
    for group in plan['groups']:
        cases={row['id']:row for row in group['rows']}
        sample=group['sample']
        if (not cases or len(cases)!=len(group['rows']) or identities.intersection(cases)
                or len(sample)!=min(8,len(cases)) or len(set(sample))!=len(sample) or not set(sample).issubset(cases)
                or group['total']!=len(cases) or group['decision'] not in ('adult','excluded','uncertain')
                or group['decision']=='uncertain' and len(sample)!=len(cases)
                or any(row['decision']!=group['decision'] or row['scope']!='pending-source-family'
                       and not (row['scope']=='existing-family' and group['decision']=='uncertain') for row in cases.values())):
            raise ValueError('Invalid frozen family pilot group')
        identities.update(cases)
    if plan.get('review_only') is not True or not identities:raise ValueError('Invalid frozen family pilot')
    return plan['groups']


def _append(review,plan,number,group,ids):
    rows=[dict(row,needs_review=True,pilot_group=f'{number}/{len(plan["groups"])}',
               pilot_position=position,pilot_total=len(group['rows']))
          for position,row in enumerate(group['rows'],1) if row['id'] in ids]
    added=review.append_followup(dict(created=plan['created'],dataset_captured=plan['dataset_captured'],rows=rows),set(ids))
    return added


def register(review,plan):
    """Freeze the exact candidates and sample before making cards available."""
    _groups(plan);review.refresh()
    with review.audit.lock,review.audit.connect() as c:
        c.execute('CREATE TABLE IF NOT EXISTS family_pending_batches(id TEXT PRIMARY KEY,signature TEXT NOT NULL,plan_json TEXT NOT NULL)')
        existing=c.execute('SELECT signature,plan_json FROM family_pending_batches WHERE id=?',(plan['id'],)).fetchone()
        if existing:
            frozen=json.loads(existing['plan_json'])
            if existing['signature']!=pilot.pilot_signature(frozen) or {k:v for k,v in frozen.items() if k!='created'}!={k:v for k,v in plan.items() if k!='created'}:raise ValueError('Family pilot already frozen')
            plan=frozen
        else:
            if any(row['id'] in review.cases for group in plan['groups'] for row in group['rows']):raise ValueError('A family has already been offered for review')
            reserved=set();review_ids=set()
            for stored in c.execute('SELECT signature,plan_json FROM family_pending_batches'):
                other=json.loads(stored['plan_json'])
                if stored['signature']!=pilot.pilot_signature(other):raise ValueError('Family pilot has been modified')
                for group in other['groups']:
                    for row in group['rows']:
                        reserved.add(row['id']);review_ids.update(row['review_ids'])
            if any(row['id'] in reserved or review_ids.intersection(row['review_ids']) for group in plan['groups'] for row in group['rows']):
                raise ValueError('A family or its source review is already reserved in another package')
            plan=dict(plan,created=now())
            c.execute('INSERT INTO family_pending_batches VALUES (?,?,?)',(plan['id'],pilot.pilot_signature(plan),json.dumps(plan,ensure_ascii=False)))
    return sum(_append(review,plan,number,group,group['sample']) for number,group in enumerate(plan['groups'],1))


def plans(review):
    with review.audit.connect() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_pending_batches'").fetchone():return []
        values=[]
        for row in c.execute('SELECT * FROM family_pending_batches ORDER BY rowid'):
            plan=json.loads(row['plan_json'])
            if row['signature']!=pilot.pilot_signature(plan) or row['id']!=plan['id']:raise ValueError('Family pilot has been modified')
            _groups(plan);values.append(plan)
        return values


def sample_gate(group,answers,applied):
    sample=group['sample'];received=[cid for cid in sample if cid in answers]
    if group['decision']=='uncertain':
        # Every case needs an owner answer. No automatic approval or model agreement.
        return 'manual',[]
    wrong=[cid for cid in received if answers[cid]['decision']!=group['decision']]
    if wrong:return 'failed',wrong
    if len(received)!=len(sample) or any(cid not in applied for cid in sample):return 'checking',[]
    return 'passed',[]


def _status(c,key):return s.meta(c,'pending-family-batch-result:'+key,{})


def tick(review):
    folder=review.folder;database=folder/'personal.sqlite';summary=[]
    work=[]
    for plan in plans(review):
        for number,group in enumerate(plan['groups'],1):
            work.append((plan,number,group))
    if not work:return summary
    with s.db(database,read_only=True) as c:
        priorities=queue.ReviewPriorities(c)
        work.sort(key=lambda job:min(priorities.family(row) for row in job[2]['rows']))
        ranks={row['id']:priorities.family(row) for _,_,group in work for row in group['rows']}
    for plan,number,group in work:
        batch=plan['id']+'-'+str(number)
        cases={r['id']:r for r in sorted(group['rows'],key=lambda row:ranks[row['id']])}
        _append(review,plan,number,group,group['sample'])
        answers=review.state();errors={}
        with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
            prior=_status(c,batch)
            if prior.get('state') in ('applied','manual-complete'):
                summary.append(dict(group=number,**prior));continue
            applied={cid:s.meta(c,'pending-family-application:'+cid) for cid in cases}
        if prior.get('state')=='manual-review':errors.update(prior.get('errors',{}))
        for cid in cases:
            if applied[cid] or cid not in answers or answers[cid]['decision'] not in ('adult','excluded'):continue
            try:
                with s.db(database) as c:applied[cid]=pending.apply_saved_answer(c,folder,cid)
                errors.pop(cid,None)
            except (ValueError,LookupError) as exc:errors[cid]=str(exc)
        applied={cid:r for cid,r in applied.items() if r}
        for cid in applied:errors.pop(cid,None)
        gate,wrong=sample_gate(group,answers,applied)
        manual=bool(gate=='manual' or wrong or errors or prior.get('state')=='manual-review')
        if gate=='passed' and not manual:
            try:
                with s.db(database) as c:
                    for cid in group['sample']:
                        result=applied[cid]
                        owner=family_category.confirmed_owner(c,result['family']);original=owner.get('original_review',{})
                        if (result.get('source')!='pending-family-review' or owner.get('source')!='pending-family-review'
                                or result.get('decision')!=group['decision'] or owner.get('category')!=group['decision']
                                or result.get('input')!=cases[cid]['input'] or original.get('id')!=cid
                                or any(original.get(field)!=cases[cid][field] for field in ('input','text_input'))):
                            raise ValueError('Контрольная галерея или подтверждение владельца изменились.')
                    remaining={cid:dict(input=row['input'],decision=row['decision']) for cid,row in cases.items() if cid not in applied}
                    import nsfw_shadow
                    if any(not nsfw_shadow.frame_guard(folder,cases[cid].get('forecasts',()),
                                cases[cid]['decision'],cases[cid]['files']) for cid in remaining):
                        raise ValueError('Нужна сверка независимых ракурсов галереи.')
                    s.remember(c,'pending-family-batch-approved:'+batch,dict(sample=group['sample'],cases=remaining,approved_at=now()))
                    for cid in remaining:pending.materialize(c,folder,cases[cid],dict(decision=group['decision'],note='Все контрольные решения по пакету совпали.'),model_batch=batch)
                    result=dict(state='applied',checked=len(group['sample']),automatic=len(remaining),manual=len(applied),total=len(cases),completed=now())
                    s.remember(c,'pending-family-batch-result:'+batch,result)
                summary.append(dict(group=number,**result));continue
            except (ValueError,LookupError) as exc:manual=True;errors['batch']=str(exc)
        if manual:_append(review,plan,number,group,cases)
        result=dict(state='manual-complete' if manual and len(applied)==len(cases) else 'manual-review' if manual else 'checking',
                    checked=sum(cid in answers for cid in group['sample']),manual=len(applied),total=len(cases),wrong=wrong,errors=errors)
        if result!=prior:
            with s.db(database) as c:s.remember(c,'pending-family-batch-result:'+batch,result)
        summary.append(dict(group=number,**result))
    if summary:visual.atomic_json(folder/'pending-family-batches-status.json',dict(updated=now(),groups=summary))
    return summary
