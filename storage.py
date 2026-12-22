"""One SQLite file per profile. Atomic changes and persistent pending work."""
from contextlib import contextmanager
import json
import sqlite3
import albums
import edition_checks

from domain import now, accepts, score, Item, digest, since, edition_key, norm, price_fields

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS records(
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_kind ON records(kind,id);
CREATE TABLE IF NOT EXISTS editions(
 key TEXT PRIMARY KEY, favorite INTEGER DEFAULT 0, manual INTEGER DEFAULT 0,
 note TEXT DEFAULT '', created TEXT);
CREATE TABLE IF NOT EXISTS listings(
 lot TEXT PRIMARY KEY, edition TEXT, value TEXT, checked TEXT);
CREATE INDEX IF NOT EXISTS by_edition ON listings(edition);
CREATE TABLE IF NOT EXISTS albums(
 lot TEXT PRIMARY KEY, files TEXT DEFAULT '[]', caption TEXT DEFAULT '', retry REAL);
CREATE INDEX IF NOT EXISTS by_album_retry ON albums(retry);
CREATE TABLE IF NOT EXISTS price_events(
 id INTEGER PRIMARY KEY, lot TEXT NOT NULL, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS changes_by_lot ON price_events(lot,id DESC);
CREATE TABLE IF NOT EXISTS matches(
 interest INTEGER, lot TEXT, rank REAL, PRIMARY KEY(interest,lot));
CREATE TABLE IF NOT EXISTS notices(
 id INTEGER PRIMARY KEY, interest INTEGER, lot TEXT, signature TEXT, value TEXT,
 status TEXT, created TEXT, UNIQUE(interest,lot,signature));
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT);
"""


def dump(d):
    return json.dumps(d,ensure_ascii=False,allow_nan=False)


@contextmanager
def db(path):
    con=sqlite3.connect(path, timeout=10)
    con.row_factory=sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()
    finally:
        con.close()


def setup(path):
    with db(path) as c:
        c.executescript(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        _upgrade_listings(c)
        if not meta(c,'photo-queue-v1'):
            for row in c.execute("SELECT lot,json_extract(value,'$.url') FROM listings").fetchall():
                if albums.POST.fullmatch(row[1] or ''):
                    c.execute('INSERT OR IGNORE INTO albums(lot,retry) VALUES(?,0)',(row[0],))
            remember(c,'photo-queue-v1',True)
        c.execute("UPDATE notices SET status='Исход неизвестен' WHERE status='Отправка'")
        import budget
        budget.ensure(c)
        c.execute("UPDATE calls SET state='Прервано' WHERE state='В работе'")
        for job in rows(c,"jobs"):
            if job['state']=='В работе':
                if job.get('mode')=='feed' and job.get('posts'):
                    save(c,'jobs',dict(job,state='В очереди'))
                else:
                    save(c,"jobs",dict(job,state="Прервано",gaps=["После перезапуска повторите задачу вручную."]))


def get(c,kind,key):
    row=c.execute("SELECT value FROM records WHERE kind=? AND id=?",(kind,key)).fetchone()
    if not row:
        raise LookupError("Запись уже недоступна")
    return dict(json.loads(row[0]),id=key)


def rows(c,kind,limit=-1):
    rs=c.execute("SELECT id,value FROM records WHERE kind=? ORDER BY id DESC LIMIT ?",(kind,limit))
    return [dict(json.loads(r[1]),id=r[0]) for r in rs]


def save(c,kind,d):
    if d.get('id'):
        if not c.execute("UPDATE records SET value=? WHERE kind=? AND id=?",(dump(d),kind,d['id'])).rowcount:
            raise LookupError("Запись не найдена")
        return d['id']
    return c.execute("INSERT INTO records(kind,value) VALUES(?,?)",(kind,dump(d))).lastrowid


def meta(c,key,default=None):
    row=c.execute("SELECT value FROM metadata WHERE key=?",(key,)).fetchone()
    return json.loads(row[0]) if row else default


def remember(c,key,value):
    c.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)",(key,dump(value)))


def enqueue(c,kind,obj,mode="initial"):
    target=get(c,kind,obj)
    for previous in rows(c,'jobs'):
        if (previous['target']==obj and previous['state'] in ('В очереди','В работе') and
            previous.get('revision')==target['revision'] and previous['mode']!='feed'):
            return previous['id']
    return save(c,'jobs',dict(kind=kind,target=obj,label=target.get('name') or target['query'],
                revision=target['revision'],mode=mode,state='В очереди',created=now(),gaps=[]))


_QUOTE_FIELDS = ("status", "price", "currency", "rate", "fee", "shipping", "deposit",
                 "total", "condition", "defects")


def signature(d):
    fields=[d.get(k) for k in _QUOTE_FIELDS]
    if d.get('total') is None and d.get('total_range'):
        fields.append(d['total_range'])
    return digest(*fields)


def _event(c,d,checked):
    event = {k:d.get(k) for k in _QUOTE_FIELDS}
    event['total_range']=d.get('total_range')
    event.update(checked=checked, price_confidence=d['price_confidence'])
    c.execute("INSERT INTO price_events(lot,value) VALUES(?,?)",(d["lot"],dump(event)))


def _upgrade_listings(c):
    """Seed existing quotes once, preserving IDs referenced by notes and searches."""
    for row in c.execute("""SELECT value,checked FROM listings l WHERE NOT EXISTS
            (SELECT 1 FROM price_events p WHERE p.lot=l.lot)""").fetchall():
        d=json.loads(row["value"])
        d.update(price_fields(d))
        _event(c,d,row["checked"])
        c.execute("UPDATE listings SET value=? WHERE lot=?",(dump(d),d['lot']))
        new_key=edition_key(d)
        if new_key!=d["key"]:
            alias="edition:"+new_key
            previous=meta(c,alias,d["key"])
            # Never pick an arbitrary winner among conflicting legacy records.
            remember(c,alias,previous if previous==d["key"] else None)
    if not meta(c,'multilingual-v2'):
        reconcile(c)
        remember(c,'multilingual-v2',True)


def reconcile(c):
    """Fold exact old aliases without losing per-offer IDs, notes or price history."""
    identities={}
    for row in c.execute("SELECT value FROM listings ORDER BY rowid").fetchall():
        d=json.loads(row[0])
        canonical=edition_key(d)
        key=identities.setdefault(canonical,d['key'])
        if key!=canonical:
            remember(c,'edition:'+canonical,key)
        if d['key']==key:
            continue
        previous=c.execute("SELECT * FROM editions WHERE key=?",(d['key'],)).fetchone()
        current=c.execute("SELECT * FROM editions WHERE key=?",(key,)).fetchone()
        notes='\n'.join(dict.fromkeys(x for x in (current['note'],previous['note']) if x))
        c.execute('UPDATE editions SET favorite=max(favorite,?), manual=max(manual,?), note=? WHERE key=?',
                  (previous['favorite'],previous['manual'],notes,key))
        d['key']=key
        remember(c,'lot:'+digest(key,d['url'],norm(d['vendor'])),d['lot'])
        c.execute('UPDATE listings SET edition=?,value=? WHERE lot=?',(key,dump(d),d['lot']))


def history(c,lot,limit=100):
    return [json.loads(row[0]) for row in c.execute(
        "SELECT value FROM price_events WHERE lot=? ORDER BY id DESC LIMIT ?",(lot,limit))]


def _update_confidence(c,lot,level):
    c.execute("""UPDATE price_events SET value=json_set(value,'$.price_confidence',?)
                 WHERE id=(SELECT max(id) FROM price_events WHERE lot=?)""",(level,lot))


def set_price_verified(c,lot,verified=True):
    row=c.execute("SELECT value FROM listings WHERE lot=?",(lot,)).fetchone()
    if not row:
        raise LookupError("Предложение не найдено")
    d=json.loads(row[0])
    d.update(price_fields(d,verified))
    if verified and d['price_confidence']!='confirmed':
        raise ValueError("Нужны все расходы и подтверждение расчёта")
    c.execute("UPDATE listings SET value=? WHERE lot=?",(dump(d),lot))
    _update_confidence(c,lot,d['price_confidence'])


def preserve_parcel(c,d,old=None):
    if old is None:
        previous=c.execute("SELECT value FROM listings WHERE lot=?",(d['lot'],)).fetchone()
        old=json.loads(previous[0]) if previous else {}
    if old.get('parcel_locked') and not d.get('parcel_locked'):
        from stores import reprice_item
        fields={k:old.get(k) for k in ('weight_kg','volume_weight_kg','dimensions_cm','parcel_evidence','parcel_locked')}
        return reprice_item(dict(d,**fields),rows(c,'shops'))
    return d


def store_item(c,d):
    previous=c.execute("SELECT value FROM listings WHERE lot=?",(d['lot'],)).fetchone()
    old=json.loads(previous[0]) if previous else {}
    d=preserve_parcel(c,d,old)
    if old.get('model_family') and not d.get('model_family'):
        d=dict(d,model_family=old['model_family'])
    if old.get('photo_scope')=='shared':
        d=dict(d,photo_scope='shared')
    changed=not old or signature(old)!=signature(d)
    verified=(not changed and old.get('price_confidence')=='confirmed'
              and d.get('evidence')==old.get('evidence'))
    d=dict(d,**price_fields(d,verified))
    checked=now()
    if changed:
        _event(c,d,checked)
        if previous:
            c.execute("UPDATE notices SET status='Устарело' WHERE lot=? AND status='Ожидает'",(d['lot'],))
            # Another interest can update a shared lot while its former price
            # still passes the budget of an unrelated, stricter subscription.
            for row in c.execute("""SELECT m.interest,r.value FROM matches m JOIN records r
                    ON m.interest=r.id WHERE m.lot=? AND r.kind='interests'""",(d['lot'],)).fetchall():
                q=dict(json.loads(row['value']),id=row['interest'])
                if not accepts(q,d):
                    _unlink(c,q,d)
    elif old.get('price_confidence')!=d['price_confidence']:
        _update_confidence(c,d['lot'],d['price_confidence'])
    c.execute("INSERT OR IGNORE INTO editions(key,created) VALUES(?,?)",(d['key'],checked))
    c.execute("INSERT OR REPLACE INTO listings VALUES(?,?,?,?)",(d['lot'],d['key'],dump(d),checked))
    if albums.POST.fullmatch(d['url']):
        c.execute("INSERT OR IGNORE INTO albums(lot,retry) VALUES(?,0)",(d['lot'],))


def remember_interest(c,q,d,rank,live=False,*,local=False):
    # Reassigning an existing listing must not advance its last external check.
    if not local:
        store_item(c,d)
    c.execute("INSERT OR REPLACE INTO matches VALUES(?,?,?)",(q['id'],d['lot'],rank))
    _notice(c,q,d,live)


def _unlink(c,q,d):
    from discovery import retain_match
    retain_match(c,q,d)
    c.execute('DELETE FROM matches WHERE interest=? AND lot=?',(q['id'],d['lot']))
    # Keep a silent out-of-budget observation so returning to exactly the old
    # price is still a new event. Nothing here authorises a notification.
    _notice(c,q,d,False)


def _notice(c,q,d,live):
    if q['notify']:
        previous=c.execute("SELECT id,value FROM notices WHERE interest=? AND lot=? ORDER BY id DESC LIMIT 1",
                           (q['id'],d['lot'])).fetchone()
        if previous and signature(json.loads(previous['value']))==signature(d):
            return
        sig=digest(previous['id'] if previous else 0,signature(d))
        old=json.loads(previous['value']) if previous else None
        events={'new'} if not old or old['status']=='archive' else {'change'}
        if d['status'] in ('stock','preorder') and (not old or old['status']!=d['status']):
            events.add(d['status'])
        if old and (old['total'],old['price'])!=(d['total'],d['price']):
            events.add('price')
            if d['total'] is not None and old['total'] is not None and d['total']<old['total']:
                events.add('drop')
        allowed=not q.get('alerts') or bool(events.intersection(q['alerts']))
        status="Ожидает" if live and allowed and d['status']!='archive' else "База"
        c.execute("INSERT OR IGNORE INTO notices(interest,lot,signature,value,status,created) VALUES(?,?,?,?,?,?)",
                  (q['id'],d['lot'],sig,dump(d),status,now()))


def refresh_links(c,q):
    c.execute("DELETE FROM matches WHERE interest=?",(q['id'],))
    for row in c.execute("SELECT value FROM listings").fetchall():
        d=json.loads(row[0])
        rank=score(q,d)
        if rank and accepts(q,d) and within(q,d):
            remember_interest(c,q,d,rank,local=True)


def refresh_listing_links(c,d):
    """Only re-evaluate the lot whose costs changed. Preserve prior semantic links."""
    existing={r['interest']:r['rank'] for r in c.execute('SELECT interest,rank FROM matches WHERE lot=?',(d['lot'],))}
    for q in rows(c,'interests'):
        if q.get('paused'):
            continue
        rank=existing.get(q['id']) or score(q,d)
        if rank and accepts(q,d) and within(q,d):
            remember_interest(c,q,d,rank,local=True)
        elif q['id'] in existing:
            _unlink(c,q,d)


def move_listing(c,lot,target):
    """Owner-confirmed association; keep offer ID, photos, match links, and price history."""
    row=c.execute('SELECT edition,value FROM listings WHERE lot=?',(lot,)).fetchone()
    if not row:
        raise LookupError()
    old_key=row['edition']
    d=json.loads(row['value'])
    original=digest(edition_key(d),d['url'],norm(d['vendor']))
    count=c.execute('SELECT count(*) FROM listings WHERE edition=?',(old_key,)).fetchone()[0]
    old=c.execute('SELECT favorite,manual,note FROM editions WHERE key=?',(old_key,)).fetchone()
    if target==old_key:
        return old_key
    if not target:
        if count<2:
            raise ValueError('В карточке уже одно предложение.')
        target=digest('manual edition',lot,now())
        c.execute('INSERT INTO editions(key,favorite,manual,note,created) VALUES(?,?,?,?,?)',
                  (target,old['favorite'],old['manual'],'',now()))
    elif not c.execute('SELECT 1 FROM editions WHERE key=?',(target,)).fetchone():
        raise LookupError()
    if count==1:
        current=c.execute('SELECT favorite,manual,note FROM editions WHERE key=?',(target,)).fetchone()
        note='\n'.join(dict.fromkeys(v for v in (current['note'],old['note']) if v))
        c.execute('UPDATE editions SET favorite=?,manual=?,note=? WHERE key=?',
                  (max(current['favorite'],old['favorite']),max(current['manual'],old['manual']),note[:1200],target))
    d.update(key=target,matched_by='Связь подтверждена вручную')
    c.execute('UPDATE listings SET edition=?,value=? WHERE lot=?',(target,dump(d),lot))
    remember(c,'manual-edition:'+original,dict(key=target,lot=lot))
    remember(c,'manual-edition:'+lot,dict(key=target,lot=lot))
    return target


def within(q,d):
    start=since(q['months'])
    return bool(not start or not d.get('date') or d['date']>=start or
                (d['status']=='archive' and not d['price']))


def transfer(c,kind,query,items,*,semantic=False,live=False,update_tracked=False):
    """Unrelated items are discarded before any write. Searches store only snapshots."""
    hits={}
    rejected=0
    normalized=[]
    for item in items:
        try:
            d=Item.model_validate(item).normalized()
        except ValueError:
            rejected+=1
            continue
        normalized.append((item,d))
    annotate_source_photos([d for _,d in normalized])
    for item,d in normalized:
        edition_checks.resolve(c,d, list(hits.values())+query.get('results',[]) if kind=='searches' else ())
        d=preserve_parcel(c,d)
        rank=score(query,d,semantic and not (item.get('_structured') or item.get('_catalog')))
        if not rank or not accepts(query,d) or not within(query,d):
            # A changed tracked lot must not keep yesterday's lower quote.
            if (live or update_tracked) and kind=='interests' and rank and c.execute(
                    'SELECT 1 FROM listings WHERE lot=?',(d['lot'],)).fetchone():
                store_item(c,d)
                _unlink(c,query,d)
                hits.pop(d['lot'],None)
            continue
        hits[d['lot']]=dict(d,rank=rank)
        if kind=='interests':
            remember_interest(c,query,d,rank,live)
    return list(hits.values()),rejected


def annotate_source_photos(items):
    """A multi-edition publication's album is shared until attribution is confirmed."""
    publications={}
    for d in items:
        if d.get('url'):
            publications.setdefault(d['url'],set()).add((d['key'],d.get('variant'),d.get('jan'),d.get('height_cm')))
    for d in items:
        if len(publications.get(d.get('url'),()))>1:
            d['photo_scope']='shared'
        if d.get('photo_scope')=='shared':
            d['shared_photo_count']=len(d.get('photos',[])) or d.get('source_photo_count',0)
    return items


def library(c):
    links={}
    for m in c.execute('SELECT * FROM matches'):
        links.setdefault(m['lot'],{})[m['interest']]=m['rank']
    grouped={}
    for r in c.execute("""SELECT e.*,l.value,l.checked,a.files,a.caption FROM listings l
            JOIN editions e ON e.key=l.edition LEFT JOIN albums a ON a.lot=l.lot ORDER BY e.rowid DESC"""):
        group=grouped.setdefault(r['key'],dict(key=r['key'],favorite=bool(r['favorite']),
          manual=bool(r['manual']),note=r['note'],all=[],matches=set(),offers=[],rank=0))
        d=dict(json.loads(r['value']),checked=r['checked'])
        d['jan']=edition_checks.barcode(d)
        d['version']=digest(signature(d),d['evidence'])
        edition_checks.annotate(d)
        d['photos']=['/api/media/'+name for name in json.loads(r['files'] or '[]')]
        d['photo_caption']=r['caption'] or ''
        d['history']=history(c,d['lot'],limit=10)
        d['history_count']=len(d['history']) if len(d['history'])<10 else c.execute(
            "SELECT count(*) FROM price_events WHERE lot=?",(d['lot'],)).fetchone()[0]
        matched=links.get(d['lot'],{})
        d['matches']=list(matched)
        group['matches'].update(matched)
        group['all'].append(d)
        if matched or group['manual'] or group['favorite']:
            group['offers'].append(d)
            group['rank']=max(group['rank'],max(matched.values(),default=0))
    annotate_source_photos([d for g in grouped.values() for d in g['all']])
    for g in grouped.values():
        for d in g['all']:
            if d.get('photo_scope')!='shared':
                continue
            files=d['photos']
            if not files:
                continue
            d['album_version']=digest(*files)
            selected=meta(c,'photo-assignment:'+d['lot'],[])
            if selected:
                confirmed=[v for v in files if v in selected]
                if confirmed:
                    d['photo_scope']='assigned'
                    d['shared_photos']=files
                    d['photos']=confirmed
    for g in grouped.values():
        g['archived']=not (g['favorite'] or g['manual'] or g['matches'])
        if not g['offers']:
            g['offers']=g['all']
        del g['all']
        g['matches']=sorted(g['matches'])
    return list(grouped.values())


def assign_photos(c,lot,version,positions):
    row=c.execute('SELECT files FROM albums WHERE lot=?',(lot,)).fetchone()
    if not row:
        raise ValueError('Альбом отсутствует.')
    photos=['/api/media/'+v for v in json.loads(row['files'])]
    if version!=digest(*photos):
        raise ValueError('Альбом изменился. Откройте карточку заново.')
    if any(n<1 or n>len(photos) for n in positions):
        raise ValueError('Номер снимка вне альбома.')
    remember(c,'photo-assignment:'+lot,[photos[n-1] for n in sorted(set(positions))])
