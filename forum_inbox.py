"""Owner-forwarded announcements become explicit character interests and favorites."""
import json
import re
import sqlite3
import time
from uuid import uuid4

import albums
import budget
import codex_bridge as ai
import collection_sources
import feed_composition
import feed_queue
import families
import forum
import forum_transport as transport
import local_extract
import nsfw_policy
import repost_composition as composition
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


def _interest(c,item,*,enqueue=True,local=False):
    aliases,franchise=_identity(item)
    known={norm(v) for v in aliases}
    for q in s.rows(c,'interests'):
        if q['kind']!='Персонаж':
            continue
        terms={norm(v) for v in [q['query'],q.get('canonical',''),*q.get('aliases',[])] if v}
        if known&terms and q.get('franchise') and (forum.title_matches(dict(query=q['franchise']),franchise) or forum.title_matches(dict(query=franchise),q['franchise'])):
            return q
    q=dict(Settings(query=aliases[0][:180],kind='Персонаж',aliases=aliases,notify=not local).model_dump(),
           canonical=aliases[0],franchise=franchise,revision=uuid4().hex,paused=local,created=now(),gaps=[])
    if local:
        q['repost_pending']=True
    q['id']=s.save(c,'interests',q)
    _refresh_interest(c,q,enqueue and not local)
    return q


def _interest_key(row):
    return 'repost:interest:'+str(row['id'])


def awaiting_choice(c,id,*,include_edited=False):
    """Editing settings invalidates automatic activation, not the pending choice."""
    if not reposts.available(c):
        return False
    for row in c.execute("""SELECT i.id FROM forum_inbox i JOIN metadata m
                            ON m.key='repost:interest:'||i.id
                            WHERE i.dismissed=0 AND i.state<>'Добавлено'
                               AND json_extract(m.value,'$.id')=?
                               AND json_extract(m.value,'$.local')=1""",(id,)):
        if include_edited or interest_status(c,row)['status']=='local':
            return True
    return False


def _link_interest(c,row,items):
    """Prepare local matches only for a proven, single character and franchise."""
    if s.meta(c,_interest_key(row)):
        return
    identities=[_identity(item) for item in items]
    if not identities or any(identity!=identities[0] for identity in identities):
        return
    q=_interest(c,items[0],local=True)
    s.remember(c,_interest_key(row),dict(id=q['id'],query=q['query'],revision=q.get('revision'),
                                         local=bool(q.get('repost_pending'))))


def interest_status(c,row):
    link=s.meta(c,_interest_key(row))
    if not link:
        return None
    try:
        q=s.get(c,'interests',link['id'])
    except LookupError:
        status='removed'
    else:
        if q.get('revision')!=link['revision']:
            status='changed'
        elif not q.get('paused'):
            status='active'
        elif link['local'] and q.get('repost_pending') and not q.get('notify'):
            status='local'
        else:
            status='paused'
    return dict(id=link['id'],query=link['query'],status=status)


def _activate_interest(c,row,item,enqueue):
    link=interest_status(c,row)
    if not link:
        return _interest(c,item,enqueue=enqueue)
    if link['status'] in ('removed','changed'):
        return None
    q=s.get(c,'interests',link['id'])
    if link['status']=='local' and enqueue:
        q=dict(q,paused=False,notify=True,revision=uuid4().hex)
        q.pop('repost_pending')
        s.save(c,'interests',q)
        _refresh_interest(c,q,True)
    return q


def complete(c,row,item,*,enqueue=True):
    import families
    try:
        _identity(item)
    except ValueError as exc:
        c.execute("UPDATE forum_inbox SET state='Нужна проверка',error=? WHERE id=?",(str(exc),row['id']))
        return
    q=_activate_interest(c,row,item,enqueue and s.repost_jobs_allowed.get())
    if q and not q.get('paused'):
        s.refresh_listing_links(c,item)
    family=families.membership(c,item['key'])['family']
    c.execute("UPDATE forum_inbox SET state='Добавлено',error='',lease='',variants='' WHERE id=?",(row['id'],))
    forum._record(c,forum.FAVORITES,family,q['query'] if q else item['character'],'Входящий репост','Добавлено')


