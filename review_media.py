"""Cache original source photos for pending category reviews, without creating listings."""
from pathlib import Path
from urllib.parse import urlsplit
import json
import sqlite3
from contextlib import closing
import time

import albums
from domain import digest,now
import storage as s
import telegram_bridge as tg
import vk_bridge


def key(offer):
    return 'review-media:'+digest(offer['url'],offer.get('source_fingerprint',''),
                                 *[albums.photo_url_key(url) for url in offer.get('gallery_urls',[])])


def feed_version(c,offer):
    source=offer.get('source_url') or offer['url'].rsplit('/',1)[0]
    return s.meta(c,'feed:latest:'+digest(source,offer['url']),'')


def cached_files(c,offer):
    import feed_composition
    if feed_composition.mixed_media(c,offer):return []
    record=s.meta(c,key(offer),{})
    if record.get('feed_version') and record['feed_version']!=feed_version(c,offer):return []
    return record.get('files',[])


def listing_cache_candidate(c,lot):
    import feed_composition
    row=c.execute('SELECT l.value,a.files FROM listings l LEFT JOIN albums a ON a.lot=l.lot WHERE l.lot=?',(lot,)).fetchone()
    if row is None or json.loads(row['files'] or '[]'):return None
    offer=json.loads(row['value'])
    if not offer.get('source_fingerprint') or feed_composition.mixed_media(c,offer):return None
    names=cached_files(c,offer)
    sibling=None
    if not names and albums.POST.fullmatch(offer['url']) and offer.get('source_photo_count'):
        for stored,files in c.execute("SELECT l.value,a.files FROM listings l JOIN albums a ON a.lot=l.lot WHERE json_extract(l.value,'$.url')=? AND l.lot<>? ORDER BY l.lot",(offer['url'],lot)):
            other=json.loads(stored);original=json.loads(files or '[]')
            if other.get('source_fingerprint')!=offer['source_fingerprint'] or other.get('source_photo_count')!=offer['source_photo_count'] or len(original)<offer['source_photo_count']:continue
            shared=offer.get('photo_scope')==other.get('photo_scope')=='shared'
            same_identity=all(offer.get(field) and offer.get(field)==other.get(field) for field in ('character','franchise','maker'))
            if not shared and not same_identity:continue
            names=original;sibling=other['lot'];break
    if not names:return None
    return dict(lot=lot,key=key(offer),version=feed_version(c,offer),names=names,
                count=offer.get('source_photo_count') or len(offer.get('gallery_urls') or []),sibling=sibling)


def attach_listing_cache(c,candidate,valid):
    import feed_composition
    if not valid:return dict(copied=0,complete=False)
    lot=candidate['lot'];complete=bool(candidate['count'] and len(valid)>=candidate['count'])
    row=c.execute('SELECT l.value,a.files,a.retry FROM listings l LEFT JOIN albums a ON a.lot=l.lot WHERE l.lot=?',(lot,)).fetchone()
    if row is None or json.loads(row['files'] or '[]'):return dict(copied=0,complete=False)
    current=json.loads(row['value'])
    if feed_composition.mixed_media(c,current):return dict(copied=0,complete=False)
    if key(current)!=candidate['key'] or feed_version(c,current)!=candidate['version']:return dict(copied=0,complete=False)
    if candidate.get('sibling'):
        fresh=listing_cache_candidate(c,lot)
        if fresh!=candidate:return dict(copied=0,complete=False)
    if complete:albums.attach(c,lot,valid)
    else:
        c.execute('''INSERT INTO albums(lot,files,retry) VALUES(?,?,?)
                    ON CONFLICT(lot) DO UPDATE SET files=excluded.files,retry=excluded.retry''',
                  (lot,json.dumps(valid),row['retry'] if row['retry'] is not None else 0))
    return dict(copied=len(valid),complete=complete)


def reuse_listing_cache(path,lot):
    """Attach already downloaded review media to an accepted listing of the exact post."""
    folder=Path(path).resolve().parent
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;candidate=listing_cache_candidate(c,lot)
    if candidate is None:return dict(copied=0,complete=False)
    valid=[name for name in dict.fromkeys(candidate['names']) if albums.usable(folder,name)]
    with s.db(path) as c:return attach_listing_cache(c,candidate,valid)


def original_files(c,offer,folder):
    """Only reuse an album with the same source post and text fingerprint."""
    import feed_composition
    if feed_composition.mixed_media(c,offer):return []
    fingerprint=offer.get('source_fingerprint')
    if not fingerprint:return []
    files=[]
    for row in c.execute("SELECT l.value,a.files FROM listings l LEFT JOIN albums a ON a.lot=l.lot WHERE json_extract(l.value,'$.url')=?",(offer['url'],)):
        stored=json.loads(row['value'])
        if stored.get('source_fingerprint')!=fingerprint:continue
        files.extend(json.loads(row['files'] or '[]'))
        files.extend((stored.get('gallery_cache') or {}).values())
    return [name for name in dict.fromkeys(files) if albums.usable(folder,name)]


