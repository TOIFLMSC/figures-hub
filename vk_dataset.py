"""Normalize explicitly imported public wall-post snapshots."""
import re
import json
from datetime import date, datetime
import calendar
from urllib.parse import urlsplit
import storage as s
import collection_sources
import discovery
import watchpilot
import feed_queue
from domain import now, since, MOSCOW, digest


def normalize(row,source):
    if not isinstance(row,dict):
        raise ValueError('Ожидалась запись публикации.')
    url=str(row.get('url') or row.get('postUrl') or '')
    match=re.fullmatch(r'https://(?:vk\.com|vk\.ru)/wall(-[1-9]\d*)_([1-9]\d*)/?',url)
    if not match:
        raise ValueError('Нужна прямая ссылка на публикацию сообщества.')
    owner,mid=map(int,match.groups())
    handle=str(row.get('ownerScreenName') or row.get('ownerHandle') or '').lower().lstrip('@')
    slug=source.rsplit('/',1)[-1].casefold()
    numeric=re.fullmatch(r'(?:club|public|event)([1-9]\d*)',slug)
    if (numeric and -int(numeric[1])!=owner) or (not numeric and slug!=handle):
        raise ValueError('Сообщество публикации не совпадает с выбранным источником.')
    if row.get('ownerId') is not None and int(row['ownerId'])!=owner:
        raise ValueError('Не совпал ID владельца записи.')
    date=None
    if row.get('date'):
        date=datetime.fromisoformat(str(row['date']).replace('Z','+00:00'))
        if not date.tzinfo:
            raise ValueError('Дата публикации должна содержать часовой пояс.')
        date=date.astimezone(MOSCOW)
    elif row.get('origin')!='browser-visible':
        raise ValueError('Не указана дата публикации.')
    text=row.get('text')
    media_only=row.get('origin')=='browser-visible' and row.get('text_state')=='media-only'
    if not isinstance(text,str) or (not text.strip() and not media_only) or len(text)>60000:
        raise ValueError('Не найден текст публикации.')
    images=list(row['photoUrls']) if isinstance(row.get('photoUrls'),list) else []
    images+= [a['url'] for a in row.get('attachments',[]) if isinstance(a,dict)
              and a.get('type')=='photo' and isinstance(a.get('url'),str)] if isinstance(row.get('attachments'),list) else []
    images=[v for v in images[:20] if isinstance(v,str) and len(v)<=4000 and urlsplit(v).scheme=='https'
            and urlsplit(v).hostname and any(urlsplit(v).hostname.endswith('.'+h) for h in ('userapi.com','vkuserphoto.ru','vkusercontent.com','vk.com'))]
    return dict(id=mid,url=f'https://vk.ru/wall{owner}_{mid}',source=source,text=text,date=date.isoformat() if date else '',
                observed=now(),origin=row.get('origin','export'),
                edited=row.get('editedAt'),album=None,photo=bool(images),images=list(dict.fromkeys(images)),
                **({'text_state':'media-only'} if media_only else {}))


def confirmed_owner(c,source):
    return next((str(v['owner_id']) for v in s.meta(c,'vk:checks',[])
                 if v.get('source')==source and v.get('state')=='Доступно' and
                 re.fullmatch(r'-[1-9]\d*',str(v.get('owner_id','')))),None)


def history_owner(c,source):
    cursor=s.meta(c,'vk:browser-cursor:'+source)
    if not cursor:
        return None
    owner=str(cursor.get('owner',''))
    rule=collection_sources.policy(c)
    if rule and owner!=str(rule['walls'].get(source)):return None
    if (not re.fullmatch(r'-[1-9]\d*',owner) or confirmed_owner(c,source) not in (None,owner) or
            s.meta(c,'vk:browser-owner:'+source) not in (None,owner)):
        return None
    return owner


