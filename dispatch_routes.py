"""A shipping choice is commercial data, not a new sculpt or a new category."""
from collections import defaultdict
import json
import re
import review_media

import albums
import collection_sources
import duplicate_review_pilot as pilot
import families
import family_category
import identity_merge
import nsfw_policy
import storage as s
from domain import digest, dispatch_label, dispatch_origin, norm, now

DECISION='Одна комплектация. Разные цены отправки из Китая и Тайваня.'
VK_SOURCE='https://vk.ru/sugoitoys'
VK_OWNER='-213494634'
VK_POST=re.compile(rf'https://vk\.ru/wall{VK_OWNER}_[1-9][0-9]*')
TG_POST=re.compile(r'https://t\.me/sugoitoys(?:uncensored)?/[1-9][0-9]*')


def trusted_post(url):
    """Canonical post addresses only. The current shop binding is checked separately."""
    return bool(VK_POST.fullmatch(url) or TG_POST.fullmatch(url))


def _source(c,items,shops):
    first=items[0]
    url=first['url']
    if not trusted_post(url):return False
    vk=bool(VK_POST.fullmatch(url))
    source=VK_SOURCE if vk else url.rsplit('/',1)[0]
    if vk and any(d.get('source_url')!=source for d in items):return False
    if any(d['url']!=url or d.get('source_url') not in ('',None,source)
           or norm(d.get('vendor') or '').replace(' ','') not in ('sugoitoys','sugoitoysuncensored')
           for d in items):return False
    rule=collection_sources.policy(c)
    if rule is not None and not all(collection_sources.allows(rule,d) for d in items):return False
    if vk:
        import vk_dataset
        owners=(s.meta(c,'vk:browser-owner:'+source),vk_dataset.confirmed_owner(c,source))
        if any(value is not None and str(value)!=VK_OWNER for value in owners):return False
    matches=[shop for shop in shops if any(src['url'].rstrip('/')==source and src['role'] not in ('Правила','Отзывы')
                                          for src in shop['sources'])]
    return len(matches)==1 and matches[0]['id']==first.get('shop_id') and matches[0]['name'].casefold()=='sugoi toys'


def _commercial_pair(c,a,b,shops):
    if not pilot.dispatch_pair([a],[b]) or not _source(c,[a,b],shops):return False
    if not a.get('franchise') and not all(pilot.named_dispatch_release(d) for d in (a,b)):return False
    if any((d.get('deposit') or 0)>d['price'] or d.get('source_replaced') or d.get('defects')
           or nsfw_policy.explicit_age_conflict(d) for d in (a,b)):return False
    if any(a.get(field)!=b.get(field) for field in ('status','nsfw_status','nsfw','date','expected_by','deadline','released_on')):return False
    if a.get('nsfw_status') in ('review','excluded'):return False
    for d in (a,b):
        text=' '.join([d.get(k) or '' for k in ('name','variant','evidence')]+(d.get('tags') or []))
        if re.search(r'(?i)\b(?:с элементами 18\+|без цензуры|цензурирован\w*|цензурн\w*|нецензурн\w*)',text):return False
        if re.search(r'(?i)цензур',text) and dispatch_label(d)!='Китай · возможна цензура':return False
    return True


def _protected_answers(c,keys):
    """A replaced HTML case can still have an owner answer awaiting application."""
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone():return False
    return bool(c.execute("""SELECT 1 FROM duplicate_review_answers a, json_each(a.keys_json) k
                             WHERE k.value IN (?,?) AND (a.decision!='same' OR a.status!='applied')
                             LIMIT 1""",keys).fetchone())