def next_offer(c,folder,platform):
    import feed_composition
    import review_priority
    import sale_policy
    allowed={v['url'].rstrip('/').lower() for shop in s.rows(c,'shops') for v in shop['sources'] if v['role'] not in ('Отзывы','Правила')}
    active=any(q['kind']=='NSFW' and not q.get('paused') for q in s.rows(c,'interests'))
    if not active:return None
    by_url={}
    for row in c.execute("SELECT value FROM records WHERE kind='nsfw_reviews' AND json_extract(value,'$.state')='pending' ORDER BY id"):
        review=json.loads(row['value'])
        for offer in review.get('items',[review['item']]):
            by_url.setdefault(offer['url'],[]).append(offer)
    eligible={}
    for url,offers in by_url.items():
        if len(offers)>1 and sale_policy.bulk_publication(dict(url=url),offers):continue
        for offer in offers:
            if feed_composition.mixed_media(c,offer):continue
            urls=offer.get('gallery_urls') or []
            count=offer.get('source_photo_count') or len(urls)
            if not count or not offer.get('source_fingerprint'):continue
            post=albums.POST.fullmatch(offer['url'])
            if platform=='telegram':
                if not post or not {offer['url'].lower(),post[1].lower()}&allowed:continue
            elif not urls or urlsplit(offer['url']).hostname not in ('vk.com','vk.ru') or offer.get('source_url','').rstrip('/').lower() not in allowed:
                continue
            prior=s.meta(c,key(offer),{})
            if prior.get('retry',0)>time.time():continue
            eligible.setdefault(url,[]).append((offer,count))
    if not eligible:return None
    priorities=review_priority.ranks(c)
    url_ranks=review_priority.url_ranks(c,priorities,eligible)
    order={url:review_priority.review_rank(priorities,url_ranks,dict(items=by_url[url]))
           for url in eligible}
    # Prefer missing galleries over partial ones only within the same priority.
    partial=None
    partial_rank=None
    for url in sorted(eligible,key=order.get):
        current_rank=order[url]
        if partial is not None and current_rank>partial_rank:return partial
        for offer,count in eligible[url]:
            existing=set(original_files(c,offer,folder))|set(cached_files(c,offer))
            existing={name for name in existing if albums.usable(folder,name)}
            if len(existing)>=count:continue
            if not existing:return offer
            if partial is None:partial,partial_rank=offer,current_rank
    return partial


def process(path,platform):
    folder=Path(path).resolve().parent
    with s.db(path) as c:
        offer=next_offer(c,folder,platform)
        if not offer:return False
        previous=s.meta(c,key(offer),{})
        s.remember(c,key(offer),dict(previous,retry=time.time()+900))
        allowed={v['url'].rstrip('/').lower() for shop in s.rows(c,'shops') for v in shop['sources'] if v['role'] not in ('Отзывы','Правила')}
    _download(path,folder,offer,platform,previous,allowed)
    return True


def _download(path,folder,offer,platform,previous,allowed):
    try:
        with s.db(path) as c:version=feed_version(c,offer)
        if platform=='telegram':
            source,post_id=albums.POST.fullmatch(offer['url']).groups()
            if source.lower() not in allowed:source=offer['url']
            blobs=tg.album(source,int(post_id),expected_fingerprint=offer['source_fingerprint'])
        else:
            blobs=vk_bridge.album({'images':offer['gallery_urls']})
        prior=previous.get('files',[]) if previous.get('feed_version','')==version else []
        files=list(dict.fromkeys([*prior,*(albums.cache(folder,blob) for blob in blobs)]))
        with s.db(path) as c:
            if feed_version(c,offer)!=version:
                s.remember(c,key(offer),dict(previous,retry=0));return []
            s.remember(c,key(offer),dict(files=files,checked=now(),retry=time.time()+86400,feed_version=version))
        return files
    except (tg.TelegramError,vk_bridge.VKError,OSError,ValueError) as exc:
        delay=max(300,getattr(exc,'retry_after',None) or 0)
        with s.db(path) as c:s.remember(c,key(offer),dict(previous,retry=time.time()+delay))
        return []


def process_listing_vk(path):
    """Retry failed VK album downloads for accepted offers without a new extraction."""
    import review_priority
    import feed_composition
    folder=Path(path).resolve().parent
    with s.db(path) as c:
        allowed={v['url'].rstrip('/').lower() for shop in s.rows(c,'shops') for v in shop['sources'] if v['role'] not in ('Отзывы','Правила')}
        review_priority.sql_order(c)
        candidates=c.execute('''SELECT l.value,a.files FROM listings l JOIN editions e ON e.key=l.edition LEFT JOIN albums a ON a.lot=l.lot
            WHERE (e.favorite OR e.manual OR EXISTS(SELECT 1 FROM matches m WHERE m.lot=l.lot))
            AND json_array_length(json_extract(l.value,'$.gallery_urls'))>0
            AND (json_extract(l.value,'$.url') LIKE 'https://vk.ru/wall%' OR json_extract(l.value,'$.url') LIKE 'https://vk.com/wall%')
            ORDER BY fh_priority(l.edition),l.rowid''')
        offer=None;files=[]
        for row in candidates:
            candidate=json.loads(row[0])
            if feed_composition.mixed_media(c,candidate):continue
            if not candidate.get('source_fingerprint') or candidate.get('source_url','').rstrip('/').lower() not in allowed:continue
            if any(albums.usable(folder,name) for name in json.loads(row['files'] or '[]')):continue
            previous=s.meta(c,key(candidate),{})
            files=[name for name in dict.fromkeys([*original_files(c,candidate,folder),*cached_files(c,candidate)]) if albums.usable(folder,name)]
            if not files and previous.get('retry',0)>time.time():continue
            offer=candidate
            if not files:s.remember(c,key(offer),dict(previous,retry=time.time()+900))
            break
        if not offer:return False
    if not files:files=_download(path,folder,offer,'vk',previous,allowed)
    if files:
        with s.db(path) as c:
            row=c.execute('SELECT value FROM listings WHERE lot=?',(offer['lot'],)).fetchone()
            if row and key(json.loads(row[0]))==key(offer) and not feed_composition.mixed_media(c,offer):
                albums.attach(c,offer['lot'],files)
    return True