def enqueue(c,source,records,watch=False,baseline=False,*,history=False,manual_web=False):
    shop=next((v for v in collection_sources.shops(c) if source in {r['url'] for r in v['sources']
               if r['role'] not in ('Правила','Отзывы')}),None)
    if not shop or not source.startswith('https://vk.ru/'):
        raise ValueError('Выберите подключённое сообщество VK.')
    posts={}
    rejected=0
    for row in records:
        try:
            p=normalize(row,source)
            posts[p['url']]=p
        except (ValueError,TypeError,OverflowError):
            rejected+=1
    owners={p['url'].split('wall')[1].split('_')[0] for p in posts.values()}
    if len(owners)>1:
        raise ValueError('В выборке несколько разных стен. Откройте конкретное сообщество.')
    rule=collection_sources.policy(c)
    if rule is not None and any(not collection_sources.allows(rule,p) for p in posts.values()):
        raise ValueError('Стена не совпадает с разрешённым источником.')
    if manual_web and feed_queue.live_urls(s.rows(c,'jobs')).intersection(posts):
        raise ValueError('Публикация уже обрабатывается. Повторите импорт после завершения задания.')
    binding='vk:browser-owner:'+source
    if owners:
        owner=next(iter(owners))
        if s.meta(c,binding) not in (None,owner) or confirmed_owner(c,source) not in (None,owner):
            raise ValueError('ID стены изменился. Проверьте адрес магазина.')
        s.remember(c,binding,owner)
    previous=s.meta(c,'vk:browser-cursor:'+source) if watch and not baseline else None
    captured_at=now()
    if watch and posts:
        owner=next(iter(owners))
        if previous and previous['owner']!=owner:
            raise ValueError('ID стены изменился. Остановите сбор и проверьте адрес магазина.')
        s.remember(c,'vk:browser-cursor:'+source,dict(owner=owner,
                   id=max([p['id'] for p in posts.values()]+[previous['id'] if previous else 0]),
                   started=(previous or {}).get('started',captured_at),checked=captured_at))
    queued=0
    def is_historical(p):
        return not (watch and previous and p['id']>previous['id'] and p['date'] and
                    datetime.fromisoformat(p['date'])>datetime.fromisoformat(previous.get('started',previous['checked'])))
    for p in posts.values():
        p['historical']=is_historical(p)
    queued=len(feed_queue.enqueue(c,source,shop,posts.values(),captured_at))
    if posts and not history:
        s.remember(c,'vk:browser-state:'+source,dict(checked=captured_at,posts=len(posts),jobs=queued,
                                                 dated=sum(bool(p['date']) for p in posts.values()),
                                                 with_photos=sum(bool(p['images']) for p in posts.values()),
                                                 photos=sum(len(p['images']) for p in posts.values()),
                                                 coverage='Видимые записи браузера'))
        watchpilot.record_live(c,source,shop,list(posts.values()),max(p['id'] for p in posts.values()),
                              sample=not watch or not previous)
    return {'posts':len(posts),'rejected':rejected,'jobs':queued}


HISTORY='vk:history-plan'
HISTORY_RUNNING=('waiting','scanning','visibility')


def history_paused(c):
    jobs=[j for j in s.rows(c,'jobs') if j.get('posts') and j['state'] in ('В очереди','В работе')]
    return (len(jobs)>=150 or sum(bool(j.get('historical')) for j in jobs)>=60
            or sum(len(j['posts']) for j in jobs)>=150
            or sum(len(j['posts']) for j in jobs if j.get('historical'))>=150)


def history_plan(c, sources):
    plan={}
    shops=collection_sources.shops(c)
    for source in sources:
        shop=next((v for v in shops if source in {r['url'] for r in v['sources']}),None)
        if not shop:
            continue
        interests=[q for q in s.rows(c,'interests') if not q.get('paused') and q['months']!=0
                   and (not q.get('shop_ids') or shop['id'] in q['shop_ids'])]
        if interests:
            months=None if any(q['months'] is None for q in interests) else max(q['months'] for q in interests)
            plan[source]=dict(cutoff=since(months),interests=len(interests),interest_signature=digest(sorted((q['id'],q.get('revision',''),q['months']) for q in interests)),state='waiting',posts=0,
                              dated=0,oldest='',jobs=0,missing=0)
    return plan


def history_status(c,sources,*,persist=True):
    plan=s.meta(c,HISTORY,{})
    if collection_sources.policy(c) is not None and plan:
        plan['sources']={url:entry for url,entry in plan.get('sources',{}).items() if url in sources}
        plan['active']=bool(plan.get('active')) and any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values())
        if plan.get('parallel'):plan['parallel']=min(plan['parallel'],max(1,len(plan['sources'])))
        return plan
    if not plan.get('active'):
        return plan
    changed=False
    for source,entry in plan.get('sources',{}).items():
        if source not in sources and entry['state'] in HISTORY_RUNNING:
            entry['state']='removed'
            changed=True
    if changed:
        plan['active']=any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values())
        if persist:s.remember(c,HISTORY,plan)
    return plan


def history_start(c,sources,run):
    current=history_status(c,sources,persist=False)
    if current.get('active'):
        return current
    entries=history_plan(c,sources)
    if not entries:
        raise ValueError('Нет активных интересов с историей.')
    result=dict(run=run,active=True,started=now(),sources=entries)
    s.remember(c,HISTORY,result)
    return result


def history_visible(c,sources,generation):
    current=history_status(c,sources,persist=False)
    if current.get('active') and current.get('mode')=='visible':
        return current
    entries=history_plan(c,sources)
    if not entries:
        raise ValueError('Нет активных интересов с историей.')
    previous=current.get('sources',{})
    compatible=bool(current.get('run') and set(previous)==set(entries) and
                    any(v['state']!='boundary' for v in previous.values()) and
                    all((previous[source].get('interest_signature')==v['interest_signature']
                         if previous[source].get('interest_signature') else
                         previous[source].get('cutoff')==v['cutoff'] and previous[source].get('interests')==v['interests'])
                        for source,v in entries.items()))
    if compatible:
        plan=current
        for source,entry in plan['sources'].items():
            entry['interest_signature']=entries[source]['interest_signature']
            if entry['state']!='boundary':
                entry.update(state='waiting',stagnant=0)
    else:
        if current.get('verified'):return history_verified(c,sources,generation,current.get('parallel',1),restart=True)
        plan=dict(run=generation,started=now(),sources=entries)
    plan.update(mode='visible',generation=generation,active=any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values()),
                window=dict(state='waiting',checked=now()))
    s.remember(c,HISTORY,plan)
    return plan


