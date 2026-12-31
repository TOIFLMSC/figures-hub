"""Grouped, persistent Telegram notifications for model families."""
import json
import hashlib
import os
import time
from datetime import datetime
from urllib.parse import urlsplit

import storage as s
import families
import telegram_bridge as tg
import albums
import photo_attribution
import sfw_media
import vk_bridge
import catalog_bridge
import schedule
import edition_checks
import parcel_reference
from domain import now, MOSCOW, accepts, norm, preorder_bonus, dispatch_origin, dispatch_label


SCHEMA=[
    """CREATE TABLE IF NOT EXISTS family_roots(
       destination TEXT, family TEXT, message_id INTEGER, state TEXT, created TEXT,
       PRIMARY KEY(destination,family))""",
    """CREATE TABLE IF NOT EXISTS family_sent(
       destination TEXT, family TEXT, variant TEXT, seller TEXT, value TEXT, notice INTEGER,
       PRIMARY KEY(destination,family,variant,seller))""",
    """CREATE TABLE IF NOT EXISTS family_delivery(
       notice INTEGER PRIMARY KEY, family TEXT, kind TEXT, root_id INTEGER, message_id INTEGER)"""
]


def setup(c):
    for stmt in SCHEMA:
        c.execute(stmt)
    # An interrupted network attempt may already have created a Telegram post.
    c.execute("UPDATE family_roots SET state='unknown' WHERE state='sending'")


def settings(c):
    return {**dict(new=True,seller=True,best=True,price=True,availability=True,price_rub=1000,price_percent=5,coalesce_seconds=30,delivery_interval=15),
            **s.meta(c,'notifications:settings',{})}


def destination_key(destination):
    return s.digest("telegram-chat",destination[1].casefold() if destination else "")


def seller(d):
    if d.get('shop_id'):
        vendor='shop:'+str(d['shop_id'])
    else:
        vendor=norm(d.get('vendor','').replace(' · сайт','')) or (urlsplit(d['url']).hostname or '')
    country=dispatch_origin(d)
    return vendor+':'+d.get('condition','unknown')+(':'+country if country else '')


def offer_signature(d):
    fields=[d.get(k) for k in ('price','currency','deposit','status','total','total_range','condition',
                              'defects','deadline','expected_by','released_on')]
    if preorder_bonus(d):fields.append(preorder_bonus(d))
    return s.digest(*fields)


def current_root(c,destination,family):
    for row in c.execute("SELECT * FROM family_roots WHERE destination=? ORDER BY CASE WHEN state='sent' AND message_id IS NOT NULL THEN 0 ELSE 1 END,created,message_id",(destination,)):
        if families.resolve(c,row['family'])==family:
            return row
    return None


def sent_rows(c,destination,family):
    result={}
    for row in c.execute('SELECT * FROM family_sent WHERE destination=? ORDER BY notice',(destination,)):
        if families.resolve(c,row['family'])!=family:
            continue
        value=json.loads(row['value'])
        listing=c.execute('SELECT edition FROM listings WHERE lot=?',(value.get('lot'),)).fetchone()
        member=families.membership(c,listing[0] if listing else value['key'])
        if member['family']==family:
            result[(member['variant'],row['seller'])]=value
    return result


def legacy(c,family):
    return c.execute("""SELECT 1 FROM notices n JOIN listings l ON n.lot=l.lot
         JOIN family_members f ON l.edition=f.edition
         LEFT JOIN family_delivery d ON n.id=d.notice
         WHERE f.family=? AND n.status IN ('Отправлено','Исход неизвестен')
         AND d.notice IS NULL LIMIT 1""",(family,)).fetchone() is not None


def _current(c,n,*,statuses=None):
    try:
        q=s.get(c,'interests',n['interest'])
    except LookupError:
        return None,None,'Отменено'
    if q.get('paused') or not q.get('notify'):
        return None,None,'Отменено'
    row=c.execute("""SELECT l.value FROM listings l JOIN matches m ON l.lot=m.lot
        WHERE m.interest=? AND l.lot=?""",(q['id'],n['lot'])).fetchone()
    if not row:
        return None,None,'Устарело'
    d=edition_checks.annotate(json.loads(row[0]))
    import collection_sources
    if d.get('source_superseded') or not collection_sources.allows(collection_sources.policy(c),d):
        return None,None,'Устарело'
    import family_category
    if q.get('sfw_only') or family_category.is_nsfw(q):
        if statuses is None:
            statuses=family_category.project(c,family_ids={families.membership(c,d['key'])['family']},active_only=True)
        if not family_category.accepts_projected(q,d,statuses) or not s.within(q,d):
            return None,None,'Устарело'
    elif not accepts(q,d):
        return None,None,'Устарело'
    if s.notice_signature(d)!=s.notice_signature(json.loads(n['value'])):
        return None,None,'Устарело'
    if q.get('sfw_only'):
        d['sfw_media']=sfw_media.names(c,[d])[d['lot']]
    return d,q,None


