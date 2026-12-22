"""Serial research worker with separate, idempotent notification delivery."""
import json
import os
import time
from datetime import datetime
from threading import Event, Thread

import codex_bridge as ai
import telegram_bridge as tg
import storage as s
import budget
import stores
import discovery
import markets
import schedule
import albums
import watchpilot
import comparisons
import edition_checks
import local_extract
import vk_bridge
import exchange
import catalog_bridge
from domain import now, MOSCOW, since, match_score, accepts, score
from sample import fixtures


def config(demo):
    return dict(demo=demo,codex=not demo and ai.enabled(),telegram=not demo and tg.reader_enabled(),
                bot=not demo and tg.bot_enabled())


def vk_only(entries):
    return list(dict.fromkeys(x['url'] for x in entries if x['url'].startswith('https://vk.ru/')
        and not x['url'].split('/')[-1].startswith(('topic','wall','album','market','product'))))


def configured_posts(path,q,links,terms,mode,gaps):
    posts=[]
    if not vk_only(links):
        return posts
    if not vk_bridge.enabled():
        with s.db(path) as c:
            for source in vk_only(links):
                checked=s.meta(c,'vk:browser-state:'+source)
                gaps.append(source+' · '+('Последняя выборка браузера '+checked['checked']+
                    '; для новой выборки откройте стену в расширении.' if checked else
                    'Ожидает первого чтения через браузер или VK API.'))
        return posts
    if mode not in ('initial','refresh','daily','more'):
        return posts
    for source in vk_only(links):
        try:
            # Check all aliases in bounded pages; report the remainder explicitly.
            if mode=='daily':
                with s.db(path) as c:
                    known=[d['url'] for d in discovery._watched(c,q) if d.get('source_url')==source]
                batch=vk_bridge.recheck(source,known) if known else []
                more=len(known)>100
                bounded=False
            else:
                batch,more,bounded=vk_bridge.search(source,terms,since(q['months']))
            posts.extend(batch)
            if more or bounded:
                gaps.append(source+' · часть историю или вариантов поиска нужно проверить отдельно.')
        except vk_bridge.VKError as exc:
            gaps.append(source+' · '+str(exc))
    return posts


def reuse_catalog_identity(c,item):
    """The same explicitly resolved product URL preserves the edition and user annotation."""
    if not item.get('_catalog') and not item.get('_structured'):
        return item
    rows=[json.loads(r[0]) for r in c.execute(
        "SELECT value FROM listings WHERE json_extract(value,'$.url')=?",(item['url'],))]
    if len(rows)!=1:
        return item
    old=rows[0]
    from domain import norm
    from edition_checks import parts
    def maker(v):
        return sorted(set(norm(v).replace('studio','').split()))
    if maker(old['maker'])!=maker(item['maker']) or (old.get('variant') and item.get('variant') and
        old['variant'].casefold()!=item['variant'].casefold()):
        return item
    if (not parts(old['character']) & parts(item['character']) or
        not parts(old['franchise']) & parts(item['franchise']) or
        (old['scale'] and item['scale'] and old['scale']!=item['scale']) or
        (old.get('height_cm') and item.get('height_cm') and abs(old['height_cm']-item['height_cm'])>.5)):
        return item
    # Reuse the existing identity because the product URL itself names a specific SKU.
    return dict(item,**{k:old[k] for k in ('name','character','franchise','maker','scale','height_cm','nsfw','vendor','production')},
                variant=old.get('variant',''),tags=old.get('tags',[]),
                expected_by=old.get('expected_by',''),parcel_evidence=old.get('parcel_evidence',''))


def prune_feed(c):
    for job in s.rows(c,'jobs'):
        if job.get('mode')!='feed' or job['state']!='В очереди':
            continue
        try:
            q=s.get(c,'interests',job['target'])
        except LookupError:
            q={}
        if q.get('revision')!=job['revision'] or q.get('paused'):
            s.save(c,'jobs',dict(job,state='Отменено',posts=[],gaps=['Интерес изменён или приостановлен.']))