def history_verified(c,sources,run,parallel=1,*,restart=False):
    """Start a new complete traversal; keep old captures and library entries."""
    current=history_status(c,sources,persist=False)
    if collection_sources.policy(c) is not None:parallel=min(parallel,max(1,len(sources)))
    if not restart and current.get('active') and current.get('verified') and current.get('parallel',1)==parallel:
        return current
    if not restart and current.get('verified') and set(current.get('sources',{}))==set(sources) and any(v['state']!='boundary' for v in current['sources'].values()):
        for entry in current['sources'].values():
            if entry['state'] not in ('boundary','removed'):
                entry.update(state='waiting',stagnant=0,window=dict(state='waiting',checked=now()))
                # Preserve real unread-card blockers; a transport error is retried from the saved frontier.
                entry['coverage_blocked']=[v for v in entry.get('coverage_blocked',[]) if v.get('reason')!='browser_error']
        current.update(generation=run,parallel=parallel,active=any(v['state'] in HISTORY_RUNNING for v in current['sources'].values()),window=dict(state='waiting',checked=now()))
        s.remember(c,HISTORY,current);return current
    entries=history_plan(c,sources)
    if not entries:raise ValueError('Нет активных интересов с историей.')
    if current.get('run'):
        s.remember(c,'vk:history-previous:'+current['run'],current)
    for entry in entries.values():entry.update(verified_viewports=0,verified_wait_ms=0,media_only=0)
    result=dict(run=run,generation=run,active=True,verified=True,parallel=parallel,mode='visible',started=now(),sources=entries,
                window=dict(state='waiting',checked=now()))
    s.remember(c,HISTORY,result)
    return result


def history_nsfw_replay(c,sources,generation,interest_id):
    """Replay existing walls without discarding coverage, listings or queued work."""
    current=s.meta(c,HISTORY,{})
    if not current.get('verified') or set(current.get('sources',{}))!=set(sources):
        current=history_verified(c,sources,generation,3,restart=True)
    old=current['generation']
    s.remember(c,'vk:history-before-nsfw:'+old,current)
    current.update(generation=generation,previous_generation=old,active=True,parallel=min(3,len(sources)) if collection_sources.policy(c) else 3,window=dict(state='waiting',checked=now()),
                   policy=dict(early_release_stop=True,stop_on_past_estimate=True,replay_all=True,interest_id=interest_id))
    for source,entry in current['sources'].items():
        entry.update(cutoff=None,state='waiting',stagnant=0,missing=0,verified_viewports=0,verified_wait_ms=0,
                     replay_checked=0,window=dict(state='waiting',checked=now()))
        for name in ('coverage_last','coverage_boundary','coverage_blocked','coverage_blocked_position','coverage_blocked_coreIds','early_release','boundary_reason','scroll'):
            entry.pop(name,None)
        s.remember(c,'vk:history-release-sampled:'+current['run']+':'+source,[])
    s.remember(c,HISTORY,current)
    return current


def history_full(c,sources,generation,parallel=3):
    """Fresh pass for every current interest with independent date and release gates."""
    plan=history_verified(c,sources,generation,parallel,restart=True)
    interests=s.rows(c,'interests');shops=s.rows(c,'shops')
    plan['policy']=dict(early_release_stop=True,stop_on_past_estimate=True,replay_all=True,require_all_boundaries=True)
    for source,entry in plan['sources'].items():
        shop=next(v for v in shops if source in {r['url'] for r in v['sources']})
        selected=[q for q in interests if not q.get('paused') and q['months']!=0 and (not q.get('shop_ids') or shop['id'] in q['shop_ids'])]
        regular=[q for q in selected if not q.get('nsfw_vk_until_release')]
        unlimited=any(q['months'] is None for q in regular)
        entry.update(require_release=any(q.get('nsfw_vk_until_release') for q in selected),
                     require_date=bool(regular) and not unlimited,require_exhaustion=unlimited,
                     cutoff=since(max(q['months'] for q in regular)) if regular and not unlimited else None,
                     known_upper=s.known_source_upper(c,source),live_checkpoint=s.meta(c,'vk:browser-cursor:'+source,{}).get('id',0))
    s.remember(c,HISTORY,plan)
    return plan


