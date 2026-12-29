"""Owner-forwarded announcements become explicit character interests and favorites."""
import re
import sqlite3
import time
from uuid import uuid4

import albums
import budget
import codex_bridge as ai
import collection_sources
import forum
import forum_transport as transport
import local_extract
import nsfw_policy
import reposts
import sale_policy
import storage as s
import stores
import telegram_bridge as tg
from domain import Item,Settings,norm,now


LINK=re.compile(r'https://t\.me/([A-Za-z][A-Za-z0-9_]{2,31})/([1-9]\d{0,9})')
LEASE_SECONDS=600


def poll(path):
    with s.db(path) as c:
        cfg=forum.config(c)
        if not cfg.get('inbox') or time.time()<s.meta(c,'forum:inbox-next',0):
            return False
        cursor=s.meta(c,'forum:inbox-cursor',cfg['cursor'])
    try:
        rows,head=transport.inbox_page(cfg['inbox'],cursor,cfg.get('inbox_authorization'))
    except tg.TelegramError as exc:
        with s.db(path) as c:
            s.remember(c,'forum:inbox-next',time.time()+(exc.retry_after or 60))
            s.remember(c,'forum:inbox-error',str(exc))
        return False
    grouped={}
    for row in rows:
        old=grouped.get(row['group'])
        caption=row.get('has_caption',bool(row.get('caption')))
        previous=old and old.get('has_caption',bool(old.get('caption')))
        if caption and previous and row['url']!=old['url']:
            grouped[row['group']]=dict(old,url='',has_caption=True)
        elif not old or caption and not previous:
            grouped[row['group']]=row
    with s.db(path) as c:
        if s.meta(c,'forum:inbox-cursor',cfg['cursor'])!=cursor or forum.config(c)!=cfg:
            return False
        for row in grouped.values():
            url=row['url']
            if c.execute('SELECT 1 FROM forum_inbox WHERE id=? OR album=?',(row['id'],row['group'])).fetchone():
                continue
            match=LINK.fullmatch(url)
            url='https://t.me/'+match[1].lower()+'/'+match[2] if match else ''
            if url:
                reposts.retire_unbound_history(c,url)
            state='Ожидает' if match else 'Нужна проверка'
            error='' if state=='Ожидает' else 'Не подтверждена публичная исходная публикация.'
            inserted=c.execute('INSERT OR IGNORE INTO forum_inbox(id,album,url,state,error) VALUES(?,?,?,?,?)',(row['id'],row['group'],url,state,error))
            if inserted.rowcount and url:
                reposts.bind(c,c.execute('SELECT * FROM forum_inbox WHERE id=?',(row['id'],)).fetchone())
        s.remember(c,'forum:inbox-cursor',head)
        s.remember(c,'forum:inbox-next',time.time()+30)
        s.remember(c,'forum:inbox-error','')
    return bool(rows)


def _aliases(value):
    return list(dict.fromkeys(v.strip() for v in value.split(' / ') if v.strip() and len(v.strip())<=160))


def _identity(item):
    aliases=_aliases(item['character'])
    franchise=item['franchise'].strip()
    if not aliases or not franchise or any(re.search(r'\s(?:и|and|&)\s|[,;&]',v,re.I) for v in aliases):
        raise ValueError('Не определён один конкретный персонаж и его произведение.')
    return aliases,franchise


def _refresh_interest(c,q,enqueue):
    s.refresh_links(c,q)
    if enqueue:
        job=s.get(c,'jobs',s.enqueue(c,'interests',q['id']))
        s.save(c,'jobs',dict(job,repost=True))


def _interest(c,item,*,enqueue=True):
    aliases,franchise=_identity(item)
    known={norm(v) for v in aliases}
    for q in s.rows(c,'interests'):
        if q['kind']!='Персонаж':
            continue
        terms={norm(v) for v in [q['query'],q.get('canonical',''),*q.get('aliases',[])] if v}
        if known&terms and q.get('franchise') and (forum.title_matches(dict(query=q['franchise']),franchise) or forum.title_matches(dict(query=franchise),q['franchise'])):
            if q.get('paused'):
                q=dict(q,paused=False,revision=uuid4().hex)
                s.save(c,'interests',q)
                _refresh_interest(c,q,enqueue)
            return q
    q=dict(Settings(query=aliases[0][:180],kind='Персонаж',aliases=aliases,notify=True).model_dump(),canonical=aliases[0],franchise=franchise,revision=uuid4().hex,paused=False,created=now(),gaps=[])
    q['id']=s.save(c,'interests',q)
    _refresh_interest(c,q,enqueue)
    return q


