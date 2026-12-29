"""Secondary, snapshot-only audit of already catalogued single-frame VK publications."""
from collections import defaultdict
from contextlib import nullcontext
import re

import source_alignment as align
from domain import dispatch_origin, digest, now
import storage as s


def scale_caption(d):
    """Strip redundant measurements only when they repeat the structured fields."""
    value=d.get('variant') or ''
    scale=d.get('scale')
    if not scale or not d.get('height_cm'):return d
    match=re.fullmatch(r'(?:масштаб\s+)?'+re.escape(scale)+r'(?:,\s*(\d+(?:[.,]\d+)?)\s*см)?',value,re.I)
    if match and (not match[1] or float(match[1].replace(',','.'))==d['height_cm']):
        return dict(d,variant='')
    return d


def mapping(vk,tg):
    if len(vk)!=len(tg) or not vk:return
    scales={d.get('scale') for d in vk}
    if len(scales)!=len(vk) or scales!={d.get('scale') for d in tg}:return
    out=[]
    for i,d in enumerate(vk):
        j=next(k for k,b in enumerate(tg) if b['scale']==d['scale'])
        b=tg[j]
        if (not d.get('height_cm') or not d.get('character') or not d.get('franchise')
                or not d.get('price') or not d.get('currency') or not d.get('shop_id')
                or not d.get('date') or not b.get('character') or d.get('status')!='preorder'
                or not all(d.get(key)==b.get(key) for key in
                           ('shop_id','height_cm','price','currency','deposit','date','status','production','franchise'))
                or {d.get('condition'),b.get('condition')}-{'new','unknown'}
                or not align.compatible(scale_caption(d),scale_caption(b))):return
        if dispatch_origin(d)!=dispatch_origin(b):
            # A sole quote with an unspecified route remains unspecified. Never copy a route.
            if (len(vk)!=1 or dispatch_origin(d) or not align.policy.confirmed(d)
                    or not align.policy.confirmed(b)):return
        out.append((i,j))
    return out


def candidates(c):
    rows,_,_,posts=align.shared.inventory(c)
    pending={d['url'] for r in rows.values() if r['state']=='pending' for d in r.get('items',[r['item']])}
    index=defaultdict(list)
    def key(d):
        return d.get('shop_id'),d.get('date'),d.get('currency'),d.get('price'),d.get('deposit'),align.model(d)[0]
    for url,es in posts.items():
        if align._platform(url)=='Telegram':
            for e in es:index[key(e['item'])].append(e)
    jobs={};plans=[];seen=set()
    for u,es in sorted(posts.items()):
        if align._platform(u)!='VK':continue
        for e in es:
            d=e['item']
            if len(e['files'])!=1 or not d.get('price') or not align.model(d)[0]:continue
            for b in index[key(d)]:
                v=b['item']['url']
                if (u,v) in seen or e['family']==b['family'] or len(b['files'])<2:continue
                seen.add((u,v))
                other=posts[v]
                links=mapping([x['item'] for x in es],[x['item'] for x in other])
                if (u in pending or v in pending or any(len({x['family'] for x in entries})!=1
                    or len({x['variant'] for x in entries})!=len(entries) for entries in (es,other))):
                    links=None
                token=digest(u,v)
                jobs[token]=[e['files'][0],b['files']]
                plans.append(dict(token=token,vk=u,tg=v,name=b['item']['name'],left=es,right=other,links=links))
    return plans,jobs