def _review(c,item,post,photos):
    nsfw_policy.remember_review(c,item,post)
    if photos:
        import review_media
        candidate=nsfw_policy.review_candidate(item,post)
        version=review_media.feed_version(c,candidate)
        files=list(dict.fromkeys([*review_media.cached_files(c,candidate),*photos]))
        s.remember(c,review_media.key(candidate),dict(files=files,feed_version=version,checked=now()))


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
    d=s.source_quote(c,d)
    previous=c.execute('SELECT value FROM listings WHERE lot=?',(d['lot'],)).fetchone()
    if previous:
        old=json.loads(previous[0])
        if (old.get('source_fingerprint')!=d.get('source_fingerprint')
                or old['key']!=d['key'] or old.get('url')!=d['url']
                or any(old.get(k)!=d.get(k) for k in ('price','deposit','currency','variant','shop_id'))):
            raise ValueError('Условия сохранённого предложения отличаются. Требуется проверка.')
        if any(s.meta(c,prefix+d['lot']) for prefix in ('owner-photo-scope:','photo-assignment:','manual-edition:')):
            raise ValueError('У предложения есть ручная привязка. Требуется проверка.')
        if old.get('source_photo_count') and d['source_photo_count']!=old['source_photo_count']:
            raise ValueError('Число фотографий отличается от сохранённого альбома.')
        d=dict(old,photo_scope=d['photo_scope'],source_photo_count=d['source_photo_count'])
    s.store_item(c,d)
    if photos:
        _attach(c,d['lot'],photos)


def _attach(c,lot,photos):
    album=c.execute('SELECT files,caption FROM albums WHERE lot=?',(lot,)).fetchone()
    files=json.loads(album['files'] or '[]') if album else []
    if not set(photos)<=set(files):
        albums.attach(c,lot,[*files,*photos],album['caption'] if album else '')


def _materialize(c,row,items,photos,post,report):
    """Store a verified set atomically. A conflict must not leave a stray sibling."""
    original_posts=dict(c.stored_posts or {})
    c.execute('SAVEPOINT repost_set')
    try:
        resolved=[]
        for item in items:
            d=_resolve(c,item)
            if report['routes']:
                s.retain_route_lot(c,d,{})
            if d.get('identity_ambiguous'):
                raise ValueError(d.get('identity_issue') or 'Не подтверждена связь с сохранённой фигуркой.')
            if any(old['lot']==d['lot'] for old in resolved):
                raise ValueError('Разные предложения получили одну привязку.')
            _store(c,d,photos)
            resolved.append(d)
        if report['verified_variants']:
            members=[families.membership(c,d['key']) for d in resolved]
            if (len({m['family'] for m in members})!=1 or len({m['variant'] for m in members})!=len(items)
                    or any(m['manual'] for m in members)):
                raise ValueError('Не подтверждены границы выпуска и его комплектаций.')
        if row['edition'] and row['edition'] not in {d['key'] for d in resolved}:
            raise ValueError('Новое предложение отличается от сохранённого выбора.')
        stored=composition.listings(c,row['url'])
        if len(stored)!=len(items):
            raise ValueError('В библиотеке есть дополнительные предложения этой публикации.')
        if not composition.coverage(post,stored)['complete']:
            raise ValueError('Изменились условия предложения. Требуется проверка.')
    except ValueError:
        c.execute('ROLLBACK TO repost_set')
        c.stored_posts=original_posts
        raise
    finally:
        c.execute('RELEASE repost_set')


