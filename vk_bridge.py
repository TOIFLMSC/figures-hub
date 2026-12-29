"""Official read-only VK API, public communities selected by the owner."""
import json
import http.client
import re
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit
from threading import Lock

import private_config
from domain import now

VERSION = '5.199'
HOST = 'api.vk.ru'
_lock = Lock()
_last_request = 0.0
MONTHLY_CAP = 5000


class VKError(RuntimeError):
    pass


def enabled():
    return bool(private_config.read('vk.json').get('token'))


def _charge():
    """Limit requests made by this local service, independently of VK account quotas."""
    base=private_config.home()
    base.mkdir(parents=True,exist_ok=True)
    month=now()[:7]
    with sqlite3.connect(base/'vk-usage.sqlite',timeout=10) as c:
        c.execute('CREATE TABLE IF NOT EXISTS usage(month TEXT PRIMARY KEY,count INTEGER NOT NULL)')
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT count FROM usage WHERE month=?',(month,)).fetchone()
        if row and row[0]>=MONTHLY_CAP:
            raise VKError('Достигнут локальный месячный лимит VK API.')
        c.execute('INSERT INTO usage VALUES(?,1) ON CONFLICT(month) DO UPDATE SET count=count+1',(month,))


def _call(method, params, token=None):
    global _last_request
    token = token or private_config.read('vk.json').get('token')
    if not token:
        raise VKError('Не подключён ключ VK API.')
    if method not in ('groups.getById','wall.get','wall.search','wall.getById','board.getComments'):
        raise VKError('Метод VK не разрешён.')
    with _lock:
        _charge()
        time.sleep(max(0,0.35-(time.monotonic()-_last_request)))
        connection = http.client.HTTPSConnection(HOST, timeout=20)
        try:
            connection.request('POST','/method/'+method,
                urlencode({**params,'v':VERSION}).encode(),
                {'Authorization':'Bearer '+token,'Content-Type':'application/x-www-form-urlencoded'})
            response=connection.getresponse()
            data=json.loads(response.read(8_000_000))
            if response.status!=200 or 'error' in data:
                code=data.get('error',{}).get('error_code',response.status)
                reason={5:'ключ отклонён',6:'лимит запросов',7:'недостаточно прав',15:'доступ запрещён',
                        18:'сообщество удалено',29:'лимит запросов',100:'неверные параметры',200:'доступ ограничен'}
                raise VKError('VK API · '+reason.get(code,'ошибка')+' ('+str(code)+')')
            if 'response' not in data:
                raise VKError('VK вернул неполный ответ.')
            return data['response']
        except VKError:
            raise
        except (OSError,ValueError,TypeError,AttributeError,http.client.HTTPException):
            raise VKError('Не удалось прочитать VK API.') from None
        finally:
            connection.close()
            _last_request=time.monotonic()


def _domain(source):
    match=re.fullmatch(r'https://vk\.ru/([a-zA-Z0-9_.-]+)',source)
    if not match or re.match(r'(?:id\d+|wall|topic|market|product|album)',match[1]):
        raise VKError('Нужен публичный адрес сообщества VK.')
    return match[1]


def resolve(source, token=None):
    domain=_domain(source)
    gid=re.fullmatch(r'(?:club|public|event)([1-9]\d*)',domain)
    data=_call('groups.getById',{'group_id':gid[1] if gid else domain},token)
    groups=data.get('groups',[]) if isinstance(data,dict) else data
    if not isinstance(groups,list) or len(groups)!=1:
        raise VKError('Не удалось подтвердить сообщество.')
    group=groups[0]
    if not isinstance(group,dict):
        raise VKError('VK вернул неполные сведения о сообществе.')
    if type(group.get('id')) is not int or group['id']<=0 or group.get('is_closed',0)!=0:
        raise VKError('Сообщество недоступно или закрыто.')
    return -group['id']


def _post(item,owner,source):
    if (not isinstance(item,dict) or item.get('owner_id')!=owner or type(item.get('id')) is not int
            or item['id']<=0 or type(item.get('date')) is not int):
        raise VKError('VK вернул запись другого сообщества.')
    photos=[]
    attachments=item.get('attachments') or []
    if not isinstance(attachments,list):
        raise VKError('Некорректные вложения VK.')
    for attachment in attachments:
        if not isinstance(attachment,dict):
            raise VKError('Некорректное вложение VK.')
        if attachment.get('type')!='photo':
            continue
        photo=attachment.get('photo') or {}
        sizes=photo.get('sizes') or [] if isinstance(photo,dict) else []
        supported=[s for s in sizes if isinstance(s,dict) and isinstance(s.get('url'),str) and s['url'].startswith('https://')]
        if supported:
            link=max(supported,key=lambda s:s.get('width',0)*s.get('height',0))['url']
            parsed=urlsplit(link)
            if parsed.hostname and not parsed.username and not parsed.password:
                photos.append(link)
    try:
        posted=datetime.fromtimestamp(item['date'],timezone.utc).isoformat()
    except (ValueError,OverflowError,OSError):
        raise VKError('Некорректная дата VK.') from None
    if not isinstance(item.get('text',''),str):
        raise VKError('Некорректный текст VK.')
    return dict(id=item['id'],url=f'https://vk.ru/wall{owner}_{item["id"]}', source=source,
        text=item.get('text',''),date=posted,
        edited=None,album=None,photo=bool(photos),images=list(dict.fromkeys(photos)))


