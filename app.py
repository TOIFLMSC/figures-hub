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

from domain import Settings, Shop, now, norm, score, digest
from worker import Worker, config
import storage as s
from library_state import Projection
import reposts
import collection_sources
import sale_policy
import families
import family_category
import notifications
import telegram_bridge as tg
import albums
import qr_auth
import budget
import stores
import markets
import schedule
from tariffs import Tariff, Parcel
import comparisons
import watchpilot
import forum
import initial_search
import my_collection
import edition_checks
import private_config
import vk_bridge
import exchange
import vk_dataset
import tg_history
import nsfw_policy
import sfw_media
from connections import bot_routes

ROOT=Path(__file__).parent.resolve()
DATA=Path(os.getenv('TIRAZH_DATA',str(ROOT/'data')))
PORT=int(os.getenv("TIRAZH_PORT","8787"))


class Action(BaseModel):
    id:int


class RepostChoice(Action):
    key:str=Field(min_length=1,max_length=200)


class InitialRetry(Action):
    revision:str=Field(min_length=1,max_length=200)
    version:str=Field(min_length=1,max_length=128)
    confirm_charge:bool=Field(default=False,strict=True)


def journal_jobs(c):
    jobs=sorted(s.rows(c,'jobs'),key=lambda j:{'В работе':0,'В очереди':1}.get(j['state'],2))
    visible=[]
    for index,job in enumerate(jobs):
        if index>=80 and not (initial_search.applies(job) and job['state'] in initial_search.FAILURES):
            continue
        public=initial_search.public_job(c,job)
        if index<80 or public.get('initial_search',{}).get('manual_retry'):
            visible.append({k:v for k,v in public.items() if k!='posts'})
    return visible


class NSFWListingDecision(BaseModel):
    lot:str
    decision:Literal['adult','excluded']
    scope:Literal['variant','family']='variant'
    version:str
    reason:str=Field(default='',max_length=500)


class NSFWDecision(Action):
    decision:Literal['adult','excluded']
    version:str
    reason:str=Field(default='',max_length=500)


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


class CollectionAction(BaseModel):
    key:str=Field(min_length=1,max_length=80)
    status:Literal['add','want','ordered','owned','remove']
    edition:str=Field(default='',max_length=80)


class NotificationSettings(BaseModel):
    hold:bool
    new:bool=True
    seller:bool=True
    best:bool=True
    price:bool=True
    availability:bool=True
    price_rub:int=Field(0,ge=0,le=1000000)
    price_percent:float=Field(0,ge=0,le=100)
    coalesce_seconds:int=Field(30,ge=0,le=3600)
    delivery_interval:int=Field(15,ge=0,le=3600)


class ForumCleanupApproval(BaseModel):
    confirmation:str=Field(min_length=24,max_length=24,pattern=r'^[a-f0-9]{24}$')
    include_other_in_archives:bool=False


class ForumRebuildRoute(BaseModel):
    route:str=Field(min_length=1,max_length=80)


class FamilyMove(BaseModel):
    edition:str
    target:str=""
    whole_family:bool=False
    single_edition:bool=False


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


class VKHistoryCoverage(BaseModel):
    version:Literal[2]
    position:int=Field(ge=0,le=10**9)
    viewport:int=Field(ge=0,le=10**6)
    target:Literal['document','element']|None=None
    coreIds:list[str]=Field(max_length=200)
    blocked:list[dict]=Field(max_length=200)
    excluded:list[dict]=Field(default_factory=list,max_length=200)
    waitMs:int=Field(ge=0,le=120000)


class VKHistoryBatch(BaseModel):
    source:str=Field(max_length=250)
    run:str=Field(max_length=64)
    generation:str|None=Field(None,max_length=64)
    records:list[dict]=Field(max_length=200)
    state:Literal['scanning','visibility','boundary','stalled']
    missing:int=Field(0,ge=0,le=100000)
    scroll:VKHistoryScroll|None=None
    stagnant:int=Field(0,ge=0,le=1000)
    coverage:VKHistoryCoverage|None=None


