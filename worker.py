"""Serial research worker with separate, idempotent notification delivery."""
import json
import os
import sqlite3
import review_priority
import time
from collections import deque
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
import feed_queue
import feed_composition
import initial_search
import catalog_bridge
import collection_sources
import sale_policy
from domain import Item, now, MOSCOW, since, match_score, accepts, score
from sample import fixtures


def config(demo):
    model,effort=ai.profile('extract_feed')
    return dict(demo=demo,codex=not demo and ai.enabled(),telegram=not demo and tg.reader_enabled(),
                bot=not demo and tg.bot_enabled(),feedModel=dict(model=model,effort=effort) if not demo else None)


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
    with s.db(path,read_only=True) as c:
        rule=collection_sources.policy(c)
    for source in vk_only(links):
        owner=rule['walls'][source] if rule else None
        try:
            # Check all aliases in bounded pages; report the remainder explicitly.
            if mode=='daily':
                with s.db(path) as c:
                    known=[d['url'] for d in discovery._watched(c,q) if d.get('source_url')==source]
                batch=vk_bridge.recheck(source,known,expected_owner=owner) if known else []
                more=len(known)>100
                bounded=False
            else:
                batch,more,bounded=vk_bridge.search(source,terms,since(q['months']),expected_owner=owner)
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
    feed_queue.migrate_and_prune(c)

def sources(shops):
    return [source for shop in shops for source in shop['sources'] if source['role'] not in ('Правила','Отзывы')]


def tg_only(entries):
    return list(dict.fromkeys(x["url"] for x in entries if x["url"].startswith('https://t.me/')))


def prepare_composition(c,post,items,targets,shops,*,reviews,files=()):
    import nsfw_policy
    offers=[]
    age_conflict=nsfw_policy.explicit_age_conflict(dict(nsfw_reason=post['text']))
    for item in items:
        if not sale_policy.active_result(c,item) or nsfw_policy.duplicate_promotion(c,item):continue
        if sale_policy.replaced_heading(c,item,post):continue
        if age_conflict and (item.get('nsfw') or item.get('nsfw_status')=='review'):
            item=dict(item,nsfw=False,nsfw_status='review',nsfw_reason='В публикации есть указание на несовершеннолетний возраст.')
        item=nsfw_policy.apply_feedback(c,nsfw_policy.apply_source_prior(c,item,post),post)
        offers.append(stores.prepare(reuse_catalog_identity(c,item),shops))
    report=feed_composition.stage(c,post,offers,targets)
    if not report or feed_composition.protect_existing(c,post,report):
        return report,[]
    review_offers=offers
    if report.get('products'):
        # Only the independently matched products can proceed to review or interest scoring.
        offers=[item for item in offers if Item.model_validate(item).model_dump() in report['offers']]
        if report['price_scope']=='unknown' and not report['category_restriction']:
            # Keep a pending category question without turning an unlabelled price into a sale.
            products=local_extract.publication_products(post['text'])
            review_offers=[item for item in feed_composition.admissible(c,review_offers)
                           if item.get('nsfw_status')=='review' and
                           sum(local_extract._product_match(p,item,post) for p in products)==1]
            for item in review_offers:
                item.update(photo_scope='shared',image='',gallery_urls=[],gallery_cache={},gallery_source='')
        else:
            review_offers=offers
        if files and offers and report.get('mixed_reason'):
            feed_composition.remember_source_album(c,offers[0],files,revision=report['revision'])
    if reviews:
        for item in review_offers:
            if item.get('_recovered') and item.get('nsfw_status')=='review' and not item.get('nsfw_reason'):
                continue
            single=len(items)==len(review_offers)==1 and item.get('nsfw_status')=='review' and post.get('targets')
            previous=nsfw_policy.existing_offer(c,item) if single else None
            number=nsfw_policy.remember_review(c,item,post)
            if number and single:
                feed_composition.defer(c,post,report,item,targets,number,files,
                                       suspended_lot=previous['lot'] if previous and nsfw_policy.confirmed(previous) else None)
    allowed=feed_composition.admissible(c,offers)
    return report,[item for item in allowed if item.get('nsfw_status')!='review'
                   and (not item.get('nsfw') or nsfw_policy.confirmed(item))]


def _recover_feed_quotes(source_by_post, items):
    # Quote recovery needs the revision of the exact text sent for extraction.
    for index, item in enumerate(items):
        post = source_by_post.get(item['url'])
        if post and not item.get('source_fingerprint'):
            items[index] = dict(item, source_fingerprint=s.digest(post['text']))
    original_count = len(items)
    local_extract.recover_quotes(source_by_post, items)
    for item in items[original_count:]:
        item['_recovered'] = True