def _rows(data):
    if (not isinstance(data,dict) or not isinstance(data.get('items'),list)
            or type(data.get('count')) is not int):
        raise VKError('VK вернул неполный список записей.')
    return data['items']


def checked_owner(source,token,expected_owner):
    owner=resolve(source,token)
    if expected_owner is not None and owner!=expected_owner:
        raise VKError('Идентификатор стены не совпадает с разрешённым источником.')
    return owner


def search(source,terms,cutoff=None,offset=0,token=None,max_terms=12,*,expected_owner=None):
    """Bounded targeted search, preserve partial coverage and per-source continuation."""
    owner=checked_owner(source,token,expected_owner)
    found={}
    more=False
    unique=list(dict.fromkeys(t.strip().casefold() for t in terms if t.strip()))
    for term in unique[:max_terms]:
        data=_call('wall.search',dict(owner_id=owner,query=term,owners_only=1,count=100,offset=offset),token)
        rows=_rows(data)
        for raw in rows:
            post=_post(raw,owner,source)
            if not cutoff or post['date'][:10]>=cutoff:
                found[post['id']]=post
        more=more or offset+len(rows)<data['count']
    bounded=len(unique)>max_terms
    return sorted(found.values(),key=lambda p:p['id'],reverse=True), more, bounded


def poll(source,cursor,token=None,max_pages=3,checkpoint=None,*,expected_owner=None):
    """Initial baseline, then oldest-first additions; do not advance a truncated backlog."""
    owner=checked_owner(source,token,expected_owner)
    found={}
    resume=checkpoint or {}
    offset=resume.get('offset',0)
    ceiling=resume.get('ceiling')
    for page in range(max_pages):
        data=_call('wall.get',dict(owner_id=owner,count=100,offset=offset,filter='owner'),token)
        rows=[_post(r,owner,source) for r in _rows(data)]
        if cursor is None:
            return [],max([p['id'] for p in rows] or [0]),None
        if ceiling is None:
            ceiling=max([cursor,*[p['id'] for p in rows]])
        for post in rows:
            if cursor<post['id']<=ceiling:
                found[post['id']]=post
        ordinary=[p for p,r in zip(rows,data['items']) if not r.get('is_pinned')]
        if not rows or any(p['id']<=cursor for p in ordinary) or offset+100>=data['count']:
            return sorted(found.values(),key=lambda p:p['id']),ceiling,None
        # Overlap compensates for normal shifts of the feed while paging.
        offset+=80
    return sorted(found.values(),key=lambda p:p['id']),cursor,dict(offset=offset,ceiling=ceiling)


def recheck(source,urls,token=None,*,expected_owner=None):
    owner=checked_owner(source,token,expected_owner)
    ids=[]
    for url in urls:
        m=re.fullmatch(r'https://vk\.ru/wall(-[1-9]\d*)_([1-9]\d*)',url)
        if m and int(m[1])==owner:
            ids.append(m[0].split('wall',1)[1])
    if not ids:
        return []
    data=_call('wall.getById',dict(posts=','.join(ids[:100])),token)
    rows=data.get('items') if isinstance(data,dict) else data
    if not isinstance(rows,list):
        raise VKError('VK вернул неполный ответ при повторной проверке.')
    return [_post(row,owner,source) for row in rows]


def sample(source,*,expected_owner=None):
    topic=re.fullmatch(r'https://vk\.ru/topic-([1-9]\d*)_([1-9]\d*)',source)
    if topic:
        data=_call('board.getComments',dict(group_id=int(topic[1]),topic_id=int(topic[2]),count=100,sort='asc'))
        return [dict(url=source,text=row.get('text','')) for row in _rows(data) if row.get('text')]
    owner=checked_owner(source,None,expected_owner)
    data=_call('wall.get',dict(owner_id=owner,count=3,filter='owner'))
    return [_post(row,owner,source) for row in _rows(data)]


def check(sources,token):
    results=[]
    for source in sources:
        try:
            owner=resolve(source,token)
            _call('wall.get',dict(owner_id=owner,count=1),token)
            results.append(dict(source=source,owner_id=owner,state='Доступно',checked=now()))
        except VKError as exc:
            results.append(dict(source=source,state=str(exc),checked=now()))
    return results


def album(post):
    """Read public photo attachments from the fixed VK photo CDN family."""
    blobs=[]
    for link in post.get('images',[]):
        u=urlsplit(link)
        host=u.hostname or ''
        if (u.scheme!='https' or u.username or u.password or u.port or not
                any(host.endswith('.'+domain) for domain in ('userapi.com','vkuserphoto.ru','vkusercontent.com','vk.com'))):
            raise VKError('Адрес фотографии VK требует проверки.')
        conn=http.client.HTTPSConnection(host,timeout=20)
        try:
            conn.request('GET',u.path+('?' + u.query if u.query else ''))
            response=conn.getresponse()
            if response.status!=200:
                raise VKError('Фото VK недоступно.')
            data=response.read(10_000_001)
            if not data or len(data)>10_000_000:
                raise VKError('Размер фотографии VK превышает лимит.')
            blobs.append(data)
        except (OSError,http.client.HTTPException):
            raise VKError('Не удалось получить фотографии VK.') from None
        finally:
            conn.close()
    return blobs
