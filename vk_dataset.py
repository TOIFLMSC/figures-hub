"""Normalize explicitly imported public wall-post snapshots."""
import re
from datetime import datetime
from urllib.parse import urlsplit
import storage as s
import discovery
import watchpilot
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
    if not isinstance(text,str) or not text.strip() or len(text)>60000:
        raise ValueError('Не найден текст публикации.')
    images=list(row['photoUrls']) if isinstance(row.get('photoUrls'),list) else []
    images+= [a['url'] for a in row.get('attachments',[]) if isinstance(a,dict)
              and a.get('type')=='photo' and isinstance(a.get('url'),str)] if isinstance(row.get('attachments'),list) else []
    images=[v for v in images[:20] if isinstance(v,str) and len(v)<=4000 and urlsplit(v).scheme=='https'
            and urlsplit(v).hostname and any(urlsplit(v).hostname.endswith('.'+h) for h in ('userapi.com','vkuserphoto.ru','vkusercontent.com','vk.com'))]
    return dict(id=mid,url=f'https://vk.ru/wall{owner}_{mid}',source=source,text=text,date=date.isoformat() if date else '',
                observed=now(),origin=row.get('origin','export'),
                edited=row.get('editedAt'),album=None,photo=bool(images),images=list(dict.fromkeys(images)))


def confirmed_owner(c,source):
    return next((str(v['owner_id']) for v in s.meta(c,'vk:checks',[])
                 if v.get('source')==source and v.get('state')=='Доступно' and
                 re.fullmatch(r'-[1-9]\d*',str(v.get('owner_id','')))),None)


def history_owner(c,source):
    cursor=s.meta(c,'vk:browser-cursor:'+source)
    if not cursor:
        return None
    owner=str(cursor.get('owner',''))
    if (not re.fullmatch(r'-[1-9]\d*',owner) or confirmed_owner(c,source) not in (None,owner) or
            s.meta(c,'vk:browser-owner:'+source) not in (None,owner)):
        return None
    return owner