def sources(shops):
    return [source for shop in shops for source in shop['sources'] if source['role'] not in ('Правила','Отзывы')]


def tg_only(entries):
    return list(dict.fromkeys(x["url"] for x in entries if x["url"].startswith('https://t.me/')))


def run_job(path,demo=False,feed=None):
    with s.db(path) as c:
        prune_feed(c)
        prefs=schedule.read(c)
        pending=feed[0] if feed else next((j for j in sorted(reversed(s.rows(c,'jobs')),key=lambda v:bool(v.get('historical'))) if j['state']=='В очереди'
            and j.get('retry',0)<=time.time() and (j['mode']!='feed' or j.get('historical') or prefs['active'] and prefs['monitor'])
                    and (j['mode']!='feed' or not j.get('needs_model')
                         or (ai.enabled() and budget.remaining(c)>0))),None)
        if not pending:
            return False
        job=pending
        job.pop('failed',None)
        kind=job['kind']
        try:
            q=s.get(c,kind,job['target'])
        except LookupError:
            q=None
        if not q or q['revision']!=job['revision'] or q.get('paused'):
            s.save(c,'jobs',dict(job,state='Отменено'))
            return True
        shops=s.rows(c,'shops')
        s.save(c,'jobs',dict(job,state='В работе'))
    gaps=[]
    updates={}
    items=[]
    processed=[]
    missing=[]
    attachments={}
    cfg=config(demo)
    mode=job['mode']
    thread=q.get('thread_id')

    def ask(task,body):
        nonlocal thread
        if not cfg['codex']:
            return {}
        with s.db(path) as c:
            current=s.get(c,kind,q['id'])
            if current['revision']!=q['revision'] or current.get('paused'):
                raise LookupError()
        try:
            reply=budget.invoke(path,job,task,body,thread)
        except RuntimeError as e:
            job["failed"]=True
            gaps.append(str(e))
            return {}
        thread=reply.get("thread_id")
        updates["thread_id"]=thread
        gaps.extend(reply.get("gaps",[]))
        return reply

    try:
        if kind=="shops":
            samples=[]
            for url in tg_only(q['sources']):
                if cfg['telegram']:
                    try:
                        samples.extend(tg.sample(url))
                    except tg.TelegramError as exc:
                        gaps.append(url+" · "+str(exc))
                elif not demo:
                    gaps.append("Нет доступа через сессию Telegram, доступны только открытые материалы.")
                    break
            if not demo and vk_bridge.enabled():
                for source in q['sources']:
                    if not source['url'].startswith('https://vk.ru/'):
                        continue
                    try:
                        samples.extend(vk_bridge.sample(source['url']))
                    except vk_bridge.VKError as exc:
                        gaps.append(source['url']+' · '+str(exc))
            result=ask("shop",dict(name=q["name"],sources=q["sources"],samples=[v for v in samples if v["text"]]))
            if demo:
                gaps.append("Учебный режим. Внешние источники отключены.")
            elif not cfg['codex']:
                gaps.append("Подключите Codex для изучения условий.")
            if result:
                updates.update(summary=result['summary'],rules=result['rules'])
            updates["gaps"]=gaps
        else:
            if q.get('shop_ids'):
                shops=[shop for shop in shops if shop['id'] in q['shop_ids']]
            aliases=q.get("aliases",[])[:]
            cutoff=since(q["months"])
            filters={k:q.get(k) for k in ('scales','height','budget','available','minimum','types','conditions')}
            body=dict(query=q['query'],kind=q['kind'],filters=filters)
            if demo:
                if q['months']!=0:
                    items=list(fixtures())
            else:
                if cfg['codex'] and q.get('web',True) and not q.get("canonical") and mode!='feed':
                    extra=ask("expand",body)
                    if extra:
                        aliases=list(dict.fromkeys([*aliases,extra["canonical"],*extra["aliases"]]))[:30]
                        updates.update(aliases=aliases,canonical=extra["canonical"],franchise=extra["franchise"])
                        q['aliases']=aliases
                links=sources(shops)
                domains,routes=markets.selection(q.get('markets',[]),q['query'])
                with s.db(path) as c:
                    known=[json.loads(r[0])['name'] for r in c.execute(
                        "SELECT l.value FROM listings l JOIN matches m ON l.lot=m.lot WHERE m.interest=? LIMIT 60",
                        (q['id'],))]
                body.update(known=list(dict.fromkeys(known)),marketplaces=domains,routes=routes)
                franchise=updates.get("franchise",q.get("franchise",""))
                terms=[q["query"],*aliases]
                if q["kind"]=="Персонаж":
                    terms.extend(v.strip() for v in franchise.split("/") if v.strip())
                body.update(aliases=aliases,since=cutoff,sources=links,
                    shops=[{k:shop.get(k) for k in ("name","summary","rules")} for shop in shops],
                    mode=mode+" · Только подходящие модели. Ищи также по тайтлу "+franchise+
                    ". Учитывай все ранее найденные издания, не добавляй других героев. Для публикаций без даты не заявляй доступность без свежей проверки.")
                posts=[]
                if mode=="feed":
                    posts=feed[1] if feed else job.get('posts',[])
                    allowed={v['url'] for v in links}
                    dropped=[p for p in posts if (p.get('source') or p['url'].rsplit('/',1)[0]) not in allowed]
                    posts=[p for p in posts if p not in dropped]
                    if dropped:
                        gaps.append('Источник отключён или изменена его роль. Задания по нему отменены.')
                else:
                    if cfg['telegram'] and q['months']!=0:
                        posts,offsets,missing=discovery.collect(path,q,tg_only(links),terms,mode,gaps)
                        if mode!='daily':
                            updates['offsets']=offsets
                    elif tg_only(links) and not cfg['telegram']:
                        gaps.append("Сессия Telegram не подключена.")
                    if q['months']==0:
                        body['mode']+=" Только справочные издания и действующие карточки, без поиска старых постов."
                    if q['months']!=0:
                        posts.extend(configured_posts(path,q,links,terms,mode,gaps))
                    if q.get('web',True) and mode in ('initial','refresh','daily'):
                        for shop in shops:
                            if catalog_bridge.YUME in {v['url'] for v in shop['sources'] if v['role'] not in ('Правила','Отзывы')}:
                                try:
                                    direct,issues=catalog_bridge.search(shop,terms)
                                    # Ambiguous or unrelated products remain out of the requested interest.
                                    items.extend(direct)
                                    gaps.extend(issues)
                                except catalog_bridge.CatalogError as exc:
                                    gaps.append(shop['name']+' · '+str(exc))
                    if q.get('web',True) and mode!='more' and cfg['codex']:
                        items.extend(ask("discover",body).get("items",[]))
                    elif q.get('web',True) and not cfg['codex']:
                        gaps.append("Внешний поиск Codex выключен.")
                # Store only explicit structured seller facts. Ambiguous variants go to AI.
                pending_posts=[]
                source_by_post={p['url']:p for p in posts}
                for post in posts:
                    source=post.get('source') or post['url'].rsplit('/',1)[0]
                    shop=next((s for s in shops if source in {v['url'] for v in s['sources']}),None)
                    parsed,reason=local_extract.extract(post,shop) if shop else (None,'Не подтверждён магазин')
                    if parsed:
                        items.append(dict(parsed,_structured=True))
                        processed.append(post)
                    else:
                        pending_posts.append(post)
                        if reason:
                            gaps.append(post['url']+' · '+reason)
                for batch in discovery.batches(pending_posts):
                    if job.get('failed'):
                        break
                    if not cfg['codex']:
                        break
                    response=ask("extract",dict(body,posts=batch))
                    if response:
                        processed.extend(batch)
                        items.extend(response['items'])
                for item in items:
                    post=source_by_post.get(item['url'])
                    if post:
                        item['source_fingerprint']=s.digest(post['text'])
                    if post and post.get('source'):
                        item['source_url']=post['source']
                        if post.get('origin')=='browser-visible':
                            item['source_observed']=post['observed']
                            item['source_photo_count']=len(post['images'])
                        if post.get('images') and post['url'] not in attachments:
                            try:
                                attachments[post['url']]=[albums.cache(path.parent,blob) for blob in vk_bridge.album(post)]
                            except (vk_bridge.VKError,ValueError,OSError):
                                gaps.append(post['url']+' · Не удалось получить фотографии VK.')
                        if post.get('images') and not item.get('image'):
                            item['image']=post['images'][0]
                if job.get('failed'):
                    updates.pop('offsets',None)
        with s.db(path) as c:
            latest=s.get(c,kind,q["id"])
            if latest["revision"]!=q["revision"] or latest.get("paused"):
                raise LookupError()
            if kind=="shops" and "summary" in updates:
                stores.snapshot(c,latest)
            latest.update(updates)
            hits=[]
            if kind!='shops':
                if kind=='interests':
                    discovery.mark_unavailable(c,latest,missing)
                    for post in processed:
                        s.remember(c,discovery.seen_key(latest,post),True)
                current_shops=s.rows(c,'shops')
                items=[stores.prepare(reuse_catalog_identity(c,d),current_shops) for d in items]
                if 'aliases' in updates and kind=='interests':
                    s.refresh_links(c,latest)
                hits,bad=s.transfer(c,kind,latest,items,semantic=not demo,live=mode in ('daily','feed') and not job.get('historical'),
                                    update_tracked=mode=='refresh')
                if kind=='interests':
                    for d in hits:
                        if attachments.get(d['url']):
                            albums.attach(c,d['lot'],attachments[d['url']])
                else:
                    for d in hits:
                        if attachments.get(d['url']):
                            d['photos']=['/api/media/'+f for f in attachments[d['url']]]
                s.annotate_source_photos(hits)
                if mode=='feed':
                    accepted={d['url'] for d in hits}
                    job['decisions']=[dict(url=p['url'],state='Добавлено' if p['url'] in accepted else
                        'Пропущено по фильтрам или нет подтверждённого лота' if p in processed else 'Ожидает разбора')
                        for p in posts]
                if bad:
                    gaps.append(f"Отклонено строк с некорректными полями — {bad}.")
                if kind=='searches':
                    existing={d['lot']:d for d in latest['results']}
                    if 'aliases' in updates:
                        for row in c.execute('SELECT value FROM listings'):
                            d=json.loads(row[0])
                            rank=score(latest,d)
                            if rank and accepts(latest,d) and s.within(latest,d):
                                existing[d['lot']]=dict(d,rank=rank)
                    existing.update({d['lot']:d for d in hits})
                    latest['results']=list(existing.values())
                elif mode!='feed' and cfg['codex'] and not job.get('failed'):
                    latest["last_day"]=now()[:10]
            latest.update(checked=now(),gaps=list(dict.fromkeys(gaps)))
            s.save(c,kind,latest)
            if mode=='feed':
                unfinished=[p for p in posts if p not in processed]
                job['posts']=unfinished
                if unfinished:
                    job.update(needs_model=True,retry=time.time()+300)
            retry=bool(mode=='feed' and job.get('posts'))
            s.save(c,'jobs',dict(job,state='В очереди' if retry else 'Частично' if gaps else 'Готово',
                   gaps=latest['gaps'],count=len(hits),ended=now()))
    except Exception as exc:
        with s.db(path) as c:
            s.save(c,'jobs',dict(job,state="Отменено" if isinstance(exc,LookupError) else 'В очереди' if job.get('posts') else 'Ошибка',
                   retry=time.time()+300,
                   gaps=[str(exc) if isinstance(exc,tg.TelegramError) else 'Проверьте источники и параметры задания.']))
    return True


