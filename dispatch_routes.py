"""A shipping choice is commercial data, not a new sculpt or a new category."""
from collections import defaultdict
import json
import review_media

import albums
import duplicate_review_pilot as pilot
import families
import family_category
import identity_merge
import nsfw_policy
import sale_policy
import storage as s
from domain import digest, dispatch_origin, now

DECISION='Одна комплектация. Разные цены отправки из Китая и Тайваня.'


def _source(c,items,shops):
    first=items[0]
    source=first.get('source_url') or first['url'].rsplit('/',1)[0]
    if source not in ('https://t.me/sugoitoysuncensored','https://t.me/sugoitoys'):return False
    if any(d.get('source_url') not in ('',None,source) or not d['url'].startswith(source+'/')
           or not d['url'].removeprefix(source+'/').isdigit() for d in items):return False
    return any(shop['id']==first.get('shop_id') and shop['name'].casefold()=='sugoi toys'
               and any(src['url'].rstrip('/')==source and src['role'] not in ('Правила','Отзывы')
                       for src in shop['sources']) for shop in shops)


def _eligible(c,folder,entries,shops,blocked,inventory):
    a,b=(r['item'] for r in entries)
    if not pilot.dispatch_pair([a],[b]) or not _source(c,[a,b],shops):return False
    if a['lot']==b['lot'] or not (a.get('scale') or a.get('height_cm') or a.get('model_family')):return False
    if not a.get('franchise') or a.get('status')!=b.get('status') or a.get('nsfw_status')!=b.get('nsfw_status'):return False
    if a.get('nsfw')!=b.get('nsfw') or a.get('nsfw_status')=='review':return False
    if any(d.get('source_replaced') or nsfw_policy.explicit_age_conflict(d) or d.get('defects') for d in (a,b)):return False
    if any(d.get('date')!=a.get('date') or d.get('expected_by')!=a.get('expected_by') for d in (a,b)):return False
    if any(d.get('source_photo_count')!=len(r['files']) or len(set(r['files']))!=len(r['files'])
           for d,r in zip((a,b),entries)):return False
    files=set(entries[0]['files'])
    if len(files)<2 or files!=set(entries[1]['files']):return False
    if not all(albums.usable(folder,name) for name in files):return False
    if not all(_album_current(c,r) for r in entries):return False
    if any(r['manual'] or r['edition'] in blocked for r in entries):return False
    if s.meta(c,'shared-gallery-owner:'+digest(a['url'])):return False
    for d in (a,b):
        if any(s.meta(c,prefix+d['lot']) for prefix in ('manual-edition:','owner-photo-scope:','photo-assignment:','owner-gallery-order:')):return False
        if any(s.meta(c,prefix+d['key']) for prefix in ('edition:ambiguous:','owner-variant-label:')):return False
        key=nsfw_policy.identity(d)
        if any(s.meta(c,prefix+key) for prefix in ('nsfw:veto:','nsfw:conflict:')):return False
        if s.meta(c,'nsfw:feedback:'+key,{}).get('decision',d.get('nsfw_status'))!=d.get('nsfw_status'):return False
    related,_,source_items=inventory
    if any(nsfw_policy.explicit_age_conflict(d) for d in source_items[a['url']]):return False
    if any(nsfw_policy.identity(d) not in {nsfw_policy.identity(a),nsfw_policy.identity(b)} for d in related[a['url']]):return False
    return True


def _album_current(c,entry):
    item=entry['item']
    files=entry['files']
    proof=s.meta(c,'dispatch-album:'+item['lot'],{})
    if proof:
        return proof==dict(revision=nsfw_policy.model_signature(c,item),files=sorted(files))
    return set(files)==set(review_media.cached_files(c,item))