def _set(c,ids,status):
    c.executemany('UPDATE notices SET status=? WHERE id=?',[(status,i) for i in ids])


def _route(c,d):
    allowed={v['url'].lower() for shop in s.rows(c,'shops') for v in shop['sources']
             if v['role'] not in ('Отзывы','Правила')}
    if d['url'].startswith('https://t.me/'):
        source,_,pid=d['url'].rpartition('/')
        permitted=source if source.lower() in allowed else d['url']
        if permitted.lower() not in allowed or not pid.isdecimal():
            return None
        return permitted
    if d.get('source_url') and d['source_url'].lower() not in allowed:
        return None
    return d.get('source_url') or d['url']


def _quote(c,d,shops,refs):
    from tariffs import describe
    d['preorder_bonus']=s.offer_bonus(c,d)
    parcel_reference.attach(d,refs)
    d['parcel_examples']=parcel_reference.comparable(d,refs)
    d['costs']=describe(d,shops)
    return d


def total_range(d):
    if d.get('total') is not None:
        return [d['total']]*2
    return d.get('costs',{}).get('total') or d.get('total_range')


def savings(previous,d):
    bounds=total_range(d)
    old=[total_range(v) for v in previous if v.get('condition')==d.get('condition') and v.get('status')!='archive']
    old=[v for v in old if v]
    if not bounds or not old:
        return None
    lower=min(v[0] for v in old)
    if lower>bounds[1]:
        diff=lower-bounds[1]
        return diff,100*diff/lower if lower else 0
    return None


def meaningful(old,new,rule,previous=()):
    if not old:
        return rule['seller'] or (rule['best'] and savings(previous,new))
    if offer_signature(old)==offer_signature(new):
        return False
    if old.get('status')!=new.get('status') or any(old.get(k)!=new.get(k) for k in ('deadline','expected_by','released_on')):
        return rule['availability']
    if rule['best'] and savings(previous,new):
        return True
    if not rule['price']:
        return False
    a,b=total_range(old),total_range(new)
    if not a or not b:
        if old.get('currency')!=new.get('currency') or old.get('price') is None or new.get('price') is None:
            return True
        if old.get('currency')!='RUB':
            return old.get('price')!=new.get('price')
        a,b=[old['price']]*2,[new['price']]*2
    delta=max(abs(a[0]-b[0]),abs(a[1]-b[1]))
    return delta>0 and delta>=rule['price_rub'] and (not a[1] or 100*delta/a[1]>=rule['price_percent'])


def _money(value,currency='RUB'):
    if value is None:
        return 'уточнить'
    return f'{value:,.0f}'.replace(',',' ')+' '+('₽' if currency=='RUB' else currency)


def _range(value):
    if not value:
        return 'уточнить'
    return _money(value[0]) if value[0]==value[1] else _money(value[0])+'–'+_money(value[1])


def offer_option(d):
    variant=d.get('variant') or ''
    route=dispatch_label(d)
    if not route:return variant
    if not variant or dispatch_origin(dict(variant=variant)) or variant.casefold() in ('18+','версия 18+','с элементами 18+','поставка с возможной цензурой'):
        return route
    return variant+' · '+route


def _line(d):
    bounds=total_range(d)
    costs=d.get('costs',{})
    route=costs.get('shipping')
    shipping=_range(route) if route else 'уточнить'
    if not route:
        analog=costs.get('analog_shipping') or costs.get('physical_shipping')
        if analog:
            shipping='ориентир '+_range(analog)+' до склада; прочие расходы уточнить'
        elif costs.get('scale_minimum') is not None:
            shipping='от '+_money(costs['scale_minimum'])+' до склада; прочие расходы уточнить'
    status={'stock':'В наличии','preorder':'Предзаказ','order':'Под заказ','archive':'Недоступна'}[d['status']]
    condition={'new':'новая','open':'распакована','used':'б/у','unknown':'состояние уточнить'}[d['condition']]
    variant=' · '.join(v for v in (offer_option(d),d.get('scale'),str(d['height_cm'])+' см' if d.get('height_cm') else '') if v)
    total=('≈ ' if d.get('price_confidence')!='confirmed' else '')+_range(bounds) if bounds else 'уточнить'
    return (f"{variant+' · ' if variant else ''}{d['vendor']} · {status} · {condition}\n"
            f"Цена {_money(d['price'],d['currency'])}"+(f", аванс {_money(d['deposit'])}" if d.get('deposit') is not None else '')+
            f" · доставка {shipping} · до Москвы {total}"+
            (f" · релиз {d['expected_by']}" if d.get('expected_by') else '')+
            (f"\nБонус за предзаказ — {preorder_bonus(d)}" if preorder_bonus(d) else ''))