def daily(path):
    if not ai.enabled():
        return
    with s.db(path) as c:
        preferences=schedule.read(c)
        stats=budget.report(c)
        if not preferences['active'] or budget.remaining(c)<=0:
            return
        prune_feed(c)
        active={(j['kind'],j['target']) for j in s.rows(c,'jobs') if j['state'] in ('В очереди','В работе')
                and (j['mode']!='feed' or preferences['monitor'])}
        if preferences['store_days']:
            for shop in s.rows(c,'shops'):
                previous=s.meta(c,'last-shop:'+str(shop['id'])) or shop.get('checked')
                if ('shops',shop['id']) in active or (previous and (datetime.now(MOSCOW)-datetime.fromisoformat(previous)).days<preferences['store_days']):
                    continue
                s.enqueue(c,'shops',shop['id'],'daily')
                s.remember(c,'last-shop:'+str(shop['id']),now())
        # One daily job at a time; oldest successful check first.
        if active:
            return
        for q in sorted(s.rows(c,'interests'),key=lambda q:(q.get('last_day',''),q['id'])):
            if q.get('paused') or ('interests',q['id']) in active:
                continue
            if datetime.now(MOSCOW).hour>=preferences['hour'] and q.get("last_day")!=now()[:10] and q.get('daily_attempt')!=now()[:10]:
                s.enqueue(c,'interests',q['id'],'daily')
                s.save(c,'interests',dict(q,daily_attempt=now()[:10]))
                break