def _same_album(c,entries):
    first,second=entries
    files=set(first['files'])
    if len(files)<2 or files!=set(second['files']):return False
    urls=first['item'].get('gallery_urls') or []
    cache=first['item'].get('gallery_cache') or {}
    if urls and (len(set(urls))!=len(files) or len(urls)!=len(files)):return False
    for r in entries:
        d=r['item']
        if d.get('source_photo_count')!=len(files) or len(r['files'])!=len(files):return False
        if (d.get('gallery_urls') or [])!=urls or d.get('gallery_source') not in ('',None,d['url']):return False
        mapping=d.get('gallery_cache') or {}
        if not set(mapping)<=set(urls) or not set(mapping.values())<=files:return False
        if any(cache.get(u,name)!=name for u,name in mapping.items()):return False
        if not _album_current(c,r):return False
    return True


def _eligible(c,folder,entries,shops,blocked,inventory):
    a,b=(r['item'] for r in entries)
    if not _commercial_pair(c,a,b,shops):return False
    if a['lot']==b['lot'] or not (a.get('scale') or a.get('height_cm') or a.get('model_family')):return False
    if not _same_album(c,entries):return False
    if not all(albums.usable(folder,name) for name in entries[0]['files']):return False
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
    if VK_POST.fullmatch(item['url']):
        cache=item.get('gallery_cache') or {}
        if cache and set(cache)==set(item.get('gallery_urls') or []) and set(cache.values())==set(files):return True
    return set(files)==set(review_media.cached_files(c,item))


def revalidate(c,previous,candidate,*,files=None):
    """Reopen only an automatic link whose commercial proof has changed."""
    if not previous or not trusted_post(previous.get('url','')):return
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
            and _commercial_pair(c,candidate,other,s.rows(c,'shops'))
            and all(candidate.get(field)==previous.get(field) for field in
                    ('source_photo_count','source_fingerprint','gallery_urls','gallery_source','gallery_cache','photo_scope'))
            and (files is None or files==record.get('files'))):return
    if any(families.membership(c,key)['manual'] for key in keys):return
    if s.meta(c,'family-category-owner:'+record['family'],{}).get('catalog_snapshot'):return
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone():
        if c.execute("""SELECT 1 FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d ON d.case_id=a.case_id
                        WHERE d.kind IS NULL AND ? IN (SELECT value FROM json_each(a.keys_json))
                          AND ? IN (SELECT value FROM json_each(a.keys_json))""",keys).fetchone():return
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
    if source!=a['url'] or not _commercial_pair(c,a,b,s.rows(c,'shops')):return False
    if any(entry.get('manual') for entry in offers) or not _same_album(c,offers):return False
    if any(d.get('source_fingerprint')!=a['source_fingerprint'] for d in related):return False
    if any(nsfw_policy.explicit_age_conflict(d) for d in (a,b,*related)):return False
    return not s.meta(c,'shared-gallery-owner:'+digest(source))


def reconcile(c,folder,*,urls=None,manifest=None):
    """Recheck the current database inside the caller's transaction. Preserve both lots."""
    import nightly_review
    if not c.in_transaction:raise ValueError('Требуется транзакция')
    if urls is not None and not urls:return []
    reserved_cases,reserved,pairs=nightly_review.reserved(c)
    blocked={key for pair in pairs for key in pair}
    if urls is not None and not any(trusted_post(url) for url in urls):return []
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
        if any(spec['id'] in reserved_cases or set(spec['keys'])!=set(keys) for key in keys for spec in cases[key]):continue
        if any(s.meta(c,'owner-family-presentation:'+family) for family in roots):continue
        if families.separation_reason(c,roots):continue
        members=[dict(row) for row in c.execute('SELECT * FROM family_members') if row['family'] in roots]
        if any(m['manual'] or m['edition'] in blocked for m in members):continue
        if any(len([i for i in members if i['variant']==m['variant']])>1 for m in members if m['edition'] in keys):continue
        if len(roots)>1 and len(members)!=2:continue
        if any(r['edition'] in keys and source!=url for source,offers in by_source.items() for r in offers):continue
        if any(c.execute('SELECT 1 FROM duplicate_feedback WHERE (left_key=? OR right_key=?) AND decision!=?',(key,key,'same')).fetchone() for key in keys):continue
        if _protected_answers(c,keys):continue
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
