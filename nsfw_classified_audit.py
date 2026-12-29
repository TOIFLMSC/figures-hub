"""Prospective re-audit of accepted labels; answers are isolated from catalogue decisions."""
from argparse import ArgumentParser
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
import json
import random
import secrets
import sqlite3

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
import uvicorn

import albums
import batch_review
from domain import digest, now
import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import nsfw_visual_learning as visual


PLAN='nsfw-classified-audit.json'
CONTROL='nsfw-classified-audit.html'
REPAIR='nsfw-classified-audit-full.html'
DIFFERENCES='nsfw-classified-audit-disagreements.html'
STATUS='nsfw-classified-audit-status.json'
DATABASE='nsfw-classified-audit.sqlite'
TOKEN='nsfw-classified-audit.key'
PORT=8793


def packages(proposals,seed,size=100,sample_size=5):
    if len({p['id'] for p in proposals})!=len(proposals):raise ValueError('Duplicate audit card')
    rng=random.Random(seed);groups=[]
    for start in range(0,len(proposals),size):
        rows=proposals[start:start+size]
        group=dict(number=len(groups)+1,proposals=rows,sample=rng.sample([p['id'] for p in rows],min(sample_size,len(rows))))
        groups.append(group)
    return groups


def prepare(folder):
    if (folder/PLAN).exists() or (folder/DATABASE).exists():
        audit=Audit(folder);audit.render(initial=True);return audit.plan
    w=folder/'nsfw-vision'
    training=json.loads((w/'all-classified-audit-training.json').read_text('utf-8'))
    dataset=json.loads((w/'all-classified-audit-current.json').read_text('utf-8'))
    evaluation=json.loads((w/'comment-all-classified-audit-evaluation.json').read_text('utf-8'))
    gallery=json.loads((w/'gallery-all-classified-audit-evaluation.json').read_text('utf-8'))
    if dataset.get('audit_only') is not True or evaluation['captured']!=training['captured'] or gallery['captured']!=training['captured']:
        raise ValueError('Audit data or model snapshot mismatch')
    modes={m['model']:m['mode'] for m in evaluation['candidates']};modes[gallery['shadow_candidate']['model']]='clip-per-frame'
    owner_keys={r['key'] for r in training['rows'] if r['origin']=='owner'}
    weak_keys={r['key'] for r in training['rows'] if r['origin'] in ('seller-channel','seller-18plus')}
    visual_modes=set(modes.values())-{'text'}
    if visual_modes!={'clip-image','dinov2-image','dinov2-fusion','clip-per-frame'}:raise ValueError('Missing visual models')
    predictions={}
    for forecast in json.loads((w/'all-classified-audit-predictions.json').read_text('utf-8')):
        if forecast['model'] in modes:predictions.setdefault(forecast['id'],{})[modes[forecast['model']]]=forecast
    proposals=[]
    for row in sorted(dataset['rows'],key=lambda r:(r.get('answered_at') or '',str(r['id']))):
        scores=predictions.get(row['id'],{})
        if 'text' not in scores or any((f['cycle'],f['evidence'],f['media'],f['input'])!=(row['cycle'],row['evidence'],row['media'],row['text_input'] if mode=='text' else row['input']) for mode,f in scores.items()):
            raise ValueError(f'Missing current forecast for {row["id"]}')
        if visual_modes<=scores.keys():
            decision,confidence,method=batch_review.category_proposal(scores,visual_modes,strict=False)
        elif set(scores)=={'text'}:
            score=scores['text']['score'];decision='adult' if score>=.5 else 'excluded';confidence=max(score,1-score);method='text-only'
        else:raise ValueError(f'Partial visual forecast for {row["id"]}')
        cid='A-'+digest('classified-audit-v1',dataset['captured'],str(row['id']),row['input'])
        proposals.append(dict(id=cid,source_id=row['id'],key=row['key'],previous=row['previous'],previous_origin=row['previous_origin'],
                              answered_at=row['answered_at'],date_basis=row['date_basis'],decision=decision,confidence=confidence,method=method,
                              trained_owner=row['key'] in owner_keys,trained_weak=row['key'] in weak_keys,
                              familiar=any(f.get('familiar') for f in scores.values()),
                              files=len(row['files']),displayed_photos=row['displayed_photos'],shared=row['shared'],
                              input=row['input'],cycle=row['cycle'],evidence=row['evidence'],media=row['media'],
                              forecasts=list(scores.values()),card_html=row['card_html']))
    seed=secrets.randbits(64);plan=dict(id='classified-audit-v1',created=now(),captured=dataset['captured'],training_captured=training['captured'],
                                       models=modes,seed=seed,coverage=dataset['coverage'],review_only=True,groups=packages(proposals,seed))
    visual.atomic_json(folder/PLAN,plan)
    audit=Audit(folder);audit.render(initial=True)
    return plan