def combined_boundary(entry,cutoff_reached,release_reached):
    """Remember independently proven limits; a release streak cannot shorten a date scan."""
    entry['cutoff_confirmed']=bool(entry.get('cutoff_confirmed') or cutoff_reached)
    entry['release_confirmed']=bool(entry.get('release_confirmed') or release_reached)
    if entry.get('require_exhaustion'):return ''
    if entry.get('require_date') and not entry['cutoff_confirmed']:return ''
    if entry.get('require_release') and not entry['release_confirmed']:return ''
    if entry.get('require_date') and entry.get('require_release'):return 'cutoff_and_release'
    if entry.get('require_release'):return 'release_estimate'
    if entry.get('require_date'):return 'cutoff'
    return ''


def history_recheck_dates(c,generation):
    """Replay the verified frontier without discarding any ingested posts or offers."""
    plan=s.meta(c,HISTORY,{})
    if not plan.get('verified'):
        raise ValueError('Нет проверенного прохода для сверки дат.')
    s.remember(c,'vk:history-before-dates:'+plan['run'],plan)
    if collection_sources.policy(c) is not None:
        plan=history_status(c,collection_sources.policy(c)['walls'],persist=False)
    for entry in plan['sources'].values():
        if entry['state']=='removed':continue
        entry.update(state='waiting',stagnant=0,verified_viewports=0,verified_wait_ms=0,missing=0,window=dict(state='waiting',checked=now()))
        for key in ('coverage_last','coverage_boundary','coverage_blocked','coverage_blocked_position','coverage_blocked_coreIds','early_release','boundary_reason','scroll'):
            entry.pop(key,None)
    for source,entry in plan['sources'].items():
        if entry['state']=='removed':continue
        base=plan['run']+':'+source
        s.remember(c,'vk:history-release-sampled:'+base,[])
        s.remember(c,'vk:history-dates-before-recheck:'+base,s.meta(c,'vk:history-dated:'+base,[]))
        s.remember(c,'vk:history-dated:'+base,[])
        s.remember(c,'vk:history-date-values:'+base,{})
        entry.update(dated=0,oldest='')
    plan.update(active=True,previous_generation=plan.get('generation'),generation=generation,window=dict(state='waiting',checked=now()),date_recheck=True)
    s.remember(c,HISTORY,plan)
    return plan


def history_window(c,run,generation,state,source=None,detail=''):
    plan=s.meta(c,HISTORY,{})
    if plan.get('mode')!='visible' or plan.get('run')!=run or plan.get('generation')!=generation:
        raise ValueError('Окно относится к прежнему заданию.')
    if not plan.get('active'):
        return {'ok':True}
    if source and plan.get('verified'):
        entry=plan['sources'].get(source)
        if not entry:raise ValueError('Неизвестная стена проверенного сбора.')
        entry['window']=dict(state=state,checked=now(),detail=detail[:500])
        if state in ('closed','changed','error') and entry['state'] in HISTORY_RUNNING:
            entry.update(state='stalled',coverage_blocked=[*entry.get('coverage_blocked',[]),dict(reason='browser_error',detail=detail[:500])])
        plan['active']=any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values())
        if not plan['active']:
            plan['window']=dict(state='completed' if all(v['state'] in ('boundary','removed') for v in plan['sources'].values()) else 'incomplete',checked=now())
        elif plan.get('parallel')==3:
            windows=[v.get('window',{}).get('state') for v in plan['sources'].values() if v['state'] in HISTORY_RUNNING]
            plan['window']=dict(state='visible' if 'visible' in windows else 'hidden' if 'hidden' in windows else 'waiting',checked=now())
        elif state not in ('closed','changed','error'):
            plan['window']=dict(state=state,checked=now())
        s.remember(c,HISTORY,plan);return {'ok':True}
    plan['window']=dict(state=state,checked=now())
    if state in ('closed','changed','error'):
        plan['active']=False
    s.remember(c,HISTORY,plan)
    return {'ok':True}


def history_retry(c,sources,generation=None):
    plan=history_status(c,sources,persist=False)
    if not plan.get('active') and any(v['state'] in HISTORY_RUNNING for v in plan.get('sources',{}).values()):
        raise ValueError('Сбор остановлен. Запустите его заново.')
    was_active=plan.get('active',False)
    changed=False
    for source,entry in plan.get('sources',{}).items():
        if source in sources and entry['state']=='stalled':
            entry.update(state='waiting',stagnant=0)
            if plan.get('verified'):
                entry['coverage_blocked']=[b for b in entry.get('coverage_blocked',[]) if b.get('reason')!='browser_error']
                entry['window']=dict(state='waiting',checked=now())
            changed=True
    if not changed:
        return plan
    if plan.get('mode')=='visible' and not was_active and generation:
        if plan.get('verified'):plan.update(window=dict(state='waiting',checked=now()))
        else:plan.update(generation=generation,window=dict(state='waiting',checked=now()))
    plan['active']=any(v['state'] in HISTORY_RUNNING for v in plan.get('sources',{}).values())
    s.remember(c,HISTORY,plan)
    return plan


def _observation_key(post):
    return 'vk:observation:'+digest(post['url'],post['text'])


