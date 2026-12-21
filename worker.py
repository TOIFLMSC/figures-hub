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
from domain import now, MOSCOW, since, match_score, accepts, score
from sample import fixtures


def config(demo):
    return dict(demo=demo,codex=not demo and ai.enabled(),telegram=not demo and tg.reader_enabled(),
                bot=not demo and tg.bot_enabled())


def sources(shops):
    return [source for shop in shops for source in shop['sources'] if source['role'] not in ('Правила','Отзывы')]


def tg_only(entries):
    return list(dict.fromkeys(x["url"] for x in entries if x["url"].startswith('https://t.me/')))


def run_job(path,demo=False,feed=None):
    with s.db(path) as c:
        pending=feed[0] if feed else next((j for j in reversed(s.rows(c,'jobs')) if j['state']=='В очереди'),None)
        if not pending:
            return False
        job=pending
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
            elif not cfg['codex']:
                gaps.append("Внешний поиск отключён. Показаны только локальные совпадения.")
            else:
                if q.get('web',True) and not q.get("canonical") and mode!='feed':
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
                    posts=feed[1]
                else:
                    if cfg['telegram'] and q['months']!=0:
                        posts,offsets,missing=discovery.collect(path,q,tg_only(links),terms,mode,gaps)
                        if mode!='daily':
                            updates['offsets']=offsets
                    elif tg_only(links) and not cfg['telegram']:
                        gaps.append("Сессия Telegram не подключена.")
                    if q['months']==0:
                        body['mode']+=" Только справочные издания и действующие карточки, без поиска старых постов."
                    if q.get('web',True) and mode!='more':
                        items.extend(ask("discover",body).get("items",[]))
                for batch in discovery.batches(posts):
                    if job.get('failed'):
                        break
                    response=ask("extract",dict(body,posts=batch))
                    if response:
                        processed.extend(batch)
                        items.extend(response['items'])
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
                items=[stores.prepare(d,shops) for d in items]
                if 'aliases' in updates and kind=='interests':
                    s.refresh_links(c,latest)
                hits,bad=s.transfer(c,kind,latest,items,semantic=not demo,live=mode in ('daily','refresh','feed'))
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
            s.save(c,'jobs',dict(job,state='Частично' if gaps else 'Готово',gaps=latest['gaps'],count=len(hits),ended=now()))
    except Exception as exc:
        with s.db(path) as c:
            s.save(c,'jobs',dict(job,state="Отменено" if isinstance(exc,LookupError) else 'Ошибка',
                   gaps=[str(exc) if isinstance(exc,tg.TelegramError) else 'Проверьте источники и параметры задания.']))
    return True