class Audit:
    def __init__(self,folder):
        self.folder=Path(folder);self.path=self.folder/DATABASE;self.lock=RLock()
        self.last_failed=None
        with self.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS audit_plan(signature TEXT PRIMARY KEY NOT NULL, plan_json TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS audit_answers(case_id TEXT PRIMARY KEY, decision TEXT NOT NULL, note TEXT NOT NULL, updated TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS audit_history(case_id TEXT NOT NULL, decision TEXT NOT NULL, note TEXT NOT NULL, updated TEXT NOT NULL)')
            existing=c.execute('SELECT signature,plan_json FROM audit_plan').fetchone()
            if existing:
                self.plan=json.loads(existing['plan_json'])
                if existing['signature']!=pilot.pilot_signature(self.plan):raise ValueError('Frozen audit plan was modified')
                try:disk=json.loads((self.folder/PLAN).read_text('utf-8'))
                except (OSError,ValueError):disk=None
                if disk!=self.plan:visual.atomic_json(self.folder/PLAN,self.plan)
            else:
                self.plan=json.loads((self.folder/PLAN).read_text('utf-8'))
                c.execute('INSERT INTO audit_plan VALUES (?,?)',(pilot.pilot_signature(self.plan),json.dumps(self.plan,ensure_ascii=False)))
        if self.plan.get('review_only') is not True:raise ValueError('Invalid audit plan')
        self.proposals={p['id']:p for g in self.plan['groups'] for p in g['proposals']}
        token_path=self.folder/TOKEN
        if not token_path.exists():token_path.write_text(secrets.token_urlsafe(32),'ascii')
        self.token=token_path.read_text('ascii').strip()

    @contextmanager
    def connect(self):
        connection=sqlite3.connect(self.path,timeout=10);connection.row_factory=sqlite3.Row
        try:
            with connection:yield connection
        finally:connection.close()

    def state(self):
        with self.connect() as c:
            resolved={r['case_id'] for r in c.execute('SELECT DISTINCT case_id FROM audit_history')}
            result={}
            for r in c.execute('SELECT * FROM audit_answers'):
                cid=r['case_id'];answer=dict(decision=r['decision'],note=r['note'],updated=r['updated'],status='review' if r['decision']=='uncertain' else 'applied',detail='Ответ сохранён в аудите.')
                result[cid]=answer
                if cid in resolved:result[cid+'-resolve']=answer
            return result

    def submit(self,answers):
        if not isinstance(answers,dict) or any(cid.removesuffix('-resolve') not in self.proposals for cid in answers):raise ValueError('Неизвестная карточка аудита')
        with self.lock,self.connect() as c:
            for cid,answer in answers.items():
                if not isinstance(answer,dict) or answer.get('decision') not in ('adult','excluded','uncertain') or not isinstance(answer.get('note',''),str):raise ValueError('Неверный ответ аудита')
                original=cid.removesuffix('-resolve');resolving=original!=cid
                choice=answer['decision'];note=answer.get('note','');existing=c.execute('SELECT decision,note,updated FROM audit_answers WHERE case_id=?',(original,)).fetchone()
                if resolving and existing and existing['decision']=='uncertain' and choice in ('adult','excluded'):
                    c.execute('INSERT INTO audit_history VALUES (?,?,?,?)',(original,existing['decision'],existing['note'],existing['updated']))
                    c.execute('UPDATE audit_answers SET decision=?,note=?,updated=? WHERE case_id=?',(choice,note,now(),original))
                elif resolving and (not existing or not c.execute('SELECT 1 FROM audit_history WHERE case_id=?',(original,)).fetchone() or (existing['decision'],existing['note'])!=(choice,note)):
                    raise ValueError('Нет отложенного ответа для уточнения')
                elif existing and (existing['decision'],existing['note'])!=(choice,note):raise ValueError('Ответ уже сохранён')
                else:c.execute('INSERT OR IGNORE INTO audit_answers VALUES (?,?,?,?)',(original,choice,note,now()))
        self.render()
        state=self.state();return {cid:state[cid] for cid in answers}

    def group_status(self,group,answers):
        rows=group['proposals'];sample=set(group['sample'])
        sampled=[p for p in rows if p['id'] in sample and p['id'] in answers]
        wrong_model=[p['id'] for p in sampled if p['decision']!=answers[p['id']]['decision']]
        wrong_previous=[p['id'] for p in sampled if p['previous']!=answers[p['id']]['decision']]
        all_answers=[p for p in rows if p['id'] in answers]
        all_wrong_model=[p['id'] for p in all_answers if p['decision']!=answers[p['id']]['decision']]
        all_wrong_previous=[p['id'] for p in all_answers if p['previous']!=answers[p['id']]['decision']]
        failed=bool(all_wrong_model or all_wrong_previous or any(p['id']+'-resolve' in answers for p in rows))
        uncertain=sum(answers[p['id']]['decision']=='uncertain' for p in all_answers)
        status='manual-complete' if failed and len(all_answers)==len(rows) and not uncertain else 'failed' if failed else 'validated' if len(sampled)==len(sample) else 'checking'
        disagreements=[p for p in rows if p['previous']!=p['decision']]
        return dict(number=group['number'],state=status,total=len(rows),sample=len(sample),answered=len(sampled),manual_answers=len(all_answers),uncertain=uncertain,
                    wrong_model=wrong_model,wrong_previous=wrong_previous,all_wrong_model=all_wrong_model,all_wrong_previous=all_wrong_previous,
                    forecast_disagreements=len(disagreements),unreviewed_disagreements=sum(p['id'] not in answers for p in disagreements))

    def section(self,group,index,p,reopen=False):
        labels=queue.CATEGORY_OPTIONS;scores={self.plan['models'][f['model']]:f['score'] for f in p['forecasts']}
        if p['method']=='text-only':description=f'Доступен только текстовый прогноз: {scores["text"]:.2f} (NSFW).'
        else:
            support=sum(('adult' if value>=.5 else 'excluded')==p['decision'] for name,value in scores.items() if name!='text')
            description=f'Согласны {support} из 4 моделей с фото. Оценка {p["confidence"]:.2f}. Текст отдельно: {scores["text"]:.2f}.'
        warnings=[]
        if p['shared']:warnings.append('Общий альбом: проверь принадлежность фотографий.')
        if not p['displayed_photos']:warnings.append('В библиотеке пока нет фотографий этой позиции.')
        if p['trained_owner']:warnings.append('Ручная метка этой позиции использована при обучении.')
        elif p['trained_weak']:warnings.append('Позиция присутствовала в слабой разметке обучения.')
        elif p['familiar']:warnings.append('Связанный персонаж, модель или снимки встречались в обучении.')
        spec=dict(id=p['id']+('-resolve' if reopen else ''),kind='nsfw',keys=[],reason='Уточнение отложенного решения.' if reopen else 'Повторная проверка ранее сохранённой категории.',warnings=warnings)
        old=labels[p['previous']];new=labels[p['decision']]
        banner=(f'<div class="pilot-proposal"><strong>Пакет {group["number"]}/{len(self.plan["groups"])} · Карточка {index}/{len(group["proposals"])} · '
                f'Новый прогноз: {queue.esc(new)}</strong><br>{queue.esc("Ранее: "+old+". "+description)}</div>')
        spec['html']=queue.section(spec,[p['card_html']]).replace('<div class="cards">',banner+'<div class="cards">',1)
        if reopen:spec['html']=spec['html'].replace(f'<option value="uncertain">{queue.CATEGORY_OPTIONS["uncertain"]}</option>','')
        return spec

    def render(self,initial=False):
        with self.lock:
            answers=self.state();statuses=[self.group_status(g,answers) for g in self.plan['groups']]
            failed={s['number'] for s in statuses if s['state'] in ('failed','manual-complete')}
            if initial or not (self.folder/CONTROL).exists():
                sections=[self.section(g,i,p) for g in self.plan['groups'] for i,p in enumerate(g['proposals'],1) if p['id'] in g['sample']]
                queue.assemble(self.folder/CONTROL,dict(cases=sections),self.token,PORT,set(),pilot=True,audit=True)
            uncertain={cid for cid,answer in answers.items() if answer['decision']=='uncertain'}
            repair_signature=(failed,uncertain)
            if initial or repair_signature!=self.last_failed or not (self.folder/REPAIR).exists():
                sections=[self.section(g,i,p,p['id'] in uncertain) for g in self.plan['groups'] if g['number'] in failed for i,p in enumerate(g['proposals'],1)]
                queue.assemble(self.folder/REPAIR,dict(cases=sections),self.token,PORT,set(),pilot=True,audit=True);self.last_failed=repair_signature
                sections=[self.section(g,i,p,p['id'] in uncertain) for g in self.plan['groups'] for i,p in enumerate(g['proposals'],1) if p['decision']!=p['previous']]
                queue.assemble(self.folder/DIFFERENCES,dict(cases=sections),self.token,PORT,set(),pilot=True,audit=True)
            visual.atomic_json(self.folder/STATUS,dict(id=self.plan['id'],updated=now(),groups=statuses))


def create_app(audit):
    app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None);origin=f'http://127.0.0.1:{PORT}'

    @app.middleware('http')
    async def local(request: Request,call_next):
        cors=request.headers.get('origin')
        if request.headers.get('host')!=f'127.0.0.1:{PORT}' or cors not in (None,'null',origin):return JSONResponse({'detail':'Недопустимый адрес'},status_code=403)
        if request.url.path.startswith('/api/') and request.method=='OPTIONS':response=JSONResponse({})
        elif request.url.path.startswith('/api/') and not secrets.compare_digest(request.headers.get('x-review-token',''),audit.token):
            response=JSONResponse({'detail':'Неверный ключ'},status_code=403)
        else:response=await call_next(request)
        if cors=='null' and request.url.path.startswith('/api/'):
            response.headers['Access-Control-Allow-Origin']='null';response.headers['Access-Control-Allow-Methods']='GET, POST, OPTIONS';response.headers['Access-Control-Allow-Headers']='Content-Type, X-Review-Token';response.headers['Access-Control-Allow-Private-Network']='true'
        response.headers['Cache-Control']='no-store';response.headers['X-Frame-Options']='DENY';response.headers['Referrer-Policy']='no-referrer'
        return response

    @app.get('/')
    @app.get('/nsfw-classified-audit.html')
    def control():return FileResponse(audit.folder/CONTROL,media_type='text/html')

    @app.get('/repair')
    @app.get('/nsfw-classified-audit-full.html')
    def repair():return FileResponse(audit.folder/REPAIR,media_type='text/html')

    @app.get('/nsfw-classified-audit-disagreements.html')
    def disagreements():return FileResponse(audit.folder/DIFFERENCES,media_type='text/html')

    @app.get('/media/{name}')
    def media(name:str):
        p=audit.folder/'media'/name
        if not albums.FILE.fullmatch(name) or not p.is_file() or p.is_symlink():raise HTTPException(404)
        return FileResponse(p)

    @app.get('/api/state')
    def state():return audit.state()

    @app.get('/api/queue')
    def additions(offset:int=0):return dict(cases=[],archived=[],replacements={})

    @app.post('/api/decisions')
    def decisions(data:dict,ack:bool=False):
        try:return audit.submit(data)
        except ValueError as exc:raise HTTPException(409,str(exc)) from exc

    return app


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=('prepare','serve'));parser.add_argument('--data',type=Path,default=Path('data'));args=parser.parse_args();folder=args.data.resolve()
    if args.action=='prepare':
        plan=prepare(folder);print('Audit',sum(len(g['proposals']) for g in plan['groups']),'cases',sum(len(g['sample']) for g in plan['groups']),'control',flush=True)
    else:
        audit=Audit(folder);audit.render(initial=True);uvicorn.run(create_app(audit),host='127.0.0.1',port=PORT,access_log=False)
