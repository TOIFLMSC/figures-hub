"""Persistent routing and synchronized publication of Figures Hub forum topics."""
from collections import defaultdict
import json
import os
import time
from pathlib import Path
from threading import Lock

import albums
import edition_checks
import families
import family_category
import forum_transport as transport
import notifications as legacy
import storage as s
import sfw_media
import telegram_bridge as tg
from domain import norm, match_score, score, now

FAVORITES='favorites'
REBUILD='forum:rebuild'
_guard=Lock()


def setup(c):
    for sql in (
        "CREATE TABLE IF NOT EXISTS forum_topics(route TEXT PRIMARY KEY,title TEXT,thread INTEGER,state TEXT,retry REAL DEFAULT 0,error TEXT DEFAULT '')",
        "CREATE TABLE IF NOT EXISTS forum_posts(route TEXT,family TEXT,state TEXT,root INTEGER,ids TEXT DEFAULT '[]',snapshot TEXT DEFAULT '{}',pending TEXT DEFAULT '{}',updated TEXT,retry REAL DEFAULT 0,error TEXT DEFAULT '',PRIMARY KEY(route,family))",
        "CREATE TABLE IF NOT EXISTS forum_events(id INTEGER PRIMARY KEY,route TEXT,family TEXT,title TEXT,kind TEXT,state TEXT,ids TEXT,created TEXT,error TEXT DEFAULT '')",
        "CREATE TABLE IF NOT EXISTS forum_orphans(id INTEGER PRIMARY KEY,route TEXT,family TEXT,thread INTEGER,pending TEXT,removed TEXT,retry REAL DEFAULT 0)",
        "CREATE TABLE IF NOT EXISTS forum_inbox(id INTEGER PRIMARY KEY,album TEXT,url TEXT,state TEXT,error TEXT DEFAULT '',attempt REAL DEFAULT 0)",
    ):
        c.execute(sql)
    import reposts
    reposts.setup(c)
    c.execute("UPDATE forum_posts SET state='unknown' WHERE state='sending'")
    c.execute("UPDATE forum_posts SET state='delete_pending' WHERE state='deleting'")
    c.execute("UPDATE forum_inbox SET state='Ожидает',attempt=0 WHERE state='В работе' AND lease=''")


def config(c):
    return s.meta(c,'forum:config',{})


def active(c):
    return bool(config(c).get('chat'))


def rebuild_mode(c):
    value=s.meta(c,REBUILD,{})
    return value if value and value.get('phase')!='complete' else None


def route_allowed(c,route):
    mode=rebuild_mode(c)
    return not mode or mode.get('phase')=='filling' and mode.get('route')==route


def activate_group(path):
    """Activate the independently provisioned private destination, leaving intake gated."""
    with s.db(path) as c:
        existing=config(c)
        if existing:
            return existing
        state=s.meta(c,'forum:setup',{})
        if not state.get('chat') or not state.get('bot_id'):
            raise tg.TelegramError('Новая супергруппа ещё не проверена.')
        result=dict(chat=state['chat'],bot_id=state['bot_id'],invite=state.get('invite',''),legacy_chat=state['inbox'])
        s.remember(c,'forum:config',result)
        s.remember(c,'forum:cutover',now())
        s.remember(c,'forum:bootstrap-done',False)
        _,desired=inventory(c)
        s.remember(c,'forum:initial',[[route,family] for (route,family),offers in desired.items() if route==FAVORITES or _eligible(offers)])
        s.remember(c,'notifications:hold',True)
        return result


def initialize(path):
    """Persist separate inbox authorization and the original checkpoint."""
    from uuid import uuid4
    with s.db(path) as c:
        existing=config(c)
        if existing.get('inbox'):
            return existing
        state=s.meta(c,'forum:setup',{})
        if not state:
            bot=tg._bot()
            if not bot:
                raise tg.TelegramError('Бот не настроен.')
            state=dict(marker=uuid4().hex[:16],inbox=bot[1])
            s.remember(c,'forum:setup',state)
    if 'cursor' not in state:
        state['cursor']=transport.inbox_head(state['inbox'])
        with s.db(path) as c:
            s.remember(c,'forum:setup',state)
    if not state.get('chat'):
        state.update(transport.provision_group(state['marker']))
        with s.db(path) as c:
            s.remember(c,'forum:setup',state)
    result=activate_group(path)
    result.update(inbox=state['inbox'],cursor=state['cursor'])
    with s.db(path) as c:
        s.remember(c,'forum:config',result)
        s.remember(c,'forum:inbox-cursor',state['cursor'])
    return result


def connect_subscriber_inbox(path,*,approved=False):
    """Connect only the previously configured legacy recipient after explicit approval."""
    if approved is not True:
        raise ValueError('Нужно явное разрешение читать старый канал как подписчик.')
    with s.db(path) as c:
        cfg=config(c)
        state=s.meta(c,'forum:setup',{})
        chat=cfg.get('legacy_chat')
        if not cfg.get('chat') or not chat or chat!=state.get('inbox') or chat==cfg['chat']:
            raise ValueError('Старый получатель не подтверждён.')
        if cfg.get('inbox') and cfg.get('inbox_authorization'):
            return cfg
        # Start at the original forum cutover; do not import old manual or bot history.
        cutover=s.meta(c,'forum:cutover') or c.execute("SELECT min(created) FROM forum_events WHERE kind='Публикация' AND state='Отправлено'").fetchone()[0]
    authorization,cursor=transport.authorize_subscriber_inbox(chat,cutover)
    with s.db(path) as c:
        current=config(c)
        if current!=cfg:
            raise ValueError('Настройки получателя изменились во время проверки.')
        current.update(inbox=chat,cursor=cursor,inbox_authorization=authorization)
        s.remember(c,'forum:config',current)
        s.remember(c,'forum:inbox-cursor',cursor)
        s.remember(c,'forum:inbox-next',0)
        s.remember(c,'forum:inbox-error','')
        return current