def run_shared_feed(path,job,shops,demo=False,direct=False):
    """Parse each distinct publication, then apply each interest's local filters."""
    rebuilding=bool(job.get('rebuild_generation'))
    gaps=[]
    decisions=list(job.get('decisions',[]))
    hits=set()
    prior_count=job.get('count',0)
    pending=[]
    parsed={}
    cached=set()
    import vk_dataset,nsfw_policy,sale_policy
    with s.db(path,read_only=True) as c:
        rule=collection_sources.policy(c)
        posts=[vk_dataset.enriched_post(c,post) for post in job['posts'] if collection_sources.allows(rule,post)]
        if len(posts)>1:
            priorities=review_priority.url_ranks(c,review_priority.ranks(c),{p['url'] for p in posts})
            posts.sort(key=lambda p:priorities.get(p['url'].lower(),3))
        bulk_urls={post['url'] for post in posts if sale_policy.bulk_excluded_item(c,post,post) and not sale_policy.bulk_source_protected(c,post['url'])}
        adult_targets={post['url'] for post in posts if any(q.get('nsfw_confirmed_only') for q in feed_queue.current_targets(c,post))}
        if not rebuilding:
            cached={post['url'] for post in posts if post['url'] in adult_targets and
                    feed_composition.reusable(c,post,feed_queue.current_targets(c,post))}
    extracted={}
    for post in posts:
        if post['url'] in cached:
            parsed[post['url']]=[]
            continue
        if post['url'] in bulk_urls or sale_policy.preview_post(post) or sale_policy.mixed_sale_reason(post):
            parsed[post['url']]=[]
            continue
        shop=next((v for v in shops if post['source'] in {r['url'] for r in v['sources']}),None)
        result,_=local_extract.extract(post,shop) if shop and 'date' in post else (None,'Недостаточно сведений о публикации')
        if result:extracted[post['url']]=result
    with s.db(path,read_only=True) as c:
        for post in posts:
            if post['url'] in parsed:continue
            result=extracted.get(post['url'])
            if result:
                result=nsfw_policy.apply_feedback(c,result,post)
                if post['url'] not in adult_targets or result.get('nsfw_status') in ('adult','excluded'):
                    parsed[post['url']]=[dict(result,_structured=True)]
                    continue
            # A text-only broad category needs semantic classification even
            # when prices and dimensions were parsed by the local extractor.
            pending.append(post)
    def commit(batch,items):
        attached={}
        invalid_urls=set()
        for item in items:
            try:Item.model_validate(item)
            except ValueError:invalid_urls.add(item['url'])
        if invalid_urls:
            gaps.extend(url+' · Некорректная позиция; разбор публикации повторится.' for url in sorted(invalid_urls))
            batch=[post for post in batch if post['url'] not in invalid_urls]
            items=[item for item in items if item['url'] not in invalid_urls]
        with s.db(path) as c:
            batch=[vk_dataset.enriched_post(c,p) for p in batch]
            source_by_post={p['url']:p for p in batch}
            valid={p['url'] for p in batch if feed_queue.current_targets(c,p)}
            excluded=sale_policy.excluded_bulk_publications(c,[p for p in batch if p['url'] in valid],items)
            # When a protected source blocks exclusion, an empty extraction
            # is not evidence that previously reviewed offers disappeared.
            preserved={p['url'] for p in batch if p['url'] in valid and p['url'] not in excluded
                       and (p['url'] in bulk_urls or sale_policy.mixed_sale_reason(p))}
            valid.difference_update(excluded | preserved)
            _recover_feed_quotes(source_by_post, items)
            classified=[]
            for item in items:
                if item['url'] not in valid:continue
                post=source_by_post.get(item['url'])
                if not sale_policy.supported(item,post) or sale_policy.generic_heading(item) and sale_policy.replaced_heading(c,item,post):continue
                if nsfw_policy.duplicate_promotion(c,item):continue
                classified.append(item)
        items=classified
        for item in items:
            post=source_by_post.get(item['url'])
            if not post:
                continue
            item['source_url']=post['source']
            if post.get('photo_ids'):
                item['source_photo_count']=len(post['photo_ids'])
            if post.get('origin')=='browser-visible':
                item['source_observed']=post['observed']
                item['source_photo_count']=len(post.get('images',[]))
                item['gallery_urls']=post.get('images',[])
                if post.get('date'):item['date']=post['date'][:10]
            if post.get('images') and post['url'] not in attached:
                try:
                    attached[post['url']]=[albums.cache(path.parent,blob) for blob in vk_bridge.album(post)]
                except (vk_bridge.VKError,ValueError,OSError):
                    gaps.append(post['url']+' · Не удалось получить фотографии VK.')
            if post.get('images') and not item.get('image'):
                item['image']=post['images'][0]
        with s.db(path) as c:
            latest_shops=collection_sources.shops(c)
            processed=set()
            gallery_urls=set()
            for post in batch:
                targets=feed_queue.current_targets(c,post,latest_shops)
                if post['url'] in cached:
                    if feed_composition.reusable(c,post,targets):
                        processed.add(feed_queue.version_key(post))
                        keys=feed_composition.read(c,post)['related_keys']
                        decisions.append(dict(url=post['url'],state='Состав уже подтверждён',
                                              related_count=len(keys),related_keys=keys))
                    continue
                if post['url'] in preserved:
                    processed.add(feed_queue.version_key(post))
                    decisions.append(dict(url=post['url'],state='Сохранены защищённые предложения подборки'))
                    continue
                if rebuilding:feed_queue.record_discarded(c,job,post,{str(q['id']):q['revision'] for q in targets})
                prefs=schedule.read(c)
                live=not job.get('historical',False) and (direct or prefs['active'] and prefs['monitor'])
                report,offers=None,[]
                if targets and post['url'] in valid:
                    report,offers=prepare_composition(c,post,[item for item in items if item['url']==post['url']],
                        targets,latest_shops,reviews=any(q.get('nsfw_confirmed_only') for q in targets),
                        files=attached.get(post['url'],()))
                restricted=bool(targets and post['url'] in valid and report is None and not sale_policy.preview_post(post))
                incomplete=restricted or feed_composition.incomplete(report)
                if incomplete:
                    gaps.append(post['url']+' · Состав не подтверждён полностью. Предыдущие предложения сохранены.')
                found=set();invalid=0;matched_by_interest={}
                adult_matches=[]
                mixed=bool(report and report.get('mixed_reason'))
                for q in targets:
                    # Broad semantic fallback requires the model to identify this interest.
                    matched,bad=s.transfer(c,'interests',q,offers,semantic='feed',
                                           live=live and not incomplete and not mixed,update_tracked=rebuilding and not incomplete)
                    matched_by_interest[q['id']]={d['lot'] for d in matched}
                    if q.get('nsfw_confirmed_only') and q['kind']=='NSFW':
                        adult_matches.extend(matched)
                    for d in matched:
                        found.add(d['lot'])
                        if attached.get(d['url']) and not mixed:
                            albums.attach(c,d['lot'],attached[d['url']])
                            gallery_urls.add(d['url'])
                    if bad:
                        gaps.append(f'Некорректных строк: {bad}.')
                        invalid+=bad
                for d in feed_composition.save_companions(c,post,report,adult_matches):
                    if attached.get(d['url']) and not mixed:
                        albums.attach(c,d['lot'],attached[d['url']])
                        gallery_urls.add(d['url'])
                report=feed_composition.finish(c,post,report)
                if report and report['complete'] and report['stored_complete'] is False and found:
                    gaps.append(post['url']+' · В библиотеке сохранена только часть состава.')
                    if report['verified_variants']:incomplete=True
                if incomplete and c.stored_posts:
                    c.stored_posts.pop(post['url'],None)
                hits.update(found)
                if invalid and rebuilding:continue
                if rebuilding and incomplete:
                    job['rebuild_incomplete_composition']=True
                if rebuilding and targets and not incomplete:
                    s.supersede_source(c,post['url'],s.digest(post['text']))
                    feed_queue.mark_verified(c,post,targets)
                for q in targets:
                    if rebuilding and not incomplete:
                        confirmed=matched_by_interest[q['id']]
                        for old in c.execute('''SELECT l.value FROM listings l JOIN matches m ON m.lot=l.lot
                            WHERE m.interest=? AND json_extract(l.value,'$.url')=?''',(q['id'],post['url'])).fetchall():
                            previous=json.loads(old[0])
                            if previous['lot'] not in confirmed:s._unlink(c,q,previous)
                    s.remember(c,discovery.seen_key(q,post),True)
                    s.save(c,'interests',dict(q,checked=now()))
                processed.add(feed_queue.version_key(post))
                decisions.append(dict(url=post['url'],state='Добавлено' if found else
                                      'Пропущено по фильтрам или нет подтверждённого лота',
                                      related_count=len(report['related']) if report else 0,
                                      related_keys=report['related_keys'] if report else []))
            hits.difference_update(sale_policy.reconcile_headings(c,gallery_urls))
            hits.difference_update(s.reconcile_post_duplicates(c,gallery_urls))
            if gallery_urls:
                import dispatch_routes
                dispatch_routes.reconcile(c,path.parent,urls=gallery_urls)
            remaining=[p for p in job['posts'] if feed_queue.version_key(p) not in processed]
            state='В работе' if remaining else 'Частично' if gaps else 'Готово'
            update=dict(job,posts=remaining,state=state,decisions=decisions,count=prior_count+len(hits),gaps=gaps)
            if rebuilding:update['rebuild_coverage_complete']=not remaining and not job.get('rebuild_incomplete_composition')
            s.save(c,'jobs',update)
        job['posts']=remaining
    invalid_count=0
    try:
        structured=[p for p in posts if p['url'] in parsed]
        if structured:
            commit(structured,[d for p in structured for d in parsed[p['url']]])
        if config(demo)['codex']:
            batches=deque(discovery.batches(pending))
            while batches:
                batch=batches.popleft()
                limit=job.get('feed_batch_limit',len(batch))
                if len(batch)>limit:
                    batches.appendleft(batch[limit:])
                    batch=batch[:limit]
                with s.db(path,read_only=True) as c:
                    active={}
                    for post in batch:
                        targets=feed_queue.current_targets(c,post)
                        post['interest_ids']=[q['id'] for q in targets]
                        active.update({q['id']:q for q in targets})
                if not active:
                    commit(batch,[])
                    continue
                # A fresh shared request does not replay the conversation of any one interest.
                wanted=[p for p in batch if p['interest_ids']]
                # Matching uses the full alias set locally. Keep model context compact.
                context=[dict(id=q['id'],query=q['query'],kind=q['kind'],franchise=q.get('franchise','')[:180],
                              aliases=[v[:100] for v in q.get('aliases',[])[:8]]) for q in active.values()]
                payload=dict(posts=wanted,interests=context)
                if rebuilding:payload['verify_coverage']=True
                if any(q.get('nsfw_confirmed_only') for q in active.values()):
                    with s.db(path,read_only=True) as c:payload['nsfw_examples']=nsfw_policy.examples(c,posts=wanted)
                try:
                    ai._prompt('extract_feed',payload)
                except ValueError:
                    for row in context:
                        row['aliases']=[]
                    ai._prompt('extract_feed',payload)
                try:
                    response=budget.invoke(path,job,'extract_feed',payload)
                except ai.InvalidFeedResponse:
                    invalid_count+=1
                    if len(batch)>1:
                        middle=len(batch)//2
                        job['feed_batch_limit']=middle
                        batches.extendleft((batch[middle:],batch[:middle]))
                    else:
                        gaps.append(batch[0]['url']+' · Ответ не прошёл проверку. Публикация оставлена для повтора.')
                    if invalid_count>=3:
                        break
                    continue
                gaps.extend(response.get('gaps',[]))
                if rebuilding:
                    checks={}
                    duplicates=set()
                    for check in response.get('checks',[]):
                        url=check['url']
                        if url in checks:duplicates.add(url)
                        checks[url]=check
                    returned={item['url'] for item in response['items']}
                    verified=[]
                    for post in batch:
                        url=post['url'];check=checks.get(url,{})
                        if not post['interest_ids'] or (url not in duplicates and (check.get('status')=='parsed' and url in returned or check.get('status')=='no_match' and url not in returned)):
                            verified.append(post)
                        else:
                            gaps.append(url+' · Разбор публикации не подтверждён; повтор в очереди.')
                    verified_urls={post['url'] for post in verified}
                    commit(verified,[item for item in response['items'] if item['url'] in verified_urls])
                else:
                    commit(batch,response['items'])
    except sqlite3.OperationalError:
        # Use the last committed checkpoint, not a partially processed in-memory batch.
        raise
    except RuntimeError as exc:
        gaps.append(str(exc))
    except Exception:
        gaps.append('Проверьте источники и параметры задания.')
    with s.db(path) as c:
        retry=bool(job['posts'])
        update=dict(job,state='В очереди' if retry else 'Частично' if gaps else 'Готово',
                            needs_model=retry,retry=time.time()+(3600 if invalid_count else 300) if retry else 0,
                            gaps=list(dict.fromkeys(gaps)),decisions=decisions,
                            count=prior_count+len(hits),ended=now())
        if rebuilding:update['rebuild_coverage_complete']=not retry and not job.get('rebuild_incomplete_composition')
        s.save(c,'jobs',update)
    return True