def enriched_post(c,post):
    if post.get('origin')!='browser-visible' or not post.get('text'):return post
    extra=s.meta(c,_observation_key(post),{})
    return dict(post,date=extra.get('date') or post.get('date',''),
                images=list(dict.fromkeys([*post.get('images',[]),*extra.get('images',[])]))[:20])


def enrich_observation(c,post):
    """Update already targeted offers/queued captions without a second model call."""
    import feed_composition
    if not post.get('text'):return
    jobs=[]
    for row in c.execute("SELECT id,value FROM records WHERE kind='jobs' AND json_extract(value,'$.mode')='feed' AND json_extract(value,'$.target')=? AND json_extract(value,'$.state') IN ('В очереди','В работе')",(post['source'],)):
        job=dict(json.loads(row['value']),id=row['id'])
        if any(p['url']==post['url'] and p['text']==post['text'] for p in job.get('posts',[])):jobs.append(job)
    matches=c.execute("SELECT lot,value FROM listings WHERE json_extract(value,'$.url')=?",(post['url'],)).fetchall()
    if not jobs and not matches:return
    before=s.meta(c,_observation_key(post),{})
    observation=dict(date=post.get('date') or before.get('date',''),images=list(dict.fromkeys([*before.get('images',[]),*post.get('images',[])]))[:20])
    s.remember(c,_observation_key(post),observation)
    if 'images' in post:
        feed_composition.check_source_album(c,post,post['images'])
    for job in jobs:
        if job['state']!='В очереди':continue
        updated=[enriched_post(c,p) if p['url']==post['url'] and p['text']==post['text'] else p for p in job['posts']]
        if updated!=job['posts']:s.save(c,'jobs',dict(job,posts=updated))
    for row in matches:
        d=json.loads(row['value'])
        if d.get('source_fingerprint')!=digest(post['text']):continue
        if feed_composition.mixed_media(c,d):continue
        old=d.get('gallery_urls') or []
        urls=list(dict.fromkeys([*old,*observation['images']]))[:20]
        corrected_date=observation['date'][:10] if observation.get('date') else d.get('date','')
        if urls!=old or corrected_date!=d.get('date',''):
            d['gallery_urls']=urls;d['source_photo_count']=max(d.get('source_photo_count') or 0,len(urls))
            d['date']=corrected_date
            c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(d),row['lot']))


def json_key(item):
    return (item.get('url'),item.get('reason'))


_RELEASE_MONTHS=('январь','февраль','март','апрель','май','июнь','июль','август','сентябрь','октябрь','ноябрь','декабрь')
_RELEASE_QUARTERS={'1':1,'2':2,'3':3,'4':4,'i':1,'ii':2,'iii':3,'iv':4,
                   'первый':1,'второй':2,'третий':3,'четвертый':4,'четвёртый':4}
_RELEASE_Q='(?:'+ '|'.join(sorted(_RELEASE_QUARTERS,key=len,reverse=True))+')'


def release_end(value):
    """Latest possible day of an explicitly stated release period."""
    value=value.strip().casefold().rstrip('.! ')
    match=re.fullmatch(r'(\d{1,2})[./](\d{1,2})[./](20\d{2})',value)
    if match:
        try:return date(int(match[3]),int(match[2]),int(match[1])).isoformat()
        except ValueError:return ''
    match=re.fullmatch(r'(20\d{2})-(\d{2})-(\d{2})',value)
    if match:
        try:return date.fromisoformat(value).isoformat()
        except ValueError:return ''
    match=re.fullmatch(r'(?:'+_RELEASE_Q+r'\s*[-–—]\s*)?('+_RELEASE_Q+r')\s*(?:квартал|кв\.?|quarter|q)\s*(20\d{2})(?:\s*г\.?)?',value)
    if not match:match=re.fullmatch(r'q([1-4])\s*(20\d{2})',value)
    if match:
        month=_RELEASE_QUARTERS[match[1]]*3;year=int(match[2])
        return date(year,month,calendar.monthrange(year,month)[1]).isoformat()
    match=re.fullmatch(r'('+'|'.join(_RELEASE_MONTHS)+r')\s*(20\d{2})(?:\s*г\.?)?',value)
    if match:
        month=_RELEASE_MONTHS.index(match[1])+1;year=int(match[2])
        return date(year,month,calendar.monthrange(year,month)[1]).isoformat()
    return ''


def release_signal(post,today):
    """Classify only explicit single-offer release statements; estimates stay estimates."""
    text=post.get('text','')
    if not text or not re.search(r'\bпредзаказ\w*\b|\bpre-?order\b',text,re.I):
        return 'unknown'
    if re.search(r'(?im)\b(?:в наличии|под заказ|готов к отправке|in stock|available|переиздание|reissue|re-release)\b|^\s*(?:версия|вариант|комплектация)\s+[ABАБВ12]\b',text):
        return 'unknown'
    actual=re.findall(r'(?im)^\s*(?:фактическая дата релиза|релиз состоялся|выпуск состоялся|released on)\s*[:—-]?\s*([^\r\n]+)',text)
    planned=re.findall(r'(?im)^\s*(?:примерная дата релиза|предполагаемая дата релиза|плановая дата релиза|ожидаемая дата релиза|дата релиза|релиз|release date)\s*:\s*([^\r\n]+)',text)
    values=actual or planned
    if len(values)!=1 or actual and planned:
        return 'unknown'
    end=release_end(values[0])
    if not end or end>since(3,today):
        return 'unknown'
    return 'released' if actual else 'past_estimate'


