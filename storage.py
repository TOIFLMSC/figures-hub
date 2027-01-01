"""One SQLite file per profile. Atomic changes and persistent pending work."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import json
import re
import sqlite3
import albums
import edition_checks
import families
import sale_policy

from domain import now, accepts, score, Item, digest, since, edition_key, norm, price_fields, preorder_bonus, dispatch_origin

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
CREATE INDEX IF NOT EXISTS by_listing_url ON listings(json_extract(value,'$.url'));
CREATE INDEX IF NOT EXISTS listing_url_nocase ON listings(json_extract(value,'$.url') COLLATE NOCASE);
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


# An authenticated remote window can expire while a transaction is running.
commit_guard = ContextVar("commit_guard", default=None)
repost_jobs_allowed = ContextVar("repost_jobs_allowed", default=True)


class _Connection(sqlite3.Connection):
    """Resolve a forwarded post only once all its offers are visible together."""
    stored_posts=None


@contextmanager
def db(path,*,read_only=False,timeout=10):
    if read_only:
        path=Path(path).resolve().as_uri()+"?mode=ro"
    con=sqlite3.connect(path, timeout=timeout, uri=read_only, factory=_Connection)
    con.row_factory=sqlite3.Row
    try:
        if read_only:
            con.execute("PRAGMA query_only=ON")
            con.execute("BEGIN")
        else:
            con.execute("BEGIN IMMEDIATE")
        yield con
        if con.stored_posts:
            import reposts
            for item in list(con.stored_posts.values()):
                reposts.on_store(con,item)
        guard = commit_guard.get()
        if not read_only and guard is not None and not guard():
            raise PermissionError("Window expired")
        con.commit()
    finally:
        con.close()


def setup(path):
    with db(path) as c:
        c.executescript(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        _upgrade_listings(c)
        families.setup(c)
        import identity_merge
        identity_merge.setup(c)
        import my_collection
        my_collection.setup(c)
        import notifications
        notifications.setup(c)
        import forum
        forum.setup(c)
        import forum_actions
        forum_actions.setup(c)
        revalidate_character_links(c)
        c.execute("UPDATE notices SET status='Ожидает' WHERE status='Подготовка альбома'")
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
        import reposts
        reposts.rekey(c,previous['key'],d)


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


def offer_bonus(c,d):
    confirmed=meta(c,'preorder-bonus:'+d['lot']) if d.get('lot') else None
    return _offer_bonus(d,confirmed)


def _offer_bonus(d,confirmed):
    if confirmed and confirmed['url']==d['url'] and confirmed['date']==d.get('date'):
        if (confirmed['fingerprint'] or '')==(d.get('source_fingerprint') or ''):
            return confirmed['bonus']
    return preorder_bonus(d)


def confirm_preorder_bonus(c,lot,bonus):
    """Annotate the exact source reviewed by the owner; keep it across reimports."""
    row=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
    if not row or not bonus.strip() or len(bonus)>300:
        raise ValueError('Некорректное предложение или подарок')
    d=json.loads(row[0])
    bonus=bonus.strip()
    remember(c,'preorder-bonus:'+lot,dict(url=d['url'],date=d.get('date'),fingerprint=d.get('source_fingerprint'),bonus=bonus,confirmed=now()))
    d['preorder_bonus']=bonus
    c.execute('UPDATE listings SET value=? WHERE lot=?',(dump(d),lot))


def owner_gallery_order(c,d):
    """Keep owner-selected covers and shared frames ordered on subsequent imports."""
    selection=meta(c,'owner-gallery-order:'+d['lot'],{})
    if not selection or selection.get('url')!=d.get('url'):return d
    urls=list(dict.fromkeys(d.get('gallery_urls',[])))
    if not urls:return d
    shared=set(selection['shared'])
    ordered=[u for u in urls if u not in shared]+[u for u in urls if u in shared]
    cover=selection['cover']
    if cover in ordered:ordered.remove(cover);ordered.insert(0,cover)
    cache=d.get('gallery_cache',{})
    return dict(d,image=ordered[0],gallery_urls=ordered,gallery_cache={u:cache[u] for u in ordered if u in cache})


def source_quote(c,d):
    """Apply a checked quote only to the same seller post revision and edition."""
    fingerprint=d.get('source_fingerprint')
    if not fingerprint:return d
    country=dispatch_origin(d)
    fields=(d['url'],fingerprint,norm(d.get('variant') or ''))
    quote=meta(c,'source-quote:'+digest(*fields,country)) if country else None
    if not quote:
        quote=meta(c,'source-quote:'+digest(*fields))
        if country and dispatch_origin(dict(variant=d.get('variant')))!=country and (quote or {}).get('country')!=country:
            return d
    if not quote or quote['currency']!=d.get('currency'):return d
    result=dict(d,price=quote['price'],deposit=quote.get('deposit'))
    if result['price']!=d.get('price') or quote.get('published_only'):
        result.update(total=None,total_range=None)
    if quote.get('published_only'):
        result.update(rate=None,fee=None,shipping=None)
    return dict(result,**price_fields(result))


def post_identity_reviews(c):
    """Pending conflicts are kept outside the visible offer inventory."""
    return [json.loads(row[0]) for row in c.execute(
        "SELECT value FROM metadata WHERE key GLOB 'post-identity-review:*' ORDER BY key")]


def _post_identity_review(c, d):
    key = 'post-identity-review:' + digest(d['url'], d.get('source_fingerprint'))
    pending = meta(c, key, {})
    candidates = pending.get('candidates', [])
    if d not in candidates:
        candidates.append(d)
    existing = [r[0] for r in c.execute(
        "SELECT lot FROM listings WHERE json_extract(value,'$.url')=? ORDER BY lot", (d['url'],))]
    remember(c, key, dict(url=d['url'], source_fingerprint=d.get('source_fingerprint'),
                          reason=d['identity_issue'], candidates=candidates, existing_lots=existing))


def _preserve_post_observation(d, old):
    """Fill only missing observations of the same seller position and revision."""
    if (not d.get('source_fingerprint') or not d.get('shop_id')
            or any(d.get(k) != old.get(k) for k in ('url', 'shop_id', 'variant'))
            or dispatch_origin(d) != dispatch_origin(old)):
        return
    if not d.get('source_url') and old.get('source_url'):
        d['source_url'] = old['source_url']
    if d['source_fingerprint'] != old.get('source_fingerprint'):
        return
    if not d.get('date') and old.get('date'):
        d['date'] = old['date']
    urls = d.get('gallery_urls') or []
    count = d.get('source_photo_count') or 0
    if not count or len(urls) < count:
        previous = old.get('gallery_urls') or []
        if previous:
            d['gallery_urls'] = list(dict.fromkeys([*previous, *urls]))
            d['gallery_source'] = old.get('gallery_source', '')
            d['image'] = old.get('image', '') or d.get('image', '')
        if not count:
            d['source_photo_count'] = old.get('source_photo_count') or 0


def _registered_vendor(c, d):
    """Only a current shop name on its active source can replace a seller label."""
    from tariffs import item_sources
    try:
        shop = get(c, 'shops', d['shop_id'])
    except LookupError:
        return False
    sources = item_sources(d)
    return (norm(shop['name']) == norm(d.get('vendor', ''))
            and any(source['role'] not in ('Правила', 'Отзывы') and source['url'].lower() in sources
                    for source in shop['sources']))


def _raw_route_conflict(d):
    raw = d.get('raw_costs') or {}
    if not raw:
        return False
    if raw.keys() - {'rate', 'fee', 'shipping', 'evidence'}:
        return True
    evidence = raw.get('evidence') or ''
    if not isinstance(evidence, str):
        return True
    origin = dispatch_origin(dict(evidence=evidence))
    return bool(origin and origin != dispatch_origin(d))


def _observed_quote(c, d, old):
    """Only an exact repeat of a system-archived publication may restore its status."""
    if old.get('status') != 'archive' or d.get('status') == 'archive':
        return old
    marker = meta(c, 'unavailable-post:' + old['lot'], {})
    if marker.get('archive') != digest(dump(old)):
        return old
    original = dict(old, status=marker['status'], evidence=marker['evidence'])
    fields = ('url', 'source_url', 'source_fingerprint', 'shop_id', 'vendor', 'name', 'character',
              'franchise', 'maker', 'scale', 'height_cm', 'variant', 'model_family', 'jan', 'date',
              'price', 'currency', 'deposit', 'status', 'condition', 'production', 'evidence', 'tags',
              'source_photo_count', 'gallery_urls', 'raw_costs', 'rate', 'fee', 'shipping', 'defects',
              'expected_by', 'deadline', 'released_on', 'preorder_bonus', 'nsfw', 'nsfw_status', 'nsfw_reason')
    if all(d.get(k) == original.get(k) for k in fields):
        return original
    return old


def _route_conflict(c, d, old):
    """Check the actual destination lot, including incomplete seller readings."""
    import nsfw_policy
    if not old or not (dispatch_origin(d) or dispatch_origin(old)):
        return False
    if (not d.get('shop_id') or not d.get('source_fingerprint') or not dispatch_origin(d)
            or any(d.get(k) != old.get(k) for k in ('url', 'shop_id', 'variant'))
            or dispatch_origin(d) != dispatch_origin(old)
            or nsfw_policy.identity(d) != nsfw_policy.identity(old)):
        return True
    if norm(d.get('vendor', '')) != norm(old.get('vendor', '')) and not _registered_vendor(c, d):
        return True
    if d.get('source_url') and old.get('source_url') and d['source_url'] != old['source_url']:
        return True
    if old.get('status') == 'archive' and d.get('status') != 'archive':
        return True
    return (d.get('price') is None and old.get('price') is not None
            or edition_checks.single_post_disagreement(d, old))


def _prepare_offer(c, d, hits):
    """Select a route once, then check its resolved lot before any overwrite."""
    import nsfw_policy
    if _raw_route_conflict(d):
        d.update(identity_ambiguous=True, identity_issue='Исходные условия доставки противоречат предложению.')
        return
    if d.get('source_replaced') or d.get('source_superseded'):
        previous = c.execute('SELECT value FROM listings WHERE lot=?', (d['lot'],)).fetchone()
        return json.loads(previous[0]) if previous else {}
    route = dispatch_origin(d)
    if route or (not d.get('variant') and sale_policy.social(d)):
        rows = [json.loads(row[0]) for row in c.execute(
            """SELECT value FROM listings WHERE json_extract(value,'$.url')=?
               AND NOT coalesce(json_extract(value,'$.source_replaced'),0)
               AND NOT coalesce(json_extract(value,'$.source_disabled'),0)
               AND NOT coalesce(json_extract(value,'$.source_superseded'),0)""", (d['url'],))]
        if d.get('source_fingerprint') and d.get('shop_id'):
            edition_checks.resolve_single_post(c, d, [_observed_quote(c, d, old) for old in rows])
            if d.get('identity_issue'):
                return
        # A bare name is not enough to reuse a quote when a route or paid
        # variant was omitted, even if the nominal lot is still available.
        base = nsfw_policy.identity(dict(d, variant=''))
        peers = [old for old in rows if dispatch_origin(old)
                 and nsfw_policy.identity(dict(old, variant='')) == base]
        if peers:
            if (not route or not d.get('source_fingerprint') or not d.get('shop_id')
                    or any(old.get('shop_id') != d['shop_id'] for old in peers)
                    or (not d.get('variant') and any(old.get('variant') for old in peers))):
                d.update(identity_ambiguous=True, identity_issue='Не подтверждены продавец, редакция или маршрут поставки.')
                return
            matches = [old for old in peers if old.get('variant') == d.get('variant')
                       and dispatch_origin(old) == route]
            if len(matches) > 1:
                d.update(identity_ambiguous=True, identity_issue='Для маршрута найдено несколько предложений.')
                return
            if matches:
                d.update(key=matches[0]['key'], lot=matches[0]['lot'])
            elif d.get('variant') and any(old['lot'] == d['lot'] for old in peers):
                edition_checks.resolve(c, d)
    retain_route_lot(c, d, hits)
    previous = c.execute('SELECT value FROM listings WHERE lot=?', (d['lot'],)).fetchone()
    old = json.loads(previous[0]) if previous else hits.get(d['lot'], {})
    observed = _observed_quote(c, d, old)
    if old and old.get('lot') == d['lot'] and edition_checks.single_post_disagreement(d, observed):
        d.update(identity_ambiguous=True, identity_issue='Различаются условия, артикул или возрастные сведения публикации.')
        return
    if _route_conflict(c, d, observed):
        d.update(identity_ambiguous=True, identity_issue='Условия или привязка маршрута отличаются от сохранённого предложения.')
        return
    _preserve_post_observation(d, old)
    return old


def store_item(c,d):
    old = _prepare_offer(c, d, {})
    if d.get('identity_issue'):
        raise ValueError(d['identity_issue'])
    _write_listing(c, source_quote(c,d), old)


def _current_listing(c, old):
    row = c.execute('SELECT edition,value FROM listings WHERE lot=?', (old['lot'],)).fetchone()
    if not row or row['edition'] != old['key'] or json.loads(row['value']) != old:
        raise ValueError('Сохранённое предложение изменилось. Обновите карточку.')


def store_repriced(c, old, revised, *, parcel=False):
    """Apply only tariff and parcel changes to the exact saved quote."""
    _current_listing(c, old)
    allowed = {'rate', 'fee', 'shipping', 'raw_costs', 'total', 'total_range',
               'price_confidence', 'missing_costs', 'evidence'}
    if parcel:
        allowed.update(('weight_kg', 'volume_weight_kg', 'dimensions_cm', 'parcel_evidence', 'parcel_locked'))
    else:
        import stores
        expected = stores.prepare(dict(old, shop_id=None), rows(c, 'shops')).get('shop_id')
        if revised.get('shop_id') != expected:
            raise ValueError('Изменилось соответствие предложения магазину.')
        allowed.add('shop_id')
    if any(old.get(k) != revised.get(k) for k in old.keys() - allowed):
        raise ValueError('При пересчёте изменились условия предложения.')
    d = dict(old, **{k: revised[k] for k in allowed if k in revised})
    if dispatch_origin(d) != dispatch_origin(old) or _raw_route_conflict(old) or _raw_route_conflict(d):
        raise ValueError('При пересчёте изменился маршрут доставки.')
    _write_listing(c, d, old)


def archive_unavailable(c, old):
    """A confirmed missing publication only changes availability and its reason."""
    _current_listing(c, old)
    d = dict(old, status='archive', evidence='Публикация больше недоступна при повторной проверке. ' + old['evidence'])
    _write_listing(c, d, old)
    archived = c.execute('SELECT value FROM listings WHERE lot=?', (old['lot'],)).fetchone()[0]
    remember(c, 'unavailable-post:' + old['lot'], dict(archive=digest(archived), status=old['status'],
                                                        evidence=old['evidence']))
    return d


def _write_listing(c, d, old):
    if sale_policy.source_disabled(c,d.get('url')):
        raise ValueError('Сайт YumeGram отключён как источник предложений.')
    if sale_policy.replaced_heading(c,d):
        raise ValueError('Заголовок заменён подтверждёнными предложениями этой публикации.')
    if sale_policy.excluded_live_photo(c,d):
        raise ValueError('Публикация с живыми фото Bookari исключена из каталога.')
    if not d.get('source_superseded') and sale_policy.bulk_excluded_item(c,d):
        raise ValueError('Сборная публикация исключена из каталога.')
    bonus=offer_bonus(c,d)
    unchanged_source=old.get('url')==d['url'] and old.get('date')==d.get('date') and bool(old.get('source_fingerprint')) and old['source_fingerprint']==d.get('source_fingerprint')
    if not bonus and unchanged_source:
        bonus=preorder_bonus(old)
    d=dict(d,preorder_bonus=bonus)
    d=preserve_parcel(c,d,old)
    if old.get('nsfw_status')=='adult' and not d.get('nsfw_status'):
        d=dict(d,nsfw=old['nsfw'],nsfw_status='adult',nsfw_reason=old.get('nsfw_reason',''))
    if old.get('image') and not d.get('image'):
        d=dict(d,image=old['image'])
    if old.get('gallery_urls') and not d.get('gallery_urls'):
        d=dict(d,gallery_urls=old['gallery_urls'],source_photo_count=d.get('source_photo_count') or old.get('source_photo_count',0),gallery_source=old.get('gallery_source',''))
    if old.get('gallery_cache'):
        cache = {**old['gallery_cache'], **d.get('gallery_cache', {})}
        d['gallery_cache'] = {url: cache[url] for url in d.get('gallery_urls', []) if url in cache}
    d=owner_gallery_order(c,d)
    if old.get('model_family') and not d.get('model_family'):
        d=dict(d,model_family=old['model_family'])
    confirmed_scope=meta(c,'owner-photo-scope:'+d['lot'],{})
    source=d.get('source_url') or d['url'].rsplit('/',1)[0]
    feed_version=meta(c,'feed:latest:'+digest(source,d['url']),'')
    if confirmed_scope.get('scope')=='individual' and confirmed_scope.get('url')==d['url'] and d.get('source_fingerprint') and confirmed_scope.get('fingerprint')==d['source_fingerprint'] and feed_version and confirmed_scope.get('feed_version')==feed_version and confirmed_scope.get('photo_count')==d.get('source_photo_count') and not c.execute("SELECT 1 FROM listings WHERE json_extract(value,'$.url')=? AND lot<>? LIMIT 1",(d['url'],d['lot'])).fetchone():
        d=dict(d,photo_scope='')
    elif old.get('photo_scope')=='shared':
        d=dict(d,photo_scope='shared')
    changed=not old or signature(old)!=signature(d)
    verified=(not changed and old.get('price_confidence')=='confirmed'
              and d.get('evidence')==old.get('evidence'))
    d=dict(d,**price_fields(d,verified))
    checked=now()
    if old:
        import dispatch_routes
        if dispatch_routes.trusted_post(old.get('url','')):
            dispatch_routes.revalidate(c,old,d)
    if changed:
        _event(c,d,checked)
        if old:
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
    if old.get('status') == 'archive' and d.get('status') != 'archive':
        c.execute('DELETE FROM metadata WHERE key=?', ('unavailable-post:' + d['lot'],))
    families.assign(c,d)
    if old.get('key') and old['key']!=d['key']:
        import reposts
        reposts.rekey(c,old['key'],d)
    if albums.POST.fullmatch(d['url']):
        c.execute("INSERT OR IGNORE INTO albums(lot,retry) VALUES(?,0)",(d['lot'],))
        if isinstance(c,_Connection):
            if c.stored_posts is None:c.stored_posts={}
            c.stored_posts[d['url']]=d


def archive_source_offer(c,d,reason):
    if d.get('source_superseded'):return
    old=dict(d,status='archive',source_superseded=True,evidence=reason+' '+d.get('evidence',''))
    store_item(c,old)
    c.execute('DELETE FROM matches WHERE lot=?',(d['lot'],))
    c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND status IN ('Ожидает','Подготовка альбома','Нужна привязка')",(d['lot'],))


def supersede_source(c,url,fingerprint):
    for row in c.execute("SELECT value FROM listings WHERE json_extract(value,'$.url')=?",(url,)).fetchall():
        d=json.loads(row[0])
        if d.get('source_fingerprint') and d['source_fingerprint']!=fingerprint:
            archive_source_offer(c,d,'Исходная публикация изменилась; прежнее предложение не подтверждено повторным разбором.')


def source_post_id(d,source):
    from urllib.parse import urlsplit
    parsed=urlsplit(source)
    url=d['url'];post=albums.POST.fullmatch(url)
    if parsed.hostname=='t.me':
        return int(post[2]) if post and source in (post[1],url) else None
    if parsed.hostname in ('vk.ru','vk.com') and d.get('source_url')==source:
        match=re.fullmatch(r'https://vk\.(?:ru|com)/wall-?\d+_(\d+)',url)
        return int(match[1]) if match else None
    return None


def known_source_upper(c,source):
    return max((source_post_id(json.loads(row[0]),source) or 0 for row in c.execute('SELECT value FROM listings')),default=0)


def archive_missing_source(c,source,observed,lower,upper):
    """Only retire known source posts inside a fully verified scan boundary."""
    if not upper:return
    for row in c.execute('SELECT value FROM listings').fetchall():
        d=json.loads(row[0]);url=d['url']
        if url in observed or d.get('source_superseded') or not d.get('date') or lower and d['date']<lower:continue
        post_id=source_post_id(d,source)
        if post_id and post_id<=upper:archive_source_offer(c,d,'В подтверждённой области повторного сбора публикация с этим предложением не найдена.')


def remember_interest(c,q,d,rank,live=False,*,local=False,fresh_only=False,catalog=False):
    if not sale_policy.supported(d):return
    import collection_sources
    if d.get('source_superseded') or not collection_sources.allows(collection_sources.policy(c),d):return
    # Reassigning an existing listing must not advance its last external check.
    existed=c.execute('SELECT 1 FROM matches WHERE interest=? AND lot=?',(q['id'],d['lot'])).fetchone() if fresh_only else None
    if not local:
        store_item(c,d)
    if live and fresh_only and not existed:
        m=families.membership(c,d['key'])
        import notifications
        import telegram_bridge as tg
        root=notifications.current_root(c,notifications.destination_key(tg._bot()),m['family'])
        posted=bool(root and root['state']=='sent')
        live=bool(posted or (not catalog and d.get('date','')>=now()[:10]))
    c.execute("INSERT OR REPLACE INTO matches VALUES(?,?,?)",(q['id'],d['lot'],rank))
    _notice(c,q,d,live)


def _unlink(c,q,d):
    from discovery import retain_match
    retain_match(c,q,d)
    c.execute('DELETE FROM matches WHERE interest=? AND lot=?',(q['id'],d['lot']))
    # Keep a silent out-of-budget observation so returning to exactly the old
    # price is still a new event. Nothing here authorises a notification.
    _notice(c,q,d,False)


def notice_signature(d):
    return digest(signature(d),d.get('deadline'),d.get('expected_by'),d.get('released_on'))


def _notice(c,q,d,live):
    if q['notify']:
        previous=c.execute("SELECT id,value FROM notices WHERE interest=? AND lot=? ORDER BY id DESC LIMIT 1",
                           (q['id'],d['lot'])).fetchone()
        if previous and notice_signature(json.loads(previous['value']))==notice_signature(d):
            return
        sig=digest(previous['id'] if previous else 0,notice_signature(d))
        if previous:
            c.execute("UPDATE notices SET status='Устарело' WHERE id=? AND status='Ожидает'",(previous['id'],))
        old=json.loads(previous['value']) if previous else None
        events={'new'} if not old or old['status']=='archive' else {'change'}
        if d['status'] in ('stock','preorder') and (not old or old['status']!=d['status']):
            events.add(d['status'])
        if old and (old['total'],old['price'])!=(d['total'],d['price']):
            events.add('price')
            if d['total'] is not None and old['total'] is not None and d['total']<old['total']:
                events.add('drop')
        allowed=not q.get('alerts') or bool(events.intersection(q['alerts']))
        delivered=c.execute("SELECT 1 FROM notices WHERE lot=? AND status='Отправлено' LIMIT 1",(d['lot'],)).fetchone()
        status="Ожидает" if live and allowed and (d['status']!='archive' or delivered) else "База"
        c.execute("INSERT OR IGNORE INTO notices(interest,lot,signature,value,status,created) VALUES(?,?,?,?,?,?)",
                  (q['id'],d['lot'],sig,dump(d),status,now()))


def revalidate_character_links(c):
    if meta(c,'character-match-v3'):
        return
    for q in rows(c,'interests'):
        if q['kind']!='Персонаж':
            continue
        for row in c.execute('SELECT m.lot,l.value FROM matches m JOIN listings l ON l.lot=m.lot WHERE m.interest=?',(q['id'],)).fetchall():
            if score(q,json.loads(row['value'])):
                continue
            c.execute('DELETE FROM matches WHERE interest=? AND lot=?',(q['id'],row['lot']))
            c.execute("UPDATE notices SET status='Устарело' WHERE interest=? AND lot=? AND status IN ('Ожидает','Подготовка альбома','Нужна привязка')",(q['id'],row['lot']))
    remember(c,'character-match-v3',True)


def refresh_links(c,q):
    import collection_sources
    rule=collection_sources.policy(c)
    existing={r['lot']:r['rank'] for r in c.execute('SELECT lot,rank FROM matches WHERE interest=?',(q['id'],))}
    c.execute("DELETE FROM matches WHERE interest=?",(q['id'],))
    for row in c.execute("SELECT value FROM listings").fetchall():
        d=json.loads(row[0])
        if d.get('source_superseded') or not sale_policy.supported(d):continue
        rank=score(q,d)
        if rank and accepts(q,d) and within(q,d):
            if not collection_sources.allows(rule,d):
                if d['lot'] in existing:
                    c.execute('INSERT INTO matches VALUES(?,?,?)',(q['id'],d['lot'],existing[d['lot']]))
                continue
            remember_interest(c,q,d,rank,local=True)


def refresh_listing_links(c,d):
    import family_category
    """Only re-evaluate the lot whose costs changed. Preserve prior semantic links."""
    if not sale_policy.supported(d):
        c.execute('DELETE FROM matches WHERE lot=?',(d['lot'],))
        c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND status='Ожидает'",(d['lot'],))
        return
    existing={r['interest']:r['rank'] for r in c.execute('SELECT interest,rank FROM matches WHERE lot=?',(d['lot'],))}
    for q in rows(c,'interests'):
        if q.get('paused'):
            continue
        rank=score(q,d) if q['kind']=='Персонаж' or family_category.is_nsfw(q) else existing.get(q['id']) or score(q,d)
        if rank and accepts(q,d) and within(q,d):
            remember_interest(c,q,d,rank,local=True)
        elif q['id'] in existing:
            _unlink(c,q,d)


def confirm_catalog_model(c,lot,label,character,*,cover=None,shared=()):
    """Correct an exact seller catalogue position, preserving the offer and family identity."""
    row=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
    if not row:raise LookupError('Предложение не найдено')
    d=json.loads(row[0])
    sku=edition_checks.seller_catalog_sku(d)
    if not sku:raise ValueError('Нужен артикул каталога')
    member=families.membership(c,d['key'])
    if c.execute('SELECT count(*) FROM family_members WHERE family=?',(member['family'],)).fetchone()[0]!=1:
        raise ValueError('Сначала выделите самостоятельную модель из семейства')
    if cover and (cover not in d.get('gallery_urls',[]) or cover in shared or not set(shared)<=set(d['gallery_urls'])):
        raise ValueError('Неверная обложка или общие фотографии')
    association=dict(key=d['key'],lot=lot,label=label,character=character,variant='')
    for alias in (lot,digest(edition_key(d),d['url'],norm(d['vendor']))):
        remember(c,'manual-edition:'+alias,association)
    remember(c,'manual-catalog-model:'+digest(d['url']),association)
    d.update(name=label,model_family=label,character=character,variant='',matched_by='Модель подтверждена вручную')
    remember(c,'manual-edition:'+digest(edition_key(d),d['url'],norm(d['vendor'])),association)
    if cover:
        remember(c,'owner-gallery-order:'+lot,dict(url=d['url'],cover=cover,shared=list(shared)))
        if shared and '-' in sku:remember(c,'owner-separated-catalog-parent:'+sku.split('-',1)[0],True)
        d=owner_gallery_order(c,d)
    c.execute('UPDATE listings SET value=? WHERE lot=?',(dump(d),lot))
    c.execute('UPDATE family_members SET manual=1,option=? WHERE edition=?',('',d['key']))
    c.execute('UPDATE figure_families SET name=? WHERE id=?',(label,member['family']))
    refresh_listing_links(c,d)
    return d


def confirm_catalog_option(c,lot,label,character):
    """Identify a character in a confirmed multi-option catalogue family without clearing its option."""
    row=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
    if not row:raise LookupError('Предложение не найдено')
    d=json.loads(row[0]);sku=edition_checks.seller_catalog_sku(d)
    if not sku or '-' not in sku or not label.strip() or not character.strip():raise ValueError('Нужна конкретная позиция каталога.')
    association=dict(key=d['key'],lot=lot,label=label,character=character,variant=d.get('variant') or '')
    remember(c,'manual-edition:'+lot,association)
    remember(c,'manual-catalog-model:'+digest(d['url']),association)
    remember(c,'manual-edition:'+digest(edition_key(d),d['url'],norm(d['vendor'])),association)
    d.update(name=label,character=character,model_family=label,matched_by='Персонаж комплектации подтверждён вручную')
    remember(c,'manual-edition:'+digest(edition_key(d),d['url'],norm(d['vendor'])),association)
    c.execute('UPDATE listings SET value=? WHERE lot=?',(dump(d),lot))
    refresh_listing_links(c,d)
    return d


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
    separate=not target
    if not target:
        if count<2:
            raise ValueError('В карточке уже одно предложение.')
        target=digest('manual edition',lot,now())
        c.execute('INSERT INTO editions(key,favorite,manual,note,created) VALUES(?,?,?,?,?)',
                  (target,old['favorite'],old['manual'],'',now()))
    elif not c.execute('SELECT 1 FROM editions WHERE key=?',(target,)).fetchone():
        raise LookupError()
    if not separate:
        families.check_model_separation(c,{families.membership(c,old_key)['family'],families.membership(c,target)['family']})
    if count==1:
        current=c.execute('SELECT favorite,manual,note FROM editions WHERE key=?',(target,)).fetchone()
        note='\n'.join(dict.fromkeys(v for v in (current['note'],old['note']) if v))
        c.execute('UPDATE editions SET favorite=?,manual=?,note=? WHERE key=?',
                  (max(current['favorite'],old['favorite']),max(current['manual'],old['manual']),note[:1200],target))
    d.update(key=target,matched_by='Связь подтверждена вручную')
    c.execute('UPDATE listings SET edition=?,value=? WHERE lot=?',(target,dump(d),lot))
    catalog_alias='manual-catalog-model:'+digest(d['url'])
    association=meta(c,catalog_alias,{})
    if association.get('lot')==lot:
        association=dict(association,key=target)
        remember(c,catalog_alias,association)
    else:association=dict(key=target,lot=lot)
    remember(c,'manual-edition:'+original,association)
    remember(c,'manual-edition:'+lot,association)
    families.manual_edition(c,d,old_key,separate)
    import reposts
    reposts.rekey(c,old_key,d)
    return target


def split_model(c,source,split_lots,source_label,split_label):
    """Record an owner-confirmed split within an edition, preserving offer IDs."""
    rows={r['lot']:json.loads(r['value']) for r in c.execute('SELECT lot,value FROM listings WHERE edition=?',(source,))}
    moved=set(split_lots)
    if not moved or not moved<set(rows) or not source_label or not split_label:
        raise ValueError('Нужны две непустые группы предложений и названия моделей.')
    target=None
    for lot in sorted(moved):target=move_listing(c,lot,target)
    original_keys={}
    for lot,original in rows.items():
        key=target if lot in moved else source
        label=split_label if lot in moved else source_label
        canonical=edition_key(original)
        original_keys.setdefault(canonical,set()).add(key)
        original_lot=digest(canonical,original['url'],norm(original['vendor']))
        catalog_alias='manual-catalog-model:'+digest(original['url'])
        prior=meta(c,catalog_alias,{})
        association={field:prior[field] for field in ('character','variant') if prior.get('lot')==lot and field in prior}
        association.update(key=key,lot=lot,label=label,source_name=original['name'])
        remember(c,'manual-edition:'+original_lot,association)
        remember(c,'manual-edition:'+lot,association)
        if edition_checks.seller_catalog_sku(original):
            remember(c,catalog_alias,association)
        d=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()[0])
        d.update(name=label,model_family=label,matched_by='Модель подтверждена владельцем')
        c.execute('UPDATE listings SET value=? WHERE lot=?',(dump(d),lot))
        named_lot=digest(edition_key(d),d['url'],norm(d['vendor']))
        target_lot=digest(key,d['url'],norm(d['vendor']))
        for alias in (named_lot,target_lot):
            previous=meta(c,'manual-edition:'+alias,{})
            if not previous or previous.get('lot')==lot:remember(c,'manual-edition:'+alias,association)
        previous=meta(c,'lot:'+target_lot)
        if not previous or previous==lot:remember(c,'lot:'+target_lot,lot)
    for original,keys in original_keys.items():
        if len(keys)>1:remember(c,'edition:ambiguous:'+original,True)
    for key,label in ((source,source_label),(target,split_label)):
        member=families.membership(c,key)
        c.execute('UPDATE figure_families SET name=? WHERE id=?',(label,member['family']))
        c.execute('INSERT OR IGNORE INTO duplicate_baseline VALUES(?)',(key,))
    left,right=sorted((source,target))
    c.execute('INSERT OR REPLACE INTO duplicate_feedback VALUES(?,?,?,?,?)',(left,right,'distinct','Владелец разделил разные модели внутри одной карточки',now()))
    remember(c,'owner-model-split:'+target,dict(source=source,target=target,lots=sorted(moved),source_label=source_label,split_label=split_label,at=now()))
    return target


def within(q,d):
    start=None if q.get('nsfw_vk_until_release') and d['url'].startswith(('https://vk.ru/','https://vk.com/')) else since(q['months'])
    return bool(not start or not d.get('date') or d['date']>=start or
                (d['status']=='archive' and not d['price']))


def standalone_post_heading(c, heading, member, offer):
    """A standalone duplicate must carry no other seller, owner decision or delivery."""
    family=member['family']
    key,lot=heading['key'],heading['lot']
    if member['favorite'] or len(history(c,lot))!=1:return False
    if c.execute('SELECT 1 FROM family_members WHERE family=? AND edition<>?',(family,key)).fetchone():return False
    if c.execute('SELECT 1 FROM listings WHERE edition=? AND lot<>?',(key,lot)).fetchone():return False
    if c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? OR right_key=?',(key,key)).fetchone():return False
    if any(meta(c,prefix+family) for prefix in ('family-category-owner:','owner-family-presentation:')):return False
    if any(meta(c,prefix+key) for prefix in ('edition:ambiguous:','edition:')):return False
    if any(meta(c,prefix+lot) for prefix in ('forward-info:','preorder-bonus:','verified-source-edition:')):return False
    if c.execute("SELECT 1 FROM notices WHERE lot=? AND status NOT IN ('База','Отменено','Устарело')",(lot,)).fetchone():return False
    if c.execute("SELECT 1 FROM records WHERE kind='nsfw_reviews' AND json_extract(value,'$.item.url')=?",(heading['url'],)).fetchone():return False
    if any(c.execute('SELECT 1 FROM '+table+' WHERE family=?',(family,)).fetchone()
           for table in ('collection_items','family_sent','family_roots','family_delivery','forum_posts')):return False
    if c.execute('SELECT 1 FROM family_redirects WHERE old=? OR family=?',(family,family)).fetchone():return False
    if c.execute('SELECT 1 FROM duplicate_identity WHERE edition=?',(key,)).fetchone():return False
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone():
        if c.execute('SELECT 1 FROM duplicate_review_answers, json_each(keys_json) WHERE json_each.value=?',(key,)).fetchone():return False
    return json.loads(member['files'] or '[]')==json.loads(offer['files'] or '[]')


def reconcile_post_duplicates(c, urls=None):
    """Keep the current offer and its interest links, retaining the old import as history."""
    import nsfw_policy
    from collections import defaultdict
    if urls is not None and not urls:
        return []
    query="""SELECT l.value,m.family,m.variant,m.manual,e.favorite,e.manual AS saved,e.note,a.files
             FROM listings l JOIN family_members m ON m.edition=l.edition
             JOIN editions e ON e.key=l.edition LEFT JOIN albums a ON a.lot=l.lot"""
    if urls is not None:
        query+=" WHERE json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))"
    by_url=defaultdict(list)
    for row in c.execute(query,(json.dumps(sorted(urls)),) if urls is not None else ()):
        d=json.loads(row['value'])
        if sale_policy.supported(d) and not d.get('source_superseded'):
            by_url[d['url']].append((d,row))
    hidden=[]
    for entries in by_url.values():
        if len(entries)!=2:continue
        (a,first),(b,second)=entries
        reparse=edition_checks.same_post_reparse(a,b) or edition_checks.same_post_reparse(b,a)
        detailed=edition_checks.detailed_post_offer(a,b)
        if not reparse and not detailed and not edition_checks.same_post_offer(a,b):continue
        if edition_checks.post_heading(a):
            a,b,first,second=b,a,second,first
        if (first['family'],first['variant'])!=(second['family'],second['variant']):
            # Only retire a standalone heading. Never merge the families or move their variants.
            if not reparse or first['family']==second['family']:continue
            if families.separation_reason(c,(first['family'],second['family'])):continue
            if not standalone_post_heading(c,b,second,first):continue
        if any(row['manual'] or row['saved'] or row['note'] for row in (first,second)):continue
        if first['favorite'] and second['favorite']:continue
        if any(meta(c,prefix+item['lot']) for item in (a,b) for prefix in (
                'owner-photo-scope:','manual-edition:','photo-assignment:','owner-gallery-order:')):continue
        if any(meta(c,prefix+first['family']) for prefix in ('family-category-owner:','owner-family-presentation:')):continue
        if any(meta(c,'owner-variant-label:'+item['key']) for item in (a,b)):continue
        if offer_bonus(c,b) and offer_bonus(c,b)!=offer_bonus(c,a):continue
        if meta(c,'shared-gallery-owner:'+digest(a['url'])) or meta(c,'nsfw:feedback:'+nsfw_policy.identity(b)):continue
        if b.get('height_cm') and not a.get('height_cm'):continue
        if b.get('jan') and not a.get('jan') or b.get('expected_by') and not a.get('expected_by'):continue
        history_rows=history(c,b['lot'])
        if len(history_rows)>1 and any(
                any(row.get(k)!=b.get(k) for k in ('price','deposit','currency'))
                for row in history_rows):continue
        if c.execute('SELECT 1 FROM duplicate_feedback WHERE (left_key=? OR right_key=?) AND decision<>?',(b['key'],b['key'],'same')).fetchone():continue
        files=set(json.loads(first['files'] or '[]'))
        if len(files)<2 or files!=set(json.loads(second['files'] or '[]')):continue
        if (detailed or reparse) and (len(files)!=a.get('source_photo_count') or len(files)!=len(json.loads(first['files']))
                         or len(files)!=len(json.loads(second['files']))):continue
        inherit_category=b.get('nsfw_status') and not a.get('nsfw_status')
        if inherit_category:
            if b['nsfw_status'] not in ('adult','excluded') or a.get('nsfw'):continue
            if bool(b.get('nsfw'))!=(b['nsfw_status']=='adult'):continue
            a=dict(a,nsfw_status=b['nsfw_status'],nsfw=bool(b.get('nsfw')),nsfw_reason=b.get('nsfw_reason',''))
        if second['favorite'] or len(history_rows)>1 or meta(c,'forward-info:'+b['lot']):
            # Keep the original lot and its status history when the owner saved it.
            # The other row remains in the journal, with the full commercial description.
            if first['favorite'] or any(meta(c,prefix+a['lot']) for prefix in ('forward-info:','preorder-bonus:')):continue
            if (a.get('nsfw_status') or '')!=(b.get('nsfw_status') or '') or bool(a.get('nsfw'))!=bool(b.get('nsfw')):continue
            if any(meta(c,prefix+nsfw_policy.identity(a)) for prefix in ('nsfw:feedback:','nsfw:conflict:','nsfw:veto:')):continue
            if c.execute('SELECT 1 FROM price_events WHERE lot=? LIMIT 1 OFFSET 1',(a['lot'],)).fetchone():continue
            current=dict(a,key=b['key'],lot=b['lot'],post_original_key=a['key'])
            c.execute('UPDATE listings SET value=? WHERE lot=?',(dump(current),b['lot']))
            a,b=current,a
        elif a['price']!=b['price']:
            # The primary offer retains the evidence for both advertised amounts.
            a=edition_checks.verified_stock_quote(a)
            store_item(c,a)
        elif inherit_category:
            c.execute('UPDATE listings SET value=? WHERE lot=?',(dump(a),a['lot']))
        c.execute('''INSERT INTO matches(interest,lot,rank) SELECT interest,?,rank FROM matches WHERE lot=?
                     ON CONFLICT(interest,lot) DO UPDATE SET rank=max(matches.rank,excluded.rank)''',(a['lot'],b['lot']))
        c.execute('DELETE FROM matches WHERE lot=?',(b['lot'],))
        c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND status='Ожидает'",(b['lot'],))
        c.execute('UPDATE listings SET value=? WHERE lot=?',(dump(dict(b,source_replaced=True,replacement_lots=[a['lot']])),b['lot']))
        hidden.append(b['lot'])
    return hidden


def retain_route_lot(c,d,hits):
    """Keep quote IDs stable when both prices use the same product name and URL."""
    country=dispatch_origin(d)
    if not d.get('source_fingerprint'):return
    related=[json.loads(row[0]) for row in c.execute('SELECT value FROM listings WHERE edition=?',(d['key'],))]
    related.extend(hits.values())
    same=[offer for offer in related if not offer.get('source_replaced') and all(offer.get(k)==d.get(k) for k in ('key','url'))
          and (offer.get('shop_id')==d.get('shop_id') if d.get('shop_id') else norm(offer.get('vendor',''))==norm(d.get('vendor','')))]
    existing={dispatch_origin(offer):offer['lot'] for offer in same if dispatch_origin(offer)}
    if not country:
        if d['lot'] in existing.values():
            d['lot']=digest(d['key'],d['url'],norm(d['vendor']),'dispatch','unidentified')
        return
    if country in existing:
        d['lot']=existing[country]
    elif d['lot'] in existing.values():
        d['lot']=digest(d['key'],d['url'],norm(d['vendor']),'dispatch',country)


def character_replay(c,query,d):
    """A character search can rediscover a richer feed row. Reuse only its exact sale."""
    from domain import dispatch_label
    import nsfw_policy
    if (query.get('kind')!='Персонаж' or not albums.POST.fullmatch(d.get('url',''))
            or d.get('source_photo_count') or d.get('source_url') or d.get('condition')!='unknown'
            or d.get('nsfw_status') or d.get('gallery_cache') or d.get('gallery_urls')
            or d.get('identity_ambiguous') or nsfw_policy.explicit_age_conflict(d)
            or meta(c,'manual-edition:'+d['lot']) or meta(c,'edition:ambiguous:'+d['key'])):return None
    if any(not d.get(k) for k in ('source_fingerprint','shop_id','price','name','date','maker','franchise','character','variant')):return None
    rows=[json.loads(r[0]) for r in c.execute("SELECT value FROM listings WHERE json_extract(value,'$.url')=?",(d['url'],))]
    matches=[r for r in rows if r.get('name')==d['name'] and sale_policy.supported(r) and not r.get('source_superseded')]
    if len(matches)!=1:return None
    old=matches[0]
    if meta(c,'manual-catalog-model:'+digest(d['url'])):return None
    for item in (d,old):
        if (meta(c,'edition:'+item['key']) or meta(c,'lot:'+item['lot'])
                or meta(c,'verified-source-edition:'+item['lot'])):return None
    members=[families.membership(c,x['key']) for x in (d,old)]
    if (families.separation_reason(c,[x['family'] for x in members])
            or members[0]['family']==members[1]['family'] and members[0]['variant']!=members[1]['variant']):return None
    if (not old.get('source_photo_count') or old.get('condition')!='new' or old.get('identity_ambiguous')
            or meta(c,'manual-edition:'+old['lot']) or meta(c,'edition:ambiguous:'+old['key'])
            or nsfw_policy.explicit_age_conflict(old) or norm(old['vendor'])!=norm(d['vendor'])):return None
    terms=('source_fingerprint','shop_id','date','price','deposit','currency','status','scale','height_cm',
           'maker','franchise','model_family','expected_by','deadline','released_on','defects','production',
           'jan','rate','fee','shipping','total','total_range','raw_costs','photo_scope','nsfw','image','days')
    if any(old.get(k)!=d.get(k) for k in terms):return None
    if any(f(old)!=f(d) for f in (preorder_bonus,nsfw_policy.article_number,edition_checks.barcode,edition_checks.seller_catalog_sku)):return None
    if dispatch_label(old)!=dispatch_label(d):
        # Never infer a route. Reuse only a previously reconciled extraction of this exact offer.
        incoming=dict(d)
        retain_route_lot(c,incoming,{})
        if dispatch_label(d) or not any(r.get('source_replaced') and r.get('replacement_lots')==[old['lot']]
                and all(r.get(k)==incoming.get(k) for k in (*terms,'name','variant','character','evidence','tags','lot','key'))
                for r in rows):return None
    if not edition_checks.same_post_characters(old.get('character'),d['character']):
        aliases={norm(x) for x in (query['query'],*query.get('aliases',[]))}
        title=norm(d['name'].partition(' — ')[0])
        if (title not in aliases or norm(old.get('character','')) not in aliases
                or norm(d['character']) not in aliases or d['franchise']!=query.get('franchise')):return None
    def option(value):
        label=value.casefold().strip().replace('ё','е')
        label=re.sub(r'^вариант ([abcd]), ',r'\1 — ',label)
        label=label.replace(' и сменные ноги',', сменные ноги')
        if label in ('темная версия, одна статуя','светлая версия, одна статуя'):return label.removesuffix(', одна статуя')
        if (norm(d['name']).endswith('набор светлой и темной версий')
                and label=='светлая и темная статуи, сменная голова и две подставки'):
            return 'две статуи, сменная голова и две подставки'
        return label
    if not old.get('variant') or option(old['variant'])!=option(d['variant']):return None
    if c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=? AND decision<>?',
                 (*sorted((d['key'],old['key'])),'same')).fetchone():return None
    return old


def transfer(c,kind,query,items,*,semantic=False,live=False,update_tracked=False,fresh_only=False):
    import family_category
    """Unrelated items are discarded before any write. Searches store only snapshots."""
    hits={}
    rejected=0
    normalized=[]
    import nsfw_policy
    import collection_sources
    rule=collection_sources.policy(c)
    items=[item for item in items if collection_sources.allows(rule,item)]
    by_source={}
    for item in items:
        if sale_policy.social(item):by_source.setdefault(item['url'],[]).append(item)
    bulk_urls={url for url,offers in by_source.items() if len(offers)>2 and sale_policy.bulk_publication(dict(url=url),offers) and not sale_policy.bulk_source_protected(c,url)}
    for item in items:
        if item['url'] in bulk_urls:continue
        if sale_policy.source_disabled(c,item['url']):continue
        if not sale_policy.supported(item):continue
        if sale_policy.replaced_heading(c,item) and sale_policy.generic_heading(item):continue
        if sale_policy.bulk_excluded_item(c,item):continue
        if nsfw_policy.duplicate_promotion(c,item):continue
        if kind=='interests' and family_category.is_nsfw(query) and nsfw_policy.source_default(item):
            item=nsfw_policy.apply_source_prior(c,item)
            if item.get('nsfw_status') in ('review','excluded'):nsfw_policy.remember_review(c,item)
        item=source_quote(c,nsfw_policy.apply_feedback(c,item))
        try:
            d=Item.model_validate(item).normalized()
        except ValueError:
            rejected+=1
            continue
        normalized.append((item,d))
    annotate_source_photos([d for _,d in normalized])
    for item,d in normalized:
        if edition_checks.legacy_post(d) and sale_policy.generic_heading(d) and sale_policy.replaced_heading(c,d):continue
        replay=character_replay(c,query,d) if kind=='interests' and query.get('kind')=='Персонаж' else None
        if replay:
            rank=score(query,replay)
            if rank and accepts(query,replay) and within(query,replay):
                hits[replay['lot']]=dict(replay,rank=rank)
                remember_interest(c,query,replay,rank,local=True)
            continue
        old=nsfw_policy.existing_offer(c,d) if d.get('nsfw_status') or dispatch_origin(d) else None
        if (old and nsfw_policy.identity(old) == nsfw_policy.identity(d)
                and not edition_checks.single_post_disagreement(d, _observed_quote(c, d, old))):
            d.update(key=old['key'],lot=old['lot'])
        else:edition_checks.resolve(c,d, list(hits.values())+query.get('results',[]) if kind=='searches' else ())
        if not d.get('identity_issue'):
            _prepare_offer(c, d, hits)
        if d.get('identity_issue'):
            if kind == 'interests':
                _post_identity_review(c, d)
            rejected += 1
            continue
        reused=(d.get('matched_by')=='Повторное предложение из того же поста'
                or d.get('matched_by')=='Повторный разбор одного объявления' and edition_checks.post_heading(item))
        d=owner_gallery_order(c,d)
        d=preserve_parcel(c,d)
        use_semantic=semantic and (semantic!='feed' or query['id'] in item.get('interest_ids',[]))
        rank=score(query,d,use_semantic and not (item.get('_structured') or item.get('_catalog')))
        if not rank or not accepts(query,d) or not within(query,d):
            # A changed tracked lot must not keep yesterday's lower quote.
            if not reused and (live or update_tracked) and kind=='interests' and rank and c.execute(
                    'SELECT 1 FROM listings WHERE lot=?',(d['lot'],)).fetchone():
                store_item(c,d)
                _unlink(c,query,d)
                hits.pop(d['lot'],None)
            continue
        hits[d['lot']]=dict(d,rank=rank)
        if kind=='interests':
            remember_interest(c,query,d,rank,live,local=reused,fresh_only=fresh_only,catalog=item.get('_catalog',False))
    return list(hits.values()),rejected


def annotate_source_photos(items):
    """A multi-edition publication's album is shared until attribution is confirmed."""
    publications={}
    for d in items:
        if d.get('url'):
            publications.setdefault(d['url'],set()).add((d['family_id'],d['variant_id']) if d.get('family_id') and d.get('variant_id') else (d['key'],d.get('variant'),d.get('jan'),d.get('height_cm')))
    for d in items:
        if len(publications.get(d.get('url'),()))>1:
            d['photo_scope']='shared'
        if d.get('photo_scope')=='shared':
            d['shared_photo_count']=len(d.get('photos',[])) or d.get('source_photo_count',0)
    return items