def figure_link(family):
    base=os.getenv('FIGURES_HUB_PUBLIC_URL') or 'http://127.0.0.1:'+os.getenv('TIRAZH_PORT','8787')
    u=urlsplit(base)
    if u.scheme not in ('http','https') or not u.hostname or u.username or u.password or u.query or u.fragment:
        base='http://127.0.0.1:'+os.getenv('TIRAZH_PORT','8787')
    return base.rstrip('/')+'/#figure/'+family


def _message(family,items,root,previous,photo_count=0):
    first=items[0][1]
    label=items[0][2]['name'] or first['name']
    heading=('Обновление · ' if root else '')+label+' · '+first['franchise']
    lines=[heading,first['maker']]
    compact=list(lines)
    links=[]
    for _,d,m,_,_ in items:
        if root:
            best=savings([v for (variant,_),v in previous.items() if variant==m['variant']],d)
            if best:
                alert='▼ Новый лучший итог · экономия '+_money(best[0])+f' ({best[1]:.1f}%)'
                lines.append(alert)
                compact.append(alert)
        lines.append(_line(d))
        total=_range(total_range(d)) if total_range(d) else 'уточнить'
        status={'stock':'В наличии','preorder':'Предзаказ','order':'Под заказ','archive':'Недоступна'}[d['status']]
        compact.append(f"{offer_option(d) or d.get('scale') or 'Версия'} · {d['vendor']} · {status} · {_money(d['price'],d['currency'])} · до Москвы {total}"+
                       (f" · бонус за предзаказ — {preorder_bonus(d)}" if preorder_bonus(d) else ''))
        option=offer_option(d)
        links.append('Заказать'+(' ('+option+')' if option else '')+' — '+d['url'])
    if any(d.get('photo_scope')=='shared' for _,d,_,_,_ in items):
        lines.append('Часть фото относится к общему объявлению.')
        compact.append(lines[-1])
    footer=['Больше фото на сайте · '+str(photo_count) if photo_count>10 else '',
            'Карточка Figures Hub — '+figure_link(family)]
    footer=[v for v in footer if v]
    limit=1024 if photo_count else 4096
    links=list(dict.fromkeys(links))
    def render(body,extra=()):
        return '\n'.join([*body,*extra,*footer])
    def fits(value):
        return len(value.encode('utf-16-le'))<=limit*2
    full=render(lines,links)
    if fits(full):
        return full
    reduced=render(compact,links)
    if fits(reduced):
        return reduced
    # Reserve one source link, the card link and photo count; further links and
    # full cost details belong to the card when Telegram's single caption fills.
    details='Все комплектации и условия на сайте.'
    required=[links[0],details]
    if not fits(render([],required)):
        required=['Заказать — '+first['url'],details]
    if not fits(render([],required)):
        required=['Ссылка на продавца в карточке.',details]
    body=[]
    for line in compact:
        if fits(render([*body,line],required)):
            body.append(line)
    for link in links[1:]:
        if fits(render(body,[*required,link])):
            required.append(link)
    return render(body,required)


def _verify_source(d,source):
    if d['url'].startswith('https://t.me/') and d.get('source_fingerprint'):
        _,_,pid=d['url'].rpartition('/')
        current,missing=tg.recheck(source,[int(pid)])
        if missing or len(current)!=1 or s.digest(current[0]['text'])!=d['source_fingerprint']:
            raise ValueError('Публикация изменена.')
    elif d['url'].startswith('https://vk.ru/wall') and d.get('source_url') and vk_bridge.enabled():
        current=vk_bridge.recheck(source,[d['url']])
        if len(current)!=1 or current[0]['url']!=d['url'] or not d.get('source_fingerprint') or s.digest(current[0]['text'])!=d['source_fingerprint']:
            raise ValueError('Публикация изменена.')
        return current[0]
    elif d['url'].startswith(catalog_bridge.YUME+'/catalog/'):
        return catalog_bridge.photos(d['url'],expected_price=d.get('price'),expected_status=d.get('status'))
    elif d['url'].startswith('https://vk.ru/wall') and d.get('source_observed'):
        if (datetime.now(MOSCOW)-datetime.fromisoformat(d['source_observed'])).total_seconds()>86400:
            raise tg.TelegramError('Ожидаем свежую проверку публикации.',retry_after=900)