def retry_busy_job(path,job):
    with s.db(path,timeout=45) as c:
        saved=s.get(c,'jobs',job['id'])
        if saved['state']!='В работе' or saved.get('revision')!=job.get('revision'):return
        if saved.get('mode')=='feed' and not saved.get('posts'):return
        s.save(c,'jobs',dict(saved,state='В очереди',retry=time.time()+30,
                             gaps=list(dict.fromkeys([*saved.get('gaps',[]),'База занята. Задание будет повторено.']))))


def run_job(path,demo=False,feed=None):
    first_search=None
    with s.db(path) as c:
        prune_feed(c)
        prefs=schedule.read(c)
        if feed:
            pending=s.get(c,'jobs',feed[0]['id'])
        else:
            jobs=s.rows(c,'jobs')
            initial_search.recover(c,jobs)
            runnable=[j for j in reversed(jobs) if j['state']=='В очереди'
                and j.get('retry',0)<=time.time() and (j['mode']!='feed' or j.get('historical') or prefs['active'] and prefs['monitor'])
                and (j['mode']!='feed' or not j.get('needs_model') or (ai.enabled() and budget.remaining(c)>0))]
            pending=next(iter(review_priority.job_order(c,runnable)),None)
        if not pending or pending['state']!='В очереди':
            return False
        job=pending
        job.pop('failed',None)
        kind=job['kind']
        if kind=='feed':
            q=None
        else:
            try:
                q=s.get(c,kind,job['target'])
            except LookupError:
                q=None
        if kind!='feed' and (not q or q['revision']!=job['revision'] or q.get('paused')):
            if initial_search.applies(job):
                initial_search.cancel(c,job)
            else:
                s.save(c,'jobs',dict(job,state='Отменено'))
            return True
        rule=collection_sources.policy(c)
        shops=collection_sources.shops(c)
        if kind=='shops' and rule is not None:
            selected=collection_sources.shops(c,[q])
            if not selected:
                s.save(c,'jobs',dict(job,state='Отменено',gaps=['Нет разрешённых источников.']))
                return True
            q=selected[0]
        if initial_search.applies(job):
            first_search=initial_search.Search(c,job,q,jobs)
            if job['state']!='В работе':
                return True
        else:
            job['state']='В работе'
            s.save(c,'jobs',job)
    if kind=='feed':
        try:
            return run_shared_feed(path,job,shops,demo,direct=feed is not None)
        except sqlite3.OperationalError as exc:
            if not any(word in str(exc).lower() for word in ('locked','busy')):raise
            retry_busy_job(path,job)
            return True
    gaps=[]
    updates={}
    items=[]
    posts=[]
    processed=[]
    missing=[]
    attachments={}
    mode=job['mode']
    thread=q.get('thread_id')

    def ask(task,body):
        nonlocal thread
        if not cfg['codex']:
            return {}
        with s.db(path,read_only=True) as c:
            current=s.get(c,kind,q['id'])
            if current['revision']!=q['revision'] or current.get('paused'):
                raise LookupError()
        if first_search:
            reply=first_search.invoke(path,task,body,thread)
        else:
            try:
                reply=budget.invoke(path,job,task,body,thread)
            except RuntimeError as e:
                job["failed"]=True
                gaps.append(str(e))
                return {}
        thread=reply.get("thread_id")
        updates["thread_id"]=thread
        if first_search and reply.get('gaps'):
            gaps.append('Внешний поиск сообщил о неполных данных.')
        else:
            gaps.extend(reply.get("gaps",[]))
        return reply

    try:
        result=first_search.snapshot.get('result') if first_search else None
        cfg=config(demo) if result is None else result['config']
        if result is not None:
            gaps,updates,items,posts,processed,missing,attachments=(
                result[key] for key in ('gaps','updates','items','posts','processed','missing','attachments'))
        elif kind=="shops":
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
                        samples.extend(vk_bridge.sample(source['url'],expected_owner=rule['walls'][source['url']] if rule else None))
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
                domains,routes=markets.selection(q.get('markets',[]),q['query']) if rule is None else ([],[])
                with s.db(path,read_only=True) as c:
                    known=[json.loads(r[0])['name'] for r in c.execute(
                        "SELECT l.value FROM listings l JOIN matches m ON l.lot=m.lot WHERE m.interest=? LIMIT 60",
                        (q['id'],))]
                body.update(known=list(dict.fromkeys(known)),marketplaces=domains,routes=routes)
                franchise=updates.get("franchise",q.get("franchise",""))
                if q.get("sfw_only"):
                    filters["sfw_only"]=True
                terms=[q["query"],*aliases]
                if q["kind"]=="Персонаж":
                    terms.extend(v.strip() for v in franchise.split("/") if v.strip())
                body.update(aliases=aliases,since=cutoff,sources=links,
                    shops=[{k:shop.get(k) for k in ("name","summary","rules")} for shop in shops],
                    mode=mode+" · Учитывай тайтл "+franchise+
                    " при проверке соответствия запросу. Для публикаций без даты не заявляй доступность без свежей проверки.")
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
                    if rule is None and q.get('web',True) and mode in ('initial','refresh','daily'):
                        for shop in shops:
                            if catalog_bridge.YUME in {v['url'] for v in shop['sources'] if v['role'] not in ('Правила','Отзывы')}:
                                try:
                                    direct,issues=catalog_bridge.search(shop,terms)
                                    # Ambiguous or unrelated products remain out of the requested interest.
                                    items.extend(direct)
                                    gaps.extend(issues)
                                except catalog_bridge.CatalogError as exc:
                                    gaps.append(shop['name']+' · '+str(exc))
                    if rule is None and q.get('web',True) and mode!='more' and cfg['codex']:
                        search_mode=body['mode']+" Только подходящие модели, без других героев."
                        if q.get("sfw_only"):search_mode+=" Ищи исключительно обычные несексуализированные коллекционные фигурки."
                        items.extend(ask("discover",dict(body,mode=search_mode)).get("items",[]))
                    elif rule is None and q.get('web',True) and not cfg['codex']:
                        gaps.append("Внешний поиск Codex выключен.")
                posts=[dict(post,source=post.get('source') or post['url'].rsplit('/',1)[0])
                       for post in posts if collection_sources.allows(rule,post)]
                # Store only explicit structured seller facts. Ambiguous variants go to AI.
                pending_posts=[]
                source_by_post={p['url']:p for p in posts}
                with s.db(path) as c:
                    bulk_urls={post['url'] for post in posts if sale_policy.bulk_excluded_item(c,post,post) and not sale_policy.bulk_source_protected(c,post['url'])}
                for post in posts:
                    if post['url'] in bulk_urls or sale_policy.preview_post(post) or sale_policy.mixed_sale_reason(post):
                        processed.append(post)
                        continue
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
                with s.db(path,read_only=True) as c:
                    items=[item for item in items if (rule is None or item['url'] in source_by_post)
                           and item['url'] not in bulk_urls and not sale_policy.source_disabled(c,item['url'])
                           and sale_policy.supported(item,source_by_post.get(item['url']))]
                _recover_feed_quotes(source_by_post, items)
                for item in items:
                    post=source_by_post.get(item['url'])
                    if post and post.get('source'):
                        item['source_url']=post['source']
                        if post.get('photo_ids'):
                            item['source_photo_count']=len(post['photo_ids'])
                        if post.get('origin')=='browser-visible':
                            item['source_observed']=post['observed']
                            item['source_photo_count']=len(post['images'])
                            item['gallery_urls']=post['images']
                        if post.get('images') and post['url'] not in attachments:
                            try:
                                attachments[post['url']]=[albums.cache(path.parent,blob) for blob in vk_bridge.album(post)]
                            except (vk_bridge.VKError,ValueError,OSError):
                                gaps.append(post['url']+' · Не удалось получить фотографии VK.')
                        if post.get('images') and not item.get('image'):
                            item['image']=post['images'][0]
                if job.get('failed'):
                    updates.pop('offsets',None)
        if first_search and result is None:
            first_search.checkpoint(path,dict(config=cfg, gaps=gaps, updates=updates, items=items,
                posts=posts, processed=processed, missing=missing, attachments=attachments))
        with s.db(path) as c:
            latest=first_search.guard(c) if first_search else s.get(c,kind,q["id"])
            if latest["revision"]!=q["revision"] or latest.get("paused"):
                raise LookupError()
            if kind=='interests' and posts:
                bulk_urls=sale_policy.excluded_bulk_publications(c,[post for post in posts if feed_queue.is_latest(c,post)],items)
                items=[item for item in items if item['url'] not in bulk_urls]
            elif kind=='searches' and posts:
                bulk_urls={post['url'] for post in posts if sale_policy.bulk_publication(post,[item for item in items if item['url']==post['url']])
                           and not sale_policy.bulk_source_protected(c,post['url'])}
                items=[item for item in items if item['url'] not in bulk_urls]
            if kind=="shops" and "summary" in updates:
                stores.snapshot(c,latest)
            latest.update(updates)
            hits=[]
            if kind!='shops':
                if kind=='interests':
                    discovery.mark_unavailable(c,latest,missing)
                    for post in processed:
                        s.remember(c,discovery.seen_key(latest,post),True)
                current_shops=collection_sources.shops(c)
                reports={}
                if posts:
                    by_post={p['url']:[] for p in posts}
                    direct=[]
                    for item in items:
                        if item['url'] in by_post:
                            by_post[item['url']].append(item)
                        else:
                            direct.append(item)
                    items=[dict(stores.prepare(reuse_catalog_identity(c,d),current_shops),
                                interest_ids=[latest['id']]) for d in direct]
                    for post in processed:
                        url=post['url']
                        if url in bulk_urls or not feed_queue.is_latest(c,post) or sale_policy.preview_post(post):continue
                        report,offers=prepare_composition(c,post,by_post[url],[latest],current_shops,
                            reviews=kind=='interests' and latest.get('nsfw_confirmed_only'),
                            files=attachments.get(url,()))
                        if not report:continue
                        reports[url]=(post,report)
                        if report.get('mixed_reason'):
                            attachments.pop(url,None)
                        if feed_composition.incomplete(report):
                            gaps.append(url+' · Состав не подтверждён полностью. Предыдущие предложения сохранены.')
                        for item in offers:
                            item['interest_ids']=[latest['id']] if item.get('query_match') is True else []
                            items.append(item)
                else:
                    items=[stores.prepare(reuse_catalog_identity(c,d),current_shops) for d in items]
                if 'aliases' in updates and kind=='interests':
                    s.refresh_links(c,latest)
                hits,bad=s.transfer(c,kind,latest,items,semantic='feed' if posts else not demo,live=mode in ('daily','feed') and not job.get('historical'),
                                    update_tracked=mode=='refresh',fresh_only=mode=='daily')
                companions=[]
                for url,(post,report) in reports.items():
                    matched=[d for d in hits if d['url']==url]
                    if kind=='interests' and latest['kind']=='NSFW' and latest.get('nsfw_confirmed_only'):
                        companions.extend(feed_composition.save_companions(c,post,report,matched))
                    result=feed_composition.finish(c,post,report)
                    if kind=='interests' and matched and result['stored_complete'] is False:
                        if c.stored_posts:c.stored_posts.pop(url,None)
                        gaps.append(url+' · В библиотеке сохранена только часть состава.')
                if kind=='interests':
                    for d in [*hits,*companions]:
                        if attachments.get(d['url']):
                            albums.attach(c,d['lot'],attachments[d['url']])
                    gallery_sources={d['url'] for d in hits if attachments.get(d['url'])}
                    replaced=set(sale_policy.reconcile_headings(c,gallery_sources))
                    replaced.update(s.reconcile_post_duplicates(c,gallery_sources))
                    if gallery_sources:
                        import dispatch_routes
                        dispatch_routes.reconcile(c,path.parent,urls=gallery_sources)
                    hits=[d for d in hits if d['lot'] not in replaced]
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
                    existing={d['lot']:d for d in latest['results']
                              if sale_policy.active_result(c,d) and (latest['kind']!='Персонаж' or score(latest,d))}
                    if 'aliases' in updates:
                        current_rule=collection_sources.policy(c)
                        for row in c.execute('SELECT value FROM listings'):
                            d=json.loads(row[0])
                            if (d.get('source_superseded') or not collection_sources.allows(current_rule,d)
                                    or not sale_policy.supported(d) or sale_policy.bulk_excluded_item(c,d)):continue
                            rank=score(latest,d)
                            if rank and accepts(latest,d) and s.within(latest,d):
                                existing[d['lot']]=dict(d,rank=rank)
                    existing.update({d['lot']:d for d in hits})
                    if latest['kind']=='NSFW' or latest.get('sfw_only'):
                        import family_category
                        history={}
                        projected=family_category.project(c,active_only=True,history=history)
                        if latest['kind']=='NSFW':
                            # Include all eligible offers of already proven releases, preserving individual labels.
                            for row in c.execute('SELECT value FROM listings'):
                                d=json.loads(row[0])
                                if projected.get(d['lot'])=='adult' and sale_policy.active_result(c,d) and s.within(latest,d):
                                    existing[d['lot']]=dict(d,rank=100)
                        previous={d['lot'] for d in latest['results']}
                        for lot in previous:
                            if lot in history:projected[lot]=history[lot]
                        latest['results']=family_category.filter_results(c,latest,list(existing.values()),statuses=projected)
                        accepted={d['lot'] for d in latest['results']}
                        hits=[d for d in hits if d['lot'] in accepted]
                    else:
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
            if first_search:
                first_search.complete(c,'Частично' if gaps else 'Готово',len(hits))
            else:
                s.save(c,'jobs',dict(job,state='В очереди' if retry else 'Частично' if gaps else 'Готово',
                       gaps=latest['gaps'],count=len(hits),ended=now()))
    except Exception as exc:
        if first_search:
            first_search.fail(path,exc)
            return True
        if isinstance(exc,sqlite3.OperationalError) and any(word in str(exc).lower() for word in ('locked','busy')):
            retry_busy_job(path,job)
            return True
        with s.db(path,timeout=45) as c:
            s.save(c,'jobs',dict(job,state="Отменено" if isinstance(exc,LookupError) else 'В очереди' if job.get('posts') else 'Ошибка',
                   retry=time.time()+300,
                   gaps=[str(exc) if isinstance(exc,tg.TelegramError) else 'Проверьте источники и параметры задания.']))
    return True