class VKHistoryWindow(BaseModel):
    run:str=Field(max_length=64)
    generation:str=Field(max_length=64)
    state:Literal['waiting','visible','hidden','closed','changed','error','completed']
    source:str|None=Field(None,max_length=250)
    detail:str=Field('',max_length=500)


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
    interval:Literal[15,30,60,120]
    sources:list[VKMonitorSource]=Field(max_length=40)
    error:str=Field(default='',max_length=300)


def vk_wall_sources(c):
    return list(dict.fromkeys(v['url'] for shop in collection_sources.shops(c) for v in shop['sources']
                  if v['role'] not in ('Правила','Отзывы') and v['url'].startswith('https://vk.ru/')
                  and not v['url'].split('/')[-1].startswith(('topic','wall','album','market','product'))))


def vk_monitor_allowed(c):
    prefs=schedule.read(c)
    return prefs['active'] and prefs['monitor']


def _active_search_results(c, q, statuses=None, *, out=None):
    """Recheck a saved category search against today's offer and membership."""
    items = [d for d in q.get('results', []) if sale_policy.active_result(c, d)]
    if not items:
        return items
    if not (family_category.is_nsfw(q) or q.get('sfw_only')):
        if out is not None:
            out.update(family_category.search_statuses(c, items, statuses=statuses))
        return items
    return family_category.filter_results(c, q, items, statuses=statuses, out=out)