def title_matches(q,value):
    if not value:
        return False
    names=[part for name in (q['query'],q.get('canonical',''),*q.get('aliases',[])) for part in __import__('re').split(r'\s*/\s*|[()]',name) if part]
    parts=[norm(part) for part in __import__('re').split(r'\s*/\s*|[()]',value) if norm(part)]
    for name in names:
        label=norm(name)
        if not label:
            continue
        if label in parts or len(label)>=6 and any(' '+label+' ' in ' '+part+' ' for part in parts):
            return True
    return False


def routes(c):
    interests=[q for q in s.rows(c,'interests') if not q.get('paused') and q.get('notify')]
    interests.sort(key=lambda q:q['id'])
    titles=[q for q in interests if q['kind'] in ('Тайтл','Игра') and not family_category.is_nsfw(q)]
    owners={}
    desired={FAVORITES:'⭐ Избранное'}
    for q in interests:
        category='general' if family_category.is_nsfw(q) else 'title' if q['kind'] in ('Тайтл','Игра') else 'character' if q['kind']=='Персонаж' else 'general'
        target=q
        if category=='character' and q.get('franchise'):
            target=next((t for t in titles if title_matches(t,q['franchise'])),q)
            if target!=q:
                category='title'
        elif category=='title':
            # Equivalent title interests share a topic when the explicit alias sets intersect.
            target=next((t for t in titles if t['id']<=q['id'] and (title_matches(t,q['query']) or title_matches(q,t['query']))),q)
        key=category+':'+str(target['id'])
        owners[q['id']]=key
        if key not in desired:
            name=target['query'][:110]
            if name in desired.values():
                name=(name+' · '+(target.get('franchise') or target['kind']))[:120]
            if name in desired.values():
                name=(name[:115]+' · '+str(target['id']))[:128]
            desired[key]=name
    return interests,owners,desired


def inventory(c,*,category_links=None):
    topics,desired,_=_inventory(c,category_links=category_links)
    return topics,desired


def _inventory(c,*,category_links=None):
    """Read matches once per family. A title route wins over a character or category."""
    interests,owners,topics=routes(c)
    import collection_sources
    rule=collection_sources.policy(c)
    qs={q['id']:q for q in interests}
    ordinary_routes={route:qs[int(route.split(':')[1])] for route in owners.values()
                     if qs[int(route.split(':')[1])].get('sfw_only')}
    adult_routes={owners[q['id']] for q in interests if family_category.is_nsfw(q)}
    listing_matches=defaultdict(list)
    for match in c.execute('SELECT interest,lot,rank FROM matches'):
        if match['interest'] in qs:
            listing_matches[match['lot']].append((qs[match['interest']],match['rank']))
    if category_links is None:
        statuses={}
        family_matches={}
        family_category.matches(c,interests,statuses=statuses,delivery=family_matches)
    else:
        statuses,family_matches=category_links
    # An edited Telegram post may point at a different product. Keep a new,
    # unverified star local, while preserving any pre-existing family favorite.
    provisional=set()
    if any(r[1]=='owned' for r in c.execute('PRAGMA table_info(forum_inbox)')):
        provisional={r[0] for r in c.execute("""SELECT edition FROM forum_inbox
                WHERE owned=1 AND dismissed=0 AND edition<>'' AND state<>'Добавлено'
                EXCEPT SELECT edition FROM forum_inbox WHERE dismissed=0 AND state='Добавлено'""")}
    rows=defaultdict(list)
    for row in c.execute('''SELECT l.value,l.edition,l.checked,e.favorite,m.family,m.variant,f.name family_name
         FROM listings l JOIN editions e ON e.key=l.edition JOIN family_members m ON m.edition=l.edition
         JOIN figure_families f ON f.id=m.family'''):
        import sale_policy
        d=json.loads(row['value'])
        if d.get('source_superseded') or not sale_policy.supported(d):continue
        d['family_nsfw_status']=statuses.get(d['lot'],'review')
        d=edition_checks.annotate(d)
        catalog=families.catalog_parts(d)
        extra,rest=families.catalog_collaboration(d)
        if extra:d['maker']+=', '+extra;d['variant']=rest
        if catalog:d['variant']=catalog[2]
        member=dict(family=row['family'],variant=row['variant'],name=row['family_name'])
        choices=[]
        allowed=collection_sources.allows(rule,d)
        for q,rank in listing_matches[d['lot']] if allowed else ():
            if family_category.is_nsfw(q):continue
            if q.get('sfw_only') and not family_category.accepts_projected(q,d,statuses):continue
            # Character false positives from an old index must not escape a title boundary.
            if q['kind']=='Персонаж' and not score(q,d):
                continue
            route=owners[q['id']]
            if route in ordinary_routes and not family_category.accepts_projected(ordinary_routes[route],d,statuses):continue
            if route.startswith('title:') and q['kind']=='Персонаж' and not title_matches(qs.get(int(route.split(':')[1]),q),d.get('franchise','')):
                continue
            priority=0 if route.startswith('title:') else 1 if route.startswith('character:') else 2
            choices.append((priority,-rank,q['id'],route))
        for interest,rank in family_matches.get(d['lot'],{}).items():
            if interest not in qs:continue
            choice=(2,-rank,interest,owners[interest])
            if choice not in choices:choices.append(choice)
        rows[member['family']].append(dict(d=d,m=member,choices=choices,favorite=bool(row['favorite']),
                                           checked=row['checked'],allowed=allowed))
    desired={}
    for family,offers in rows.items():
        choices=[v for entry in offers for v in entry['choices'] if v[3] not in adult_routes]
        if choices:
            route=min(choices)[3]
            # The ordinary title/character route remains independent of NSFW.
            selected=[dict(entry,choices=[v for v in entry['choices'] if v[3] not in adult_routes])
                      for entry in offers if any(v[3] not in adult_routes for v in entry['choices'])]
            if route in ordinary_routes:
                selected=[entry for entry in selected
                          if family_category.accepts_projected(ordinary_routes[route],entry['d'],statuses)]
                if not selected:raise ValueError('Пустой список после проверки конечной темы')
            if route in ordinary_routes or any(qs[v[2]].get('sfw_only') for v in choices):
                for entry in selected:entry['sfw_only']=True
            desired[(route,family)]=selected
        for route in adult_routes:
            selected=[]
            for entry in offers:
                choices=[v for v in entry['choices'] if v[3]==route]
                if choices:selected.append(dict(entry,choices=sorted(choices)))
            if selected:desired[(route,family)]=selected
        if any(e['favorite'] and e['d']['key'] not in provisional for e in offers):
            desired[(FAVORITES,family)]=offers
    return topics,desired,adult_routes