def daily(path):
    if not ai.enabled():
        return
    with s.db(path) as c:
        preferences=schedule.read(c)
        if not preferences['active'] or budget.remaining(c)<=0:
            return
        prune_feed(c)
        jobs=s.rows(c,'jobs')
        active={(j['kind'],j['target']) for j in jobs if j['state'] in ('В очереди','В работе')
                and (j['mode']!='feed' or preferences['monitor'] and j.get('retry',0)<=time.time())}
        if preferences['store_days']:
            for shop in collection_sources.shops(c):
                previous=s.meta(c,'last-shop:'+str(shop['id'])) or shop.get('checked')
                if ('shops',shop['id']) in active or (previous and (datetime.now(MOSCOW)-datetime.fromisoformat(previous)).days<preferences['store_days']):
                    continue
                s.enqueue(c,'shops',shop['id'],'daily')
                s.remember(c,'last-shop:'+str(shop['id']),now())
        # One daily job at a time; oldest successful check first.
        if active:
            return
        for q in sorted(s.rows(c,'interests'),key=lambda q:(q.get('last_day',''),q['id'])):
            if q.get('paused') or ('interests',q['id']) in active or initial_search.blocked(c,q,jobs):
                continue
            if datetime.now(MOSCOW).hour>=preferences['hour'] and q.get("last_day")!=now()[:10] and q.get('daily_attempt')!=now()[:10]:
                s.enqueue(c,'interests',q['id'],'daily')
                s.save(c,'interests',dict(q,daily_attempt=now()[:10]))
                break