def deliver(path):
    from connections import lock
    destination=tg._bot()
    with s.db(path) as c:
        notice=c.execute("""SELECT n.* FROM notices n LEFT JOIN metadata m
            ON m.key='media-wait:'||n.id WHERE n.status='Ожидает'
            AND coalesce(json_extract(m.value,'$.until'),0)<=? ORDER BY n.id LIMIT 1""",
            (time.time(),)).fetchone()
        if not notice:
            return
        status='Отправка' if tg.bot_enabled() and os.getenv("FIGURES_HUB_ALERTS")=="1" else 'В журнале'
        wait_key='media-wait:'+str(notice['id'])
        wait=s.meta(c,wait_key,{})
        quote_shops=s.rows(c,'shops')
        fx=s.meta(c,'exchange:rates',{})
        monitoring=schedule.read(c)['monitor']
        if wait and wait.get('destination')!=s.digest(destination):
            status='Отменено'
        try:
            q=s.get(c,'interests',notice['interest'])
            if q.get('paused') or not q['notify']:
                status='Отменено'
            current=c.execute("""SELECT l.value FROM listings l JOIN matches m ON m.lot=l.lot
                                  WHERE m.interest=? AND m.lot=?""",(q['id'],notice['lot'])).fetchone()
            if not current:
                status='Устарело'
            else:
                item=edition_checks.annotate(json.loads(current[0]))
                if (item['status']=='archive' or not accepts(q,item) or
                    s.signature(item)!=s.signature(json.loads(notice['value']))):
                    status='Устарело'
                elif status=='Отправка':
                    # Check the most recent real delivery, including an uncertain outcome.
                    last=c.execute("SELECT id,value FROM notices WHERE lot=? AND status IN ('Отправлено','Исход неизвестен') ORDER BY id DESC LIMIT 1",(notice['lot'],)).fetchone()
                    if last and s.signature(json.loads(last['value']))==s.signature(item):
                        changed=any(s.signature(json.loads(v[0]))!=s.signature(item) for v in c.execute(
                            'SELECT value FROM notices WHERE lot=? AND id>? AND id<?',(notice['lot'],last['id'],notice['id'])))
                        if not changed:
                            status='Учтено в другом интересе'
        except LookupError:
            status='Отменено'
        c.execute("UPDATE notices SET status=? WHERE id=?",(status,notice['id']))
    if status!='Отправка':
        return
    d=json.loads(notice['value'])
    from tariffs import describe
    costs=describe(d,quote_shops)
    exchange.describe(d,fx)
    price=(("" if d.get('price_confidence')=='confirmed' else "≈ ")+f"{d['total']:,.2f} ₽" if d['total'] else
           f"≈ {d['total_range'][0]:,.0f}–{d['total_range'][1]:,.0f} ₽" if d.get('total_range') else "уточнить доставку и цену")
    if d.get('total') is None and not d.get('total_range'):
        if costs.get('known_minimum'):
            price=f"ориентир от {costs['known_minimum']:,.0f} ₽ до склада; прочие расходы уточнить"
        elif costs.get('missing'):
            price='уточнить '+', '.join(costs['missing'])
    base=f"{d['price']} {d['currency']}" if d['price'] else "по запросу"
    if d.get('reference_fx'):
        base+=f" (≈ {d['reference_fx']['amount']:,.0f} ₽ по ЦБ)"
    condition={"new":"новая","open":"распакована","used":"б/у","unknown":"состояние неизвестно"}
    label={"stock":"В наличии","preorder":"Предзаказ","order":"Под заказ","archive":"Архив"}
    text=(f"{d['name']} · {d['franchise']}\n{d['maker']} · {d['scale']} · {d['height_cm'] or '—'} см\n"
          f"{d['vendor']} · {label[d['status']]} · {condition[d['condition']]} {d['defects']}\n"
          f"У продавца — {base} · До Москвы — {price}\nЗаказать у продавца — {d['url']}")
    if d.get('photo_scope')=='shared':
        text+="\nФото относятся к общему объявлению; принадлежность конкретной позиции требует сверки."
    try:
        media=d['image'] or None
        if d['url'].startswith('https://t.me/'):
            media=None
            source,_,pid=d['url'].rpartition('/')
            with s.db(path) as c:
                allowed={url.lower() for url in tg_only(sources(s.rows(c,'shops')))}
            permitted=source if source.lower() in allowed else d['url']
            if pid.isdecimal() and permitted.lower() in allowed and tg.reader_enabled():
                try:
                    if d.get('source_fingerprint'):
                        current,missing=tg.recheck(permitted,[int(pid)])
                        if missing or len(current)!=1 or s.digest(current[0]['text'])!=d['source_fingerprint']:
                            with s.db(path) as c:
                                c.execute("UPDATE notices SET status='Устарело' WHERE id=?",(notice['id'],))
                            return
                    media=tg.album(permitted,int(pid))
                except tg.TelegramError as exc:
                    # No delivery attempt yet. Only downloading may be retried.
                    attempts=wait.get('attempts',0)+1
                    with s.db(path) as c:
                        if attempts<=3:
                            s.remember(c,wait_key,dict(attempts=attempts,destination=s.digest(destination),
                                until=time.time()+max(60*attempts,exc.retry_after or 0)))
                            status='Ожидает'
                        else:
                            status='Ошибка получения фото'
                        c.execute("UPDATE notices SET status=? WHERE id=?",(status,notice['id']))
                    return
        elif d['url'].startswith('https://vk.ru/wall') and d.get('source_url') and vk_bridge.enabled():
            with s.db(path) as c:
                allowed={v['url'] for v in sources(s.rows(c,'shops'))}
            if d['source_url'] not in allowed:
                raise tg.TelegramError('Источник VK отключён.')
            current=vk_bridge.recheck(d['source_url'],[d['url']])
            if (len(current)!=1 or current[0]['url']!=d['url'] or not d.get('source_fingerprint')
                    or s.digest(current[0]['text'])!=d['source_fingerprint']):
                with s.db(path) as c:
                    c.execute("UPDATE notices SET status='Устарело' WHERE id=?",(notice['id'],))
                return
            media=vk_bridge.album(current[0]) or None
        elif d['url'].startswith('https://vk.ru/wall') and d.get('source_observed'):
            if (datetime.now(MOSCOW)-datetime.fromisoformat(d['source_observed'])).total_seconds()>86400:
                with s.db(path) as c:
                    c.execute("UPDATE notices SET status='Устарело' WHERE id=?",(notice['id'],))
                return
            media=albums.for_delivery(path,d['lot'])
            if not media or len(media)<d.get('source_photo_count',0):
                with s.db(path) as c:
                    c.execute("UPDATE notices SET status='Ошибка получения фото' WHERE id=?",(notice['id'],))
                return
        else:
            media=albums.for_delivery(path,d['lot']) or media
        # Reading a whole album can take seconds. Recheck the subscription and
        # destination just before handing the images to Telegram.
        with lock:
            with s.db(path) as c:
                try:
                    latest=s.get(c,'interests',notice['interest'])
                except LookupError:
                    latest={}
                row=c.execute("""SELECT l.value FROM listings l JOIN matches m ON l.lot=m.lot
                        WHERE m.interest=? AND m.lot=?""",(notice['interest'],notice['lot'])).fetchone()
                if (not latest.get('notify') or latest.get('paused') or latest.get('revision')!=q.get('revision')
                        or destination!=tg._bot() or os.getenv('FIGURES_HUB_ALERTS')!='1'):
                    status='Отменено'
                elif monitoring and not (schedule.read(c)['active'] and schedule.read(c)['monitor']):
                    status='Отменено'
                elif not row or s.signature(edition_checks.annotate(json.loads(row[0])))!=s.signature(d):
                    status='Устарело'
                elif d['url'].startswith('https://t.me/') and permitted.lower() not in {
                        url.lower() for url in tg_only(sources(s.rows(c,'shops')))}:
                    status='Отменено'
                elif d.get('source_url') and d['source_url'] not in {v['url'] for v in sources(s.rows(c,'shops'))}:
                    status='Отменено'
            if status=='Отправка':
                tg.send(text,media)
                status='Отправлено'
    except (tg.TelegramError,vk_bridge.VKError) as exc:
        status='Исход неизвестен' if getattr(exc,'uncertain',False) else 'Ошибка отправки'
    with s.db(path) as c:
        c.execute("UPDATE notices SET status=? WHERE id=?",(status,notice['id']))
        if status in ('Отправлено','Исход неизвестен'):
            # Two interests (e.g. hero and title) may have queued the same lot.
            for duplicate in c.execute("""SELECT id,value FROM notices WHERE status='Ожидает'
                     AND lot=? AND interest!=?""",(notice['lot'],notice['interest'])).fetchall():
                if s.signature(json.loads(duplicate['value']))==s.signature(d):
                    c.execute("UPDATE notices SET status=? WHERE id=?",('Учтено в другом интересе',duplicate['id']))