def _available(entry):
    return entry['d']['availability']['code'] in ('preorder','stock')


def _snapshot(offers):
    """Prefer the freshest available seller listing of each actual variant."""
    result={}
    for entry in sorted(offers,key=lambda e:(e['d'].get('date',''),e['checked'],_available(e))):
        d=entry['d']
        key=entry['m']['variant']+'|'+legacy.seller(d)
        previous=result.get(key)
        if previous:
            old=previous['d']
            same_quote=(legacy.offer_signature({**old,'preorder_bonus':'','tags':[]})==legacy.offer_signature({**d,'preorder_bonus':'','tags':[]})
                        and s.signature(old)==s.signature(d) and old.get('date')==d.get('date')
                        and old.get('availability',{}).get('code')==d.get('availability',{}).get('code'))
            if same_quote and legacy.preorder_bonus(old) and not legacy.preorder_bonus(d):
                continue
        result[key]=entry
    return result


def _eligible(offers):
    return any(_available(e) for e in _snapshot(offers).values())


def _post_index(c):
    """Resolve each family once, so a large backfill never scans posts per offer."""
    rows=[dict(row) for row in c.execute('SELECT * FROM forum_posts ORDER BY updated')]
    resolved={family:families.resolve(c,family) for family in {r['family'] for r in rows}}
    result={}
    for row in rows:
        if row['state']=='deleted':
            continue
        key=(row['route'],resolved[row['family']])
        current=result.get(key)
        def priority(item):
            return (item['state']=='sent' and bool(item['root']),item['family']==key[1],-int(item['root'] or 0))
        if not current or priority(row)>priority(current):
            result[key]=row
    for row in rows:
        result.setdefault((row['route'],resolved[row['family']]),row)
    return result


def _record(c,route,family,title,kind,state,ids=(),error=''):
    c.execute('INSERT INTO forum_events(route,family,title,kind,state,ids,created,error) VALUES(?,?,?,?,?,?,?,?)',
              (route,family,title,kind,state,s.dump(list(ids)),now(),error))


def reconcile_held(path):
    """Restore confirmed delivery receipts while the publication queue is on hold."""
    query="""SELECT p.*,t.thread FROM forum_posts p JOIN forum_topics t ON p.route=t.route
             WHERE p.state='unknown' AND t.thread>1 ORDER BY p.updated DESC"""
    with _guard:
        with s.db(path,read_only=True) as c:
            if not s.meta(c,'notifications:hold') or rebuild_mode(c):raise ValueError('Нужна пауза публикаций.')
            cfg=config(c)
            pending={(r['route'],r['family']):dict(r) for r in c.execute(query)}
            used={i for r in c.execute('SELECT ids FROM forum_posts') for i in json.loads(r[0])}
        requests=[]
        for key,row in pending.items():
            details=json.loads(row['pending'])
            if details.get('text') and details.get('started') and details.get('snapshot'):
                requests.append((key,row['thread'],details['text'],details['started']))
        if not requests:return dict(recovered=0,retry_after=0)
        found,retry=transport.recover_held(cfg['chat'],cfg['bot_id'],requests,used)
        with s.db(path) as c:
            if not s.meta(c,'notifications:hold') or rebuild_mode(c) or config(c)!=cfg:
                raise ValueError('Настройки публикаций изменились.')
            current={(r['route'],r['family']):dict(r) for r in c.execute(query)}
            used={i for r in c.execute('SELECT ids FROM forum_posts') for i in json.loads(r[0])}
            count=0
            for key,ids in found.items():
                row=pending[key]
                if current.get(key)!=row or not ids or set(ids)&used or any(i<=1 or i==row['thread'] for i in ids):continue
                details=json.loads(row['pending'])
                c.execute("""UPDATE forum_posts SET state='sent',root=?,ids=?,snapshot=?,pending='{}',retry=0,error=''
                             WHERE route=? AND family=?""",
                          (row['root'] or ids[0],s.dump(json.loads(row['ids'])+ids),s.dump(details['snapshot']),*key))
                _record(c,*key,'Публикация','Сверка','Отправлено',ids)
                used.update(ids)
                count+=1
        return dict(recovered=count,retry_after=retry)