def _clean_gallery(d,excluded):
    d['gallery_cache']={u:(n if n.startswith('/api/media/') else '/api/media/'+n) for u,n in d.get('gallery_cache',{}).items()
                        if albums.FILE.fullmatch(n.removeprefix('/api/media/'))}
    d['photos']=albums.clean_product_gallery(d,d.get('photos',[]),excluded)


def annotate_gallery_media(c,d,folder=None,excluded=None,fingerprints=None):
    folder=folder or Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if excluded is None:excluded=albums.promotional_frames(folder)
    _clean_gallery(d,excluded)
    files=set(d.get('photos',[]))|set(d['gallery_cache'].values())
    stored = fingerprints if fingerprints is not None else {}
    for url in files:
        name=url.rsplit('/',1)[-1]
        if name not in stored:stored[name]=albums.stored_fingerprint(folder,name)
    _attach_fingerprints(d,files,stored)


def _attach_fingerprints(d,files,stored):
    d['photo_fingerprints']={url:stored[url.rsplit('/',1)[-1]] for url in files if stored.get(url.rsplit('/',1)[-1])}


def _library_history(c,lots):
    """Read only the ten newest values per offer, including the full count."""
    result={}
    for row in c.execute("""WITH ranked AS (
        SELECT lot,id,ROW_NUMBER() OVER (PARTITION BY lot ORDER BY id DESC) AS position,
               COUNT(*) OVER (PARTITION BY lot) AS total
        FROM price_events WHERE lot IN (SELECT value FROM json_each(?))
    )
    SELECT ranked.lot,ranked.total,p.value FROM ranked JOIN price_events p ON p.id=ranked.id
    WHERE ranked.position<=10 ORDER BY ranked.lot,ranked.id DESC""",(json.dumps(list(lots)),)):
        values,_=result.setdefault(row['lot'],([],row['total']))
        values.append(json.loads(row['value']))
    return result