class Worker:
    def __init__(self,path,demo):
        self.path,self.demo=path,demo
        self.stop=Event()
        self.thread=Thread(target=self.loop,daemon=True)

    def loop(self):
        next_check=0
        next_comparison=0
        next_album=0
        next_pilot=0
        while not self.stop.is_set():
            if not self.demo and time.monotonic()>=next_check:
                with s.db(self.path) as c:
                    preferences=schedule.read(c)
                daily(self.path)
                if preferences['monitor']:
                    exchange.refresh(self.path)
                try:
                    if preferences['active'] and preferences['monitor']:
                        receive(self.path)
                except (tg.TelegramError, RuntimeError) as error:
                    with s.db(self.path) as c:
                        s.remember(c,"tg_error",str(error))
                next_check=time.monotonic()+preferences['interval']
            if not self.demo:
                if time.monotonic()>=next_pilot:
                    if not schedule_monitor(self.path):
                        watchpilot.tick(self.path)
                    next_pilot=time.monotonic()+2
                deliver(self.path)
                if time.monotonic()>=next_comparison:
                    comparisons.process(self.path)
                    next_comparison=time.monotonic()+5
                if tg.reader_enabled() and time.monotonic()>=next_album:
                    albums.process(self.path)
                    next_album=time.monotonic()+5
            if not run_job(self.path,self.demo):
                self.stop.wait(0.8)