def _live_notice(c,qid,d):
    signature=s.notice_signature(d)
    return any(s.notice_signature(json.loads(row[0]))==signature for row in c.execute(
        "SELECT value FROM notices WHERE interest=? AND lot=? AND status='Ожидает'",(qid,d['lot'])))


def _allowed_event(c,entry,old=None):
    d=entry['d']
    event={'new'} if not old else {'change'}
    if not old or old.get('status')!=d['status']:
        event.add(d['status'])
    if old and (old.get('price'),old.get('total'))!=(d.get('price'),d.get('total')):
        event.add('price')
        if legacy.savings([old],d):
            event.add('drop')
    for _,_,qid,_ in entry['choices']:
        q=s.get(c,'interests',qid)
        if family_category.is_nsfw(q):
            if _live_notice(c,qid,d):
                return True
            continue
        if not q.get('alerts') or event.intersection(q['alerts']):
            return True
        if _live_notice(c,qid,d):
            return True
    return False


def _existing_favorite(c, family, post, item):
    # A merge can expose another stored quote to an already delivered star.
    # Never silence a later price change or another Telegram root.
    baseline = s.meta(c, 'same-post-favorite:'+family, {})
    if (baseline.get('root') != post['root']
            or baseline.get('offers', {}).get(item['lot']) != legacy.offer_signature(item)):
        return False
    # Each seller advances independently. Once this slot has a new delivered
    # price, a return to its original price is a genuine update as well.
    variant = baseline.get('variants', {}).get(item['lot'], baseline.get('variant'))
    if not variant:
        return False
    key = variant + '|' + legacy.seller(item)
    saved = json.loads(post['snapshot']).get(key)
    return baseline['previous'].get(key) == (legacy.offer_signature(saved) if saved else None)


