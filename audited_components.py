"""Offline second pass. Only exact, individually audited previews may be applied."""
from collections import defaultdict
from itertools import combinations
import hashlib
import json
from pathlib import Path

import albums
import batch_review
import comparison_advice as advice
import identity_merge as identity
import nightly_review as nightly
import nsfw_policy
import related_review as related
import storage
import verified_components as verified
from domain import norm
from verified_source_family_link import _complete_gallery


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def support(job,parts,groups,forecasts):
    slots={key:i for i,part in enumerate(parts) for key in part}
    for cid in job['cases']:
        row=forecasts.get(cid)
        if not row or len(row['keys'])!=2 or not set(row['keys'])<=slots.keys():return False
        a,b=row['keys']
        if row['revision']!=batch_review.identity_revision(groups,[a,b]):return False
        if not verified.local_support(row,'same' if slots[a]==slots[b] else 'variants'):return False
    return True


def protected(c,job,offers):
    if any(storage.meta(c,p+f) for f in job['families'] for p in
           ('family-category-owner:','owner-family-presentation:')):return True
    if any(storage.meta(c,'owner-variant-label:'+k) for k in job['keys']):return True
    labels=set()
    for d in offers:
        key=nsfw_policy.identity(d)
        if (storage.meta(c,'shared-gallery-owner:'+storage.digest(d['url']))
                or storage.meta(c,'nsfw:conflict:'+key) or nsfw_policy.explicit_age_conflict(d)
                or d.get('source_replaced') or d.get('source_superseded')):return True
        status=d.get('nsfw_status')
        if status and status not in ('adult','excluded'):return True
        if status:labels.add(status)
        if d.get('nsfw'):labels.add('adult')
        feedback=storage.meta(c,'nsfw:feedback:'+key,{})
        if feedback and (not status or feedback.get('decision')!=status):return True
        if storage.meta(c,'nsfw:veto:'+key) and status!='excluded':return True
    return len(labels)>1


def uniform(items,fields):
    return all(items[0].get(f) and len({d.get(f) for d in items})==1 for f in fields)


def priced_set(items):
    if len(items)!=3 or not uniform(items,('url','source_fingerprint','shop_id','currency','scale','height_cm')):return False
    singles=[d for d in items if d.get('character') and d.get('variant')=='Отдельная фигурка '+d['character']]
    sets=[d for d in items if d.get('variant')=='Набор из двух персонажей']
    if len(singles)!=2 or len(sets)!=1:return False
    a,b=singles
    return (a['character']!=b['character'] and sets[0]['character'] in
            (a['character']+' & '+b['character'],b['character']+' & '+a['character'])
            and a['price']==b['price']<sets[0]['price']<=a['price']+b['price'])


def repost(groups,keys,complete):
    """Each edition must carry the very same post, including the complete photo list."""
    by_key=[]
    for k in keys:
        versions=set()
        for d in groups[k].offers:
            files=frozenset(groups[k].media_state[d['lot']][0])
            versions.add((d['url'],d['shop_id'],d['price'],d.get('deposit'),d['currency'],files))
        by_key.append(versions)
    for url,shop,price,deposit,currency,files in set.intersection(*by_key):
        if not url.startswith('https://t.me/') or len(files)<3:continue
        source=[d for k in keys for d in groups[k].offers if d['url']==url]
        if len({d.get('source_fingerprint') for d in source if d.get('source_fingerprint')})!=1:continue
        if any(d.get('variant') or d.get('photo_scope')=='shared' for d in source):continue
        if any(not complete[d['lot']] and (d.get('source_photo_count') or d.get('gallery_urls')) for d in source):continue
        if any(frozenset(groups[k].media_state[d['lot']][0])!=files
               for k in keys for d in groups[k].offers if d['url']==url):continue
        if any(complete[d['lot']] and d.get('source_fingerprint') for d in source):return url


def proof(data,groups,keys,parts):
    items=[d for k in keys for d in groups[k].offers]
    if not items or any(not d.get('shop_id') or not d.get('character') or not d.get('maker')
                        or not d.get('price') or d['price']<=0 or not d.get('currency') for d in items):return
    if len({norm(d['maker']) for d in items})!=1:return
    if any(len({d[f] for d in items if d.get(f)})>1 for f in ('scale','height_cm','jan')):return
    if not any(uniform(items,[f]) for f in ('scale','height_cm')):return
    complete={}
    for k in keys:
        for d in groups[k].offers:
            files=set(groups[k].media_state[d['lot']][0])
            if not files or not all(albums.usable(data,f) for f in files):return
            complete[d['lot']]=_complete_gallery(data,d,files)
    if len(parts)==1 and (url:=repost(groups,keys,complete)):
        if all(not d.get('variant') and (d['url']==url or complete[d['lot']]) for d in items):
            return 'same-post'
    if not all(complete.values()) or not all(d.get('source_fingerprint') for d in items):return
    if len(parts)==3 and len(keys)==3 and priced_set(items):return 'priced-set'
    slots={k:i for i,part in enumerate(parts) for k in part}
    if len(items)!=len(keys) or any(len(part)<2 for part in parts):return
    delivery=sorted(d.get('variant') or '' for d in items)==sorted(
        ['', 'Поставка из Тайваня', 'Поставка из Китая, возможна цензура'])
    if delivery:
        routes=[d for d in items if d.get('variant')]
        if len(parts)!=1 or not uniform(routes,['url','source_fingerprint','shop_id']):return
    elif len(parts)==1:
        if any(d.get('variant') or d.get('model_family') for d in items):return
    elif len(parts)!=2 or sorted(d.get('variant') or '' for d in items)!=sorted(
            ['', 'Стандартная версия','Original Color','Original Color']):return
    for a,b in combinations(keys,2):
        x,y=groups[a],groups[b]
        if slots[a]!=slots[b]:
            if identity.overlap(x.photos,y.photos):return
            continue
        if delivery:
            if len(identity.overlap(x.photos,y.photos))<5:return
        elif len(identity.overlap(x.trusted,y.trusted))<5:return
    return 'delivery' if delivery else 'gallery'