def _apply(c,current,items,post,photos,report):
    """A category result can make a set eligible, but cannot choose its variant."""
    if not report['complete']:
        composition.remember(c,current,post,items,photos,report,'incomplete',
                             report['reason'] if items else composition.INCOMPLETE)
        return
    if report['verified_variants'] or report['routes']:
        items=[dict(item,photo_scope='shared') for item in items]
    if len(items)==1 and items[0].get('nsfw_status')=='review':
        saved=nsfw_policy.existing_offer(c,items[0])
        if saved and saved.get('source_fingerprint')==items[0].get('source_fingerprint'):
            items=[dict(saved,nsfw=False,nsfw_status='review',nsfw_reason=items[0].get('nsfw_reason',''))]
            if photos and not s.meta(c,'photo-assignment:'+saved['lot']):
                _attach(c,saved['lot'],photos)
    adult=any(nsfw_policy.confirmed(item) for item in items)
    for item in items:
        if not reposts.eligible(c,item) and (item.get('nsfw_reason') or not adult):
            _review(c,item,post,photos)
    if not report['verified_variants'] and not all(reposts.eligible(c,item) for item in items):
        composition.remember(c,current,post,items,photos,report,'category',composition.CATEGORY)
        return
    try:
        _materialize(c,current,items,photos,post,report)
    except ValueError as exc:
        composition.remember(c,current,post,items,photos,report,'incomplete',str(exc))
        return
    _finish(c,current,items,post,photos,report)


def _finish(c,current,items,post,photos,report):
    status='choice' if report['verified_variants'] else 'single'
    reason=composition.CHOICE if status=='choice' else ''
    composition.remember(c,current,post,items,photos,report,status,reason)
    available=composition.available(c,current,composition.evidence(c,current))
    if not available:
        composition.remember(c,current,post,items,photos,report,'category',composition.CATEGORY)
        return
    if current['variants']:
        c.execute("UPDATE forum_inbox SET variants='' WHERE id=?",(current['id'],))
    if current['state']!='Добавлено' and status=='choice':
        _link_interest(c,current,available)
    elif current['state']!='Добавлено' and status=='single':
        item=reposts.bind(c,current)
        if item:
            complete(c,current,item)


def category_changed(c,row,data,candidate,approved):
    import edition_checks
    post=data['post']
    if not feed_queue.is_latest(c,post) or data['status'] not in ('category','choice'):
        return
    items=data['items']
    for item in items:
        if (item.get('source_fingerprint')==candidate.get('source_fingerprint')
                and (nsfw_policy.identity(item)==nsfw_policy.identity(candidate)
                     or len(items)==1 and edition_checks.same_single_post(item,candidate))):
            saved=nsfw_policy.existing_offer(c,candidate)
            if saved and saved.get('source_fingerprint')==candidate.get('source_fingerprint'):
                item.update(saved)
            item.update(nsfw=approved['nsfw'],nsfw_status=approved['nsfw_status'],nsfw_reason=approved['nsfw_reason'])
            report=composition.coverage(post,items)
            if saved and report['complete'] and len(items)==len(composition.listings(c,row['url'])):
                _finish(c,row,items,post,data['photos'],report)
            else:
                _apply(c,row,items,post,data['photos'],report)
            return


def commit(c,row,items,photos,post=None):
    current=c.execute('SELECT * FROM forum_inbox WHERE id=?',(row['id'],)).fetchone()
    if not current or current['dismissed'] or current['state']=='Добавлено' and not dict(row).get('repair'):
        return
    if dict(row).get('lease') and (current['lease']!=row['lease'] or current['state'] not in ('В работе','Добавлено')):
        return
    if any(item['url'].lower()!=current['url'].lower() for item in items):
        raise ValueError('Не подтверждена исходная публикация.')
    if not post:
        # Compatibility for already verified single-item imports without a caption.
        if len(items)!=1 or items[0].get('photo_scope')=='shared':
            raise ValueError(composition.INCOMPLETE)
        item=checked_item(c,items[0],None)
        if not reposts.eligible(c,item):
            raise ValueError(composition.CATEGORY)
        d=_resolve(c,item)
        if d.get('identity_ambiguous'):
            raise ValueError(d.get('identity_issue') or composition.INCOMPLETE)
        _store(c,d,photos)
        reposts._favorite(c,current,d)
        complete(c,current,d)
        return
    if post['url']!=current['url'] or composition.restricted(c,post,items):
        raise ValueError('Источник, состав или категория публикации требуют проверки.')
    checked=[checked_item(c,item,post) for item in items]
    report=composition.coverage(post,checked)
    if report['verified_variants']:
        for item in checked:
            item['photo_scope']='shared'
    previous=feed_composition.read(c,post)
    if not previous or not previous['complete']:
        targets=feed_queue.current_targets(c,dict(post,targets=(previous or {}).get('targets',{})))
        previous=feed_composition.stage(c,post,checked,targets)
    if previous and (previous.get('last_attempt') or feed_composition.has_category_restriction(previous)):
        report.update(complete=False,reason=composition.INCOMPLETE)
    _apply(c,current,checked,post,photos,report)
    if previous:
        feed_composition.finish(c,post,previous)