def _plan(c):
    topics,desired,adult_routes=_inventory(c)
    controlled=rebuild_mode(c)
    if controlled and controlled.get('phase')!='filling':return None
    allowed=lambda route:not controlled or controlled.get('route')==route
    saved={r['route']:dict(r) for r in c.execute('SELECT * FROM forum_topics')}
    for route,title in topics.items():
        if not allowed(route):continue
        row=saved.get(route)
        if not row or row['state']!='ready' or row['title']!=title:
            if not row or row['retry']<=time.time():
                return ('topic',route,title,row,[t['thread'] for k,t in saved.items() if k!=route and t['thread']])
    # A removed favorite must clear confirmed IDs even while an additional
    # album is awaiting uncertain-delivery reconciliation.
    for row in c.execute("SELECT * FROM forum_posts WHERE route=? AND state='unknown' AND retry<=?",(FAVORITES,time.time())):
        if not allowed(row['route']):continue
        if (FAVORITES,families.resolve(c,row['family'])) not in desired:
            return ('delete-known',dict(row),saved.get(FAVORITES))
    orphan=next((r for r in c.execute('SELECT * FROM forum_orphans WHERE retry<=? ORDER BY id',(time.time(),)) if allowed(r['route'])),None)
    if orphan:
        return ('orphan',dict(orphan))
    # Recover interrupted sends by exact album/caption before further work.
    for row in c.execute("SELECT * FROM forum_posts WHERE state='unknown' AND retry<=? ORDER BY updated",(time.time(),)):
        if not allowed(row['route']):continue
        topic=saved.get(row['route'])
        if topic and topic['thread']:
            return ('recover',dict(row),topic)
    # Prioritize removing favorites even when normal backfill is busy.
    for row in c.execute("SELECT * FROM forum_posts WHERE route=? AND state IN ('sent','delete_pending') AND retry<=?",(FAVORITES,time.time())):
        if not allowed(row['route']):continue
        canonical=families.resolve(c,row['family'])
        if (row['state']=='delete_pending' or (FAVORITES,canonical) not in desired) and json.loads(row['ids']):
            return ('delete',dict(row),saved.get(FAVORITES))
    # Retire inactive topics as soon as their eligible relocated families have
    # reached a new topic. Unrelated backfill must not postpone this transition.
    relocations=set()
    posts=_post_index(c)
    destinations=defaultdict(list)
    for key,offers in desired.items():
        # The NSFW route is an independent subscription, never the successor
        # of a retiring topic. It requires its own authorized event.
        if key[0]!=FAVORITES and key[0] not in adult_routes and _eligible(offers):
            destinations[key[1]].append(key)
    for route,topic in saved.items():
        if controlled:continue
        if route in topics or topic['state']!='ready' or topic['retry']>time.time() or route==FAVORITES or any(k in topics and t['thread']==topic['thread'] for k,t in saved.items() if k!=route):
            continue
        pending=set()
        for (old_route,family),old in posts.items():
            if old_route!=route or not old['root'] or old['state']=='deleted':
                continue
            for key in destinations.get(family,[]):
                target=posts.get(key)
                if not target or not target['root'] or target['state']=='deleted':
                    pending.add(key)
        if not pending:
            return ('close',route,topic)
        relocations.update(pending)
    rule=legacy.settings(c)
    delivered=defaultdict(int)
    existing=set()
    for key,row in posts.items():
        if row['root'] and row['state']!='deleted':
            delivered[key[0]]+=1
            existing.add(key)
    initial_routes={tuple(key) for key in s.meta(c,'forum:initial',[])}
    bootstrap_done=s.meta(c,'forum:bootstrap-done',False)
    # Updates remain responsive during the long initial import; new cards are
    # distributed across topics instead of exhausting one topic first.
    import reposts
    forwarded=reposts.priority_keys(c)
    urgent={family for (route,family),offers in desired.items() if route==FAVORITES
            and any(e['d']['key'] in forwarded for e in offers)}
    def order_key(key):
        route,family=key
        tier=0 if family in urgent else 1 if (FAVORITES,family) in desired else 2
        return (key not in relocations,tier,key not in existing,delivered[route],route!=FAVORITES,route,family)
    order=sorted(desired,key=order_key)
    for route,family in order:
        if not allowed(route):continue
        topic=saved.get(route)
        if not topic or topic['state']!='ready':
            continue
        post=posts.get((route,family))
        if post and post['state'] in ('unknown','sending','deleting','delete_pending'):
            continue
        if post and post['retry']>time.time():
            continue
        offers=[entry for entry in desired[(route,family)] if entry['allowed']]
        previous=json.loads(post['snapshot']) if post and post['state']=='sent' else {}
        root=post['root'] if previous else None
        if not root:
            initial=(route,family) in initial_routes or not bootstrap_done
            # A category change can remove a family from a still active topic.
            # Only a pending transfer from a retiring topic bypasses the event gate.
            relocated=(route,family) in relocations
            changed={key:e for key,e in _snapshot(offers).items() if route==FAVORITES or _available(e) and (controlled or initial or relocated or _allowed_event(c,e))}
            if not changed or route!=FAVORITES and not rule['new'] and not relocated and not controlled:
                continue
        else:
            current=_snapshot(offers)
            changed={}
            for key,entry in current.items():
                old=previous.get(key)
                if not old and route!=FAVORITES and not _available(entry):
                    continue
                best=[v for k,v in previous.items() if k.split('|',1)[0]==key.split('|',1)[0]]
                if route==FAVORITES or controlled:
                    significant=not old or legacy.offer_signature(old)!=legacy.offer_signature(entry['d'])
                    if significant and route==FAVORITES and _existing_favorite(c,family,post,entry['d']):
                        continue
                else:
                    significant=legacy.meaningful(old,entry['d'],rule,best) and _allowed_event(c,entry,old)
                if significant:
                    changed[key]=entry
            if not changed:
                continue
        return ('send',route,family,topic,post,changed,previous,root)
    return None


def cached_media_names(c,d,folder,excluded,*,sfw_only=False):
    """Use identical local product-image selection for preflight and delivery."""
    if sfw_only:
        return sfw_media.names(c,[d],folder=folder,excluded=excluded)[d['lot']]
    d=s.owner_gallery_order(c,d)
    row=c.execute('SELECT files FROM albums WHERE lot=?',(d['lot'],)).fetchone()
    names=list(json.loads(row['files'])) if row else []
    cache=d.get('gallery_cache',{})
    ordered=[cache[url] for url in d.get('gallery_urls',[]) if url in cache]
    selected=s.meta(c,'photo-assignment:'+d['lot'],[])
    if selected:
        frames=s.assignment_frames(d,['/api/media/'+name for name in names],selected)
        names=[cache.get(url,url.removeprefix('/api/media/')) for url in frames if url in selected]
    elif s.meta(c,'owner-gallery-order:'+d['lot']):
        names=ordered if d.get('image') in cache and albums.cached(folder,cache[d['image']]) else []
    else:
        names.extend(ordered)
        names.extend(cache.values())
    return [name for name in dict.fromkeys(names) if not albums.is_promotional(name,excluded)]


def _cached_media(path,entries,*,approved=None):
    """Preserve every original in the web gallery while selecting distinct transport copies."""
    found=[];excluded=albums.promotional_frames(path.parent)
    with s.db(path) as c:
        for entry in entries:
            restricted=entry.get('sfw_only',False)
            names=(approved[entry['d']['lot']] if restricted and approved is not None
                   else cached_media_names(c,entry['d'],path.parent,excluded,sfw_only=restricted))
            found.append((entry,names,restricted or bool(s.meta(c,'photo-assignment:'+entry['d']['lot'],[]))))
    batches=[]
    for entry,names,assigned in found:
        d=entry['d']; pictures=[]
        for name in names:
            raw=albums.cached(path.parent,name)
            if raw:
                try:
                    pictures.append(albums.telegram_photo(raw))
                except (OSError,ValueError):
                    pass
        if not pictures and assigned:continue
        if not pictures and d.get('cover') is not None:
            legacy_cover=path.parent/f"marin{int(d['cover'])}.jpg"
            if legacy_cover.is_file():
                pictures.append(albums.telegram_photo(legacy_cover.read_bytes()))
        if not pictures:
            with s.db(path) as c:
                source=legacy._route(c,d)
            if source:
                try:
                    pictures=legacy._media(path,d,source)
                except (RuntimeError,OSError,ValueError):
                    pass
        if pictures:
            batches.append(pictures)
    # Take representative photos from each variation before filling the album.
    from itertools import zip_longest
    unique=albums.unique_photos([p for group in zip_longest(*batches) for p in group if p is not None]) if batches else []
    return unique