def library(c,*,family_ids=None,category_links=None):
    from domain import seller_display
    from offer_groups import annotate_repeats
    import family_category
    import collection_sources
    rule=collection_sources.policy(c)
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    excluded=albums.promotional_frames(folder)
    interests={q['id']:q for q in rows(c,'interests')}
    if category_links is None:
        family_status={}
        projected=family_category.matches(c,interests.values(),display_statuses=family_status,
                                          family_ids=family_ids,promotional=excluded)
    else:
        family_status,projected=category_links
    links={}
    for m in c.execute('SELECT * FROM matches'):
        links.setdefault(m['lot'],{})[m['interest']]=m['rank']
    grouped={}
    by_lot={}
    assignments={}
    query="""SELECT e.*,l.value,l.checked,a.files,a.caption,b.value AS bonus,p.value AS assignment
            FROM listings l JOIN editions e ON e.key=l.edition LEFT JOIN albums a ON a.lot=l.lot
            LEFT JOIN metadata b ON b.key='preorder-bonus:'||l.lot
            LEFT JOIN metadata p ON p.key='photo-assignment:'||l.lot"""
    args=()
    if family_ids is not None:
        query+=" WHERE e.key IN (SELECT edition FROM family_members WHERE family IN (SELECT value FROM json_each(?)))"
        args=(json.dumps(sorted(family_ids)),)
    for r in c.execute(query+" ORDER BY e.rowid DESC",args):
        d=dict(json.loads(r['value']),checked=r['checked'])
        if not sale_policy.supported(d):continue
        status=family_status.get(d['lot'],'review')
        d.pop('family_nsfw_status',None)
        if status!='review' or d.get('nsfw') or d.get('nsfw_status') or d.get('nsfw_reason'):
            d['family_nsfw_status']=status
        group=grouped.setdefault(r['key'],dict(key=r['key'],favorite=bool(r['favorite']),
          manual=bool(r['manual']),note=r['note'],all=[],matches=set(),offers=[],rank=0))
        by_lot[d['lot']]=d
        if r['assignment'] is not None:assignments[d['lot']]=r['assignment']
        d['preorder_bonus']=_offer_bonus(d,json.loads(r['bonus']) if r['bonus'] is not None else None)
        if not d.get('vendor'):
            from domain import offer_channel
            d['vendor']=offer_channel(d['url'])
        d['vendor']=seller_display(d['url'],d['vendor'])
        d['jan']=edition_checks.barcode(d)
        d['version']=digest(signature(d),d['evidence'])
        edition_checks.annotate(d)
        d['photos']=['/api/media/'+name for name in json.loads(r['files'] or '[]')]
        d['photo_caption']=r['caption'] or ''
        _clean_gallery(d,excluded)
        matched={}
        for qid,rank in links.get(d['lot'],{}).items():
            q=interests.get(qid)
            if q and family_category.is_nsfw(q):continue
            if q and q.get('sfw_only') and not family_category.accepts_projected(q,d,family_status):continue
            matched[qid]=rank
        matched.update(projected.get(d['lot'],{}))
        if status=='adult' and not collection_sources.allows(rule,d):
            # A previous direct match can survive a collection change without
            # creating links for later interests or new alerts.
            for qid,rank in links.get(d['lot'],{}).items():
                q=interests.get(qid)
                if (q and family_category.is_nsfw(q) and not q.get('paused')
                        and family_category.accepts_projected(q,d,family_status) and within(q,d)):
                    matched[qid]=rank
        d['matches']=list(matched)
        group['matches'].update(matched)
        group['all'].append(d)
        if matched or group['manual'] or group['favorite']:
            group['offers'].append(d)
            group['rank']=max(group['rank'],max(matched.values(),default=0))
    histories=_library_history(c,by_lot)
    import photo_attribution
    import sfw_media
    attributed=photo_attribution.gallery(c,by_lot.values())
    hidden_sources={d['url'] for d in by_lot.values() if any(d.get(flag) for flag in
                    ('private','source_private','restricted','age_restricted','source_restricted'))}
    for lot,d in by_lot.items():
        d['history'],d['history_count']=histories.get(lot,([],0))
        d.pop('accessory_photos',None)
        if d['url'] in hidden_sources:
            sfw_media.restrict(d,[])
            d.pop('portrait',None)
        elif lot in attributed:
            portraits,accessories=attributed[lot]
            sfw_media.restrict(d,[url for url in portraits if not albums.is_promotional(url,excluded)])
            accessories=[url for url in accessories if not albums.is_promotional(url,excluded)]
            if accessories:
                d['accessory_photos']=accessories
    presentations=families.library_presentations(c,grouped)
    import publication_gallery
    publication_gallery.present(c,by_lot,presentations)
    blocked_covers=photo_attribution.blocked_covers(c,presentations)
    blocked_covers.update(presentations[d['key']]['family_id'] for d in by_lot.values()
                          if d['url'] in hidden_sources and d['key'] in presentations)
    families.annotate(c,[dict(g,offers=g['all']) for g in grouped.values()],presentations)
    sources={}
    for group in grouped.values():
        sources.setdefault(group['all'][0]['family_id'],[]).extend(group['all'])
    names={url.rsplit('/',1)[-1] for d in by_lot.values() for url in [*d['photos'],*d['gallery_cache'].values()]}
    fingerprints,details=albums.library_sidecars(folder,names)
    detail_files={}
    for offers in sources.values():
        names=[url.rsplit('/',1)[-1] for d in offers for url in [*d['photos'],*d['gallery_cache'].values()]]
        index=albums.frame_index(folder,names,fingerprints=fingerprints,detail_files=detail_files,details=details)
        for d in offers:
            _attach_fingerprints(d,set(d['photos'])|set(d['gallery_cache'].values()),fingerprints)
            d['photo_ids']={url:index[url.rsplit('/',1)[-1]] for url in [*d['photos'],*d['gallery_cache'].values()]
                            if url.rsplit('/',1)[-1] in index}
    publication_items=[d for g in grouped.values() for d in g['all']]
    if family_ids is not None:
        urls={item['url'] for item in publication_items}
        for row in c.execute("""SELECT l.value,m.family,m.variant FROM listings l JOIN family_members m
                                ON m.edition=l.edition WHERE json_extract(l.value,'$.url') IN
                                (SELECT value FROM json_each(?))""",(json.dumps(sorted(urls)),)):
            if row['family'] in family_ids:continue
            item=json.loads(row['value'])
            if sale_policy.supported(item):
                publication_items.append(dict(item,family_id=row['family'],variant_id=row['variant']))
    annotate_source_photos(publication_items)
    for g in grouped.values():
        for d in g['all']:
            if d['lot'] in attributed:
                d['photo_scope']='assigned' if d['photos'] else 'shared'
                continue
            if d.get('photo_scope')!='shared':
                continue
            selected=json.loads(assignments[d['lot']]) if d['lot'] in assignments else []
            files=assignment_frames(d,d['photos'],selected)
            if not files:
                continue
            d['album_version']=digest(*files)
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
    result=families.annotate(c,list(grouped.values()),presentations)
    annotate_repeats(c,result)
    for group in result:
        cover=group.get('family_cover')
        if group['family_id'] in blocked_covers or albums.is_promotional(cover,excluded):
            group.pop('family_cover',None)
            group.pop('family_cover_kind',None)
            for offer in group['offers']:
                offer.pop('family_cover',None)
                offer.pop('family_cover_kind',None)
    return result