def history_release_progress(c,run,source,entry,core,coverage,previous,policy):
    if not policy.get('early_release_stop') or previous and coverage['position']<previous['position']:
        return False
    key='vk:history-release-sampled:'+run+':'+source
    sampled=set(s.meta(c,key,[]))
    progress=entry.get('early_release',{})
    confirmed=progress.get('confirmed',0);past=progress.get('past',0)
    recent=progress.get('recent',{})
    today=datetime.now(MOSCOW).date()
    threshold=30
    reached=False
    for post in core:
        url=post['url'];signal=release_signal(post,today)
        if url in sampled:
            if url in recent and recent[url]!=signal:
                if signal=='unknown':confirmed=past=0;recent={}
                elif signal=='past_estimate':confirmed=0;recent[url]=signal
            continue
        sampled.add(url)
        confirmed=confirmed+1 if signal=='released' else 0
        past=past+1 if signal in ('released','past_estimate') else 0
        recent={} if signal=='unknown' else dict(list(recent.items())[-(threshold-1):]+[(url,signal)])
        reached=reached or past>=threshold
    entry['early_release']=dict(confirmed=confirmed,past=past,threshold=threshold,advisory=past>=threshold,recent=recent)
    s.remember(c,key,sorted(sampled))
    return reached if policy.get("stop_on_past_estimate") else confirmed>=threshold


def promo_regions(coverage):
    return [v for v in coverage.get('excluded',[]) if v.get('reason')=='business_video_promo'
            and isinstance(v.get('key'),str) and 0<len(v['key'])<=120
            and type(v.get('top')) is int and type(v.get('bottom')) is int
            and v['bottom']>max(v['top'],0) and v['top']<coverage['viewport']]


def promo_only(coverage):
    return any(v['top']<=8 and v['bottom']>=coverage['viewport']-8 for v in promo_regions(coverage))


def promo_overlap(previous,current):
    left=max(previous['position'],current['position'])
    right=min(previous['position']+previous['viewport'],current['position']+current['viewport'])
    for a in promo_regions(previous):
        start=previous['position']+a['top'];end=previous['position']+a['bottom']
        for b in promo_regions(current):
            next_start=current['position']+b['top'];next_end=current['position']+b['bottom']
            if (a['key']==b['key'] and abs(start-next_start)<=24 and abs(end-next_end)<=24
                    and min(right,end,next_end)-max(left,start,next_start)>=12):
                return True
    return False