def complete(c,row,item,*,enqueue=True):
    import families
    try:
        _identity(item)
    except ValueError as exc:
        c.execute("UPDATE forum_inbox SET state='Нужна проверка',error=? WHERE id=?",(str(exc),row['id']))
        return
    q=_interest(c,item,enqueue=enqueue and s.repost_jobs_allowed.get())
    s.refresh_listing_links(c,item)
    family=families.membership(c,item['key'])['family']
    c.execute("UPDATE forum_inbox SET state='Добавлено',error='',lease='',variants='' WHERE id=?",(row['id'],))
    forum._record(c,forum.FAVORITES,family,q['query'],'Входящий репост','Добавлено')


def _review(c,item,post,photos):
    nsfw_policy.remember_review(c,item,post)
    if photos:
        import review_media
        candidate=nsfw_policy.review_candidate(item,post)
        version=review_media.feed_version(c,candidate)
        files=list(dict.fromkeys([*review_media.cached_files(c,candidate),*photos]))
        s.remember(c,review_media.key(candidate),dict(files=files,feed_version=version,checked=now()))


def _verified_known(c,row,post,photos):
    if not row['edition']:
        return False
    item=reposts.choices(c,row['url']).get(row['edition'])
    if not item or item.get('source_fingerprint')!=s.digest(post['text']):
        return False
    if photos:
        albums.attach(c,item['lot'],photos)
    complete(c,row,item)
    return True


def checked_item(c,item,post):
    _identity(item)
    if (not collection_sources.allows(collection_sources.policy(c),item)
            or not sale_policy.supported(item,post) or sale_policy.bulk_excluded_item(c,item,post)
            or sale_policy.source_disabled(c,item['url']) or sale_policy.replaced_heading(c,item,post)
            or nsfw_policy.duplicate_promotion(c,item)):
        raise ValueError('Предложение требует проверки источника или условий продажи.')
    return nsfw_policy.apply_feedback(c,nsfw_policy.apply_source_prior(c,item,post),post)


def _resolve(c,item):
    import edition_checks
    d=Item.model_validate(item).normalized()
    edition_checks.resolve(c,d)
    return d


def _store(c,d,photos):
    s.store_item(c,d)
    if photos:
        albums.attach(c,d['lot'],photos)


def save_choice(c,row,item,photos,*,enqueue=True):
    d=_resolve(c,item)
    _store(c,d,photos)
    reposts._favorite(c,row,d,enqueue)
    complete(c,row,d,enqueue=enqueue)


def commit(c,row,items,photos,post=None):
    current=c.execute('SELECT * FROM forum_inbox WHERE id=?',(row['id'],)).fetchone()
    if not current or current['dismissed'] or current['state']=='Добавлено':
        return
    if dict(row).get('lease') and (current['lease']!=row['lease'] or current['state']!='В работе'):
        return
    if not items or any(item['url'].lower()!=current['url'].lower() for item in items):
        raise ValueError('Не подтверждена исходная публикация.')
    if post and sale_policy.bulk_publication(post,items):
        raise ValueError('Сборная публикация исключена из каталога.')
    if len(items)!=1 or items[0].get('photo_scope')=='shared':
        variants=[]
        for item in items:
            try:
                item=checked_item(c,dict(item,photo_scope='shared'),post)
            except ValueError:
                continue
            if not reposts.eligible(c,item):
                _review(c,item,post,photos)
            variants.append(item)
        if not variants:
            raise ValueError('Нет вариантов с подтверждёнными условиями продажи.')
        reposts.stage(c,current,variants,post,photos)
        return
    item=checked_item(c,items[0],post)
    if not reposts.eligible(c,item):
        reposts.unbind(c,current)
        _review(c,item,post,photos)
        c.execute("UPDATE forum_inbox SET state='Нужна проверка',error='Требуется сверка категории.',lease='' WHERE id=?",(row['id'],))
        return
    d=_resolve(c,item)
    if current['edition'] and current['edition']!=d['key'] or d.get('identity_ambiguous'):
        reposts.stage(c,current,[item],post,photos)
        return
    _store(c,d,photos)
    if not current['edition'] and not reposts.bind(c,current):
        return
    complete(c,current,d)