def deliver(path):
    import notifications
    import forum
    with s.db(path) as c:
        if forum.active(c):
            return None
    return notifications.deliver(path)


class Worker:
    def __init__(self,path,demo):
        self.path,self.demo=path,demo
        self.stop=Event()
        self.thread=Thread(target=self.loop,daemon=True)
        self.reader=Thread(target=self.read_loop,daemon=True)
        self.history_reader=Thread(target=self.history_loop,daemon=True)
        self.media=Thread(target=self.media_loop,daemon=True)
        self.art=Thread(target=self.art_loop,daemon=True)
        self.duplicates=Thread(target=self.duplicate_loop,daemon=True)
        self.forum=Thread(target=self.forum_loop,daemon=True)
        # A slow extraction or gallery must not delay saving the next forward.
        self.inbox_reader=Thread(target=self.inbox_loop,args=('poll',),daemon=True)
        self.inbox=Thread(target=self.inbox_loop,args=('process',),daemon=True)
        self.actions=Thread(target=self.actions_loop,daemon=True)

    def forum_loop(self):
        import forum
        import sqlite3
        while not self.stop.is_set():
            enabled=False
            try:
                with s.db(self.path) as c:
                    enabled=forum.active(c)
                if enabled:
                    forum.tick(self.path)
            except (RuntimeError,OSError,ValueError,sqlite3.Error) as exc:
                if isinstance(exc,sqlite3.OperationalError) and ('locked' in str(exc).lower() or 'busy' in str(exc).lower()):
                    self.stop.wait(1)
                    continue
                with s.db(self.path) as c:
                    s.remember(c,'forum:error',type(exc).__name__)
            self.stop.wait(2 if enabled else 15)

    def inbox_loop(self,stage):
        import forum,forum_inbox
        import sqlite3
        while not self.stop.is_set():
            enabled=False
            try:
                with s.db(self.path) as c:
                    enabled=forum.active(c)
                if enabled:
                    if stage=='poll':forum_inbox.poll(self.path)
                    else:forum_inbox.process(self.path)
            except (RuntimeError,OSError,ValueError,sqlite3.Error) as exc:
                if isinstance(exc,sqlite3.OperationalError) and ('locked' in str(exc).lower() or 'busy' in str(exc).lower()):
                    self.stop.wait(1)
                    continue
                with s.db(self.path) as c:
                    s.remember(c,'forum:inbox-error',type(exc).__name__)
            self.stop.wait(3 if enabled else 15)

    def actions_loop(self):
        import forum_actions
        import sqlite3
        while not self.stop.is_set():
            try:
                forum_actions.poll(self.path)
                forum_actions.control_tick(self.path)
            except (RuntimeError,OSError,ValueError,sqlite3.Error):
                self.stop.wait(2)
            self.stop.wait(2)

    def duplicate_loop(self):
        import identity_merge,sqlite3
        while not self.stop.is_set():
            try:
                identity_merge.auto_sweep(self.path)
            except (OSError,ValueError,sqlite3.Error):
                pass
            self.stop.wait(45)

    def art_loop(self):
        import interest_art
        import sqlite3
        while not self.stop.is_set():
            try:
                found=interest_art.one(self.path)
            except (RuntimeError,OSError,ValueError,TypeError,AttributeError,KeyError,sqlite3.OperationalError):
                found=False
            self.stop.wait(5 if found else 30)

    def media_loop(self):
        import public_media
        import review_media
        import sqlite3
        while not self.stop.is_set():
            try:
                review_found=review_media.process(self.path,'telegram') if tg.reader_enabled() else False
                web_review_found=review_media.process(self.path,'vk') or review_media.process_listing_vk(self.path)
                found=public_media.hydrate_one(self.path) or catalog_bridge.hydrate_one(self.path) or catalog_bridge.cache_gallery_one(self.path) or review_found or web_review_found
            except (RuntimeError,OSError,ValueError,TypeError,AttributeError,KeyError,sqlite3.OperationalError):
                found=False
            self.stop.wait(2 if found else 30)

    def history_loop(self):
        import sqlite3,tg_history
        while not self.stop.is_set():
            try:
                found=tg_history.tick(self.path)
            except (RuntimeError,OSError,ValueError,sqlite3.Error):
                found=False
            self.stop.wait(2 if found else 15)

    def read_loop(self):
        import sqlite3
        while not self.stop.is_set():
            try:
                with s.db(self.path) as c:
                    preferences=schedule.read(c)
                try:
                    daily(self.path)
                    if preferences['active'] and preferences['monitor']:
                        exchange.refresh(self.path)
                        receive(self.path,drain=False)
                except (tg.TelegramError, RuntimeError) as error:
                    with s.db(self.path) as c:
                        s.remember(c,"tg_error",str(error))
                self.stop.wait(preferences['interval'])
            except sqlite3.OperationalError as exc:
                if not ('locked' in str(exc).lower() or 'busy' in str(exc).lower()):
                    raise
                self.stop.wait(1)

    def loop(self):
        next_comparison=0
        next_album=0
        next_pilot=0
        import sqlite3
        while not self.stop.is_set():
            try:
                if not self.demo:
                    if time.monotonic()>=next_pilot:
                        import forum
                        with s.db(self.path) as c:
                            forum_enabled=forum.active(c)
                        if not forum_enabled and not schedule_monitor(self.path):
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
            except sqlite3.OperationalError as exc:
                if not ('locked' in str(exc).lower() or 'busy' in str(exc).lower()):
                    raise
                self.stop.wait(1)

