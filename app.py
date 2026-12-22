"""Figures Hub. Start with python app.py. Local, single-user, single worker only."""
from contextlib import asynccontextmanager
import json
import os
import re
import secrets
import hashlib
import hmac
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.exceptions import RequestValidationError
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
import vk_bridge
import exchange
import parcel_reference
import vk_dataset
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


class VKKey(BaseModel):
    token:str=Field(min_length=10,max_length=512,pattern=r'^[a-zA-Z0-9_.-]+$')


class SavedParcel(BaseModel):
    lot:str
    weight_kg:float|None=Field(None,gt=0,le=10000)
    volume_weight_kg:float|None=Field(None,gt=0,le=10000)
    dimensions_cm:list[float]|None=Field(None,min_length=3,max_length=3)
    evidence:str=Field(min_length=1,max_length=1000)


class MoveListing(BaseModel):
    lot:str
    target:str=''


class PhotoAssignment(BaseModel):
    lot:str
    version:str
    positions:list[int]=Field(max_length=100)


class VKImport(BaseModel):
    source:str=Field(max_length=250)
    records:list[dict]=Field(min_length=1,max_length=200)
    watch:bool=False
    baseline:bool=False
    automatic_run:str=Field(default='',max_length=64,pattern=r'^[a-zA-Z0-9-]*$')


class VKHistoryScroll(BaseModel):
    position:int=Field(ge=0,le=10**9)
    extent:int=Field(ge=0,le=10**9)
    viewport:int=Field(ge=0,le=10**6)
    target:Literal['document','element']
    rendered:int=Field(ge=0,le=100000)
    page:Literal['wall','profile']|None=None
    visibility:Literal['visible','hidden']|None=None


class VKHistoryBatch(BaseModel):
    source:str=Field(max_length=250)
    run:str=Field(max_length=64)
    records:list[dict]=Field(max_length=200)
    state:Literal['scanning','visibility','boundary','stalled']
    missing:int=Field(0,ge=0,le=100000)
    scroll:VKHistoryScroll|None=None
    stagnant:int=Field(0,ge=0,le=1000)


class VKHistoryWindow(BaseModel):
    run:str=Field(max_length=64)
    generation:str=Field(max_length=64)
    state:Literal['waiting','visible','hidden','closed','changed','error','completed']


class VKMonitorSource(BaseModel):
    source:str=Field(max_length=250)
    state:Literal['waiting','loading','success','error','permission','removed','paused']
    due:int=Field(default=0,ge=0,le=10**13)
    last_attempt:int=Field(default=0,ge=0,le=10**13)
    last_success:int=Field(default=0,ge=0,le=10**13)
    posts:int=Field(default=0,ge=0,le=200)
    jobs:int=Field(default=0,ge=0,le=10000)
    skipped:int=Field(default=0,ge=0,le=10000)
    dated:int|None=Field(default=None,ge=0,le=200)
    with_photos:int|None=Field(default=None,ge=0,le=200)
    photos:int|None=Field(default=None,ge=0,le=4000)
    details:str=Field(default='',max_length=400)
    error:str=Field(default='',max_length=300)


class VKMonitorReport(BaseModel):
    enabled:bool
    interval:Literal[15,30,60]
    sources:list[VKMonitorSource]=Field(max_length=40)
    error:str=Field(default='',max_length=300)


def vk_wall_sources(c):
    return list(dict.fromkeys(v['url'] for shop in s.rows(c,'shops') for v in shop['sources']
                  if v['role'] not in ('Правила','Отзывы') and v['url'].startswith('https://vk.ru/')
                  and not v['url'].split('/')[-1].startswith(('topic','wall','album','market','product'))))