def assignment_frames(d,local,selected=()):
    """The stored attribution survives hydration of the same remote photos."""
    remote=d.get('gallery_urls') or ([d['image']] if d.get('image') else [])
    urls=remote if set(selected).intersection(remote) else local or remote
    return list(dict.fromkeys(urls))


def assign_photos(c,lot,version,positions):
    row=c.execute("""SELECT l.value,a.files FROM listings l LEFT JOIN albums a
        ON a.lot=l.lot WHERE l.lot=?""",(lot,)).fetchone()
    if not row:
        raise ValueError('Альбом отсутствует.')
    from pathlib import Path
    item=json.loads(row['value']);local=['/api/media/'+v for v in json.loads(row['files'] or '[]')]
    local=albums.clean_product_gallery(item,local,albums.promotional_frames(Path(c.execute('PRAGMA database_list').fetchone()[2]).parent))
    photos=assignment_frames(item,local,meta(c,'photo-assignment:'+lot,[]))
    if not photos:
        raise ValueError('Альбом отсутствует.')
    if version!=digest(*photos):
        raise ValueError('Альбом изменился. Откройте карточку заново.')
    if any(n<1 or n>len(photos) for n in positions):
        raise ValueError('Номер снимка вне альбома.')
    remember(c,'photo-assignment:'+lot,[photos[n-1] for n in sorted(set(positions))])
