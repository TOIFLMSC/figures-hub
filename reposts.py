"""Durable favorite intent, keyed by the forwarded publication."""
import json
import sqlite3

import albums
import comparisons
import collection_sources
import my_collection
import repost_composition as composition
import sale_policy
import storage as s


def setup(c):
    columns={row[1] for row in c.execute('PRAGMA table_info(forum_inbox)')}
    for name,definition in (('edition',"TEXT NOT NULL DEFAULT ''"),
                            ('dismissed','INTEGER NOT NULL DEFAULT 0'),
                            ('owned','INTEGER NOT NULL DEFAULT 0'),
                            ('variants',"TEXT NOT NULL DEFAULT ''"),
                            ('lease',"TEXT NOT NULL DEFAULT ''"),
                            ('history_url',"TEXT NOT NULL DEFAULT ''"),
                            ('photo',"TEXT NOT NULL DEFAULT ''")):
        if name not in columns:
            c.execute(f'ALTER TABLE forum_inbox ADD COLUMN {name} {definition}')
    # A new forward after removal is a new intent. Keep the old message ID
    # and album as tombstones so a replay cannot revive the removed favorite.
    c.execute('DROP INDEX IF EXISTS forum_inbox_source')
    c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS forum_inbox_active_source
                 ON forum_inbox(url) WHERE url<>'' AND dismissed=0""")
    c.execute('CREATE INDEX IF NOT EXISTS forum_inbox_album ON forum_inbox(album)')
    c.execute(_RETIRE+" WHERE dismissed=1 AND (url<>'' OR state IN ('Ожидает','В работе'))")
    if 'history_url' not in columns:
        _link_legacy_favorites(c,bind='edition' not in columns)


_RETIRE="""UPDATE forum_inbox SET dismissed=1,variants='',lease='',
           history_url=CASE WHEN url<>'' THEN url ELSE history_url END,url='',
           state=CASE WHEN state='Добавлено' THEN state ELSE 'Отменено' END"""


def _link_legacy_favorites(c,*,bind):
    """Recover provenance once, without changing favorites, decisions or jobs."""
    for number,url in c.execute("""SELECT id,url FROM forum_inbox WHERE state='Добавлено'
                                  AND url<>'' AND dismissed=0 AND edition=''"""):
        if not albums.POST.fullmatch(url):
            continue
        offers=[item for item,_ in _offers(c,url)]
        keys={item['key'] for item in offers}
        if len(keys)!=1 or any(item.get('photo_scope')=='shared' or item.get('identity_ambiguous')
                               for item in offers):
            continue
        key=offers[0]['key']
        favorite=c.execute('SELECT favorite FROM editions WHERE key=?',(key,)).fetchone()
        if favorite and favorite[0] and bind:
            c.execute('UPDATE forum_inbox SET edition=? WHERE id=?',(key,number))
        elif favorite and not favorite[0] and not c.execute("""SELECT 1 FROM family_members t
                JOIN family_members m ON m.family=t.family JOIN editions e ON e.key=m.edition
                WHERE t.edition=? AND e.favorite=1""",(key,)).fetchone():
            c.execute(_RETIRE+" WHERE id=?",(number,))


def available(c):
    return any(row[1]=='lease' for row in c.execute('PRAGMA table_info(forum_inbox)'))


def retire_unbound_history(c,url):
    """A new forward supersedes an old success without a known edition."""
    c.execute(_RETIRE+""" WHERE url=? COLLATE NOCASE AND dismissed=0
                         AND state='Добавлено' AND edition=''""",(url,))


def pending(c):
    if not available(c):
        return []
    import forum
    import forum_inbox
    chat=forum.config(c).get('inbox')
    result=[]
    cursor=c.cursor()
    cursor.row_factory=sqlite3.Row
    for row in cursor.execute("""SELECT id,url,state,error,photo FROM forum_inbox
                                 WHERE dismissed=0 AND edition='' AND state<>'Добавлено'
                                 ORDER BY id DESC"""):
        item=dict(row)
        detail=composition.preview(c,row)
        if detail:
            item['composition']=detail
        interest=forum_inbox.interest_status(c,row)
        if interest:
            item['interest']=interest
        item['url']=row['url'] or forum.link(chat,row['id'])
        if not albums.FILE.fullmatch(item['photo']):
            item['photo']=''
        result.append(item)
    return result


def dismiss(c,id):
    if not available(c):
        return False
    return bool(c.execute(_RETIRE+" WHERE id=? AND dismissed=0 AND edition='' AND state<>'Добавлено'",
                          (id,)).rowcount)


def deactivate(c,keys):
    if not available(c):
        return
    c.executemany(_RETIRE+""" WHERE dismissed=0 AND (edition=? OR edition IN (
                         SELECT m.edition FROM family_members m
                         JOIN family_members removed ON removed.family=m.family
                         WHERE removed.edition=? AND NOT EXISTS (
                            SELECT 1 FROM family_members member JOIN editions e ON e.key=member.edition
                            WHERE member.family=m.family AND e.favorite=1)))""",[(key,key) for key in keys])


def rekey(c,old_key,d):
    """Follow the forwarded offer when the owner changes its edition association."""
    if old_key==d['key'] or not available(c):
        return
    url=d['url'].lower()
    if not c.execute("""SELECT 1 FROM forum_inbox WHERE dismissed=0 AND edition=? AND url=?""",
                     (old_key,url)).fetchone():
        return
    if c.execute("""SELECT 1 FROM listings WHERE edition=? AND json_extract(value,'$.url')=? COLLATE NOCASE""",
                 (old_key,url)).fetchone():
        return
    c.execute("UPDATE forum_inbox SET edition=? WHERE dismissed=0 AND edition=? AND url=?",
              (d['key'],old_key,url))
    if c.execute('SELECT 1 FROM family_members WHERE edition=?',(d['key'],)).fetchone():
        my_collection.favorite(c,d['key'],True,enqueue=s.repost_jobs_allowed.get(),edition=True)


def priority_keys(c):
    if not available(c):
        return set()
    return {r[0] for r in c.execute("""SELECT DISTINCT member.edition FROM forum_inbox i
        JOIN family_members target ON target.edition=i.edition
        JOIN family_members member ON member.family=target.family
        JOIN editions e ON e.key=member.edition
        WHERE i.dismissed=0 AND EXISTS (
            SELECT 1 FROM family_members m JOIN editions f ON f.key=m.edition
            WHERE m.family=target.family AND f.favorite=1)""")}


def priority_urls(c):
    keys=priority_keys(c)
    if not available(c):
        return set()
    return {url for url,edition,state in c.execute("""SELECT url,edition,state FROM forum_inbox
                                                        WHERE dismissed=0 AND url<>''""")
            if edition in keys or not edition and state!='Добавлено'}


def _offers(c,url):
    for value,files in c.execute("""SELECT l.value,a.files FROM listings l LEFT JOIN albums a ON a.lot=l.lot
                                    WHERE json_extract(l.value,'$.url')=? COLLATE NOCASE""",(url,)):
        item=json.loads(value)
        if (not item.get('source_superseded') and sale_policy.active_result(c,item)
                and not sale_policy.replaced_heading(c,item)):
            yield item,files


def eligible(c,item):
    import nsfw_policy
    key=nsfw_policy.identity(item)
    if (s.meta(c,'nsfw:veto:'+key) or s.meta(c,'nsfw:conflict:'+key)
            or nsfw_policy.explicit_age_conflict(item)):
        return False
    model=s.meta(c,'nsfw:model-feedback:'+key,{})
    feedback=s.meta(c,'nsfw:feedback:'+key,{})
    if feedback.get('sale_unverified'):feedback={}
    if model and not feedback and item.get('nsfw_reason')!=nsfw_policy.SOURCE_RULE_REASON:
        if model.get('decision')!=item.get('nsfw_status') or not nsfw_policy.model_matches(c,item,model):
            return False
    if item.get('nsfw_status')=='excluded':
        return not item.get('nsfw') and (feedback or model).get('decision')=='excluded'
    return item.get('nsfw_status')!='review' and (not item.get('nsfw') or nsfw_policy.confirmed(item))


def choices(c,url):
    if not url:
        return {}
    return {item['key']:item for item,_ in _offers(c,url) if eligible(c,item)
            and collection_sources.allows(collection_sources.policy(c),item)}


def _favorite(c,row,item,enqueue=True):
    key=item['key']
    owned=c.execute('UPDATE editions SET favorite=1 WHERE key=? AND favorite=0',(key,)).rowcount
    if owned and enqueue and s.repost_jobs_allowed.get():
        comparisons.enqueue(c,key)
    c.execute("UPDATE forum_inbox SET edition=?,owned=?,variants='' WHERE id=?",(key,owned,row['id']))


def unbind(c,row):
    """Withdraw only a star created by this unconfirmed forward."""
    if not row['edition']:
        return
    if row['owned']:
        other=c.execute("""SELECT id FROM forum_inbox WHERE edition=? AND id<>? AND dismissed=0
                          ORDER BY state='Добавлено' DESC,id LIMIT 1""",(row['edition'],row['id'])).fetchone()
        if other:
            c.execute('UPDATE forum_inbox SET owned=1 WHERE id=?',(other[0],))
        else:
            c.execute('UPDATE editions SET favorite=0 WHERE key=?',(row['edition'],))
            comparisons.cancel(c,row['edition'])
    c.execute("UPDATE forum_inbox SET edition='',owned=0 WHERE id=?",(row['id'],))


def _choice_row(c,id):
    if not available(c):
        return None
    return c.execute("""SELECT * FROM forum_inbox WHERE id=? AND dismissed=0
                        AND edition='' AND state='Нужна проверка'""",(id,)).fetchone()


def choice_labels(c,id,url):
    row=_choice_row(c,id)
    if not row or not row['url'] or row['url'].lower()!=url.lower():
        return {}
    items=composition.choices(c,row)
    labels={}
    for key,item in items.items():
        fields=('name','variant','scale','maker','jan','character','franchise')
        parts=list(dict.fromkeys(filter(None,(item.get(k) for k in fields))))
        if item.get('price'):
            parts.append(f"{item['price']:g} {item['currency']}")
        if item.get('deposit'):
            parts.append(f"Депозит {item['deposit']:g} {item['currency']}")
        label=' · '.join(parts)
        if label in labels.values():
            label+=f" · {item.get('evidence','')[:100]} · {len(labels)+1}"
        labels[key]=label
    return labels


def bind_choice(c,id,edition,*,enqueue=True):
    row=_choice_row(c,id)
    if not row:
        return False
    import forum_inbox
    item=composition.choices(c,row).get(edition)
    if not item:
        return False
    try:
        forum_inbox._identity(item)
    except ValueError:
        return False
    _favorite(c,row,item,enqueue)
    forum_inbox.complete(c,row,item,enqueue=enqueue)
    return True


def bind(c,row):
    """Only a current, fully checked single product can be added automatically."""
    if not row['url'] or row['dismissed'] or row['edition']:
        return None
    for _,files in _offers(c,row['url']):
        if not row['photo']:
            for name in json.loads(files or '[]'):
                if albums.FILE.fullmatch(name):
                    c.execute("UPDATE forum_inbox SET photo=? WHERE id=? AND photo=''",(name,row['id']))
                    break
    data=composition.evidence(c,row)
    if not data or data['status']!='single':
        return None
    offers=composition.available(c,row,data)
    if not offers or len(offers)>1 and not data['report']['routes']:
        return None
    _favorite(c,row,offers[0])
    return offers[0]


def on_store(c,d):
    """Called after all offers in the transaction have been written."""
    if not available(c):
        return
    row=c.execute("""SELECT * FROM forum_inbox WHERE url=? AND dismissed=0
                     AND edition='' AND state<>'Добавлено'""",(d['url'].lower(),)).fetchone()
    if not row:
        return
    # A feed import can add the previously missing block. The inbox worker
    # verifies the whole post before a star or search can be created.
    data=composition.evidence(c,row)
    if data and row['state']=='Нужна проверка' and data['snapshot']!=composition.snapshot(c,row['url']):
        c.execute("UPDATE forum_inbox SET state='Ожидает',attempt=0 WHERE id=?",(row['id'],))


def on_decision(c,row,decision):
    """A confirmed repost can be the only reason to save the reviewed offer."""
    if not available(c):
        return
    import forum_inbox
    import nsfw_policy
    for candidate in row.get('items',[row['item']]):
        inbox=c.execute("""SELECT * FROM forum_inbox WHERE url=? AND dismissed=0
                           AND edition='' AND state<>'Добавлено'""",(candidate['url'].lower(),)).fetchone()
        if not inbox or nsfw_policy.explicit_age_conflict(candidate):
            continue
        item=nsfw_policy.apply_feedback(c,dict(candidate,nsfw=decision=='adult',nsfw_status=decision,
                                               nsfw_reason=row.get('reason','')))
        if not eligible(c,item):
            continue
        data=composition.evidence(c,inbox)
        if data:
            forum_inbox.category_changed(c,inbox,data,candidate,item)
            continue
        if inbox['state']=='Нужна проверка':
            c.execute("UPDATE forum_inbox SET state='Ожидает',attempt=0 WHERE id=?",(inbox['id'],))