def daily(path):
    if not ai.enabled():
        return
    with s.db(path) as c:
        preferences=schedule.read(c)
        stats=budget.report(c)
        if (not preferences['active'] or stats['count']>=stats['cap']
                or s.meta(c,'calls:'+now()[:10],0)>=stats['dayLimit']):
            return
        active={(j['kind'],j['target']) for j in s.rows(c,'jobs') if j['state'] in ('В очереди','В работе')}
        if preferences['store_days']:
            for shop in s.rows(c,'shops'):
                previous=s.meta(c,'last-shop:'+str(shop['id'])) or shop.get('checked')
                if ('shops',shop['id']) in active or (previous and (datetime.now(MOSCOW)-datetime.fromisoformat(previous)).days<preferences['store_days']):
                    continue
                s.enqueue(c,'shops',shop['id'],'daily')
                s.remember(c,'last-shop:'+str(shop['id']),now())
        for q in s.rows(c,'interests'):
            if q.get('paused') or ('interests',q['id']) in active:
                continue
            if datetime.now(MOSCOW).hour>=preferences['hour'] and q.get("last_day")!=now()[:10]:
                s.enqueue(c,'interests',q['id'],'daily')
                s.save(c,'interests',dict(q,last_day=now()[:10]))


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
        except LookupError:
            status='Отменено'
        c.execute("UPDATE notices SET status=? WHERE id=?",(status,notice['id']))
    if status!='Отправка':
        return
    d=json.loads(notice['value'])
    price=f"≈ {d['total']:,.2f} ₽" if d['total'] else "уточнить доставку и цену"
    base=f"{d['price']} {d['currency']}" if d['price'] else "по запросу"
    condition={"new":"новая","open":"распакована","used":"б/у","unknown":"состояние неизвестно"}
    label={"stock":"В наличии","preorder":"Предзаказ","order":"Под заказ","archive":"Архив"}
    text=(f"{d['name']} · {d['franchise']}\n{d['maker']} · {d['scale']} · {d['height_cm'] or '—'} см\n"
          f"{d['vendor']} · {label[d['status']]} · {condition[d['condition']]} {d['defects']}\n"
          f"У продавца — {base} · До Москвы — {price}\nЗаказать у продавца — {d['url']}")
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
                elif not row or s.signature(edition_checks.annotate(json.loads(row[0])))!=s.signature(d):
                    status='Устарело'
                elif d['url'].startswith('https://t.me/') and permitted.lower() not in {
                        url.lower() for url in tg_only(sources(s.rows(c,'shops')))}:
                    status='Отменено'
            if status=='Отправка':
                tg.send(text,media)
                status='Отправлено'
    except tg.TelegramError as exc:
        status='Исход неизвестен' if exc.uncertain else 'Ошибка отправки'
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
                try:
                    if preferences['active']:
                        receive(self.path)
                except (tg.TelegramError, RuntimeError) as error:
                    with s.db(self.path) as c:
                        s.remember(c,"tg_error",str(error))
                next_check=time.monotonic()+preferences['interval']
            if not self.demo:
                if time.monotonic()>=next_pilot:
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


def receive(path):
    """Poll once per source, keep candidates in memory only. Replays deduplicate by lot."""
    if not (tg.reader_enabled() and ai.enabled()):
        return
    with s.db(path) as c:
        stats=budget.report(c)
        if stats['count']>=stats['cap'] or s.meta(c,'calls:'+now()[:10],0)>=stats['dayLimit']:
            s.remember(c,"tg_error","Проверка каналов отложена до обновления лимита Codex.")
            return
        interests=[q for q in s.rows(c,'interests') if not q.get("paused")]
        shops=s.rows(c,"shops")
        links=tg_only(sources(shops))
    if not interests:
        return
    for url in links:
        if url.count("/")>3:
            continue
        with s.db(path) as c:
            if s.meta(c,"retry:"+url,0)>time.time():
                continue
            cursor=s.meta(c,"cursor:"+url)
        try:
            posts,new_cursor=tg.poll(url,cursor)
        except tg.TelegramError as exc:
            with s.db(path) as c:
                s.remember(c,"retry:"+url,time.time()+(exc.retry_after or 300))
                s.remember(c,"tg_error",url+" · "+str(exc))
            continue
        done=True
        for q in interests:
            if q.get('shop_ids') and url not in tg_only(sources([v for v in shops if v['id'] in q['shop_ids']])):
                continue
            broad=q['kind'] in ('Стиль','Категория','NSFW','Тема') or q['query'].lower()=='nsfw'
            terms=[q['query'],*q['aliases']]
            if q['kind']=='Персонаж':
                terms.extend(q.get('franchise','').split('/'))
            candidates=[p for p in posts if p["text"] and (broad or match_score(terms,p["text"]))]
            if candidates:
                with s.db(path) as c:
                    candidates=[p for p in candidates if not s.meta(c,discovery.seen_key(q,p))]
            if not candidates:
                continue
            with s.db(path) as c:
                job=dict(kind="interests",target=q['id'],label=q['query'],revision=q['revision'],
                         mode="feed",state="В очереди",created=now(),gaps=[])
                job['id']=s.save(c,'jobs',job)
            run_job(path,feed=(job,candidates))
            with s.db(path) as c:
                record=s.get(c,'jobs',job['id'])
                if record['state']=='Ошибка' or record.get('failed'):
                    done=False
        if done:
            with s.db(path) as c:
                s.remember(c,"cursor:"+url,new_cursor)
                s.remember(c,"tg_error","")
        else:
            with s.db(path) as c:
                s.remember(c,"retry:"+url,time.time()+900)