def _scope(c,d):
    """None permits the original album. An empty list explicitly forbids fallback."""
    row=c.execute('SELECT value FROM listings WHERE lot=?',(d['lot'],)).fetchone()
    if not row:
        return []
    item=json.loads(row[0])
    if any(item.get(k)!=d.get(k) for k in ('key','url','source_fingerprint')):
        return []
    return photo_attribution.scoped(c,[item],delivery=True).get(d['lot'])


def _check_scope(path,d,expected):
    with s.db(path,read_only=True) as c:
        if _scope(c,d)!=expected or ('sfw_media' in d and sfw_media.names(c,[d])[d['lot']]!=d['sfw_media']):
            raise tg.TelegramError('Назначение фотографий изменилось.',retry_after=300)


def _media(path,d,source):
    with s.db(path,read_only=True) as c:
        scope=_scope(c,d)
    if d.get('_delivery_scope',scope)!=scope:
        raise tg.TelegramError('Назначение фотографий изменилось.',retry_after=300)
    names=d.get('sfw_media',scope)
    if 'sfw_media' in d or scope is not None:
        if not names or (scope is not None and names!=scope):
            raise tg.TelegramError('Ожидаем проверенные фото позиции.',retry_after=300)
        _verify_source(d,source)
        _check_scope(path,d,scope)
        photos=[]
        for name in names:
            raw=albums.cached(path.parent,name)
            if not raw:raise tg.TelegramError('Фото позиции недоступно.',retry_after=300)
            photos.append(albums.telegram_photo(raw))
        return photos
    if d['url'].startswith('https://t.me/'):
        if not tg.reader_enabled():
            raise tg.TelegramError('Сессия Telegram недоступна.')
        _,_,pid=d['url'].rpartition('/')
        _verify_source(d,source)
        _check_scope(path,d,None)
        data=tg.album(source,int(pid))
    elif d['url'].startswith('https://vk.ru/wall') and d.get('source_url') and vk_bridge.enabled():
        current=_verify_source(d,source)
        _check_scope(path,d,None)
        data=vk_bridge.album(current)
    elif d['url'].startswith('https://vk.ru/wall') and d.get('source_observed'):
        _verify_source(d,source)
        data=albums.for_delivery(path,d['lot'],include_promotional=True)
        if len(data)<d.get('source_photo_count',0) and d.get('gallery_urls'):
            _check_scope(path,d,None)
            data=vk_bridge.album({'images':d['gallery_urls']})
            with s.db(path) as c:
                albums.attach(c,d['lot'],[albums.cache(path.parent,b) for b in data])
    elif d['url'].startswith(catalog_bridge.YUME+'/catalog/') and source:
        urls=_verify_source(d,source)
        if not urls:
            raise tg.TelegramError('Ожидаем полный альбом.',retry_after=300)
        _check_scope(path,d,None)
        with s.db(path) as c:
            urls=s.owner_gallery_order(c,dict(d,gallery_urls=urls))['gallery_urls']
        data,names=catalog_bridge.delivery_photos(path,urls)
        unique_urls=list(dict(zip(names,urls)).values())
        with s.db(path) as c:
            row=c.execute('SELECT value FROM listings WHERE lot=?',(d['lot'],)).fetchone()
            if row:
                saved=json.loads(row[0])
                saved.update(gallery_urls=unique_urls,source_photo_count=len(unique_urls),gallery_cache={u:n for n,u in zip(names,urls) if u in unique_urls})
                saved=s.owner_gallery_order(c,saved)
                c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(saved),d['lot']))
                albums.attach(c,d['lot'],names)
        d['source_photo_count']=len(unique_urls)
    else:
        data=albums.for_delivery(path,d['lot'],include_promotional=True)
        _check_scope(path,d,None)
        if d.get('gallery_urls') and (d.get('gallery_cache') or len(data)<len(d['gallery_urls'])):
            data=[]
            for url in d['gallery_urls']:
                name=d.get('gallery_cache',{}).get(url)
                raw=albums.cached(path.parent,name) if name else None
                data.append(albums.telegram_photo(raw) if raw else url)
        data=data or ([d['image']] if d.get('image') else [])
    if len(data)<d.get('source_photo_count',0) or not data:
        raise tg.TelegramError('Ожидаем полный альбом.',retry_after=300)
    if d['url'].startswith(('https://t.me/','https://vk.ru/wall')) and all(isinstance(b,bytes) for b in data):
        names=[albums.cache(path.parent,b) for b in data]
        with s.db(path) as c:
            prior=c.execute('SELECT files,caption FROM albums WHERE lot=?',(d['lot'],)).fetchone()
            albums.attach(c,d['lot'],[*json.loads(prior['files']),*names] if prior else names,prior['caption'] if prior else '')
    excluded=albums.promotional_frames(path.parent)
    excluded_hashes={name.split('.')[0] for name in excluded}
    cache=d.get('gallery_cache') or {}
    return [value for value in data if (hashlib.sha256(value).hexdigest() not in excluded_hashes if isinstance(value,bytes)
            else not albums.is_promotional(cache.get(value,value),excluded))]