def _claim(c):
    row=c.execute("""SELECT * FROM forum_inbox WHERE dismissed=0 AND state IN ('Ожидает','В работе')
                     AND attempt<=? ORDER BY id LIMIT 1""",(time.time(),)).fetchone()
    if not row:
        row=composition.retry_candidate(c)
    if not row:
        return None
    row=dict(row)
    row['repair']=row['state']=='Добавлено'
    row['lease']=uuid4().hex
    row['snapshot']=composition.snapshot(c,row['url'])
    c.execute("UPDATE forum_inbox SET state=?,lease=?,attempt=? WHERE id=?",
              ('Добавлено' if row['repair'] else 'В работе',row['lease'],time.time()+LEASE_SECONDS,row['id']))
    return row


def _active(c,row):
    return c.execute("""SELECT * FROM forum_inbox WHERE id=? AND dismissed=0 AND state=? AND lease=?""",
                     (row['id'],'Добавлено' if row['repair'] else 'В работе',row['lease'])).fetchone()


def _extract(path,row,post,shop):
    local,_=local_extract.extract(post,shop)
    if local:
        return [local]
    if not ai.enabled():
        raise tg.TelegramError('Ожидаем доступ к разбору объявлений.',retry_after=300)
    # A failed application can be retried only with the saved result. A claim
    # without a result may already have consumed a paid call.
    key='repost:extract:'+s.digest(post['url'],post['text'])
    with s.db(path) as c:
        if not _active(c,row) or row['snapshot']!=composition.snapshot(c,row['url']):
            raise ValueError(composition.STALE)
        saved=s.meta(c,key)
        if saved is not None:
            if 'items' not in saved:
                raise ValueError('Предыдущий разбор не сохранился. Нужна проверка без повторного вызова.')
            return saved['items']
        s.remember(c,key,dict(claimed=True))
    response=budget.invoke(path,dict(label='Входящие репосты Figures Hub'),'extract',
                           dict(query='Коллекционная фигурка из объявления',kind='Тема',posts=[post]))
    items=response.get('items',[])
    with s.db(path) as c:
        s.remember(c,key,dict(items=items))
    return items


def _prepare(post,items,shop,shops,photos,*,known=()):
    prepared=[]
    for item in items:
        if (item.get('url') or '').lower()!=post['url']:
            raise ValueError('Не подтверждена исходная публикация.')
        item=dict(item,url=post['url'],source_url=post['source'],vendor=shop['name'],shop_id=shop['id'],
                  source_fingerprint=s.digest(post['text']),source_photo_count=len(photos))
        prepared.append(Item.model_validate(stores.prepare(item,shops)).model_dump())
    # A second reading may supply the missing version with stronger category
    # evidence. Preserve the first row and accept a sibling only if the common
    # seller block parser independently proves the complete set.
    if known:
        combined=[*known,*prepared]
        if composition.coverage(post,combined)['verified_variants']:
            prepared=combined
        elif len(known)==1 and composition.coverage(post,prepared)['verified_variants']:
            for index,item in enumerate(prepared):
                if (nsfw_policy.identity(known[0])==nsfw_policy.identity(item)
                        and all(known[0].get(k)==item.get(k) for k in ('price','deposit','currency'))):
                    prepared[index]=known[0]
    local_extract.recover_quotes({post['url']:post},prepared)
    return prepared