def schedule_monitor(path):
    with s.db(path) as c:
        preferences=schedule.read(c)
        return preferences['active'] and preferences['monitor']


def confirm_feed_read(path,url,shop_id,cursor):
    """The feed transaction has committed. A failed receipt is retried even on an empty poll."""
    if not cursor:return
    key='tg:read:'+url
    with s.db(path,read_only=True) as c:
        prefs=schedule.read(c)
        if not (prefs['active'] and prefs['monitor'] and
                s.meta(c,'tg:read-sources',{}).get(url)==shop_id and
                (collection_sources.policy(c) or {}).get('sources',{}).get(url)==shop_id and
                s.meta(c,'cursor:'+url)==cursor):
            return
        previous=s.meta(c,key,{})
        if previous.get('through',0)>=cursor:return
    try:
        receipt=tg.acknowledge(url,cursor,previous.get('peer'))
    except tg.TelegramError as exc:
        receipt=dict(previous,error=str(exc))
    with s.db(path) as c:
        if s.meta(c,key,{})==previous and s.meta(c,'cursor:'+url)==cursor:
            s.remember(c,key,dict(receipt,checked=now()))


def receive(path,*,drain=True):
    """Commit the next position and durable candidate work in the same transaction."""
    if not (tg.reader_enabled() or vk_bridge.enabled()):
        return
    with s.db(path) as c:
        prune_feed(c)
        interests=[q for q in s.rows(c,'interests') if not q.get("paused")]
        shops=collection_sources.shops(c)
        rule=collection_sources.policy(c)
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
            if sum(len(j['posts']) for j in s.rows(c,'jobs') if j.get('posts') and j['state'] in ('В очереди','В работе'))>=500:
                s.remember(c,'tg_error','Очередь мониторинга заполнена, новые посты будут прочитаны после разбора.')
                break
            if is_vk and s.meta(c,'vk:due:'+url,0)>time.time():
                continue
            checkpoint=s.meta(c,'vk:checkpoint:'+url) if is_vk else None
        try:
            if is_vk:
                posts,new_cursor,checkpoint=vk_bridge.poll(url,cursor,checkpoint=checkpoint,expected_owner=rule['walls'][url] if rule else None)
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
            if s.meta(c,'cursor:'+url)!=cursor or collection_sources.policy(c)!=rule:
                continue
            if rule and any(not collection_sources.allows(rule,dict(p,source=url)) for p in posts):continue
            queued=feed_queue.enqueue(c,url,shop,posts)
            s.remember(c,'cursor:'+url,new_cursor)
            s.remember(c,'tg_error','')
            if is_vk:
                s.remember(c,'vk:checkpoint:'+url,checkpoint)
                s.remember(c,'vk:due:'+url,time.time()+(300 if checkpoint else preferences['vk_interval']))
            watchpilot.record_live(c,url,shop,posts,new_cursor)
        if not is_vk and rule:
            confirm_feed_read(path,url,shop['id'],new_cursor)
        # Direct callers retain the previous behavior. The worker drains durable jobs individually.
        if drain and not preferences['monitor']:
            for job in queued:
                run_job(path,feed=(job,job['posts']))