def revalidate(c,previous,candidate,*,files=None):
    """Reopen only an automatic link whose commercial proof has changed."""
    if not previous or not previous.get('url','').startswith('https://t.me/sugoitoys'):return
    url=previous['url']
    meta_key='verified-dispatch:'+digest(url)
    record=s.meta(c,meta_key,{})
    if previous['lot'] not in record.get('lots',[]):return
    keys=record['keys']
    prior=c.execute('SELECT decision,note FROM duplicate_feedback WHERE left_key=? AND right_key=?',keys).fetchone()
    if not prior or tuple(prior)!=('same',DECISION):return
    other_lot=next(lot for lot in record['lots'] if lot!=previous['lot'])
    row=c.execute('SELECT value FROM listings WHERE lot=?',(other_lot,)).fetchone()
    if not row:return
    other=json.loads(row[0])
    if (candidate['key']==previous['key'] and dispatch_origin(candidate)==dispatch_origin(previous)
            and pilot.dispatch_pair([candidate],[other]) and candidate.get('source_photo_count')==previous.get('source_photo_count')
            and not candidate.get('source_superseded') and (files is None or files==record.get('files'))):return
    if any(families.membership(c,key)['manual'] for key in keys):return
    if s.meta(c,'family-category-owner:'+record['family'],{}).get('catalog_snapshot'):return
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone():
        if c.execute("""SELECT 1 FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d ON d.case_id=a.case_id
                        WHERE a.keys_json=? AND d.kind IS NULL""",(json.dumps(keys),)).fetchone():return
    for key,variant in record['variants'].items():
        c.execute('UPDATE family_members SET variant=? WHERE edition=?',(variant,key))
    c.execute('DELETE FROM duplicate_feedback WHERE left_key=? AND right_key=? AND note=?',(*keys,DECISION))
    s.remember(c,'retired-dispatch:'+digest(url,record['at']),record)
    s.remember(c,'dispatch-recheck:'+digest(*keys),keys)
    c.execute('DELETE FROM metadata WHERE key=?',(meta_key,))
    for cid in record.get('cases',[]):
        answer=c.execute("""SELECT a.* FROM duplicate_review_answers a JOIN duplicate_review_derived d ON d.case_id=a.case_id
                            WHERE a.case_id=? AND d.kind='verified-dispatch'""",(cid,)).fetchone()
        if not answer:continue
        s.remember(c,'retired-dispatch-answer:'+cid,dict(answer))
        c.execute('DELETE FROM duplicate_review_answers WHERE case_id=?',(cid,))
        c.execute('DELETE FROM duplicate_review_derived WHERE case_id=?',(cid,))
        s.remember(c,'review-identity-replacement:'+cid,'recheck')


def single_gallery(c,source,offers,related):
    """An identical identity may have two prices and still own the entire album."""
    if len(offers)!=2 or len({entry['variant'] for entry in offers})!=1:return False
    a,b=(entry['item'] for entry in offers)
    if not pilot.dispatch_pair([a],[b]) or not _source(c,[a,b],s.rows(c,'shops')):return False
    if any(entry.get('manual') or not entry.get('files') or len(entry['files'])!=entry['item'].get('source_photo_count')
           for entry in offers):return False
    if len(set(offers[0]['files']))<2 or set(offers[0]['files'])!=set(offers[1]['files']):return False
    if not all(_album_current(c,r) for r in offers):return False
    if any(d.get('source_fingerprint')!=a['source_fingerprint'] for d in related):return False
    if any(nsfw_policy.explicit_age_conflict(d) for d in (a,b,*related)):return False
    return not s.meta(c,'shared-gallery-owner:'+digest(source))


