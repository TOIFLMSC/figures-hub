"""Normalize explicitly imported public wall-post snapshots."""
import re
from datetime import datetime
from urllib.parse import urlsplit
import storage as s
import discovery
import watchpilot
from domain import now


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


def enqueue(c,source,records,watch=False,baseline=False):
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
        if s.meta(c,binding) not in (None,owner):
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
            if historical and q['months']==0:
                continue
            s.remember(c,key,True)
            groups[historical].append(p)
        for historical,candidates in groups.items():
            if candidates:
                s.save(c,'jobs',dict(kind='interests',target=q['id'],label=q['query']+' · VK',
                     revision=q['revision'],mode='feed',historical=historical,state='В очереди',
                     created=captured_at,gaps=[],posts=candidates))
                queued+=1
    if posts:
        s.remember(c,'vk:browser-state:'+source,dict(checked=captured_at,posts=len(posts),jobs=queued,
                                                 dated=sum(bool(p['date']) for p in posts.values()),
                                                 with_photos=sum(bool(p['images']) for p in posts.values()),
                                                 photos=sum(len(p['images']) for p in posts.values()),
                                                 coverage='Видимые записи браузера'))
        watchpilot.record_live(c,source,shop,list(posts.values()),max(p['id'] for p in posts.values()),
                              sample=not watch or not previous)
    return {'posts':len(posts),'rejected':rejected,'jobs':queued}