def vk_monitor_allowed(c):
    prefs=schedule.read(c)
    return prefs['active'] and prefs['monitor']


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

    @app.post('/api/vk/connect')
    def connect_vk(data:VKKey,demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            sources=[v['url'] for shop in s.rows(c,'shops') for v in shop['sources']
                     if v['url'].startswith('https://vk.ru/') and v['role'] not in ('Правила','Отзывы')]
        result=vk_bridge.check(sources,data.token)
        if not any(r['state']=='Доступно' for r in result):
            return {'connected':False,'sources':result}
        private_config.write('vk.json',{'token':data.token})
        with s.db(paths[False]) as c:
            s.remember(c,'vk:checks',result)
        return {'connected':True,'sources':result}

    @app.post('/api/vk/import')
    def import_vk(data:VKImport,demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            try:
                return vk_dataset.enqueue(c,data.source,data.records)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None

    @app.post('/api/vk/pair')
    def pair_extension(demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        token=secrets.token_urlsafe(32)
        with s.db(paths[False]) as c:
            s.remember(c,'vk:extension-key',hashlib.sha256(token.encode()).hexdigest())
            s.remember(c,'vk:browser-monitor',{})
        return {'token':token}

    def authorize_extension(request,c):
        token=request.headers.get('Authorization','').removeprefix('Bearer ')
        saved=s.meta(c,'vk:extension-key','')
        if not saved or not token or not hmac.compare_digest(saved,hashlib.sha256(token.encode()).hexdigest()):
            raise HTTPException(403,'Подключите расширение заново.')

    @app.get('/api/vk/extension/sources')
    def extension_sources(request:Request):
        with s.db(paths[False]) as c:
            authorize_extension(request,c)
            return {'sources':vk_wall_sources(c),'monitorAllowed':vk_monitor_allowed(c),
                    'history':vk_dataset.history_status(c,vk_wall_sources(c)),
                    'historyPaused':vk_dataset.history_paused(c),
                    'historyReady':[source for source in vk_wall_sources(c) if vk_dataset.history_owner(c,source)],
                    'historyOwners':{source:owner for source in vk_wall_sources(c)
                        if (owner:=vk_dataset.history_owner(c,source))}}

    @app.post('/api/vk/history/start')
    def start_vk_history(demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            try:
                return vk_dataset.history_start(c,vk_wall_sources(c),uuid4().hex)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None

    @app.post('/api/vk/history/visible')
    def start_visible_vk_history(demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            try:
                return vk_dataset.history_visible(c,vk_wall_sources(c),uuid4().hex)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None

    @app.post('/api/vk/extension/history-window')
    def extension_history_window(request:Request,data:VKHistoryWindow):
        with s.db(paths[False]) as c:
            authorize_extension(request,c)
            try:
                return vk_dataset.history_window(c,data.run,data.generation,data.state)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None

    @app.post('/api/vk/history/retry')
    def retry_vk_history(demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            try:
                return vk_dataset.history_retry(c,vk_wall_sources(c),uuid4().hex)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None

    @app.post('/api/vk/history/stop')
    def stop_vk_history(demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            plan=s.meta(c,vk_dataset.HISTORY,{})
            plan['active']=False
            if plan.get('mode')=='visible':plan['window']=dict(state='stopped',checked=now())
            s.remember(c,vk_dataset.HISTORY,plan)
            return plan

    @app.post('/api/vk/extension/history')
    def extension_history(request:Request,data:VKHistoryBatch):
        with s.db(paths[False]) as c:
            authorize_extension(request,c)
            if not vk_monitor_allowed(c) or data.source not in vk_wall_sources(c):
                raise HTTPException(409,'Автоматический сбор приостановлен или источник отключён.')
            try:
                return vk_dataset.history_batch(c,data.source,data.run,data.records,data.state,data.missing,
                    scroll=data.scroll.model_dump() if data.scroll else None,stagnant=data.stagnant)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None

    @app.post('/api/vk/extension/report')
    def extension_report(request:Request,data:VKMonitorReport):
        with s.db(paths[False]) as c:
            authorize_extension(request,c)
            allowed=set(vk_wall_sources(c))
            report=data.model_dump()
            report['sources']=[v for v in report['sources'] if v['source'] in allowed]
            s.remember(c,'vk:browser-monitor',dict(report,heartbeat=now()))
        return {'ok':True}

    @app.post('/api/vk/extension/import')
    def extension_import(request:Request,data:VKImport):
        with s.db(paths[False]) as c:
            authorize_extension(request,c)
            if (data.watch or data.automatic_run) and (not vk_monitor_allowed(c) or data.source not in vk_wall_sources(c)):
                raise HTTPException(409,'Автоматический сбор приостановлен или источник отключён.')
            try:
                key='vk:automatic-run:'+data.source
                automatic=bool(data.automatic_run)
                baseline=data.baseline or (automatic and s.meta(c,key)!=data.automatic_run)
                result=vk_dataset.enqueue(c,data.source,data.records,watch=data.watch or automatic,baseline=baseline)
                if automatic and result['posts']:
                    s.remember(c,key,data.automatic_run)
                metrics=s.meta(c,'vk:browser-state:'+data.source,{}) if result['posts'] else {}
                return dict(result,dated=metrics.get('dated',0),with_photos=metrics.get('with_photos',0),photos=metrics.get('photos',0))
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=["127.0.0.1","localhost","testserver"])

    @app.middleware("http")
    async def local_only(request:Request,call_next):
        extension=request.url.path.startswith('/api/vk/extension/')
        origin=request.headers.get('origin','')
        allowed_origin=bool(re.fullmatch(r'chrome-extension://[a-p]{32}',origin))
        if extension:
            if origin and not allowed_origin:
                return JSONResponse({'detail':'Нужен запрос расширения браузера.'},403)
            if request.method=='POST' and int(request.headers.get('content-length','0') or '0')>8_000_000:
                return JSONResponse({'detail':'Слишком большая выборка.'},413)
            if request.method=='OPTIONS' and allowed_origin:
                return JSONResponse({},headers={'Access-Control-Allow-Origin':origin,
                    'Access-Control-Allow-Methods':'GET, POST','Access-Control-Allow-Headers':'Authorization, Content-Type'})
        elif request.url.path.startswith('/api/'):
            if request.headers.get('sec-fetch-site')=='cross-site' or (request.method!='GET' and request.headers.get('X-Tirazh')!='1'):
                return JSONResponse({'detail':'Запрос разрешён из приложения'},403)
            if request.headers.get('origin') not in (None, str(request.base_url).rstrip('/')):
                return JSONResponse({'detail':'Проверьте адрес приложения'},403)
        response=await call_next(request)
        if extension and allowed_origin:
            response.headers['Access-Control-Allow-Origin']=origin
        response.headers['Cache-Control']='private, max-age=86400, immutable' if (
            request.url.path.startswith('/api/media/') and response.status_code==200) else 'no-store'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'self'; img-src 'self' https: data:; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.exception_handler(LookupError)
    async def missing(request,exc):
        return JSONResponse({"detail":"Запись не найдена. Обновите страницу."},404)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request,exc):
        # Do not echo submitted credentials from Pydantic's error input field.
        if request.url.path=='/api/vk/connect':
            return JSONResponse({'detail':'Проверьте формат ключа VK.'},422)
        from fastapi.exception_handlers import request_validation_exception_handler
        return await request_validation_exception_handler(request,exc)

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
                return [{k:v for k,v in row.items() if k not in ('thread_id','revision','posts')}
                        for row in s.rows(c,kind)]
            events=[dict(id=r['id'],interest=r['interest'],item=json.loads(r['value']),status=r['status'],created=r['created'])
                    for r in c.execute("SELECT * FROM notices WHERE status!='База' ORDER BY id DESC LIMIT 100")]
            shops=public('shops')
            library=stores.describe_costs(s.library(c),shops)
            fx=s.meta(c,'exchange:rates',{})
            parcels=s.meta(c,'parcel:references',[])
            for group in library:
                for item in group['offers']:
                    exchange.describe(item,fx)
                    parcel_reference.attach(item,parcels)
                    item['parcel_examples']=parcel_reference.comparable(item,parcels)
                    if item.get('parcel_reference') or item.get('parcel_examples'):
                        item['costs']=__import__('tariffs').describe(item,shops)
            comparisons.describe(c,library)
            searches=public('searches')
            for search in searches:
                s.annotate_source_photos(search.get('results',[]))
                for item in search.get('results',[]):
                    edition_checks.annotate(item)
                    item['costs']=__import__('tariffs').describe(item,shops)
                    exchange.describe(item,fx)
            interests=public('interests')
            for q in interests:
                art=s.meta(c,'portrait:'+str(q['id']),{})
                if art.get('query')==q['query'] and art.get('kind')==q['kind']:
                    q['portrait']='/api/media/'+art['file']
                    q['credit']=art.get('source','')
                    q['focus']=art.get('focus')
            return dict(watchpilot=watchpilot.report(c) if not demo else None,
                    config=dict(config(demo),used=budget.report(c)['dailyCharged'],
                      vk=not demo and vk_bridge.enabled(),vkChecks=s.meta(c,'vk:checks',[]) if not demo else [],
                      vkBrowser=not demo and bool(s.meta(c,'vk:extension-key')),
                      vkBrowserMonitor=s.meta(c,'vk:browser-monitor',{}) if not demo else {},
                      vkHistory=vk_dataset.history_status(c,vk_wall_sources(c)) if not demo else {},
                      vkHistoryReady=[source for source in vk_wall_sources(c) if s.meta(c,'vk:browser-cursor:'+source)] if not demo else [],
                      vkHistoryPlan=vk_dataset.history_plan(c,vk_wall_sources(c)) if not demo else {},
                      vkHistoryPaused=not demo and vk_dataset.history_paused(c),
                      vkBrowserChecks=[dict(source=r[0].removeprefix('vk:browser-state:'),**json.loads(r[1])) for r in
                          c.execute("SELECT key,value FROM metadata WHERE key GLOB 'vk:browser-state:*'")] if not demo else [],
                      exchange=fx if not demo else {},
                      qr=not demo and qr_auth.configured(),botTest=s.meta(c,'bot_test'),markets=markets.catalog(''),
                      alerts=not demo and os.getenv('FIGURES_HUB_ALERTS')=='1',stats=budget.report(c),
                      limit=budget.daily_cap(c),schedule=schedule.read(c),ceiling=budget.caps()[0],error=s.meta(c,'tg_error','')),
                    shops=shops,reports=public('reports'),interests=interests,searches=searches,
                    jobs=[{k:v for k,v in j.items() if k!='posts'} for j in s.rows(c,'jobs',80)],notices=events,library=library)

    @app.post('/api/estimate')
    def estimate(data:Parcel,demo:bool=False):
        with s.db(paths[demo]) as c:
            return stores.estimate(c,data)

    @app.post('/api/parcel')
    def save_parcel(data:SavedParcel,demo:bool=False):
        from domain import Item
        with s.db(paths[demo]) as c:
            row=c.execute('SELECT value FROM listings WHERE lot=?',(data.lot,)).fetchone()
            if not row:
                raise LookupError()
            if not (data.weight_kg or data.volume_weight_kg or data.dimensions_cm):
                raise HTTPException(422,'Укажите вес или размеры коробки.')
            item=json.loads(row[0])
            fields=data.model_dump(exclude={'lot','evidence'},exclude_none=True)
            try:
                Item.model_validate(dict(item,**fields))
            except ValueError:
                raise HTTPException(422,'Проверьте параметры упаковки.') from None
            new=stores.reprice_item(dict(item,**fields,parcel_evidence=data.evidence,parcel_locked=True),s.rows(c,'shops'))
            s.store_item(c,new)
            s.refresh_listing_links(c,new)
        return {'ok':True}

    @app.post('/api/listing/photos')
    def listing_photos(data:PhotoAssignment,demo:bool=False):
        with s.db(paths[demo]) as c:
            try:
                s.assign_photos(c,data.lot,data.version,data.positions)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None
        return {'ok':True}

    @app.post('/api/listing/move')
    def move_listing(data:MoveListing,demo:bool=False):
        with s.db(paths[demo]) as c:
            try:
                return {'key':s.move_listing(c,data.lot,data.target)}
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from None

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
            previous=schedule.read(c)
            if previous['monitor'] and previous['active'] and not (data.active and data.monitor):
                c.execute("UPDATE notices SET status='В журнале' WHERE status='Ожидает'")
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
                    s.store_item(c,stores.reprice_item(d,s.rows(c,'shops')))
                    files=[v.removeprefix('/api/media/') for v in d.get('photos',[]) if
                           v.startswith('/api/media/') and albums.FILE.fullmatch(v.removeprefix('/api/media/'))]
                    if files:
                        albums.attach(c,d['lot'],files)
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