def reconcile(path):
    """Restore roots from the owner-configured channel, without sending anything."""
    destination=tg._bot()
    if not destination:
        raise tg.TelegramError('Бот не подключён.')
    messages=tg.notification_history()
    dest=destination_key(destination)
    by_url={}
    for msg in messages:
        for url in msg['urls']:
            by_url.setdefault(url,[]).append(msg)
    linked=set()
    with s.db(path) as c:
        rows=c.execute("""SELECT n.*,l.edition FROM notices n JOIN listings l ON l.lot=n.lot
                  WHERE n.status IN ('Отправлено','Исход неизвестен') ORDER BY n.id""").fetchall()
        url_families={}
        for row in rows:
            original=json.loads(row['value'])
            url_families.setdefault(original['url'],set()).add(families.membership(c,row['edition'])['family'])
        for row in rows:
            d=json.loads(row['value'])
            m=families.membership(c,row['edition'])
            matches=[msg for msg in by_url.get(d['url'],[]) if datetime.fromisoformat(msg['date'])>=datetime.fromisoformat(row['created'])]
            def corresponds(msg):
                links=[v.split('#figure/',1)[1].split('?',1)[0] for v in msg['urls'] if '#figure/' in v]
                if links:
                    return any(families.resolve(c,key)==m['family'] for key in links)
                if len(url_families[d['url']])<=1:
                    return True
                return norm(msg.get('title',''))==norm(d['name']+' · '+d['franchise'])
            matches=[msg for msg in matches if corresponds(msg)]
            if not matches:
                continue
            msg=min(matches,key=lambda v:v['id'])
            family=m['family']
            root=current_root(c,dest,family)
            if not root or root['state'] in ('legacy','unknown') and root['message_id'] is None:
                c.execute("INSERT OR REPLACE INTO family_roots VALUES(?,?,?,'sent',?)",(dest,family,msg['id'],now()))
            elif root['message_id'] and msg['id']<root['message_id']:
                c.execute('UPDATE family_roots SET message_id=? WHERE destination=? AND family=?',
                          (msg['id'],dest,root['family']))
            d['key']=row['edition']
            c.execute('''INSERT INTO family_sent VALUES(?,?,?,?,?,?) ON CONFLICT(destination,family,variant,seller) DO UPDATE SET value=excluded.value,notice=excluded.notice WHERE excluded.notice>=family_sent.notice''',(dest,family,m['variant'],seller(d),s.dump(d),row['id']))
            linked.add(family)
        for f in linked:
            c.execute("""UPDATE notices SET status='Ожидает' WHERE status='Нужна привязка' AND lot IN
                          (SELECT l.lot FROM listings l JOIN family_members m ON m.edition=l.edition WHERE m.family=?)""",(f,))
        s.remember(c,'notifications:reconciled',dict(at=now(),families=len(linked),messages=len(messages)))
    return {'families':len(linked),'messages':len(messages)}