def process(path):
    with s.db(path) as c:
        if not forum.active(c):
            return False
        row=_claim(c)
        if not row:
            return False
    try:
        source,_,number=row['url'].rpartition('/')
        posts,missing=tg.recheck(source,[int(number)])
        if missing or len(posts)!=1 or posts[0]['url'].lower()!=row['url']:
            raise ValueError('Исходное объявление недоступно.')
        post=dict(posts[0],url=row['url'],source=source)
        if not post['text'].strip():
            raise ValueError('Исходное объявление недоступно или без описания.')
        if sale_policy.bookari_live_photo(post):raise ValueError('Публикация с живыми фото Bookari.')
        photos=[albums.cache(path.parent,b) for b in tg.album(source,int(number),expected_fingerprint=s.digest(post['text']))]
        with s.db(path) as c:
            current=_active(c,row)
            if not current:
                return True
            if composition.restricted(c,post,[]) or row['snapshot']!=composition.snapshot(c,row['url']):
                raise ValueError('Источник или редакция публикации требуют проверки.')
            if photos:
                c.execute('UPDATE forum_inbox SET photo=? WHERE id=?',(photos[0],row['id']))
            shops=s.rows(c,'shops')
            legacy=composition.legacy_snapshot(c,current,post)
            row['variants']=current['variants']
            if legacy:
                prepared,originals=legacy
            else:
                prepared=composition.current(c,post)
        if legacy:
            if any(not isinstance(name,str) or not albums.usable(path.parent,name) for name in originals):
                raise ValueError('Оригиналы фотографий репоста требуют проверки.')
            if originals and photos and set(originals)!=set(photos):
                raise ValueError('Состав фотографий репоста изменился.')
            photos=originals or photos
            if any(item['source_photo_count']!=len(photos) for item in prepared):
                raise ValueError('Состав фотографий репоста требует проверки.')
        if post.get('photo_ids') and len(set(photos))!=len(post['photo_ids']):
            raise ValueError('Не удалось получить все фотографии публикации.')
        if not legacy or not composition.coverage(post,prepared)['complete']:
            shop=next((v for v in shops if any(x['url'].lower() in (source.lower(),row['url'].lower()) for x in v['sources'])),dict(id=None,name=source.rsplit('/',1)[-1]))
            prepared=_prepare(post,prepared,shop,shops,photos)
            if not composition.coverage(post,prepared)['complete']:
                if legacy:
                    raise ValueError(composition.INCOMPLETE)
                prepared=_prepare(post,_extract(path,row,post,shop),shop,shops,photos,known=prepared)
        with s.db(path) as c:
            if row['snapshot']!=composition.snapshot(c,row['url']):
                raise ValueError(composition.STALE)
            current=_active(c,row)
            if not current:
                return True
            if current['variants']!=row['variants']:
                raise ValueError(composition.STALE)
            if legacy:
                composition.legacy_snapshot(c,current,post)
            commit(c,row,prepared,photos,post)
    except ValueError as exc:
        with s.db(path) as c:
            if _active(c,row):
                c.execute("UPDATE forum_inbox SET state=?,error=?,lease='' WHERE id=?",
                          ('Добавлено' if row['repair'] else 'Нужна проверка',str(exc)[:200],row['id']))
                s.remember(c,composition.retry_key(row),s.digest(composition.VERSION,row['snapshot']))
                forum._record(c,'inbox','','Входящий репост','Проверка','Нужна проверка',error=str(exc)[:200])
    except (RuntimeError,OSError,sqlite3.OperationalError) as exc:
        if isinstance(exc,sqlite3.OperationalError) and not any(x in str(exc).lower() for x in ('busy','locked')):
            raise
        delay=2 if isinstance(exc,sqlite3.OperationalError) else getattr(exc,'retry_after',None) or 300
        with s.db(path) as c:
            if _active(c,row):
                c.execute("UPDATE forum_inbox SET state=?,attempt=?,error=?,lease='' WHERE id=?",
                          ('Добавлено' if row['repair'] else 'Ожидает',time.time()+delay,str(exc)[:200],row['id']))
    return True