def _root_cover(c,path,family,entries):
    if any(entry.get('sfw_only') for entry in entries):return None
    display=s.meta(c,'owner-family-presentation:'+family,{})
    cover=families.presentation_cover(c,family,display)
    if not cover:return None
    if display.get('cover_kind')=='composite':
        available={e['m']['variant'] for e in entries}
        for source in display['sources']:
            member=c.execute('''SELECT m.variant FROM listings l JOIN family_members m
                ON l.edition=m.edition WHERE l.lot=? AND m.family=?''',(source['lot'],family)).fetchone()
            if not member or member['variant'] not in available:return None
    if albums.is_promotional(cover,albums.promotional_frames(path.parent)) or not albums.usable(path.parent,cover):return None
    return cover


def _send(path,cfg,job,quiet):
    _,route,family,topic,post,changed,previous,root=job
    with s.db(path) as c:
        if not route_allowed(c,route) or s.meta(c,'notifications:hold',False):return
    entries=list(changed.values())
    if not root:
        media=entries
    else:
        variants={key.split('|',1)[0] for key in previous}
        media=[e for e in entries if e['m']['variant'] not in variants]
    restricted=any(e.get('sfw_only') for e in entries)
    if restricted:
        with s.db(path,read_only=True) as c:
            assigned=sfw_media.names(c,[e['d'] for e in media])
    photos=_cached_media(path,media,approved=assigned if restricted else None) if media else []
    cover=None
    if not root and photos:
        import identity_merge
        if identity_merge.auto_sweep(path,focus=family):return
        with s.db(path) as c:
            cover=_root_cover(c,path,family,entries)
        if cover:
            photos=albums.unique_photos([albums.telegram_photo(albums.cached(path.parent,cover)),*photos])
    if not root and not photos:
        with s.db(path) as c:
            if not route_allowed(c,route) or s.meta(c,'notifications:hold',False):return
            c.execute("INSERT INTO forum_posts(route,family,state,updated,retry,error) VALUES(?,?,'retry',?,?,?) ON CONFLICT(route,family) DO UPDATE SET state='retry',retry=excluded.retry,error=excluded.error",(route,family,now(),time.time()+120,'Ожидаем фотографии'))
        return
    with s.db(path) as c:
        shops=s.rows(c,'shops');refs=s.meta(c,'parcel:references',[])
        items=[(None,legacy._quote(c,e['d'],shops,refs),e['m'],None,e['d']['url']) for e in entries]
    text=legacy._message(family,items,root,{tuple(k.split('|',1)):v for k,v in previous.items()},len(photos))
    pending={**previous,**{k:e['d'] for k,e in changed.items()}}
    actual_family=post['family'] if post else family
    with _guard,s.db(path) as c:
        if s.meta(c,'notifications:hold',False) or config(c)!=cfg or not route_allowed(c,route):
            return
        topics,desired=inventory(c)
        if (route,family) not in desired or route not in topics:
            return
        fresh=_snapshot(desired[(route,family)])
        if route.startswith('general:') and any(s.get(c,'interests',qid).get('nsfw_confirmed_only') for e in entries for _,_,qid,_ in e['choices']):
            live_notice=any(_live_notice(c,qid,fresh[k]['d']) for k in changed if k in fresh
                            for _,_,qid,_ in fresh[k]['choices'])
            quiet=quiet or not live_notice
        if any(k not in fresh or legacy.offer_signature(fresh[k]['d'])!=legacy.offer_signature(e['d']) for k,e in changed.items()):
            return
        if restricted!=any(fresh[k].get('sfw_only') for k in changed):return
        if restricted and sfw_media.names(c,[e['d'] for e in media])!=assigned:return
        if cover and _root_cover(c,path,family,[fresh[k] for k in changed])!=cover:
            return
        current=c.execute('SELECT ids,root,state FROM forum_posts WHERE route=? AND family=?',(route,actual_family)).fetchone()
        if root and (not current or current['root']!=root or current['state']!='sent'):
            return
        if not root and current and current['state']!='deleted' and (current['root'] or current['state'] in ('sending','unknown','deleting','delete_pending')):
            return
        prior_ids=json.loads(current['ids']) if current and root else []
        c.execute('''INSERT INTO forum_posts(route,family,state,root,ids,snapshot,pending,updated,retry,error) VALUES(?,?,'sending',?,?,?,?,?,0,'')
              ON CONFLICT(route,family) DO UPDATE SET state='sending',root=excluded.root,ids=excluded.ids,snapshot=excluded.snapshot,pending=excluded.pending,updated=excluded.updated,retry=0,error='' ''',
                  (route,actual_family,root,s.dump(prior_ids),s.dump(previous),s.dump(dict(snapshot=pending,text=text,started=now())),now()))
    try:
        ids=transport.send(cfg['chat'],topic['thread'],text,photos[:10],reply_to=root,quiet=quiet)
        if not ids or any(type(i)!=int or i<=0 for i in ids):
            raise tg.TelegramError('Ответ Telegram не подтверждён.',uncertain=True)
    except tg.TelegramError as exc:
        with s.db(path) as c:
            state='unknown' if exc.uncertain else 'sent' if root else 'retry'
            c.execute('UPDATE forum_posts SET state=?,retry=?,error=? WHERE route=? AND family=?',(state,time.time()+(exc.retry_after or 120),str(exc),route,actual_family))
            s.remember(c,'forum:next',time.time()+(exc.retry_after or 15))
            _record(c,route,family,entries[0]['m']['name'],'Обновление' if root else 'Публикация','Исход неизвестен' if exc.uncertain else 'Повтор',error=str(exc))
        return
    with s.db(path) as c:
        c.execute("UPDATE forum_posts SET state='sent',root=?,ids=?,snapshot=?,pending='{}',updated=?,retry=0,error='' WHERE route=? AND family=?",
                  (root or ids[0],s.dump([*prior_ids,*ids]),s.dump(pending),now(),route,actual_family))
        _record(c,route,family,entries[0]['m']['name'],'Обновление' if root else 'Публикация','Отправлено',ids)
        s.remember(c,'forum:next',time.time()+legacy.settings(c)['delivery_interval'])
        if route!=FAVORITES:
            for e in entries:
                for interest_id in {v[2] for v in e.get('choices',[])}:
                    c.execute("UPDATE notices SET status='Учтено' WHERE lot=? AND interest=? AND status='Ожидает'",(e['d']['lot'],interest_id))