def deliver(path,*,only_family=None,verify_reply=False):
    from connections import lock
    destination=tg._bot()
    dest=destination_key(destination)
    with s.db(path) as c:
        import forum
        if forum.active(c):
            return
        if s.meta(c,'notifications:hold',False) and not verify_reply:
            return
        rule=settings(c)
        if not verify_reply and time.time()-s.meta(c,'notifications:last-delivery',0)<rule['delivery_interval']:
            return
        pending=c.execute("""SELECT n.* FROM notices n LEFT JOIN metadata m ON m.key='media-wait:'||n.id
          WHERE n.status='Ожидает' AND coalesce(json_extract(m.value,'$.until'),0)<=?
          ORDER BY n.id""",(time.time(),)).fetchall()
        if not pending:
            return
        if not tg.bot_enabled() or os.getenv('FIGURES_HUB_ALERTS')!='1':
            _set(c,[pending[0]['id']],'В журнале')
            return
        selected=[]
        family=None
        root=None
        shops=s.rows(c,'shops')
        refs=s.meta(c,'parcel:references',[])
        monitoring=schedule.read(c)['monitor']
        for n in pending:
            d,q,error=_current(c,n)
            if error:
                _set(c,[n['id']],error)
                continue
            m=families.membership(c,d['key'])
            if only_family and m['family']!=only_family:
                continue
            if family is None:
                family=m['family']
                root=current_root(c,dest,family)
            if m['family']!=family:
                continue
            source=_route(c,d)
            if not source:
                _set(c,[n['id']],'Отменено')
                continue
            wait=s.meta(c,'media-wait:'+str(n['id']),{})
            if wait and wait.get('destination') not in (dest,s.digest(destination)):
                _set(c,[n['id']],'Отменено')
                continue
            selected.append((n,_quote(c,d,shops,refs),m,q,source))
        if not selected or verify_reply and (not root or root['state']!='sent' or not root['message_id']):
            return
        if root and (root['state']!='sent' or not root['message_id']) or not root and legacy(c,family):
            _set(c,[n['id'] for n,*_ in selected],'Нужна привязка')
            return
        previous=sent_rows(c,dest,family)
        unique={}
        duplicates=[]
        for entry in selected:
            n,d,m,q,source=entry
            key=(m['variant'],seller(d))
            old=previous.get(key)
            best=[v for (variant,_),v in previous.items() if variant==m['variant']]
            if root and not meaningful(old,d,rule,best):
                _set(c,[n['id']],'Учтено')
                continue
            if not root and (not rule['new'] or d['status']=='archive'):
                _set(c,[n['id']],'В журнале')
                continue
            if key in unique:
                # Newest current offer supersedes repeated posts by one seller.
                duplicates.append(unique[key])
            unique[key]=entry
        items=list(unique.values())
        if not items:
            return
        ids=[n['id'] for n,*_ in items]
        covered=[n['id'] for n,*_ in duplicates]
        restricted=any(q.get('sfw_only') for _,_,_,q,_ in items+duplicates)
        if restricted:
            import family_category
            statuses=family_category.project(c,family_ids={family},active_only=True)
            if any(statuses.get(d['lot'])!='excluded' for _,d,*_ in items+duplicates):
                return
        # During live ingestion wait briefly so sibling options from one batch arrive.
        if monitoring and not verify_reply and not any(datetime.now(MOSCOW).timestamp()-datetime.fromisoformat(n['created']).timestamp()>=rule['coalesce_seconds'] for n,*_ in items):
            return
        scopes={d['lot']:_scope(c,d) for _,d,*_ in items+duplicates}
        _set(c,ids,'Подготовка альбома')
    batches=[]
    failed={}
    seen=set()
    photo_variants={entry[2]['variant'] for entry in items if not root or not any(variant==entry[2]['variant'] for variant,_ in previous)}
    photo_urls={d['url'] for _,d,m,_,_ in items if m['variant'] in photo_variants}
    if restricted:
        with s.db(path,read_only=True) as c:
            assigned=sfw_media.names(c,[d for _,d,*_ in items])
        for _,d,*_ in items:
            d['sfw_media']=assigned[d['lot']]
    for _,d,m,_,source in sorted(items,key=lambda entry:-entry[1].get('source_photo_count',0)):
        identity=d['lot'] if restricted or scopes[d['lot']] is not None else d['url']
        if identity in seen:
            continue
        seen.add(identity)
        try:
            if d['url'] in photo_urls:
                batches.append((d['url'],_media(path,dict(d,_delivery_scope=scopes[d['lot']]),source)))
            else:
                _verify_source(d,source)
        except ValueError:
            failed[d['url']]='Устарело'
        except (tg.TelegramError,vk_bridge.VKError,catalog_bridge.CatalogError,OSError):
            failed[d['url']]='Ожидает'
    if failed:
        with s.db(path) as c:
            # A restricted group retries together. Otherwise a covered copy can
            # become the only ready notice and reopen the complete source album.
            retry_group=restricted and 'Ожидает' in failed.values()
            retry_at=time.time()
            group_attempts=max((s.meta(c,'media-wait:'+str(i),{}).get('attempts',0)
                                for i in ids+covered),default=0)+1 if retry_group else 0
            for n,d,*_ in items+duplicates:
                status=failed.get(d['url']) or ('Ожидает' if retry_group else None)
                if not status:
                    continue
                if status=='Ожидает':
                    key='media-wait:'+str(n['id'])
                    attempts=group_attempts or s.meta(c,key,{}).get('attempts',0)+1
                    s.remember(c,key,dict(attempts=attempts,destination=dest,until=retry_at+min(3600,300*attempts)))
                _set(c,[n['id']],status)
        if retry_group:return
        items=[entry for entry in items if entry[1]['url'] not in failed]
        if not items:
            return
        ids=[n['id'] for n,*_ in items]
        active_keys={(m['variant'],seller(d)) for _,d,m,_,_ in items}
        duplicates=[entry for entry in duplicates if entry[1]['url'] not in failed
                    and (entry[2]['variant'],seller(entry[1])) in active_keys]
        covered=[n['id'] for n,*_ in duplicates]
    # One failed variant removes its entire source from the message and its photos.
    photos=albums.unique_photos([photo for url,batch in batches if url not in failed for photo in batch])
    text=_message(family,items,root,previous,len(photos))
    photos=photos[:10]
    # Do not hold a transaction while downloading or sending. Revalidate after I/O.
    with lock:
        with s.db(path) as c:
            if s.meta(c,'notifications:hold',False) and not verify_reply:
                _set(c,ids,'Ожидает')
                return
            if destination!=tg._bot() or os.getenv('FIGURES_HUB_ALERTS')!='1' or monitoring and not (schedule.read(c)['active'] and schedule.read(c)['monitor']):
                _set(c,ids,'Отменено')
                return
            if restricted:
                statuses=family_category.project(c,family_ids={family},active_only=True)
            else:
                statuses=None
            for n,d,m,q,source in items+duplicates:
                current_notice=c.execute('SELECT * FROM notices WHERE id=?',(n['id'],)).fetchone()
                expected='Ожидает' if n['id'] in covered else 'Подготовка альбома'
                if not current_notice or current_notice['status']!=expected or current_notice['signature']!=n['signature']:
                    _set(c,[i for i in ids if i!=n['id']],'Ожидает')
                    return
                fresh,latest,error=_current(c,current_notice,statuses=statuses)
                member=families.membership(c,fresh['key']) if fresh else None
                if (error or latest['revision']!=q['revision'] or member['family']!=family
                        or member['variant']!=m['variant'] or _route(c,fresh)!=source):
                    _set(c,ids,'Ожидает')
                    _set(c,[n['id']],error or 'Отменено')
                    return
                if (_scope(c,fresh)!=scopes[d['lot']] or
                        bool(latest.get('sfw_only'))!=bool(q.get('sfw_only')) or
                        restricted and (statuses.get(fresh['lot'])!='excluded' or
                                        n['id'] not in covered and sfw_media.names(c,[fresh])[fresh['lot']]!=d['sfw_media'])):
                    _set(c,ids,'Ожидает')
                    return
            current=current_root(c,dest,family)
            if bool(current)!=bool(root) or current and current['message_id']!=root['message_id']:
                _set(c,ids,'Ожидает')
                return
            if not root:
                c.execute("INSERT INTO family_roots VALUES(?,?,NULL,'sending',?)",(dest,family,now()))
            prior={}
            for n,d,m,q,source in items:
                key=(m['variant'],seller(d))
                old_row=c.execute('SELECT * FROM family_sent WHERE destination=? AND family=? AND variant=? AND seller=?',(dest,family,*key)).fetchone()
                prior[key]=tuple(old_row) if old_row else None
                c.execute('INSERT OR REPLACE INTO family_sent VALUES(?,?,?,?,?,?)',(dest,family,*key,s.dump(d),n['id']))
                c.execute('INSERT OR REPLACE INTO family_delivery VALUES(?,?,?,?,NULL)',
                          (n['id'],family,'Обновление' if root else 'Исходный пост',root['message_id'] if root else None))
            # Reserve all copies, and persist the effective seller/variant signature
            # before the external call so an interrupted reply cannot be repeated.
            _set(c,ids+covered,'Отправка')
        message_id=None
        root_id=root['message_id'] if root else None
        status='Отправлено'
        retry_delay=300
        error_message=''
        try:
            message_id=tg.send(text,photos,reply_to=root_id) if root_id else tg.send(text,photos)
            if type(message_id) is not int or message_id<=0:
                status='Исход неизвестен'
                message_id=None
            if not root:
                root_id=message_id
        except tg.TelegramError as exc:
            error_message=str(exc)
            status='Исход неизвестен' if exc.uncertain else 'Ошибка отправки'
            if exc.retry_after and not exc.uncertain and not message_id:
                status='Ожидает'
                retry_delay=max(1,exc.retry_after)
            if not root:
                root_id=root_id or exc.message_id
            if message_id or root_id and not root:
                status='Исход неизвестен'
        with s.db(path) as c:
            if not root:
                c.execute('UPDATE family_roots SET state=?,message_id=? WHERE destination=? AND family=?',
                          ('sent' if root_id else 'unknown',root_id,dest,family))
                if status in ('Ошибка отправки','Ожидает') and not root_id:
                    c.execute('DELETE FROM family_roots WHERE destination=? AND family=?',(dest,family))
            _set(c,ids,status)
            if error_message:
                for id in ids+covered:
                    s.remember(c,'notification:error:'+str(id),error_message)
            else:
                c.executemany('DELETE FROM metadata WHERE key=?',[('notification:error:'+str(id),) for id in ids+covered])
            if status not in ('Отправлено','Исход неизвестен'):
                _set(c,covered,status)
                for key,old_row in prior.items():
                    c.execute('DELETE FROM family_sent WHERE destination=? AND family=? AND variant=? AND seller=?',(dest,family,*key))
                    if old_row:
                        c.execute('INSERT INTO family_sent VALUES(?,?,?,?,?,?)',old_row)
                c.executemany('DELETE FROM family_delivery WHERE notice=?',[(id,) for id in ids])
            if status=='Ожидает':
                retry_at=time.time()+retry_delay
                for id in ids+covered:
                    s.remember(c,'media-wait:'+str(id),dict(destination=dest,attempts=1,until=retry_at))
            if status in ('Отправлено','Исход неизвестен'):
                s.remember(c,'notifications:last-delivery',time.time())
                _set(c,covered,'Учтено')
                for n,d,m,q,source in items:
                    c.execute('INSERT OR REPLACE INTO family_sent VALUES(?,?,?,?,?,?)',(dest,family,m['variant'],seller(d),s.dump(d),n['id']))
                    c.execute('INSERT OR REPLACE INTO family_delivery VALUES(?,?,?,?,?)',
                              (n['id'],family,'Обновление' if root else 'Исходный пост',root_id,message_id))
                    pending_copies=c.execute("""SELECT n.id,n.value FROM notices n JOIN records r ON r.id=n.interest
                            WHERE n.status='Ожидает' AND n.lot=? AND NOT coalesce(json_extract(r.value,'$.sfw_only'),0)""",
                            (d['lot'],)).fetchall()
                    _set(c,[r['id'] for r in pending_copies if s.notice_signature(json.loads(r['value']))==s.notice_signature(d)],'Учтено в другом интересе')
    return dict(family=family,status=status,root_id=root_id,message_id=message_id,offers=len(items))


