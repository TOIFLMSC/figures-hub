"""Resumable shared Telegram history scan for a user-enabled broad interest."""
import time
from datetime import datetime
from domain import now,since,MOSCOW
import storage as s
import collection_sources
import telegram_bridge as tg
import feed_queue
import vk_dataset

KEY='tg:history-plan'


def start(c,interest,generation,*,resume=False):
    current=s.meta(c,KEY,{})
    if current.get('interest')==interest['id'] and current.get('revision')==interest['revision'] and current.get('active'):
        return current
    channels={}
    for shop in collection_sources.shops(c):
        if interest.get('shop_ids') and shop['id'] not in interest['shop_ids']:continue
        for r in shop['sources']:
            url=r['url']
            if url.startswith('https://t.me/') and r['role'] not in ('Отзывы','Правила'):
                channels[url]=dict(shop=shop['id'],state='waiting',cursor=None,messages=0,posts=0,jobs=0,pages=0,oldest='',retry=0,error='')
    if resume and current.get('interest')==interest['id'] and set(current.get('sources',{}))==set(channels) and current.get('cutoff')==since(interest['months']):
        current.update(revision=interest['revision'],active=any(e['state'] in ('waiting','scanning') for e in current['sources'].values()))
        s.remember(c,KEY,current)
        return current
    if current.get('generation'):s.remember(c,KEY+':previous:'+current['generation'],current)
    plan=dict(generation=generation,interest=interest['id'],revision=interest['revision'],cutoff=since(interest['months']),
              active=bool(channels),started=now(),sources=channels)
    s.remember(c,KEY,plan)
    return plan


def active_scope(c):
    return {str(q['id']):q['revision'] for q in s.rows(c,'interests') if not q.get('paused') and q['months']!=0}


def start_all(c,generation):
    """One contiguous sweep per eligible source, covering the longest requested history."""
    interests=[q for q in s.rows(c,'interests') if not q.get('paused') and q['months']!=0]
    channels={}
    for shop in collection_sources.shops(c):
        selected=[q for q in interests if not q.get('shop_ids') or shop['id'] in q['shop_ids']]
        if not selected:continue
        months=None if any(q['months'] is None for q in selected) else max(q['months'] for q in selected)
        cutoff=since(months)
        for row in shop['sources']:
            url=row['url']
            if not url.startswith('https://t.me/') or row['role'] in ('Отзывы','Правила'):continue
            old=channels.get(url)
            if old:
                old['cutoff']=min(old['cutoff'],cutoff) if old['cutoff'] and cutoff else None
                continue
            channels[url]=dict(shop=shop['id'],cutoff=cutoff,live_checkpoint=s.meta(c,'cursor:'+url),known_upper=s.known_source_upper(c,url),
                               state='waiting',cursor=None,messages=0,posts=0,jobs=0,pages=0,oldest='',retry=0,error='')
    current=s.meta(c,KEY,{})
    if current.get('generation'):s.remember(c,KEY+':previous:'+current['generation'],current)
    plan=dict(generation=generation,scope='all',revisions=active_scope(c),active=bool(channels),started=now(),sources=channels)
    s.remember(c,KEY,plan)
    return plan


def valid_scope(c,plan):
    if plan.get('scope')=='all':return plan.get('revisions')==active_scope(c)
    return any(q['id']==plan['interest'] and q['revision']==plan['revision'] and not q.get('paused') for q in s.rows(c,'interests'))


def tick(path):
    if not tg.reader_enabled():return False
    with s.db(path) as c:
        plan=s.meta(c,KEY,{})
        if not plan.get('active') or vk_dataset.history_paused(c):return False
        if not valid_scope(c,plan):
            plan.update(active=False,error='Состав интересов изменился. Нужен новый согласованный проход.')
            s.remember(c,KEY,plan);return False
        shops={v['id']:v for v in collection_sources.shops(c)}
        for src,entry in plan['sources'].items():
            shop=shops.get(entry['shop'])
            if not shop or src not in {v['url'] for v in shop['sources'] if v['role'] not in ('Отзывы','Правила')}:
                entry['state']='removed'
        pending=[(url,e) for url,e in plan['sources'].items() if e['state'] in ('waiting','scanning') and e['retry']<=time.time()]
        if not pending:
            plan['active']=any(e['state'] in ('waiting','scanning') for e in plan['sources'].values())
            s.remember(c,KEY,plan);return False
        url,entry=min(pending,key=lambda v:v[1]['pages']);cursor=entry['cursor'];generation=plan['generation']
        cutoff=entry.get('cutoff') if plan.get('scope')=='all' else plan['cutoff']
    try:
        result=tg.history_page(url,cutoff,cursor,limit=100)
    except tg.TelegramError as exc:
        with s.db(path) as c:
            latest=s.meta(c,KEY,{})
            if latest.get('generation')==generation:
                latest['sources'][url].update(error=str(exc),retry=time.time()+(exc.retry_after or 300))
                s.remember(c,KEY,latest)
        return False
    with s.db(path) as c:
        latest=s.meta(c,KEY,{})
        if latest.get('generation')!=generation or not latest.get('active') or not valid_scope(c,latest):return False
        entry=latest['sources'][url]
        if entry['cursor']!=cursor or vk_dataset.history_paused(c):return False
        shop=next((v for v in collection_sources.shops(c) if v['id']==entry['shop'] and url in {r['url'] for r in v['sources'] if r['role'] not in ('Отзывы','Правила')}),None)
        if not shop:return False
        live_cursor=entry.get('live_checkpoint') if latest.get('scope')=='all' else s.meta(c,'cursor:'+url)
        # The full rebuild covers every observed ID while notifications are held;
        # the narrower history pass leaves newer IDs to the live reader.
        records=[dict(v,historical=True,date=datetime.fromisoformat(v['date']).astimezone(MOSCOW).isoformat()) for v in result['posts']
                 if latest.get('scope')=='all' or live_cursor is None or v['id']<=live_cursor]
        jobs=feed_queue.enqueue(c,url,shop,records)
        if latest.get('scope')=='all':
            observed_key='rebuild:tg-observed:'+generation+':'+s.digest(url)
            observed=set(s.meta(c,observed_key,[]));observed.update(v['url'] for v in result['posts'])
            s.remember(c,observed_key,sorted(observed))
            if cursor is None:entry['upper']=max(entry.get('known_upper',0),entry.get('live_checkpoint') or 0,result.get('newest_id') or max((v['id'] for v in result['posts']),default=0))
            if result['done']:
                s.archive_missing_source(c,url,observed,cutoff,entry.get('upper'))
                entry['source_reconciled']=True
        entry.update(cursor=result['cursor'],state='boundary' if result['done'] else 'scanning',
                     messages=entry['messages']+result['messages'],posts=entry['posts']+len(result['posts']),
                     pages=entry['pages']+1,jobs=entry['jobs']+len(jobs),
                     oldest=result['oldest'] or entry['oldest'],checked=now(),retry=0,error='')
        latest['active']=any(v['state'] in ('waiting','scanning') for v in latest['sources'].values())
        s.remember(c,KEY,latest)
    return True