def process(path):
    with s.db(path) as c:
        if not forum.active(c):
            return False
        row=c.execute("""SELECT * FROM forum_inbox WHERE dismissed=0 AND state IN ('Ожидает','В работе')
                         AND attempt<=? ORDER BY id LIMIT 1""",(time.time(),)).fetchone()
        if not row:
            return False
        row=dict(row)
        row['lease']=uuid4().hex
        c.execute("UPDATE forum_inbox SET state='В работе',lease=?,attempt=? WHERE id=?",
                  (row['lease'],time.time()+LEASE_SECONDS,row['id']))
        shops=s.rows(c,'shops')
    try:
        source,_,number=row['url'].rpartition('/')
        posts,missing=tg.recheck(source,[int(number)])
        if missing or len(posts)!=1 or posts[0]['url'].lower()!=row['url']:
            raise ValueError('Исходное объявление недоступно.')
        post=dict(posts[0],url=row['url'],source=source)
        photos=[albums.cache(path.parent,b) for b in tg.album(source,int(number),expected_fingerprint=s.digest(post['text']))]
        with s.db(path) as c:
            current=c.execute("SELECT * FROM forum_inbox WHERE id=? AND dismissed=0 AND state='В работе' AND lease=?",
                              (row['id'],row['lease'])).fetchone()
            if not current:
                return True
            if photos:
                c.execute('UPDATE forum_inbox SET photo=? WHERE id=?',(photos[0],row['id']))
            if post['text'].strip() and not sale_policy.bookari_live_photo(post) and _verified_known(c,current,post,photos):
                return True
        if not post['text'].strip():
            raise ValueError('Исходное объявление недоступно или без описания.')
        if sale_policy.bookari_live_photo(post):raise ValueError('Публикация с живыми фото Bookari.')
        shop=next((v for v in shops if any(x['url'].lower() in (source.lower(),row['url'].lower()) for x in v['sources'])),dict(id=None,name=source.rsplit('/',1)[-1]))
        local,_=local_extract.extract(post,shop)
        if local:
            items=[local]
        else:
            if not ai.enabled():
                raise tg.TelegramError('Ожидаем доступ к разбору объявлений.',retry_after=300)
            response=budget.invoke(path,dict(label='Входящие репосты Figures Hub'),'extract',dict(query='Коллекционная фигурка из объявления',kind='Тема',posts=[post]))
            items=response.get('items',[])
        prepared=[]
        for item in items:
            if (item.get('url') or '').lower()!=row['url']:
                continue
            item=dict(item,url=row['url'],source_url=source,vendor=shop['name'],shop_id=shop['id'],
                      source_fingerprint=s.digest(post['text']),source_photo_count=len(photos))
            prepared.append(Item.model_validate(stores.prepare(item,shops)).model_dump())
        if not prepared:
            raise ValueError('Фигурку не удалось однозначно разобрать.')
        with s.db(path) as c:
            commit(c,row,prepared,photos,post)
    except ValueError as exc:
        with s.db(path) as c:
            updated=c.execute("""UPDATE forum_inbox SET state='Нужна проверка',error=?,lease=''
                                 WHERE id=? AND dismissed=0 AND state='В работе' AND lease=?""",
                              (str(exc)[:200],row['id'],row['lease']))
            if updated.rowcount:
                reposts.unbind(c,row)
                forum._record(c,'inbox','','Входящий репост','Проверка','Нужна проверка',error=str(exc)[:200])
    except (RuntimeError,OSError,sqlite3.OperationalError) as exc:
        if isinstance(exc,sqlite3.OperationalError) and not any(x in str(exc).lower() for x in ('busy','locked')):
            raise
        delay=2 if isinstance(exc,sqlite3.OperationalError) else getattr(exc,'retry_after',None) or 300
        with s.db(path) as c:
            c.execute("""UPDATE forum_inbox SET state='Ожидает',attempt=?,error=?,lease=''
                         WHERE id=? AND dismissed=0 AND state='В работе' AND lease=?""",
                      (time.time()+delay,str(exc)[:200],row['id'],row['lease']))
    return True