def history_batch(c,source,run,records,state,missing,*,scroll=None,stagnant=0,generation=None,coverage=None):
    rule=collection_sources.policy(c)
    if rule is not None and source not in rule['walls']:
        raise ValueError('Стена отключена для нового сбора.')
    plan=s.meta(c,HISTORY,{})
    entry=plan.get('sources',{}).get(source)
    if not plan.get('active') or plan.get('run')!=run or generation!=plan.get('generation') or not entry or entry['state'] in ('boundary','stalled'):
        raise ValueError('Исторический сбор отменён или уже завершён для этой стены.')
    if records and history_paused(c):
        raise ValueError('Ожидается разбор исторической очереди.')
    strict=plan.get('verified') is True
    if strict:
        if not coverage or coverage.get('version')!=2 or not scroll:raise ValueError('Требуется VK Reader 1.5.0 для проверенного прохода.')
        if coverage['position']!=scroll['position'] or coverage['viewport']!=scroll['viewport']:raise ValueError('Расхождение геометрии области сканирования.')
        if state in ('scanning','boundary'):
            if coverage['blocked'] or missing or not (coverage['coreIds'] or promo_only(coverage)) or coverage['viewport']<120:raise ValueError('Область стены не подтверждена.')
            previous=entry.get('coverage_last')
            if previous:
                delta=coverage['position']-previous['position']
                if delta>=0 and (previous.get('target')!=coverage.get('target') or delta>min(previous['viewport'],coverage['viewport'])*.72+4 or not (set(previous['coreIds'])&set(coverage['coreIds']) or promo_overlap(previous,coverage))):
                    raise ValueError('Обнаружен разрыв между областями стены.')
            elif coverage['position']>max(12,coverage['viewport']*.1):raise ValueError('Проверка должна начинаться сверху стены.')
    key='vk:history-seen:'+run+':'+source
    seen=set(s.meta(c,key,[]))
    versions=s.meta(c,'vk:history-versions:'+run+':'+source,{}) if strict else {}
    normalized={}
    raw_normalized={}
    rejected=0
    fresh={}
    cursor=s.meta(c,'vk:browser-cursor:'+source)
    if not cursor or not history_owner(c,source):
        raise ValueError('Ожидается подтверждённый владелец стены.')
    for row in records:
        try:
            post=normalize(row,source)
        except (ValueError,TypeError,OverflowError):
            rejected+=1
            continue
        if post['url'].split('wall')[1].split('_')[0]!=str(cursor['owner']):
            rejected+=1;continue
        normalized[post['url']]=post
        raw_normalized[post['url']]=row
        version=digest(post['text'],post['date'],post['images'],post.get('text_state'))
        old_version=versions.get(post['url'],{})
        old_digest=old_version.get('digest') if isinstance(old_version,dict) else old_version
        has_text=bool(post.get('text'))
        if strict and not has_text and isinstance(old_version,dict) and old_version.get('has_text'):continue
        if post['url'] not in seen or strict and old_digest!=version:
            fresh[post['url']]=(row,post)
            if strict:versions[post['url']]=dict(digest=version,has_text=has_text)
    pending_blockers=entry.get('coverage_blocked',[]) if strict else []
    if strict and state in ('scanning','boundary'):
        if rejected or not set(coverage['coreIds'])<=set(normalized):raise ValueError('Не все карточки области приняты сервером.')
        pending_blockers=[v for v in pending_blockers if not v.get('url') or v['url'] not in normalized]
        blocked_position=entry.get('coverage_blocked_position')
        if pending_blockers and blocked_position is not None and coverage['position']>=blocked_position-coverage['viewport']*.20:
            unknown=any(not v.get('url') for v in pending_blockers)
            prior_ids=set(entry.get('coverage_blocked_coreIds',[]))
            if unknown and set(coverage['coreIds'])-prior_ids:pending_blockers=[v for v in pending_blockers if v.get('url')]
            if pending_blockers:raise ValueError('Ранее замеченная непрочитанная карточка ещё не подтверждена.')
        core=[v for k,v in normalized.items() if k in coverage['coreIds'] and not next((row.get('pinned',False) for row in records if row.get('url')==k),False)]
        if plan.get('policy',{}).get('replay_all'):
            if 'upper' not in entry:entry['upper']=max(entry.get('known_upper',0),entry.get('live_checkpoint') or 0,max((v['id'] for v in normalized.values()),default=0))
            core_dates=[v['date'][:10] for v in core if v['date']]
            if core_dates:entry['verified_oldest']=min([v for v in [entry.get('verified_oldest',''),*core_dates] if v])
        old=bool(core and entry['cutoff'] and all(v['date'] and v['date'][:10]<entry['cutoff'] for v in core))
        prior_boundary=entry.get('coverage_boundary',{})
        if old:
            ids={v['url'] for v in core};previous_ids=set(prior_boundary.get('ids',[]));pos=coverage['position'];prior_pos=prior_boundary.get('position')
            if prior_pos is not None and pos<prior_pos:previous_ids=set();prior_boundary={};prior_pos=None
            advance=prior_pos is None or pos>prior_pos and bool(ids-previous_ids)
            boundary=dict(count=prior_boundary.get('count',0)+int(advance),position=pos if advance else prior_pos,ids=sorted(previous_ids|ids))
        else:boundary={}
        cutoff_reached=boundary.get('count',0)>=2 and len(boundary.get('ids',[]))>=2
        policy=plan.get('policy',{})
        release_reached=history_release_progress(c,run,source,entry,core,coverage,entry.get('coverage_last'),
            {**policy,'early_release_stop':False} if policy.get('require_all_boundaries') and not entry.get('require_release') else policy)
        if state=='boundary' and not cutoff_reached:raise ValueError('Граница периода не подтверждена двумя областями.')
        if policy.get('require_all_boundaries'):
            reason=combined_boundary(entry,cutoff_reached,release_reached)
            if reason:
                state='boundary';entry['boundary_reason']=reason
            elif state=='boundary':state='scanning'
        elif cutoff_reached or release_reached:
            state='boundary'
            entry['boundary_reason']=('release_estimate' if plan.get('policy',{}).get('stop_on_past_estimate') else 'release') if release_reached and not cutoff_reached else 'cutoff'
        entry['coverage_boundary']=boundary
    # History must not claim a post which the independent live monitor has
    # not yet had the chance to notify about.
    def live_candidate(post):
        return bool(cursor and post['id']>cursor['id'] and post['date'] and
                    datetime.fromisoformat(post['date'])>datetime.fromisoformat(cursor.get('started',cursor['checked'])))
    if strict:
        for _,post in fresh.values():enrich_observation(c,post)
    candidates=list(fresh.values())
    if strict and plan.get('policy',{}).get('replay_all'):
        replay_key='vk:history-replay-seen:'+plan['generation']+':'+source
        replay_seen=set(s.meta(c,replay_key,[]))
        candidates=list({post['url']:(row,post) for row,post in [*candidates,*[(raw_normalized[url],post) for url,post in normalized.items() if url not in replay_seen]]}.values())
        replay_seen.update(normalized)
        s.remember(c,replay_key,sorted(replay_seen))
        entry['replay_checked']=len(replay_seen)
    replay_all=bool(strict and plan.get('policy',{}).get('replay_all'))
    if plan.get('policy',{}).get('date_only'):
        # The browser reads overlapping areas to confirm the date boundary.
        # Older posts in those areas are evidence of coverage, not new offers.
        candidates=[(row,post) for row,post in candidates
                    if not post['date'] or post['date'][:10]>=entry['cutoff']]
    eligible=[v[0] for v in candidates if cursor and (replay_all or not live_candidate(v[1])) and v[1].get('text_state')!='media-only']
    result=enqueue(c,source,eligible,history=True) if eligible else {'posts':0,'jobs':0,'rejected':0}
    new_urls=set(fresh)-seen
    seen.update(fresh)
    if fresh:
        s.remember(c,key,sorted(seen))
        if strict:s.remember(c,'vk:history-versions:'+run+':'+source,versions)
    dates=[v[1]['date'][:10] for v in fresh.values() if v[1]['date']]
    if strict:
        # Preserve uncaptioned media for review, and count enrichment of formerly undated records separately.
        date_key='vk:history-dated:'+run+':'+source
        values_key='vk:history-date-values:'+run+':'+source
        date_values=s.meta(c,values_key,{})
        date_values.update({k:v['date'][:10] for k,v in normalized.items() if v['date']})
        dated=set(s.meta(c,date_key,[]))|set(date_values)
        s.remember(c,date_key,sorted(dated))
        s.remember(c,values_key,date_values)
        hint_key='vk:history-date-labels:'+run+':'+source
        hints=s.meta(c,hint_key,{})
        for row in records:
            url=row.get('url')
            if url not in normalized:continue
            if normalized[url]['date']:
                hints.pop(url,None);continue
            labels=row.get('dateLabels',[])
            if isinstance(labels,list):
                hints[url]=[v[:90] for v in labels[:3] if isinstance(v,str)]
        s.remember(c,hint_key,hints)
        entry['date_hints']=list(dict.fromkeys(label for labels in hints.values() for label in labels))[:8]

        review_key='vk:history-media-only:'+run+':'+source;review=s.meta(c,review_key,{})
        for k,v in normalized.items():
            if v.get('text_state')=='media-only' and not (isinstance(versions.get(k),dict) and versions[k].get('has_text')):review[k]=dict(url=k,date=v['date'],images=v['images'])
            else:review.pop(k,None)
        s.remember(c,review_key,review)
        if state in ('scanning','boundary'):
            old=entry.get('coverage_last')
            if not old or coverage['position']!=old['position'] or coverage['coreIds']!=old['coreIds']:
                entry['verified_viewports']=entry.get('verified_viewports',0)+1
                entry['verified_wait_ms']=entry.get('verified_wait_ms',0)+coverage['waitMs']
            entry['coverage_last']=coverage;entry['coverage_blocked']=pending_blockers
            if coverage.get('excluded'):
                entry['excluded_observations']=entry.get('excluded_observations',0)+len(coverage['excluded'])
            if not pending_blockers:entry.pop('coverage_blocked_position',None);entry.pop('coverage_blocked_coreIds',None)
        else:
            existing={json_key(v):v for v in pending_blockers}
            existing.update({json_key(v):v for v in coverage['blocked']})
            entry['coverage_blocked']=list(existing.values());entry['coverage_blocked_position']=coverage['position'];entry['coverage_blocked_coreIds']=coverage['coreIds']
        entry['media_only']=len(review)
    entry.update(state=state,posts=len(seen),dated=len(dated) if strict else entry['dated']+sum(bool(fresh[k][1]['date']) for k in new_urls),
                 oldest=min(date_values.values(),default='') if strict and plan.get('date_recheck') else min([v for v in [entry['oldest'],*dates] if v],default=''),
                 jobs=entry['jobs']+result['jobs'],missing=max(entry['missing'],missing),checked=now())
    if scroll is not None:
        entry.update(scroll=scroll,stagnant=stagnant)
    if state=='boundary' and entry.get('boundary_reason') not in ('release','release_estimate') and (not entry['cutoff'] or not entry['oldest'] or entry['oldest']>entry['cutoff']):
        entry['state']='stalled'
    if replay_all and entry['state']=='boundary' and entry.get('verified_oldest'):
        s.archive_missing_source(c,source,replay_seen,entry['verified_oldest'],entry.get('upper'))
        entry['source_reconciled']=True
    plan['active']=any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values())
    if plan.get('mode')=='visible' and not plan['active']:
        plan['window']=dict(state='completed' if all(v['state'] in ('boundary','removed') for v in plan['sources'].values()) else 'incomplete',checked=now())
    s.remember(c,HISTORY,plan)
    return dict(result,progress=entry,active=plan['active'])