def tick(path):
    with s.db(path) as c:
        cfg=config(c)
        if not cfg.get('chat') or s.meta(c,'notifications:hold',False) or os.getenv('FIGURES_HUB_ALERTS')!='1':
            return False
        job=_plan(c)
        if not job:
            s.remember(c,'forum:bootstrap-done',True)
            return False
        quiet=job[0]=='send' and not job[-1] and ([job[1],job[2]] in s.meta(c,'forum:initial',[]) or not s.meta(c,'forum:bootstrap-done',False))
        if job[0]=='send' and time.time()<s.meta(c,'forum:next',0):
            return False
    kind=job[0]
    if kind=='send':
        _send(path,cfg,job,quiet=quiet)
        return True
    if kind=='topic':
        _,route,title,old,reserved=job
        with _guard:
            with s.db(path) as c:
                if not route_allowed(c,route) or s.meta(c,'notifications:hold',False) or config(c)!=cfg or _plan(c)!=job:return False
            try:
                thread=transport.ensure_topic(cfg['chat'],route,title,old['thread'] if old else None,reserved)
                state='ready';error='';retry=0
            except tg.TelegramError as exc:
                thread=old['thread'] if old else None;state='retry';error=str(exc);retry=time.time()+(exc.retry_after or 120)
            with s.db(path) as c:
                c.execute('INSERT OR REPLACE INTO forum_topics(route,title,thread,state,retry,error) VALUES(?,?,?,?,?,?)',(route,title,thread,state,retry,error))
        return True
    if kind=='orphan':
        _,orphan=job
        pending=json.loads(orphan['pending'])
        with _guard:
            with s.db(path) as c:
                if not route_allowed(c,orphan['route']) or s.meta(c,'notifications:hold',False) or config(c)!=cfg:return False
                excluded=[i for row in c.execute('SELECT ids FROM forum_posts WHERE route=?',(FAVORITES,)) for i in json.loads(row['ids'])]
            ids=None
            try:
                if pending.get('text'):
                    ids=transport.recover(cfg['chat'],orphan['thread'],cfg['bot_id'],pending['text'],pending['started'],before=orphan['removed'],exclude=excluded)
                if ids:
                    transport.delete_posts(cfg['chat'],orphan['thread'],cfg['bot_id'],ids)
            except tg.TelegramError:
                ids=None
            with s.db(path) as c:
                if ids:
                    c.execute('DELETE FROM forum_orphans WHERE id=?',(orphan['id'],))
                else:
                    c.execute('UPDATE forum_orphans SET retry=? WHERE id=?',(time.time()+600,orphan['id']))
        return True
    if kind=='recover':
        _,post,topic=job
        with _guard:
            with s.db(path) as c:
                if not route_allowed(c,post['route']) or s.meta(c,'notifications:hold',False) or config(c)!=cfg:return False
            pending=json.loads(post['pending'])
            ids=None
            try:
                if pending.get('text'):
                    ids=transport.recover(cfg['chat'],topic['thread'],cfg['bot_id'],pending['text'],pending['started'])
            except tg.TelegramError:
                pass
            with s.db(path) as c:
                if ids:
                    previous=json.loads(post['ids'])
                    c.execute("UPDATE forum_posts SET state='sent',root=?,ids=?,snapshot=?,pending='{}',retry=0,error='' WHERE route=? AND family=?",
                              (post['root'] or ids[0],s.dump([*previous,*ids]),s.dump(pending['snapshot']),post['route'],post['family']))
                    _record(c,post['route'],post['family'],'Публикация','Сверка','Отправлено',ids)
                else:
                    c.execute("UPDATE forum_posts SET retry=?,error='Исход неизвестен; нужна проверка Telegram.' WHERE route=? AND family=?",(time.time()+600,post['route'],post['family']))
        return True
    if kind in ('delete','delete-known'):
        with _guard:
            _,post,topic=job
            if not topic or not topic['thread']:
                return False
            with s.db(path) as c:
                if not route_allowed(c,post['route']) or s.meta(c,'notifications:hold',False) or config(c)!=cfg:return False
                latest=c.execute('SELECT * FROM forum_posts WHERE route=? AND family=?',(FAVORITES,post['family'])).fetchone()
                if not latest or latest['root']!=post['root'] or latest['state']!=post['state']:
                    return False
                post=dict(latest)
                _,desired=inventory(c)
                if post['state']!='delete_pending' and (FAVORITES,families.resolve(c,post['family'])) in desired:
                    return False
                if kind=='delete':
                    c.execute("UPDATE forum_posts SET state='deleting' WHERE route=? AND family=?",(FAVORITES,post['family']))
            try:
                transport.delete_posts(cfg['chat'],topic['thread'],cfg['bot_id'],json.loads(post['ids']))
                state='deleted';error='';retry=0
            except tg.TelegramError as exc:
                state='unknown' if kind=='delete-known' else 'delete_pending';error=str(exc);retry=time.time()+(exc.retry_after or 120)
            with s.db(path) as c:
                c.execute('UPDATE forum_posts SET state=?,retry=?,error=?,updated=? WHERE route=? AND family=?',(state,retry,error,now(),FAVORITES,post['family']))
                if kind=='delete-known' and not error:
                    c.execute('INSERT INTO forum_orphans(route,family,thread,pending,removed,retry) VALUES(?,?,?,?,?,?)',(FAVORITES,post['family'],topic['thread'],post['pending'],now(),time.time()+60))
                    c.execute("UPDATE forum_posts SET ids='[]',root=NULL,pending='{}' WHERE route=? AND family=?",(FAVORITES,post['family']))
                _record(c,FAVORITES,post['family'],'Избранное','Удаление','Удалено' if state=='deleted' or kind=='delete-known' and not error else 'Повтор',error=error)
            return True
    _,route,topic=job
    with _guard:
        with s.db(path) as c:
            if config(c)!=cfg or s.meta(c,'notifications:hold',False) or _plan(c)!=job:
                return False
        try:
            transport.close_topic(cfg['chat'],topic['thread'])
        except tg.TelegramError as exc:
            with s.db(path) as c:
                c.execute('UPDATE forum_topics SET retry=?,error=? WHERE route=?',(time.time()+(exc.retry_after or 120),str(exc),route))
            return False
        with s.db(path) as c:
            c.execute("UPDATE forum_topics SET state='closed',error='' WHERE route=?",(route,))
            _record(c,route,'',topic['title'],'Закрытие темы','Тема закрыта')
    return True