def enqueue(c,source,records,watch=False,baseline=False,*,history=False):
    shop=next((v for v in s.rows(c,'shops') if source in {r['url'] for r in v['sources']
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
    for q in s.rows(c,'interests'):
        if q.get('paused') or (q.get('shop_ids') and shop['id'] not in q['shop_ids']):
            continue
        terms=watchpilot._names(q)
        groups={True:[],False:[]}
        for p in posts.values():
            if not (q['kind'] in ('NSFW','Стиль','Категория','Тема') or watchpilot._matches(terms,p['text'])):
                continue
            key='queued:'+str(q['id'])+':'+discovery.seen_key(q,p)
            if s.meta(c,key) or s.meta(c,discovery.seen_key(q,p)):
                continue
            historical=p['historical']
            if historical and (q['months']==0 or
                    q['months'] is not None and p['date'] and p['date'][:10]<since(q['months'])):
                continue
            s.remember(c,key,True)
            groups[historical].append(p)
        for historical,candidates in groups.items():
            if candidates:
                s.save(c,'jobs',dict(kind='interests',target=q['id'],label=q['query']+' · VK',
                     revision=q['revision'],mode='feed',historical=historical,state='В очереди',
                     created=captured_at,gaps=[],posts=candidates))
                queued+=1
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
    return len(jobs)>=150 or sum(bool(j.get('historical')) for j in jobs)>=60


def history_plan(c, sources):
    plan={}
    for source in sources:
        shop=next((v for v in s.rows(c,'shops') if source in {r['url'] for r in v['sources']}),None)
        if not shop:
            continue
        interests=[q for q in s.rows(c,'interests') if not q.get('paused') and q['months']!=0
                   and (not q.get('shop_ids') or shop['id'] in q['shop_ids'])]
        if interests:
            months=None if any(q['months'] is None for q in interests) else max(q['months'] for q in interests)
            plan[source]=dict(cutoff=since(months),interests=len(interests),interest_signature=digest(sorted((q['id'],q.get('revision',''),q['months']) for q in interests)),state='waiting',posts=0,
                              dated=0,oldest='',jobs=0,missing=0)
    return plan


def history_status(c,sources):
    plan=s.meta(c,HISTORY,{})
    if not plan.get('active'):
        return plan
    changed=False
    for source,entry in plan.get('sources',{}).items():
        if source not in sources and entry['state'] in HISTORY_RUNNING:
            entry['state']='removed'
            changed=True
    if changed:
        plan['active']=any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values())
        s.remember(c,HISTORY,plan)
    return plan


def history_start(c,sources,run):
    current=s.meta(c,HISTORY,{})
    if current.get('active'):
        return current
    entries=history_plan(c,sources)
    if not entries:
        raise ValueError('Нет активных интересов с историей.')
    result=dict(run=run,active=True,started=now(),sources=entries)
    s.remember(c,HISTORY,result)
    return result


def history_visible(c,sources,generation):
    current=s.meta(c,HISTORY,{})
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
        plan=dict(run=generation,started=now(),sources=entries)
    plan.update(mode='visible',generation=generation,active=any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values()),
                window=dict(state='waiting',checked=now()))
    s.remember(c,HISTORY,plan)
    return plan


def history_window(c,run,generation,state):
    plan=s.meta(c,HISTORY,{})
    if plan.get('mode')!='visible' or plan.get('run')!=run or plan.get('generation')!=generation:
        raise ValueError('Окно относится к прежнему заданию.')
    if not plan.get('active'):
        return {'ok':True}
    plan['window']=dict(state=state,checked=now())
    if state in ('closed','changed','error'):
        plan['active']=False
    s.remember(c,HISTORY,plan)
    return {'ok':True}


def history_retry(c,sources,generation=None):
    plan=s.meta(c,HISTORY,{})
    if not plan.get('active') and any(v['state'] in HISTORY_RUNNING for v in plan.get('sources',{}).values()):
        raise ValueError('Сбор остановлен. Запустите его заново.')
    was_active=plan.get('active',False)
    changed=False
    for source,entry in plan.get('sources',{}).items():
        if source in sources and entry['state']=='stalled':
            entry.update(state='waiting',stagnant=0)
            changed=True
    if not changed:
        return plan
    if plan.get('mode')=='visible' and not was_active and generation:
        plan.update(generation=generation,window=dict(state='waiting',checked=now()))
    plan['active']=any(v['state'] in HISTORY_RUNNING for v in plan.get('sources',{}).values())
    s.remember(c,HISTORY,plan)
    return plan


def history_batch(c,source,run,records,state,missing,*,scroll=None,stagnant=0):
    plan=s.meta(c,HISTORY,{})
    entry=plan.get('sources',{}).get(source)
    if not plan.get('active') or plan.get('run')!=run or not entry or entry['state'] in ('boundary','stalled'):
        raise ValueError('Исторический сбор отменён или уже завершён для этой стены.')
    if records and history_paused(c):
        raise ValueError('Ожидается разбор исторической очереди.')
    key='vk:history-seen:'+run+':'+source
    seen=set(s.meta(c,key,[]))
    fresh={}
    cursor=s.meta(c,'vk:browser-cursor:'+source)
    if not cursor or not history_owner(c,source):
        raise ValueError('Ожидается подтверждённый владелец стены.')
    for row in records:
        try:
            post=normalize(row,source)
        except (ValueError,TypeError,OverflowError):
            continue
        if post['url'].split('wall')[1].split('_')[0]==str(cursor['owner']) and post['url'] not in seen:
            fresh[post['url']]=(row,post)
    # History must not claim a post which the independent live monitor has
    # not yet had the chance to notify about.
    def live_candidate(post):
        return bool(cursor and post['id']>cursor['id'] and post['date'] and
                    datetime.fromisoformat(post['date'])>datetime.fromisoformat(cursor.get('started',cursor['checked'])))
    eligible=[v[0] for v in fresh.values() if cursor and not live_candidate(v[1])]
    result=enqueue(c,source,eligible,history=True) if eligible else {'posts':0,'jobs':0,'rejected':0}
    seen.update(fresh)
    if fresh:
        s.remember(c,key,sorted(seen))
    dates=[v[1]['date'][:10] for v in fresh.values() if v[1]['date']]
    entry.update(state=state,posts=len(seen),dated=entry['dated']+len(dates),
                 oldest=min([v for v in [entry['oldest'],*dates] if v],default=''),
                 jobs=entry['jobs']+result['jobs'],missing=max(entry['missing'],missing),checked=now())
    if scroll is not None:
        entry.update(scroll=scroll,stagnant=stagnant)
    if state=='boundary' and (not entry['cutoff'] or not entry['oldest'] or entry['oldest']>entry['cutoff']):
        entry['state']='stalled'
    plan['active']=any(v['state'] in HISTORY_RUNNING for v in plan['sources'].values())
    if plan.get('mode')=='visible' and not plan['active']:
        plan['window']=dict(state='completed' if all(v['state'] in ('boundary','removed') for v in plan['sources'].values()) else 'incomplete',checked=now())
    s.remember(c,HISTORY,plan)
    return dict(result,progress=entry,active=plan['active'])
