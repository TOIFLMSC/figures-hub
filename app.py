"""Figures Hub. Start with python app.py. Local, single-user, single worker only."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field

from domain import Settings, Shop, now, norm, accepts, score, digest
from worker import Worker, config
import storage as s
import albums
import qr_auth
import budget
import stores
import markets
import schedule
from tariffs import Tariff, Parcel
import comparisons
import watchpilot
import edition_checks
import private_config
from connections import bot_routes

ROOT=Path(__file__).parent.resolve()
DATA=Path(os.getenv('TIRAZH_DATA',str(ROOT/'data')))
PORT=int(os.getenv("TIRAZH_PORT","8787"))


class Action(BaseModel):
    id:int


class Edition(BaseModel):
    key:str
    note:str | None=Field(default=None,max_length=1200)


class Rules(Action):
    tariffs:list[Tariff]=Field(max_length=100)


class Verification(BaseModel):
    lot:str
    verified:bool
    version:str


class Add(Edition):
    id:int


def create_app(folder=DATA,background=True):
    paths={False:folder/'personal.sqlite',True:folder/'practice.sqlite'}
    login=qr_auth.build_router(folder)
    @asynccontextmanager
    async def lifespan(app):
        folder.mkdir(parents=True,exist_ok=True)
        workers=[]
        for mode,path in paths.items():
            s.setup(path)
            if background:
                w=Worker(path,mode)
                workers.append(w)
                w.thread.start()
        yield
        await login.shutdown()
        for w in workers:
            w.stop.set()
            w.thread.join(1)

    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    app.include_router(login)
    watchpilot.routes(app,paths[False])
    app.include_router(bot_routes(paths[False]))
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=["127.0.0.1","localhost","testserver"])

    @app.middleware("http")
    async def local_only(request:Request,call_next):
        if request.url.path.startswith('/api/'):
            if request.headers.get('sec-fetch-site')=='cross-site' or (request.method!='GET' and request.headers.get('X-Tirazh')!='1'):
                return JSONResponse({'detail':'Запрос разрешён из приложения'},403)
            if request.headers.get('origin') not in (None, str(request.base_url).rstrip('/')):
                return JSONResponse({'detail':'Проверьте адрес приложения'},403)
        response=await call_next(request)
        response.headers['Cache-Control']='private, max-age=86400, immutable' if (
            request.url.path.startswith('/api/media/') and response.status_code==200) else 'no-store'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'self'; img-src 'self' https: data:; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.exception_handler(LookupError)
    async def missing(request,exc):
        return JSONResponse({"detail":"Запись не найдена. Обновите страницу."},404)

    @app.get("/")
    def main():
        return FileResponse(ROOT/'static'/'index.html')

    @app.get('/cover/{index}')
    def cover(index:int):
        image=folder/f'marin{index}.jpg'
        if not image.is_file():
            raise HTTPException(404)
        return FileResponse(image,media_type="image/jpeg")

    @app.get('/api/media/{name}')
    def gallery_photo(name:str):
        if not albums.FILE.fullmatch(name):
            raise HTTPException(404)
        image=folder/'media'/name
        if (not image.is_file() or image.is_symlink()
                or image.resolve().parent!=folder.resolve()/'media'):
            raise HTTPException(404)
        return FileResponse(image,headers={'X-Content-Type-Options':'nosniff',
                                           'Cross-Origin-Resource-Policy':'same-origin'})

    @app.get('/api/state')
    def state(demo:bool=False):
        with s.db(paths[demo]) as c:
            def public(kind):
                return [{k:v for k,v in row.items() if k not in ('thread_id','revision')}
                        for row in s.rows(c,kind)]
            events=[dict(id=r['id'],interest=r['interest'],item=json.loads(r['value']),status=r['status'],created=r['created'])
                    for r in c.execute("SELECT * FROM notices WHERE status!='База' ORDER BY id DESC LIMIT 100")]
            shops=public('shops')
            library=stores.describe_costs(s.library(c),shops)
            comparisons.describe(c,library)
            searches=public('searches')
            for search in searches:
                for item in search.get('results',[]):
                    edition_checks.annotate(item)
            interests=public('interests')
            for q in interests:
                art=s.meta(c,'portrait:'+str(q['id']),{})
                if art.get('query')==q['query'] and art.get('kind')==q['kind']:
                    q['portrait']='/api/media/'+art['file']
                    q['credit']=art.get('source','')
                    q['focus']=art.get('focus')
            return dict(watchpilot=watchpilot.report(c) if not demo else None,
                    config=dict(config(demo),used=s.meta(c,'calls:'+now()[:10],0),
                      qr=not demo and qr_auth.configured(),botTest=s.meta(c,'bot_test'),markets=markets.catalog(''),
                      alerts=not demo and os.getenv('FIGURES_HUB_ALERTS')=='1',stats=budget.report(c),
                      limit=budget.daily_cap(c),schedule=schedule.read(c),ceiling=budget.caps()[0],error=s.meta(c,'tg_error','')),
                    shops=shops,reports=public('reports'),interests=interests,searches=searches,
                    jobs=s.rows(c,'jobs',80),notices=events,library=library)

    @app.post('/api/estimate')
    def estimate(data:Parcel,demo:bool=False):
        with s.db(paths[demo]) as c:
            return stores.estimate(c,data)

    @app.post('/api/compare')
    def compare(data:Edition,demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[demo]) as c:
            comparisons.enqueue(c,data.key)
        return {'ok':True}

    @app.get('/api/markets')
    def catalog(query:str=''):
        return markets.catalog(query[:180])

    @app.post('/api/schedule')
    def schedule_settings(data:schedule.Schedule,demo:bool=False):
        if data.daily_limit>budget.caps()[0]:
            raise HTTPException(422,'Это больше лимита процесса.')
        with s.db(paths[demo]) as c:
            s.remember(c,'schedule',data.model_dump())
        return {'ok':True}

    @app.post('/api/tariffs')
    def tariffs(data:Rules,demo:bool=False):
        with s.db(paths[demo]) as c:
            try:
                return {'updated':stores.change_rules(c,s.get(c,'shops',data.id),data.tariffs)}
            except ValueError as exc:
                raise HTTPException(422,'Проверьте источник, даты и значения тарифа.') from exc

    @app.post('/api/verify')
    def verify(data:Verification,demo:bool=False):
        with s.db(paths[demo]) as c:
            row=c.execute("SELECT value FROM listings WHERE lot=?",(data.lot,)).fetchone()
            if not row:
                raise LookupError()
            current=json.loads(row[0])
            if digest(s.signature(current),current["evidence"])!=data.version:
                raise HTTPException(409,'Цена или источник изменились. Откройте карточку заново.')
            try:
                s.set_price_verified(c,data.lot,data.verified)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None
        return {'ok':True}

    @app.post("/api/shops")
    def shop(data:Shop,demo:bool=False):
        with s.db(paths[demo]) as c:
            try:
                return {"id":stores.upsert(c,data)}
            except ValueError as exc:
                raise HTTPException(409,str(exc)) from None

    @app.post("/api/research")
    def repeat_shop(data:Action,demo:bool=False):
        with s.db(paths[demo]) as c:
            return {'job':s.enqueue(c,'shops',data.id,'refresh')}

    @app.post("/api/interests")
    def interest(data:Settings,demo:bool=False):
        validate_search(data)
        with s.db(paths[demo]) as c:
            if any(norm(q['query'])==norm(data.query) and q['kind']==data.kind and
                   q["id"]!=data.id for q in s.rows(c,'interests')):
                raise HTTPException(409,'Такой интерес уже есть. Отредактируйте его в списке.')
            q=dict(data.model_dump(),revision=uuid4().hex,paused=False,created=now(),gaps=[])
            if data.id:
                previous=s.get(c,'interests',data.id)
                q.update(paused=previous['paused'],created=previous['created'])
                if previous['query']==q['query'] and previous['kind']==q['kind']:
                    for field in ('thread_id','canonical','franchise'):
                        if field in previous:
                            q[field]=previous[field]
                c.execute("UPDATE notices SET status='Отменено' WHERE interest=? AND status='Ожидает'",(data.id,))
            q['id']=s.save(c,'interests',q)
            if not q['paused']:
                s.refresh_links(c,q)
                s.enqueue(c,'interests',q['id'])
            return {'id':q['id']}

    @app.post("/api/interest/{action}")
    def update(action:Literal['remove','pause','refresh','more'],data:Action,demo:bool=False):
        with s.db(paths[demo]) as c:
            q=s.get(c,'interests',data.id)
            if action in ("refresh","more"):
                if q['paused']:
                    raise HTTPException(409,"Сначала возобновите интерес")
                s.enqueue(c,'interests',data.id,action)
            else:
                c.execute("UPDATE notices SET status='Отменено' WHERE interest=? AND status='Ожидает'",(data.id,))
                if action=='pause':
                    s.save(c,'interests',dict(q,paused=not q['paused'],revision=uuid4().hex))
                    if q['paused']:
                        s.refresh_links(c,q)
                        s.enqueue(c,'interests',q['id'])
                else:
                    c.execute("DELETE FROM matches WHERE interest=?",(data.id,))
                    c.execute("DELETE FROM records WHERE kind='interests' AND id=?",(data.id,))
            return {"ok":True}

    @app.post("/api/searches")
    def search(data:Settings,demo:bool=False):
        validate_search(data)
        with s.db(paths[demo]) as c:
            q=dict(data.model_dump(),id=0,notify=False,revision=uuid4().hex,created=now(),gaps=[])
            q['results']=[]
            for row in c.execute('SELECT value FROM listings'):
                d=json.loads(row[0])
                rank=score(q,d)
                if rank and accepts(q,d) and s.within(q,d):
                    q['results'].append(dict(d,rank=rank))
            n=s.save(c,'searches',q)
            s.enqueue(c,'searches',n)
            return {'id':n}

    def validate_search(data):
        if data.minimum and data.budget and data.minimum>data.budget:
            raise HTTPException(422,'Минимальная цена превышает максимальную.')
        try:
            markets.selection(data.markets,data.query)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc

    @app.post("/api/save")
    def pin_result(data:Add,demo:bool=False):
        with s.db(paths[demo]) as c:
            matches=[d for d in s.get(c,'searches',data.id)['results'] if d['key']==data.key]
            if not matches:
                raise LookupError()
            for d in matches:
                if not c.execute('SELECT 1 FROM listings WHERE lot=?',(d['lot'],)).fetchone():
                    s.store_item(c,d)
            c.execute("UPDATE editions SET manual=1 WHERE key=?",(data.key,))
        return {"ok":True}

    @app.post("/api/edition")
    def edition(data:Edition,demo:bool=False):
        with s.db(paths[demo]) as c:
            if data.note is None:
                r=c.execute("UPDATE editions SET favorite=1-favorite WHERE key=?",(data.key,))
            else:
                r=c.execute("UPDATE editions SET note=? WHERE key=?",(data.note,data.key))
            if not r.rowcount:
                raise LookupError()
            if data.note is None and not demo:
                if c.execute('SELECT favorite FROM editions WHERE key=?',(data.key,)).fetchone()[0]:
                    comparisons.enqueue(c,data.key)
                else:
                    comparisons.cancel(c,data.key)
            return {"ok":True}

    app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
    return app


app=create_app()
if __name__=="__main__":
    import uvicorn
    private_config.load()
    uvicorn.run(app,host='127.0.0.1',port=PORT,access_log=False)