def link(chat,message,topic=None):
    if not chat or not message:
        return ''
    if str(chat).startswith('-100'):
        return 'https://t.me/c/'+str(chat)[4:]+'/'+(str(topic)+'/' if topic else '')+str(message)
    return ''


def report_routes(c,*,category_links=None):
    topics,desired=inventory(c,category_links=category_links)
    return topics,{k for k,v in desired.items() if k[0]==FAVORITES or _eligible(v)}


def report(c,*,routing=None):
    cfg=config(c)
    if not cfg:
        return None
    topics,eligible=routing if routing is not None else report_routes(c)
    posts=_post_index(c)
    rows=[]
    for row in c.execute('SELECT * FROM forum_topics ORDER BY title'):
        route=row['route'];count=sum(k[0]==route for k in eligible)
        sent=sum(k[0]==route and (post:=posts.get(k)) is not None and bool(post['root']) and post['state']!='deleted' for k in eligible)
        rows.append(dict(route=route,title=row['title'],state=row['state'],error=row['error'],total=count,sent=sent,url=link(cfg['chat'],row['thread'])))
    events=[]
    for event in c.execute('''SELECT e.*,t.title topic,t.thread FROM forum_events e LEFT JOIN forum_topics t ON t.route=e.route ORDER BY e.id DESC LIMIT 100'''):
        ids=json.loads(event['ids'])
        events.append(dict(title=event['title'],source=event['topic'] or event['route'],status=event['state'],at=event['created'],card=event['family'],telegram=link(cfg['chat'],ids[0],event['thread']) if ids else '',error=event['error']))
    pending=sum(1 for key in eligible if not (post:=posts.get(key)) or not post['root'] or post['state']=='deleted')
    interests,owners,_=routes(c)
    topic_by_route={r['route']:r for r in rows}
    bindings={str(q['id']):dict(title=topics[owners[q['id']]],url=topic_by_route.get(owners[q['id']],{}).get('url','')) for q in interests}
    import reposts
    active_rows='WHERE dismissed=0' if reposts.available(c) else 'WHERE 1'
    inbox=[dict(r) for r in c.execute(f'SELECT state,count(*) count FROM forum_inbox {active_rows} GROUP BY state')]
    reviews=[dict(id=r['id'],url=r['url'] or link(cfg.get('inbox'),r['id']),state=r['state'],error=r['error']) for r in c.execute(f"SELECT id,url,state,error FROM forum_inbox {active_rows} AND state<>'Добавлено' ORDER BY id DESC LIMIT 30")]
    return dict(title='Figures Hub',url=link(cfg['chat'],1),invite=cfg.get('invite',''),intake=bool(cfg.get('inbox')),topics=rows,pending=pending,events=events,inbox=inbox,reviews=reviews,bindings=bindings)