def reconcile(c,folder,*,urls=None,manifest=None):
    """Recheck the current database inside the caller's transaction. Preserve both lots."""
    import nightly_review
    if not c.in_transaction:raise ValueError('Требуется транзакция')
    if urls is not None and not urls:return []
    _,reserved,pairs=nightly_review.reserved(c)
    blocked={key for pair in pairs for key in pair}
    if urls is not None and not any(url.startswith('https://t.me/sugoitoys') for url in urls):return []
    if manifest is None:
        path=folder/'duplicate-review-current.json'
        manifest=nightly_review.read_json(path) if path.is_file() else {'cases':[]}
    cases=defaultdict(list)
    for spec in manifest['cases']:
        if spec.get('kind')=='nsfw' or spec.get('superseded'):continue
        for key in spec.get('keys',[]):cases[key].append(spec)
    inventory=family_category._source_inventory(c)
    by_source=inventory[1]
    pending_urls={d['url'] for row in s.rows(c,nsfw_policy.REVIEW_KIND)
                  if row['state']=='pending' or row['id'] in reserved
                  for d in row.get('items',[row['item']])}
    shops=s.rows(c,'shops')
    result=[]
    for url,entries in by_source.items():
        if url in pending_urls or urls is not None and url not in urls:continue
        if len(entries)!=2 or {dispatch_origin(r['item']) for r in entries}!={'Китай','Тайвань'}:continue
        if len({r['variant'] for r in entries})==1 and len({r['family'] for r in entries})==1:continue
        if not _eligible(c,folder,entries,shops,blocked,inventory):continue
        keys=sorted(r['edition'] for r in entries)
        roots={r['family'] for r in entries}
        if any(set(spec['keys'])!=set(keys) for key in keys for spec in cases[key]):continue
        if any(s.meta(c,'owner-family-presentation:'+family) for family in roots):continue
        if families.separation_reason(c,roots):continue
        members=[dict(row) for row in c.execute('SELECT * FROM family_members') if row['family'] in roots]
        if any(m['manual'] or m['edition'] in blocked for m in members):continue
        if any(len([i for i in members if i['variant']==m['variant']])>1 for m in members if m['edition'] in keys):continue
        if len(roots)>1 and len(members)!=2:continue
        if any(r['edition'] in keys and source!=url for source,offers in by_source.items() for r in offers):continue
        if any(c.execute('SELECT 1 FROM duplicate_feedback WHERE (left_key=? OR right_key=?) AND decision!=?',(key,key,'same')).fetchone() for key in keys):continue
        if any(c.execute("SELECT 1 FROM duplicate_review_answers WHERE case_id=? AND (decision!='same' OR status!='applied')",(spec['id'],)).fetchone() for spec in cases[keys[0]]):continue
        owners={f:s.meta(c,'family-category-owner:'+f) for f in roots}
        if any(owner and (owner.get('catalog_snapshot') or owner.get('category')!=entries[0]['item'].get('nsfw_status')
                          or owner.get('source')!='family-review') for owner in owners.values()):continue
        if len(roots)>1 and any(owners.values()):continue
        partition=defaultdict(list)
        for m in members:
            if m['edition'] not in keys:partition[m['variant']].append(m['edition'])
        # Keep every unrelated variant, seller, quote, album and historical lot intact.
        c.execute('SAVEPOINT shipping_routes')
        try:
            family=identity_merge.merge(c,[m['edition'] for m in members],preserve_variants=True,owner_confirmed=True,
                                         confirmed_variants=[keys,*partition.values()])
            note=DECISION
            c.execute('INSERT OR IGNORE INTO duplicate_feedback VALUES(?,?,?,?,?)',(*keys,'same',note,now()))
            applied=[]
            for spec in cases[keys[0]]:
                cid=spec['id']
                if c.execute('SELECT 1 FROM duplicate_review_answers WHERE case_id=?',(cid,)).fetchone():continue
                c.execute('INSERT INTO duplicate_review_derived(case_id,evidence,created,kind) VALUES(?,?,?,?)',
                          (cid,note,now(),'verified-dispatch'))
                c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                          (cid,json.dumps(keys),'same',note,'applied',note,now()))
                applied.append(cid)
            s.remember(c,'verified-dispatch:'+digest(url),dict(source=url,keys=keys,family=family,
                      lots=sorted(r['item']['lot'] for r in entries),fingerprint=entries[0]['item']['source_fingerprint'],
                      files=sorted(entries[0]['files']),
                      variants={m['edition']:m['variant'] for m in members if m['edition'] in keys},cases=applied,at=now()))
            c.execute('DELETE FROM metadata WHERE key=?',('dispatch-recheck:'+digest(*keys),))
        except ValueError:
            c.execute('ROLLBACK TO shipping_routes')
            continue
        finally:
            c.execute('RELEASE shipping_routes')
        result.append(url)
    return result