def link(c,folder,p,blocked,inv):
    entries=p['left']+p['right']
    keys={e['edition'] for e in entries}
    if len(keys)!=len(entries):raise ValueError('repeated edition')
    shops=s.rows(c,'shops')
    rule=align.collection_sources.policy(c)
    promo=align.albums.promotional_frames(folder)
    for group in (p['left'],p['right']):
        root=group[0]['family']
        current=align.category._current(c,root,inv)
        if (len(current)!=len(group) or any(pr['protected'] for _,pr in current)
                or s.meta(c,'family-category-owner:'+root) or s.meta(c,'owner-family-presentation:'+root)):
            raise ValueError('protected family')
        for e in group:
            d=e['item']
            align.check_owner(c,d)
            if (e['manual'] or d.get('identity_ambiguous') or d.get('source_superseded')
                    or not d.get('source_fingerprint') or align._source_owner(d,shops)!=d['shop_id']
                    or not align.collection_sources.allows(rule,d) or s.meta(c,'shared-gallery-owner:'+digest(d['url']))
                    or e['files']!=group[0]['files'] or promo.intersection(e['files'])
                    or not align._complete_gallery(folder,d,e['files'])
                    or d.get('nsfw_status') not in ('adult','',None)
                    or c.execute('SELECT count(*) FROM listings WHERE edition=?',(e['edition'],)).fetchone()[0]!=1):
                raise ValueError('incomplete or protected publication')
    align.verify_members(c,p['right'],blocked)
    align.validate_keys(c,keys,blocked)
    scales={e['edition']:e['item']['scale'] for e in entries}
    for left,right in c.execute("SELECT left_key,right_key FROM duplicate_feedback WHERE decision='same'"):
        if left in keys and right in keys and scales[left]!=scales[right]:
            raise ValueError('previous cross-scale decision')
    for k in keys:
        if c.execute('''SELECT 1 FROM duplicate_review_features f LEFT JOIN duplicate_review_answers a USING(case_id)
            WHERE (left_key=? OR right_key=?) AND (a.status IS NULL OR a.status!='applied')''',(k,k)).fetchone():
            raise ValueError('open comparison')
    roots={e['family'] for e in entries}
    delivered={align.families.resolve(c,row[0]) for row in c.execute('SELECT family FROM forum_posts')}&roots
    if len(delivered)>1:raise ValueError('two publication histories')
    target=next(iter(delivered),p['right'][0]['family'])
    align.merge.merge(c,keys,target=target,preserve_variants=True)
    # Keep every published variant ID. Only move the unpublished counterpart.
    for i,j in p['links']:
        a,b=p['left'][i],p['right'][j]
        if a['family']!=target:a,b=b,a
        c.execute('UPDATE family_members SET variant=? WHERE family=? AND edition=? AND variant=?',
                  (a['variant'],target,b['edition'],b['variant']))
    current=align.category._current(c,target)
    if (len(current)!=len(entries) or any(pr['protected'] for _,pr in current)
            or len({pr['variant'] for _,pr in current})!=len(p['links'])):
        raise ValueError('failed variant postcondition')
    for i,j in p['links']:
        if len({align.families.membership(c,e['edition'])['variant'] for e in (p['left'][i],p['right'][j])})!=1:
            raise ValueError('changed variant mapping')
    owner=dict(source='verified-model-link',category='adult',at=now(),
               anchor_lots=[e['item']['lot'] for e in p['right']],**align.category._evidence(current))
    s.remember(c,'family-category-owner:'+target,owner)
    align.category.attach_confirmed_snapshot(c,target,[pr for _,pr in current])
    return target


def run(path,*,expected=None):
    from mlhub_link import gate
    folder=path.parent
    with s.db(path,read_only=True) as c:
        plans,jobs=candidates(c)
    def stamp():
        return align.media_stamp(folder,[dict(entries=p['left']+p['right']) for p in plans])
    files=stamp()
    with gate('figures.neighbors',count=len(jobs),wait=True) if jobs else nullcontext():
        proof=align.pixel_matches(folder,jobs)
    report=[]
    with s.db(path) as c:
        if candidates(c)!=(plans,jobs) or files!=stamp():raise ValueError('stale inventory')
        _,blocked=align.reservations(c,folder)
        inv=align.category._source_inventory(c)
        for p in plans:
            row=dict(vk=p['vk'],tg=p['tg'],name=p['name'],matches=proof[p['token']])
            report.append(row)
            if not row['matches'] or not p['links']:continue
            if sum(bool(q['links']) and (q['vk']==p['vk'] or q['tg']==p['tg']) for q in plans)!=1:continue
            c.execute('SAVEPOINT link')
            try:
                family=link(c,folder,p,blocked,inv)
                row.update(family=family,options=len(p['links']))
                s.remember(c,'source-alignment:'+p['token'],dict(row,at=now(),version=align.VERSION))
            except ValueError as err:
                c.execute('ROLLBACK TO link')
                row['reason']=str(err)
            finally:c.execute('RELEASE link')
        signature=digest(align.VERSION,align.crop_proof.VERSION,align.json.dumps([plans,files,report],sort_keys=True))
        if expected is None:c.rollback()
        elif expected!=signature:raise ValueError('archive result changed')
    return dict(signature=signature,committed=expected is not None,rows=report)