def create_app(folder=DATA,background=True,*,remote=False,permissions=frozenset()):
    queue=not remote or 'jobs' in permissions
    paths={False:folder/'personal.sqlite',True:folder/'practice.sqlite'}
    projections={demo:Projection(path,remote,category_actions=not remote or 'write' in permissions)
                 for demo,path in paths.items()}
    login=qr_auth.build_router(folder) if not remote else None
    @asynccontextmanager
    async def lifespan(app):
        if remote:
            raise RuntimeError("Remote handlers cannot start a local service")
        folder.mkdir(parents=True,exist_ok=True)
        workers=[]
        for mode,path in paths.items():
            s.setup(path)
            if background:
                w=Worker(path,mode)
                if not mode:projections[mode].prime()
                workers.append(w)
                w.thread.start()
                if not mode:
                    w.reader.start()
                    w.history_reader.start()
                    w.media.start()
                    w.art.start()
                    w.duplicates.start()
                    w.forum.start()
                    w.inbox.start()
                    w.inbox_reader.start()
                    w.actions.start()
        yield
        await login.shutdown()
        for w in workers:
            w.stop.set()
            w.thread.join(1)
            if w.reader.is_alive():
                w.reader.join(1)
            if w.history_reader.is_alive():
                w.history_reader.join(1)
            if w.media.is_alive():
                w.media.join(1)
            if w.art.is_alive():
                w.art.join(1)
            if w.duplicates.is_alive():
                w.duplicates.join(1)
            if w.forum.is_alive():
                w.forum.join(1)
            if w.inbox.is_alive():
                w.inbox.join(1)
            if w.inbox_reader.is_alive():
                w.inbox_reader.join(1)
            if w.actions.is_alive():
                w.actions.join(1)

    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    if not remote:
        app.include_router(login)
        app.include_router(bot_routes(paths[False]))
    if not remote or 'monitoring' in permissions:
        watchpilot.routes(app,paths[False],remote=remote)

    @app.post('/api/vk/connect')
    def connect_vk(data:VKKey,demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            sources=[v['url'] for shop in collection_sources.shops(c) for v in shop['sources']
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
                return vk_dataset.enqueue(c,data.source,data.records,manual_web=remote)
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
        def snapshot(c,*,persist):
            sources=vk_wall_sources(c)
            owners={source:owner for source in sources if (owner:=vk_dataset.history_owner(c,source))}
            return {'sources':sources,'monitorAllowed':vk_monitor_allowed(c),
                    'history':vk_dataset.history_status(c,sources,persist=persist),
                    'historyPaused':vk_dataset.history_paused(c),
                    'historyReady':list(owners),'historyOwners':owners}

        with s.db(paths[False],read_only=True) as c:
            authorize_extension(request,c)
            if not s.meta(c,'vk:verified-pending',False):
                return snapshot(c,persist=False)
        with s.db(paths[False]) as c:
            authorize_extension(request,c)
            reader=request.headers.get('X-FiguresHub-VK-Reader')
            pending=s.meta(c,'vk:verified-pending',False)
            restart=pending=='parallel-restart'
            repair=pending=='date-repair'
            supported=reader in ('1.5.3','1.5.4') or not repair and (reader=='1.5.2' or not restart and (reader=='1.5.1' or reader=='1.5.0' and pending!=3))
            if pending and supported:
                try:
                    if repair:vk_dataset.history_recheck_dates(c,uuid4().hex)
                    else:vk_dataset.history_verified(c,vk_wall_sources(c),uuid4().hex,3 if pending==3 or restart else 1,restart=restart)
                    s.remember(c,'vk:verified-pending',False)
                except ValueError:pass
            return snapshot(c,persist=True)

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

    @app.post('/api/vk/history/verified')
    def start_verified_vk_history(parallel:Literal['1','3']='1',demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:
            try:
                plan=vk_dataset.history_verified(c,vk_wall_sources(c),uuid4().hex,int(parallel))
                s.remember(c,'vk:verified-pending',False)
                return plan
            except ValueError as exc:raise HTTPException(422,str(exc)) from None

    @app.get('/api/rebuild/collection')
    def rebuild_collection_status(demo:bool=False):
        import rebuild_collection
        if demo:raise HTTPException(403,'Учебная база')
        try:
            document=rebuild_collection.manifest(paths[False])
            with s.db(paths[False]) as c:return rebuild_collection.status(c,document)
        except ValueError as exc:raise HTTPException(422,str(exc)) from None

    @app.post('/api/rebuild/collection')
    def start_rebuild_collection(demo:bool=False):
        import rebuild_collection
        if demo:raise HTTPException(403,'Учебная база')
        try:
            document=rebuild_collection.manifest(paths[False])
            with s.db(paths[False]) as c:
                return rebuild_collection.start_collection(c,document,vk_wall_sources(c),uuid4().hex)
        except ValueError as exc:raise HTTPException(409,str(exc)) from None

    @app.get('/api/rebuild/forum')
    def forum_rebuild_status(demo:bool=False):
        import forum_rebuild
        if demo:raise HTTPException(403,'Учебная база')
        with s.db(paths[False]) as c:return forum_rebuild.summary(s.meta(c,forum_rebuild.KEY,{}))

    @app.post('/api/rebuild/forum/prepare')
    def prepare_forum_rebuild(demo:bool=False):
        import forum_rebuild
        if demo:raise HTTPException(403,'Учебная база')
        try:return forum_rebuild.prepare(paths[False])
        except (ValueError,tg.TelegramError) as exc:raise HTTPException(409,str(exc)) from None

    @app.post('/api/rebuild/forum/cleanup')
    def cleanup_forum_rebuild(data:ForumCleanupApproval,demo:bool=False):
        import forum_rebuild
        if demo:raise HTTPException(403,'Учебная база')
        try:return forum_rebuild.cleanup(paths[False],data.confirmation,include_other_in_archives=data.include_other_in_archives)
        except (ValueError,tg.TelegramError) as exc:raise HTTPException(409,str(exc)) from None

    @app.post('/api/rebuild/forum/select')
    def select_forum_rebuild_route(data:ForumRebuildRoute,demo:bool=False):
        import forum_rebuild
        import rebuild_collection
        if demo:raise HTTPException(403,'Учебная база')
        try:
            with forum._guard,s.db(paths[False]) as c:return forum_rebuild.select_route(c,data.route,rebuild_collection.manifest(paths[False]))
        except ValueError as exc:raise HTTPException(409,str(exc)) from None

    @app.post('/api/rebuild/forum/verify')
    def verify_forum_rebuild_route(demo:bool=False):
        import forum_rebuild
        if demo:raise HTTPException(403,'Учебная база')
        try:return forum_rebuild.verify_route(paths[False])
        except (ValueError,tg.TelegramError) as exc:raise HTTPException(409,str(exc)) from None

    @app.post('/api/vk/extension/history-window')
    def extension_history_window(request:Request,data:VKHistoryWindow):
        with s.db(paths[False]) as c:
            authorize_extension(request,c)
            try:
                return vk_dataset.history_window(c,data.run,data.generation,data.state,data.source,data.detail)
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
            s.remember(c,'vk:verified-pending',False)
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
                    scroll=data.scroll.model_dump() if data.scroll else None,stagnant=data.stagnant,generation=data.generation,
                    coverage=data.coverage.model_dump() if data.coverage else None)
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
                    'Access-Control-Allow-Methods':'GET, POST','Access-Control-Allow-Headers':'Authorization, Content-Type, X-FiguresHub-VK-Reader'})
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

    app.state.prime_library=projections[False].prime

    @app.get('/api/state')
    def state(demo:bool=False, request:Request=None):
        with s.db(paths[demo],read_only=True) as c:
            def public(kind):
                if remote and kind=='reports':
                    fields={'shop','checked','summary','rules','tariffs','sources','gaps'}
                    return [{k:v for k,v in row.items() if k in fields} for row in s.rows(c,kind)]
                return [{k:v for k,v in row.items() if k not in ('thread_id','revision','posts')}
                        for row in s.rows(c,kind)]
            events=[]
            for r in c.execute("SELECT n.*,d.kind,d.root_id,d.message_id FROM notices n LEFT JOIN family_delivery d ON d.notice=n.id WHERE n.status!='База' ORDER BY n.id DESC LIMIT 100"):
                item=json.loads(r['value'])
                edition=c.execute('SELECT edition FROM listings WHERE lot=?',(r['lot'],)).fetchone()
                membership=families.membership(c,edition[0] if edition else item['key'])
                events.append(dict(id=r['id'],interest=r['interest'],item=item,status=r['status'],created=r['created'],
                        family=membership['family'],deliveryKind=r['kind'],telegramUrl=forum.link(forum.config(c).get('legacy_chat') or forum.config(c).get('inbox'),r['root_id']) if forum.active(c) else notifications.message_url(r['root_id']),
                        error=s.meta(c,'notification:error:'+str(r['id']),'')))

            shops=public('shops')
            scoped=collection_sources.policy(c) is not None
            sources=[src['url'] for shop in collection_sources.shops(c,shops) for src in shop['sources']
                     if src['role'] not in ('Правила','Отзывы')]
            fx=s.meta(c,'exchange:rates',{})
            parcels=s.meta(c,'parcel:references',[])
            library,coverage_sources,routing=projections[demo].read(c,shops,fx,parcels)
            searches=public('searches')
            statuses=library.category_statuses if searches else {}
            fingerprints={}
            excluded=albums.promotional_frames(folder) if searches else set()
            for search in searches:
                categories={}
                search['results']=_active_search_results(c,search,statuses,out=categories)
                families.annotate_search(c,search['results'],categories=categories)
                s.annotate_source_photos(search['results'])
                if search.get('sfw_only'):
                    photos=sfw_media.urls(c,search['results'],folder=folder,excluded=excluded)
                    for item in search['results']:sfw_media.restrict(item,photos[item['lot']])
                for item in search['results']:
                    s.annotate_gallery_media(c,item,folder,excluded,fingerprints)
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
            stats=budget.report(c)
            settings=config(demo)
            if remote:
                present=private_config.account_presence()
                for key in ('telegram','bot'):
                    settings[key]=settings[key] or present[key]
            result=dict(watchpilot=watchpilot.report(c) if not demo else None,
                    config=dict(settings,used=stats['dailyCharged'],
                      collectionSources=sources if scoped else None,
                      **({'coverageSources':coverage_sources,'permissions':sorted(permissions)} if remote else {}),
                      vk=not demo and (present['vk'] if remote else vk_bridge.enabled()),
                      vkChecks=s.meta(c,'vk:checks',[]) if not remote and not demo else [],
                      vkBrowser=not demo and bool(s.meta(c,'vk:extension-key')),
                      vkBrowserMonitor=s.meta(c,'vk:browser-monitor',{}) if not demo else {},
                      tgHistory=s.meta(c,tg_history.KEY,{}) if not demo else {},
                      nsfwReviewCount=nsfw_policy.pending(c,0)['total'] if not demo else 0,
                      vkHistory=vk_dataset.history_status(c,vk_wall_sources(c),persist=False) if (not remote or 'history' in permissions) and not demo else {},
                      vkHistoryReady=[source for source in vk_wall_sources(c) if s.meta(c,'vk:browser-cursor:'+source)] if (not remote or 'history' in permissions) and not demo else [],
                      vkHistoryPlan=vk_dataset.history_plan(c,vk_wall_sources(c)) if (not remote or 'history' in permissions) and not demo else {},
                      vkHistoryPaused=not demo and vk_dataset.history_paused(c),
                      vkVerifiedPending=not demo and bool(s.meta(c,'vk:verified-pending',False)),
                      vkBrowserChecks=[dict(source=r[0].removeprefix('vk:browser-state:'),**json.loads(r[1])) for r in
                          c.execute("SELECT key,value FROM metadata WHERE key GLOB 'vk:browser-state:*'")] if not demo else [],
                      exchange=fx if not demo else {},
                      qr=not remote and not demo and qr_auth.configured(),botTest=None if remote else s.meta(c,'bot_test'),markets=markets.catalog(''),
                      alerts=not demo and os.getenv('FIGURES_HUB_ALERTS')=='1' and not s.meta(c,'notifications:hold',False),
                      notificationsHeld=not demo and s.meta(c,'notifications:hold',False),notificationSettings=notifications.report(c),forum=forum.report(c,routing=routing) if not demo else None,stats=stats,
                      limit=budget.daily_cap(c),schedule=schedule.read(c),ceiling=budget.caps()[0],error=s.meta(c,'tg_error','')),
                    categoryVersions=library.category_versions,
                    sfwMedia=library.sfw_media,
                    shops=shops,reports=public('reports'),interests=interests,searches=searches,
                    jobCounts={r[0]:r[1] for r in c.execute("SELECT json_extract(value,'$.state'), count(*) FROM records WHERE kind='jobs' GROUP BY 1")},
                    jobs=journal_jobs(c),notices=events,library=library,
                    pendingFavorites=pending_favorites(c) if not demo else [],
                    familyRedirects=families.redirect_map(c),collection=my_collection.report(c))
        if remote or request is None:
            return result
        if request.headers.get('x-figures-library')==library.generation:
            del result['library']
            result['reuseLibrary']=True
        return JSONResponse(result,headers={'X-Figures-Library':library.generation,'Cache-Control':'no-store'})

    def pending_favorites(c):
        items=reposts.pending(c)
        categories={}
        if any(item['state']=='Нужна проверка' for item in items):
            for number,value in c.execute("""SELECT id,value FROM records WHERE kind='nsfw_reviews'
                    AND json_extract(value,'$.state')='pending'"""):
                review=json.loads(value)
                for offer in review.get('items') or [review['item']]:
                    categories[offer['url'].lower()]=number
        for item in items:
            photo=item.pop('photo')
            item['photos']=['/api/media/'+photo] if photo else []
            item['choices']=[]
            if item['state']=='Нужна проверка':
                item['categoryReview']=categories.get(item['url'].lower())
                for key,label in reposts.choice_labels(c,item['id'],item['url']).items():
                    item['choices'].append(dict(key=key,label=label))
        return items

    @app.post('/api/repost/dismiss')
    def dismiss_repost(data:Action,demo:bool=False):
        with s.db(paths[demo]) as c:
            if not reposts.dismiss(c,data.id):
                raise HTTPException(409,'Карточка обновилась. Обновите избранное.')
            return {'ok':True}

    @app.post('/api/repost/choose')
    def choose_repost(data:RepostChoice,demo:bool=False):
        with s.db(paths[demo]) as c:
            if not reposts.bind_choice(c,data.id,data.key,enqueue=queue and not demo):
                raise HTTPException(409,'Состав публикации изменился. Обновите избранное.')
            return {'ok':True}

    @app.post('/api/estimate')
    def estimate(data:Parcel,demo:bool=False):
        with s.db(paths[demo],read_only=remote) as c:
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
            try:
                new=stores.reprice_item(dict(item,**fields,parcel_evidence=data.evidence,parcel_locked=True),s.rows(c,'shops'))
                new['shop_id']=item.get('shop_id')
                s.store_repriced(c,item,new,parcel=True)
            except ValueError as exc:
                raise HTTPException(409,str(exc)) from None
            s.refresh_listing_links(c,new)
        return {'ok':True}

    @app.post('/api/listing/photos')
    def listing_photos(data:PhotoAssignment,demo:bool=False):
        with s.db(paths[demo]) as c:
            try:
                s.assign_photos(c,data.lot,data.version,data.positions)
                sfw_media.remember_binding(c,data.lot)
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

    @app.post('/api/notifications/settings')
    def notification_settings(data:NotificationSettings,demo:bool=False):
        from connections import lock
        with lock,s.db(paths[demo]) as c:
            s.remember(c,'notifications:hold',data.hold)
            s.remember(c,'notifications:settings',data.model_dump(exclude={'hold'}))
        return {'ok':True}

    @app.post('/api/notifications/verify-reply')
    def verify_notification_reply(data:Edition,demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[demo]) as c:
            if forum.active(c):
                raise HTTPException(409,'Используется рассылка по темам.')
            if not s.meta(c,'notifications:hold',False):
                raise HTTPException(409,'Приостановите рассылку для одиночной проверки.')
            if data.key not in notifications.reply_candidates(c):
                raise HTTPException(409,'Нет ожидающего ответа с проверенным корнем.')
        result=notifications.deliver(paths[demo],only_family=data.key,verify_reply=True)
        return result or {'status':'Нет актуального обновления'}

    @app.post('/api/notifications/reconcile')
    def notification_reconcile(demo:bool=False):
        if demo:
            raise HTTPException(403,'Учебная база')
        with s.db(paths[demo]) as c:
            if forum.active(c):
                raise HTTPException(409,'Используется рассылка по темам.')
        try:
            result=notifications.reconcile(paths[demo])
            with s.db(paths[demo]) as c:
                result['replyCandidates']=notifications.reply_candidates(c)
            return result
        except tg.TelegramError as exc:
            raise HTTPException(422,str(exc)) from None

    @app.post('/api/family/move')
    def family_move(data:FamilyMove,demo:bool=False):
        with s.db(paths[demo]) as c:
            return {'family':families.move(c,data.edition,data.target or None,whole_family=data.whole_family,single_edition=data.single_edition)}

    @app.post('/api/family/favorite')
    def family_favorite(data:Edition,demo:bool=False):
        with s.db(paths[demo]) as c:
            return {'ok':True,'favorite':my_collection.favorite(c,data.key,enqueue=queue and not demo,edition=True)}

    @app.post('/api/collection')
    def change_collection(data:CollectionAction,demo:bool=False):
        with s.db(paths[demo]) as c:
            try:
                return {'ok':True,'item':my_collection.set_status(c,data.key,data.status,data.edition)}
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
        if data.daily_limit is not None and budget.caps()[0] is not None and data.daily_limit>budget.caps()[0]:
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
                return {"id":stores.upsert(c,data,enqueue=queue)}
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
                if remote and family_category.is_nsfw(previous) and 'categories' not in permissions:
                    raise HTTPException(403,'Настройка NSFW доступна на ПК.')
                q.update(paused=previous['paused'],created=previous['created'])
                if (previous.get('repost_pending') and previous['kind']==q['kind']
                        and norm(previous['query'])==norm(q['query'])):
                    q['repost_pending']=True
                if previous['query']==q['query'] and previous['kind']==q['kind']:
                    for field in ('thread_id','canonical','franchise','sfw_only','excluded_editions','nsfw_confirmed_only','nsfw_vk_until_release','strict_character_aliases'):
                        if field in previous:
                            q[field]=previous[field]
                c.execute("UPDATE notices SET status='Отменено' WHERE interest=? AND status='Ожидает'",(data.id,))
            if remote and family_category.is_nsfw(q) and 'categories' not in permissions:
                raise HTTPException(403,'Настройка NSFW доступна на ПК.')
            if q['kind']=='NSFW' and not demo:q.update(nsfw_confirmed_only=True,nsfw_vk_until_release=True)
            q['id']=s.save(c,'interests',q)
            if not q['paused']:
                s.refresh_links(c,q)
                if q['kind']=='NSFW' and not demo:
                    nsfw_policy.seed_existing(c)
                    if q['months']!=0:
                        tg_history.start(c,q,uuid4().hex)
                        plan=s.meta(c,vk_dataset.HISTORY,{})
                        if vk_wall_sources(c) and (not data.id or plan.get('policy',{}).get('interest_id')==q['id']):
                            vk_dataset.history_nsfw_replay(c,vk_wall_sources(c),uuid4().hex,q['id'])
                elif queue:s.enqueue(c,'interests',q['id'])
            return {'id':q['id']}

    @app.get('/api/nsfw/reviews')
    def nsfw_reviews(demo:bool=False,review:int|None=None):
        with s.db(paths[demo],read_only=True) as c:
            pending=nsfw_policy.pending(c,review=review)
            if pending['items']:
                versions=nsfw_policy.decision_versions(c,reviews={row['id'] for row in pending['items']})
                for row in pending['items']:row['version']=versions[row['id']]
            return pending

    def check_category_version(expected,actual):
        if not actual or expected!=actual:
            raise HTTPException(409,'Состав, фотографии или решение изменились. Обновите страницу и проверьте карточку заново.')


    @app.post('/api/nsfw/review')
    def nsfw_review(data:NSFWDecision,demo:bool=False):
        with s.db(paths[demo]) as c:
            check_category_version(data.version,nsfw_policy.decision_versions(c,reviews={data.id}).get(data.id))
            if s.get(c,nsfw_policy.REVIEW_KIND,data.id)['state']!='pending':
                raise HTTPException(409,'Сверка уже завершена. Обновите страницу.')
            try:return nsfw_policy.decide(c,data.id,data.decision,data.reason)
            except ValueError as exc:raise HTTPException(422,str(exc)) from None


    @app.post('/api/nsfw/listing')
    def nsfw_listing(data:NSFWListingDecision,demo:bool=False):
        with s.db(paths[demo]) as c:
            check_category_version(data.version,nsfw_policy.decision_versions(c,lots={data.lot}).get(data.lot))
            decide=nsfw_policy.decide_family if data.scope=='family' else nsfw_policy.decide_listing
            try:return decide(c,data.lot,data.decision,data.reason)
            except ValueError as exc:raise HTTPException(422,str(exc)) from None


    @app.post('/api/jobs/retry-initial')
    def retry_initial(data:InitialRetry,demo:bool=False):
        if not queue:
            raise HTTPException(403,'Действие требует права запускать задания.')
        with s.db(paths[demo]) as c:
            if remote and 'categories' not in permissions:
                try:
                    job=s.get(c,'jobs',data.id)
                    if initial_search.applies(job) and family_category.is_nsfw(s.get(c,'interests',job['target'])):
                        raise HTTPException(403,'Действие доступно на ПК.')
                except LookupError:
                    raise HTTPException(409,'Задание уже недоступно.') from None
            try:
                number=initial_search.retry(c,data.id,data.revision,data.version,confirm_charge=data.confirm_charge)
            except ValueError as exc:
                raise HTTPException(409,str(exc)) from None
            return {'id':number}

    @app.post("/api/interest/{action}")
    def update(action:Literal['remove','pause','refresh','more'],data:Action,demo:bool=False):
        with s.db(paths[demo]) as c:
            q=s.get(c,'interests',data.id)
            if remote and ((not queue and action in ('refresh','more')) or
                           (family_category.is_nsfw(q) and 'categories' not in permissions)):
                raise HTTPException(403,'Действие доступно на ПК.')
            if action=='pause' and q['paused'] and q.get('repost_pending'):
                import forum_inbox
                if forum_inbox.awaiting_choice(c,q['id'],include_edited=True):
                    raise HTTPException(409,'Сначала выберите версию в избранном или уберите репост.')
                q.pop('repost_pending')
            if action in ("refresh","more"):
                if q['paused']:
                    raise HTTPException(409,"Сначала возобновите интерес")
                if initial_search.blocked(c,q):
                    raise HTTPException(409,'Первый поиск не завершён. Откройте задание в журнале для восстановления.')
                if q['kind']=='NSFW' and not demo:
                    tg_history.start(c,q,uuid4().hex)
                else:s.enqueue(c,'interests',data.id,action)
            else:
                c.execute("UPDATE notices SET status='Отменено' WHERE interest=? AND status='Ожидает'",(data.id,))
                if action=='pause':
                    s.save(c,'interests',dict(q,paused=not q['paused'],revision=uuid4().hex))
                    if q['paused']:
                        resumed=s.get(c,'interests',q['id'])
                        s.refresh_links(c,resumed)
                        if resumed['kind']=='NSFW' and not demo:
                            tg_history.start(c,resumed,uuid4().hex,resume=True)
                            if vk_wall_sources(c):vk_dataset.history_nsfw_replay(c,vk_wall_sources(c),uuid4().hex,resumed['id'])
                        elif queue:s.enqueue(c,'interests',q['id'])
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
            adult=family_category.is_nsfw(q)
            statuses=family_category.project(c,active_only=True) if adult or q.get('sfw_only') else {}
            rule=collection_sources.policy(c)
            for row in c.execute('SELECT value FROM listings'):
                d=json.loads(row[0])
                if d.get('source_superseded') or not collection_sources.allows(rule,d) or not sale_policy.active_result(c,d):continue
                d.pop('family_nsfw_status',None)
                rank=100 if adult else score(q,d)
                if not rank:continue
                current=edition_checks.annotate(dict(d)) if adult or q.get('sfw_only') else d
                if family_category.accepts_projected(q,current,statuses) and s.within(q,current):
                    q['results'].append(dict(d,rank=rank))
            n=s.save(c,'searches',q)
            if queue:s.enqueue(c,'searches',n)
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
            search=s.get(c,'searches',data.id)
            matches=[d for d in _active_search_results(c,search) if d['key']==data.key]
            if not matches:
                raise LookupError()
            rule=collection_sources.policy(c)
            added=False
            for d in matches:
                if not c.execute('SELECT 1 FROM listings WHERE lot=?',(d['lot'],)).fetchone():
                    if not collection_sources.allows(rule,d):
                        raise HTTPException(409,'Источник доступен только для справки.')
                    d.pop('family_nsfw_status',None)
                    s.store_item(c,stores.reprice_item(d,s.rows(c,'shops')))
                    added=True
                    files=[v.removeprefix('/api/media/') for v in d.get('photos',[]) if
                           v.startswith('/api/media/') and albums.FILE.fullmatch(v.removeprefix('/api/media/'))]
                    if files:
                        albums.attach(c,d['lot'],files)
            # A new listing may join an existing release when it is stored.
            # Roll back the whole pin if its effective category no longer qualifies.
            if added and (family_category.is_nsfw(search) or search.get('sfw_only')):
                if len(family_category.filter_results(c,search,matches))!=len(matches):
                    raise HTTPException(409,'Категория или условия предложения изменились. Обновите поиск.')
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
            if data.note is None:
                favorite=c.execute('SELECT favorite FROM editions WHERE key=?',(data.key,)).fetchone()[0]
                if not favorite:reposts.deactivate(c,[data.key])
                if not demo and queue:
                    if favorite:comparisons.enqueue(c,data.key)
                    else:comparisons.cancel(c,data.key)
            return {"ok":True}

    app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
    return app


app=create_app()
if __name__=="__main__":
    import uvicorn
    private_config.load()
    uvicorn.run(app,host='127.0.0.1',port=PORT,access_log=False)