def report(c):
    counts={r[0]:r[1] for r in c.execute("""SELECT n.status,count(DISTINCT m.family)
        FROM notices n JOIN listings l ON n.lot=l.lot JOIN family_members m ON l.edition=m.edition
        WHERE n.status IN ('Ожидает','Подготовка альбома','Нужна привязка') GROUP BY n.status""")}
    return dict(held=s.meta(c,'notifications:hold',False),settings=settings(c),counts=counts,
                reconciled=s.meta(c,'notifications:reconciled',{}))


def message_url(message_id):
    bot=tg._bot()
    if not bot or not message_id:
        return ''
    _,chat=bot
    if chat.startswith('@'):
        return 'https://t.me/'+chat[1:]+'/'+str(message_id)
    if chat.startswith('-100'):
        return 'https://t.me/c/'+chat[4:]+'/'+str(message_id)
    return ''


def reply_candidates(c):
    dest=destination_key(tg._bot())
    result=[]
    for row in c.execute("""SELECT DISTINCT m.family FROM notices n JOIN listings l ON n.lot=l.lot
           JOIN family_members m ON m.edition=l.edition WHERE n.status='Ожидает'"""):
        root=current_root(c,dest,row[0])
        if root and root['state']=='sent' and root['message_id']:
            result.append(row[0])
    return result