def candidate(c,data,job,groups,forecasts,seal):
    if job['state'] not in ('independent','investigate'):return
    keys=[k for k in job['keys'] if k not in job.get('retired',{})]
    if len(keys)<2:return
    rows=verified.evidence(groups,keys)
    offers=[o for row in rows for o in row['offers']]
    key=advice.advice_key(advice.brief(offers),[job['keys'],rows])
    result=advice.read(data/'nsfw-vision'/'comparison-advice'/(key+'.json'))
    if result.get('state')!='done' or result.get('model')!=advice.MODEL:return
    answer=result['answer']
    if answer['verdict'] not in ('single','family'):return
    parts=verified.partition(keys,rows,answer['options'])
    if not parts or not support(job,parts,groups,forecasts):return
    members={k:(f,v) for k,f,v,m in c.execute('SELECT edition,family,variant,manual FROM family_members')
             if k in job['keys'] and not m}
    if set(members)!=set(job['keys']):return
    full=verified.extend(parts,job.get('retired',{}),members)
    items=[d for k in keys for d in groups[k].offers]
    if not full or protected(c,job,items):return
    rule=proof(data,groups,keys,parts)
    if not rule:return
    frames={name for o in offers for name in o['files']}
    content={name:hashlib.sha256((data/'media'/name).read_bytes()).hexdigest() for name in frames}
    return dict(rule=rule,parts=full,cases=job['cases'],signature=digest([
        seal,rule,content,job,rows,answer,members,related.snapshot(c,job['keys']),
        [forecasts[cid] for cid in job['cases']],[(k,groups[k].photos,groups[k].trusted) for k in keys]]))


def checked_report(w):
    path=w/nightly.IDENTITY_PREDICTIONS
    raw=path.read_bytes()
    snapshot=nightly.read_json(w/nightly.IDENTITY_CANDIDATES)
    seal=dict(input=nightly.identity_forecasts.scoring_signature(snapshot,w),output=hashlib.sha256(raw).hexdigest())
    if nightly.read_json(path.with_suffix('.cache.json'))!=seal:raise ValueError('Stale predictions')
    report=json.loads(raw)
    if report['model_scope']!=nightly.read_json(w/'auto-identity-learning-report.json')['scope']:
        raise ValueError('Stale training scope')
    for name in ('audited_components','verified_components','related_review','duplicate_review_live','nsfw_policy'):
        seal[name]=hashlib.sha256(Path(__file__).with_name(name+'.py').read_bytes()).hexdigest()
    return report,seal


def run(data,db,*,approved=None):
    from duplicate_review_live import Review
    from mlhub_link import gate
    live=approved is not None
    if live and (not approved or db.resolve()!=(data/'personal.sqlite').resolve()):
        raise ValueError('Explicit selection and working catalogue required')
    if not live and db.samefile(data/'personal.sqlite'):raise ValueError('Preview needs a copy')
    w=data/'nsfw-vision'
    manifest=nightly.read_json(data/'duplicate-review-current.json')
    report,seal=checked_report(w)
    forecasts={r['case_id']:r for r in report['rows']}
    with gate('figures.neighbors',wait=True):
        groups,_=identity.read_snapshot(db)
        review=Review(db,manifest)
        with storage.db(db,read_only=True) as c:
            jobs=list(related.scan(c,manifest,groups))
            plans=[(j,p) for j in jobs if (p:=candidate(c,data,j,groups,forecasts,seal))
                   and (not live or p['signature'] in approved)]
        if live and {p['signature'] for j,p in plans}!=set(approved):raise ValueError('Preview changed')
        if not plans:return []
        with storage.db(db) as c:
            anchors=nightly.owner_anchors(c)
            affected=[groups[k] for j,_ in plans for k in j['keys'] if k in groups]
            if not identity.snapshot_unchanged(c,groups,affected):raise ValueError('Offers changed')
            current=list(related.scan(c,manifest,groups))
            for j,p in plans:
                if j not in current or candidate(c,data,j,groups,forecasts,seal)!=p:raise ValueError('Evidence changed')
                before=related.snapshot(c,j['keys'])
                closed=review._apply_partition(c,p['parts'],None,{},lambda:None,
                    'audited-'+p['rule'],'Проверены состав, продавцы и фото. Снимок '+p['signature'])
                actual=defaultdict(set)
                for k,f,v in c.execute('SELECT edition,family,variant FROM family_members'):
                    if k in j['keys']:actual[f,v].add(k)
                if (set(closed)!=set(j['cases']) or len({f for f,v in actual})!=1 or
                        set(map(frozenset,p['parts']))!=set(map(frozenset,actual.values())) or
                        related.snapshot(c,j['keys'])!=before):raise ValueError('Postcondition failed')
            if (nightly.owner_anchors(c)!=anchors or nightly.read_json(data/'duplicate-review-current.json')!=manifest
                    or checked_report(w)[1]!=seal):
                raise ValueError('Model, queue or owner decisions changed')
            if not live:c.rollback()
        return [p for j,p in plans]
