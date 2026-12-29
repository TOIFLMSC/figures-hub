"""Targeted history and selective rechecks, without a channel archive."""
import json
from domain import accepts, digest, since
import storage as s
import telegram_bridge as tg


def fingerprint(post):
    return digest(post["url"],post["text"],post.get("edited"),post.get("photo_ids"))


def _watch_key(q):
    return 'watch:'+digest(q['id'],q.get('revision'))


def retain_match(c,q,d):
    """Remember a previously matched lot hidden by a price filter, even with alerts off."""
    if (not d['url'].startswith('https://t.me/') or accepts(q,d)
            or not accepts(dict(q,budget=None,minimum=None),d)):
        return
    if c.execute("SELECT 1 FROM matches WHERE interest=? AND lot=?",(q['id'],d['lot'])).fetchone():
        s.remember(c,_watch_key(q)+':'+d['lot'],d['lot'])


def _watched(c,q):
    import sale_policy
    # A saved association is required. Other interests and manual saves are not candidates.
    rows=c.execute("""SELECT l.value FROM listings l JOIN (
        SELECT lot FROM matches WHERE interest=?
        UNION SELECT json_extract(value,'$') FROM metadata WHERE key GLOB ?
        ) AS watched ON l.lot=watched.lot""",(q['id'],_watch_key(q)+':*'))
    filters=dict(q,budget=None,minimum=None)
    for row in rows:
        d=json.loads(row[0])
        if sale_policy.supported(d) and accepts(filters,d) and s.within(q,d):
            yield d


def _daily_ids(path,q):
    by_channel={}
    with s.db(path) as c:
        for d in _watched(c,q):
            channel,_,number=d['url'].rpartition('/')
            if (channel.startswith('https://t.me/') and len(number)<=10
                    and number.isascii() and number.isdecimal() and 0<int(number)<2**31):
                by_channel.setdefault(channel,set()).add(int(number))
    return by_channel


def _daily_page(path,q,url,by_channel):
    # Descend by message ID so new posts cannot starve the remainder of a cycle.
    channel,fixed=tg._source(url)
    base=f'https://t.me/{channel}'
    known=by_channel.get(base,set())
    ids=sorted(known if fixed is None else known.intersection({fixed}),reverse=True)
    if not ids:
        return [],[]
    key='recheck:'+digest(_watch_key(q),url)
    with s.db(path) as c:
        before=s.meta(c,key)
    if before:
        ids=[n for n in ids if n<before] or ids
    page=ids[:50]
    current,vanished=tg.recheck(url,page)
    if before or len(ids)>len(page):
        with s.db(path) as c:
            s.remember(c,key,page[-1] if len(ids)>len(page) else None)
    return current,[f'{base}/{i}' for i in vanished]


def collect(path,query,urls,terms,mode,gaps):
    previous=query.get("offsets",{}) if mode=='more' else {}
    cursor_map={}
    if query['months']==0:
        return [],{},[]
    posts={}
    missing=[]
    cutoff=since(query['months'])
    if mode=='daily' and urls:
        by_channel=_daily_ids(path,query)
    for url in urls:
        if mode=='more' and not previous.get(url):
            continue
        try:
            if mode=='daily':
                current,vanished=_daily_page(path,query,url,by_channel)
                for post in current:
                    posts[post['url']]=post
                missing.extend(vanished)
                continue
            offset=previous.get(url)
            for _ in range(3):
                batch,offset,more=tg.search_page(url,terms,cutoff,limit=40,cursor=offset)
                for post in batch:
                    posts[post['url']]=post
                if not more:
                    break
            if offset:
                cursor_map[url]=offset
                gaps.append(url+' · Остались более ранние публикации. Нажмите «Искать глубже».')
        except tg.TelegramError as e:
            gaps.append(url+' · '+str(e))
            if previous.get(url):
                cursor_map[url]=previous[url]
    candidates=list(posts.values())
    if query.get('id') and mode in ('refresh','daily','more'):
        with s.db(path) as c:
            candidates=[p for p in candidates if not s.meta(c,seen_key(query,p))]
    return candidates,cursor_map,missing


def seen_key(q,p):
    return 'seen:'+digest(q['revision'],fingerprint(p))


def mark_unavailable(c,q,urls):
    if not urls:
        return
    for d in list(_watched(c,q)):
        if d['url'] in urls and d['status']!='archive':
            d.update(status='archive',evidence='Публикация больше недоступна при повторной проверке. '+d['evidence'])
            if accepts(q,d):
                s.remember_interest(c,q,d,0,False)
            else:
                s.store_item(c,d)


def batches(posts):
    group=[]
    length=0
    for post in posts:
        if group and (len(group)>=16 or length+len(post['text'])>60000):
            yield group
            group=[]
            length=0
        group.append(post)
        length+=len(post['text'])
    if group:
        yield group