def schedule_monitor(path):
    with s.db(path) as c:
        preferences=schedule.read(c)
        return preferences['active'] and preferences['monitor']


def receive(path):
    """Commit the next position and durable candidate work in the same transaction."""
    if not (tg.reader_enabled() or vk_bridge.enabled()):
        return
    with s.db(path) as c:
        prune_feed(c)
        interests=[q for q in s.rows(c,'interests') if not q.get("paused")]
        shops=s.rows(c,"shops")
        links=(tg_only(sources(shops)) if tg.reader_enabled() else [])+(vk_only(sources(shops)) if vk_bridge.enabled() else [])
        preferences=schedule.read(c)
    if not interests:
        return
    for url in links:
        is_vk=url.startswith('https://vk.ru/')
        if not is_vk and url.count("/")>3:
            continue
        shop=next(shop for shop in shops if url in {v['url'] for v in shop['sources']})
        with s.db(path) as c:
            if s.meta(c,"retry:"+url,0)>time.time():
                continue
            cursor=s.meta(c,"cursor:"+url)
            if len([j for j in s.rows(c,'jobs') if j.get('posts') and j['state'] in ('В очереди','В работе')])>=500:
                s.remember(c,'tg_error','Очередь мониторинга заполнена, новые посты будут прочитаны после разбора.')
                break
            if is_vk and s.meta(c,'vk:due:'+url,0)>time.time():
                continue
            checkpoint=s.meta(c,'vk:checkpoint:'+url) if is_vk else None
        try:
            if is_vk:
                posts,new_cursor,checkpoint=vk_bridge.poll(url,cursor,checkpoint=checkpoint)
            else:
                posts,new_cursor=tg.poll(url,cursor)
        except (tg.TelegramError,vk_bridge.VKError) as exc:
            with s.db(path) as c:
                s.remember(c,"retry:"+url,time.time()+(getattr(exc,'retry_after',None) or (3600 if is_vk else 300)))
                s.remember(c,"tg_error",url+" · "+str(exc))
                pilot=s.meta(c,watchpilot.KEY,{})
                pilot.setdefault('channels',{}).setdefault(url,{}).update(error=str(exc),checked=now())
                s.remember(c,watchpilot.KEY,pilot)
            continue
        with s.db(path) as c:
            if s.meta(c,'cursor:'+url)!=cursor:
                continue
            queued=[]
            for q in s.rows(c,'interests'):
                if q.get('paused') or (q.get('shop_ids') and shop['id'] not in q['shop_ids']):
                    continue
                broad=q['kind'] in ('Стиль','Категория','NSFW','Тема')
                terms=watchpilot._names(q)
                candidates=[]
                for post in posts:
                    if not post['text'] or not (broad or watchpilot._matches(terms,post['text'])):
                        continue
                    key='queued:'+str(q['id'])+':'+discovery.seen_key(q,post)
                    if s.meta(c,key) or s.meta(c,discovery.seen_key(q,post)):
                        continue
                    candidates.append(post)
                    s.remember(c,key,True)
                if not candidates:
                    continue
                job=dict(kind='interests',target=q['id'],label=q['query'],revision=q['revision'],
                    mode='feed',state='В очереди',created=now(),gaps=[],posts=candidates)
                job['id']=s.save(c,'jobs',job)
                queued.append(job)
            s.remember(c,'cursor:'+url,new_cursor)
            s.remember(c,'tg_error','')
            if is_vk:
                s.remember(c,'vk:checkpoint:'+url,checkpoint)
                s.remember(c,'vk:due:'+url,time.time()+(300 if checkpoint else preferences['vk_interval']))
            watchpilot.record_live(c,url,shop,posts,new_cursor)
        # Direct callers retain the previous behavior. The worker drains durable jobs individually.
        if not preferences['monitor']:
            for job in queued:
                run_job(path,feed=(job,job['posts']))
