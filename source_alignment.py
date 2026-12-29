"""Join independently proven seller posts before category inference. No training labels."""
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import albums
from background_python import run_python
import collection_sources
import crop_proof
import duplicate_review_pilot as pilot
from domain import Item, accepts, digest, dispatch_origin, norm, now, score
import edition_checks
import families
import family_category as category
import identity_merge as merge
import model_family_link as links
import nsfw_policy as policy
import review_media
import sale_policy
import shared_gallery_resolution as shared
import storage as s
import stores
from verified_source_family_link import _complete_gallery, _platform, _source_owner

VERSION = 'source-alignment-1'


def title(d):
    name = d['name'].casefold()
    if d.get('scale'):
        name = re.sub(r'(?<!\w)'+re.escape(d['scale']).replace('/', r'\s*[/：:]\s*')+r'(?![\w.])', '', name)
    label = norm(name.replace('+',' plus ')).replace('набор из двух фигурок','парный набор')
    return re.sub(r'\bshoujo\b','girl',label)


def model(d):
    return norm(d.get('maker') or '').replace(' ',''), title(d), d.get('scale')


def option(d):
    if norm(d.get('variant') or '') == 'набор из двух фигурок':
        return 'pair:statues'
    return links.option(d)


def compatible(a,b):
    if model(a)!=model(b) or not all(model(a)) or option(a)!=option(b):
        return False
    if len({a.get('production'),b.get('production')}-{None,'','unknown'})>1:return False
    if a.get('shop_id')==b.get('shop_id') and shared.conflicting_product_codes([a,b]):return False
    # Only normalize aliases already established by the complete product title.
    left,right = dict(a),dict(b)
    left['maker']=right['maker']
    if option(a)=='pair:statues':
        left['variant']=right['variant']='Парный набор'
        if a.get('character')!=b.get('character'):
            def names(d):
                return [set(filter(None,map(norm,s.split('/')))) for s in (d.get('character') or '').split(' и ')]
            x,y=names(a),names(b)
            if len(x)!=2 or len(y)!=2 or not all(i & j for i,j in zip(x,y)):return False
            left['character']=right['character']
    # A masked VK post can lack the Telegram seller flag. Category guards run separately.
    if {_platform(a['url']),_platform(b['url'])}=={'VK','Telegram'}:
        left['nsfw']=right.get('nsfw')
    return links.compatible_edition(a,b) and not merge.conflicts(left,right)


def quote(d):
    return dispatch_origin(d),d.get('currency'),d.get('price'),d.get('deposit')


def parallel(incoming, anchors):
    """Require a complete bijection of options, allowing typed shipping alternatives."""
    groups=defaultdict(list)
    for d in incoming:
        if not d.get('character') or not (d.get('height_cm') or d.get('deposit')):return None
        matches=[i for i,b in enumerate(anchors) if compatible(d,b)
                 and b.get('character') and d.get('status')==b.get('status')
                 and (d.get('condition')==b.get('condition') or
                      d.get('status')=='preorder' and {d.get('condition'),b.get('condition')}=={'unknown','new'})
                 and d.get('production')==b.get('production')
                 and d.get('date') and d['date']==b.get('date') and d.get('shop_id')==b.get('shop_id')
                 and d.get('height_cm')==b.get('height_cm') and d.get('currency')==b.get('currency')]
        if len(matches)!=1 or not d.get('price') or not d.get('currency'):return None
        groups[matches[0]].append(d)
    if len(groups)!=len(anchors):return None
    for i,items in groups.items():
        if quote(anchors[i]) not in [quote(d) for d in items]:return None
        if len(items)>1 and (len(items)!=2 or not pilot.dispatch_pair(items[:1],items[1:])
                             or len({policy.identity(d) for d in items})!=1
                             or any((d.get('deposit') or 0)>d['price'] for d in items)):
            return None
    return [(d,i) for i,items in groups.items() for d in items]


def pixel_matches(folder,jobs):
    if not jobs:return {}
    with TemporaryDirectory(dir=folder) as temp:
        request=Path(temp)/'input.json'
        output=Path(temp)/'output.json'
        request.write_text(json.dumps(dict(media=str(folder/'media'),jobs=jobs)),'utf8')
        python=folder/'nsfw-vision'/'venv'/'Scripts'/'python.exe'
        run_python([str(python),'-B',str(Path(crop_proof.__file__).resolve()),str(request),str(output)])
        return json.loads(output.read_text('utf8'))


def reservations(c,folder):
    import nightly_review
    import nightly_family_forecasts
    _,ids,pairs=nightly_review.reserved(c)
    if (folder/'nsfw-retrained-audit.sqlite').is_file():
        ids.update(nightly_family_forecasts.reserved_family_reviews(folder)[1])
    blocked={k for pair in pairs for k in pair}
    for case,keys in c.execute('SELECT case_id,keys_json FROM duplicate_review_answers'):
        match=re.match(r'N-(\d+)-',case)
        if match:ids.add(int(match[1]))
        elif case.startswith('D-'):blocked.update(json.loads(keys))
    return ids,blocked


def validate_keys(c,keys,blocked):
    if any(k in blocked or s.meta(c,'edition:ambiguous:'+k) for k in keys):
        raise ValueError('reserved edition')
    for pair in combinations(sorted(set(keys)),2):
        if edition_checks._separated(c,*pair):raise ValueError('protected separation')
        prior=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',pair).fetchone()
        if prior and prior[0]!='same':raise ValueError('previous decision')


def inspect(c,folder,*,archive=True,after_id=0):
    reviews,related,_,posts=shared.inventory(c)
    families_by_id=defaultdict(list)
    pending=defaultdict(list)
    index=defaultdict(set)
    for url,entries in posts.items():
        for e in entries:
            families_by_id[e['family']].append(e)
            if all(model(e['item'])):index[model(e['item'])].add(url)
    for row in reviews.values():
        if row['state']=='pending':
            for url in {d['url'] for d in row.get('items',[row['item']])}:
                pending[url].append(row)
    counts=dict(families=len(families_by_id),offers=sum(map(len,posts.values())),
                pending=sum(r['state']=='pending' for r in reviews.values()),posts=len(posts))
    rule=collection_sources.policy(c)
    shops=s.rows(c,'shops')
    promotional=albums.promotional_frames(folder)
    def allowed(d):
        return (d.get('shop_id') and _source_owner(d,shops)==d['shop_id']
                and collection_sources.allows(rule,d) and not d.get('identity_ambiguous')
                and not d.get('source_superseded') and not policy.explicit_age_conflict(d)
                and _platform(d['url']) and d.get('source_fingerprint') and d.get('price')
                and not s.meta(c,'shared-gallery-owner:'+digest(d['url'])))
    def safe(e,*,inherit=True):
        family=e['family']
        return (not e['manual'] and allowed(e['item']) and policy.confirmed(e['item'])
                and (not inherit or category.approved_adult(c,e['item']))
                and not any(s.meta(c,prefix+family) for prefix in ('family-category-owner:','owner-family-presentation:'))
                and not s.meta(c,'manual-edition:'+e['item']['lot']))
    def complete(d,files):
        return (not promotional.intersection(files) and _complete_gallery(folder,d,files))
    jobs={}; plans=[]; held=[]
    pairs={tuple(sorted(pair)) for urls in index.values() for pair in combinations(urls,2)
           if len({e['family'] for u in pair for e in posts[u]})>1} if archive else set()
    counts['catalog_candidates']=len(pairs)
    for u,v in sorted(pairs):
        if len(posts[u])!=1 or len(posts[v])!=1 or u in pending or v in pending:continue
        a,b=posts[u][0],posts[v][0]
        if any(len(families_by_id[e['family']])!=1 or not safe(e,inherit=False) for e in (a,b)):continue
        x,y=a['item'],b['item']
        if not compatible(x,y) or not x.get('height_cm') or not y.get('height_cm'):continue
        if x['shop_id']==y['shop_id'] and (quote(x)!=quote(y) or x['date']!=y['date']):continue
        if any(e['item'].get('photo_scope') or len(e['files'])<3 or not complete(e['item'],e['files']) for e in (a,b)):continue
        def frames(e):
            return {f:albums.stored_fingerprint(folder,f) or albums.fingerprint((folder/'media'/f).read_bytes()) for f in e['files']}
        overlap=merge.overlap(frames(a),frames(b))
        if len(overlap)<3:continue
        if c.execute('''SELECT 1 FROM duplicate_review_features f LEFT JOIN duplicate_review_answers a USING(case_id)
                        WHERE (a.status IS NULL OR a.status!='applied') AND
                        ((left_key=? AND right_key=?) OR (left_key=? AND right_key=?))''',
                     (a['edition'],b['edition'],b['edition'],a['edition'])).fetchone():
            held.append(dict(source=u,anchor=v,reason='open identity comparison',ids=[]))
            continue
        plans.append(dict(kind='gallery',source=u,anchor=v,entries=[a,b],frames=overlap,ids=[]))
    counts['pending_candidates']=0
    for url,rows in sorted(pending.items()):
        if _platform(url)!='VK':continue
        raw=[d for r in rows for d in r.get('items',[r['item']])]
        urls={u for d in raw for u in index.get(model(d),()) if _platform(u)=='Telegram'}
        if not urls:continue
        counts['pending_candidates']+=1
        ids=sorted(r['id'] for r in rows)
        def hold(reason):
            held.append(dict(source=url,ids=ids,reason=reason,possible=sorted(urls)))
        if min(ids)<=after_id:
            hold('previous review')
            continue
        if posts.get(url):
            hold('existing publication or revision')
            continue
        if (any(not policy.model_review_eligible(c,r) or r.get('non_sale_items') for r in rows)
                or any(d['url']!=url or not sale_policy.supported(d) for d in raw)
                or len({d.get('source_fingerprint') for d in raw})!=1
                or len(related[url])!=len(raw)):
            hold('protected or incomplete source')
            continue
        offers=[s.source_quote(c,Item.model_validate(stores.prepare(d,shops)).normalized()) for d in raw]
        files=sorted(set(review_media.cached_files(c,raw[0])))
        if (not files or len(files)!=1 or any(not allowed(d) or d.get('nsfw_status')!='review'
                or not complete(d,files) for d in offers)
                or any(set(review_media.cached_files(c,d))!=set(files) for d in raw)):
            hold('incomplete or unsupported gallery')
            continue
        matches=[]
        for u in sorted(urls):
            entries=posts[u]
            if len({e['family'] for e in entries})!=1 or u in pending:continue
            mapping=parallel(offers,[e['item'] for e in entries])
            if mapping:matches.append((u,entries,mapping))
        if len(matches)!=1:
            hold('no unique complete quote mapping')
            continue
        u,entries,mapping=matches[0]
        large=sorted(set(entries[0]['files']))
        if (len(large)<2 or len({e['variant'] for e in entries})!=len(entries)
                or any(not safe(e) or set(e['files'])!=set(large) or not complete(e['item'],large) for e in entries)):
            hold('unverified anchor')
            continue
        jobs[url]=(files[0],large)
        plans.append(dict(kind='parallel',source=url,anchor=u,entries=entries,ids=ids,mapping=mapping,files=files))
    return counts,plans,held,jobs



def verify_members(c,entries,blocked,*,inherit=True):
    keys={e['edition'] for e in entries}
    validate_keys(c,keys,blocked)
    for e in entries:
        check_owner(c,e['item'])
        if (s.meta(c,'family-category-owner:'+e['family']) or e['manual']
                or s.meta(c,'owner-family-presentation:'+e['family'])):
            raise ValueError('protected family')
        if not policy.confirmed(e['item']) or inherit and not category.approved_adult(c,e['item']):
            raise ValueError('unconfirmed category')


def check_owner(c,d):
    key=policy.identity(d)
    feedback=s.meta(c,'nsfw:feedback:'+key,{})
    if (d.get('source_replaced') or s.meta(c,'owner-variant-label:'+d['key'])
            or feedback and (feedback.get('decision')!=d.get('nsfw_status') or feedback.get('sale_unverified'))
            or any(s.meta(c,prefix+key) for prefix in ('nsfw:conflict:','nsfw:veto:'))
            or any(s.meta(c,prefix+d['lot']) for prefix in
                   ('manual-edition:','owner-photo-scope:','photo-assignment:','owner-gallery-order:'))):
        raise ValueError('protected offer')


def align_existing(c,p,blocked,inventory):
    entries=p['entries']
    verify_members(c,entries,blocked,inherit=False)
    for e in entries:
        rows=category._current(c,e['family'],inventory)
        if len(rows)!=1 or rows[0][1]['protected']:raise ValueError('protected source')
    target=merge.merge(c,[e['edition'] for e in entries],target=entries[1]['family'])
    return dict(family=target,matching_frames=len(p['frames']),lots=[e['item']['lot'] for e in entries])


def align_pending(c,p,blocked):
    import nsfw_shadow
    entries=p['entries']
    verify_members(c,entries,blocked)
    family=entries[0]['family']
    rows=[s.get(c,policy.REVIEW_KIND,rid) for rid in p['ids']]
    case='PF-'+digest(p['source'],*sorted(r['key'] for r in rows))
    if (s.meta(c,'owner-separated-source-family:'+case) or s.meta(c,'pending-family-application:'+case)
            or any(not policy.model_review_eligible(c,r) for r in rows)):
        raise ValueError('protected review')
    offers=[dict(d) for d,i in p['mapping']]
    source=nsfw_shadow.source_items(c)[p['source']]
    if (Counter(policy.identity(d) for d in source)!=Counter(policy.identity(d) for d in offers)
            or {r['key'] for r in rows}!={policy.identity(d) for d in offers}):
        raise ValueError('source coverage changed')
    if c.execute("SELECT 1 FROM listings WHERE json_extract(value,'$.url')=?",(p['source'],)).fetchone():
        raise ValueError('existing listing')
    hits={}
    for d,(_,index) in zip(offers,p['mapping']):
        check_owner(c,d)
        anchor=entries[index]
        original,lot=d['key'],d['lot']
        if s.meta(c,'manual-edition:'+lot) or s.meta(c,'verified-source-edition:'+lot):
            raise ValueError('protected edition')
        edition_checks.resolve(c,d)
        validate_keys(c,{original,d['key'],anchor['edition']},blocked)
        if (d.get('identity_ambiguous') or s.meta(c,'manual-edition:'+d['lot'])
                or any(k!=anchor['edition'] and c.execute('SELECT 1 FROM editions WHERE key=?',(k,)).fetchone()
                       for k in {original,d['key']})):
            raise ValueError('edition conflict')
        d['key']=anchor['edition']
        d['lot']=digest(d['key'],d['url'],norm(d['vendor']))
        s.retain_route_lot(c,d,hits)
        check_owner(c,d)
        if (d['lot'] in hits or s.meta(c,'manual-edition:'+d['lot'])
                or c.execute('SELECT 1 FROM listings WHERE lot=?',(d['lot'],)).fetchone()):
            raise ValueError('price collision')
        hits[d['lot']]=d
    s.annotate_source_photos(offers)
    for d,(original,index) in zip(offers,p['mapping']):
        d['matched_by']='Тот же выпуск, комплектация, цена и фрагмент фото из другого канала'
        if original['key']!=d['key'] and not s.meta(c,'verified-source-edition:'+original['lot']):
            s.remember(c,'verified-source-edition:'+original['lot'],dict(
                original_key=original['key'],key=d['key'],lot=d['lot'],identity=policy.identity(d)))
        s.store_item(c,d)
        albums.attach(c,d['lot'],p['files'])
        member=families.membership(c,d['key'])
        saved=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(d['lot'],)).fetchone()[0])
        if (member['family']!=family or member['variant']!=entries[index]['variant']
                or quote(saved)!=quote(original) or saved['url']!=original['url']):
            raise ValueError('variant or route changed')
        for interest in s.rows(c,'interests'):
            if interest.get('paused') or interest['kind']=='NSFW':continue
            rank=score(interest,d)
            if rank and accepts(interest,d) and s.within(interest,d):
                s.remember_interest(c,interest,d,rank,local=True)
    for r in rows:
        s.save(c,policy.REVIEW_KIND,dict(r,state='family-resolved',family_category=family,updated=now()))
    inventory=category._source_inventory(c)
    current=category._current(c,family,inventory)
    if any(proof['protected'] or (item['lot'] not in hits and not category.approved_adult(c,item))
           for item,proof in current):
        raise ValueError('protected gallery')
    owner=dict(source='verified-model-link',category='adult',at=now(),
               anchor_lots=[e['item']['lot'] for e in entries],
               note='Категория по подтверждённому изданию из полной галереи.',**category._evidence(current))
    s.remember(c,'family-category-owner:'+family,owner)
    category.attach_confirmed_snapshot(c,family,[proof for _,proof in current],inventory=inventory)
    if not category.confirmed_owner(c,family,inventory):raise ValueError('invalid family snapshot')
    result=dict(family=family,lots=sorted(hits),reviews=p['ids'],decision='adult',source=owner['source'],
                input=owner['input'],id=case,at=now())
    s.remember(c,'pending-family-application:'+case,result)
    return dict(family=family,lots=sorted(hits),reviews=p['ids'],routes=[quote(d) for d in offers])


def apply(c,folder,plans,proofs,held):
    reserved,blocked=reservations(c,folder)
    inventory=category._source_inventory(c)
    used=Counter((p['kind'],e['family']) for p in plans for e in
                 (p['entries'] if p['kind']=='gallery' else p['entries'][:1]))
    done=[]
    for p in plans:
        label=dict(kind=p['kind'],url=p['source'],anchor=p['anchor'],name=p['entries'][-1]['item']['name'])
        c.execute('SAVEPOINT align')
        try:
            if reserved.intersection(p['ids']):raise ValueError('reserved review')
            if any(used[p['kind'],e['family']]!=1 for e in p['entries']):
                raise ValueError('multiple neighbors')
            if p['kind']=='gallery':
                result=align_existing(c,p,blocked,inventory)
            else:
                evidence=proofs.get(p['source'])
                if not evidence:raise ValueError('no crop match')
                result=align_pending(c,p,blocked)
                result['matches']=evidence
            record=dict(label,**result,at=now(),version=VERSION)
            s.remember(c,'source-alignment:'+digest(p['source'],p['anchor']),record)
            done.append(record)
        except ValueError as error:
            c.execute('ROLLBACK TO align')
            held.append(dict(label,ids=p['ids'],reason=str(error)))
        finally:
            c.execute('RELEASE align')
    return done


def media_stamp(folder,plans):
    names={name for p in plans for e in p['entries'] for name in e['files']}
    names.update(f for p in plans for f in p.get('files',[]))
    return {name:sha256((folder/'media'/name).read_bytes()).hexdigest() for name in sorted(names)}


def run(path,*,commit=False,archive=False,expected=None,after_id=0,cache=None):
    """Preview by default. Do pixel work outside the write lock and reject stale plans."""
    import sqlite3
    from contextlib import closing
    folder=path.resolve().parent
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=rw',uri=True,timeout=10)) as c:
        c.row_factory=sqlite3.Row
        def revision():return c.execute('PRAGMA data_version').fetchone()[0]
        c.execute('BEGIN')
        before=revision()
        counts,plans,held,jobs=inspect(c,folder,archive=archive,after_id=after_id)
        c.rollback()
        stamp=media_stamp(folder,plans)
        inputs=digest(VERSION,crop_proof.VERSION,json.dumps([plans,stamp],sort_keys=True))
        proofs={}
        cached=cache is not None and cache.get('inputs')==inputs
        if jobs and cached:
            proofs=cache['proofs']
        elif jobs:
            from mlhub_link import gate
            with gate('figures.neighbors',wait=archive,count=len(jobs)):
                proofs=pixel_matches(folder,jobs)
            if cache is not None:
                cache.update(inputs=inputs,proofs=proofs)
        done=[]
        if plans:
            c.execute('BEGIN IMMEDIATE')
            if before!=revision():
                # Unrelated collection heartbeats also advance SQLite's data version.
                # Rebuild all peers and protections under the lock before reusing pixels.
                counts,fresh,held,current_jobs=inspect(c,folder,archive=archive,after_id=after_id)
                if fresh!=plans or current_jobs!=jobs:
                    raise ValueError('Catalogue changed during matching. Retry on the next snapshot.')
            if stamp!=media_stamp(folder,plans):
                raise ValueError('Catalogue changed during matching. Retry on the next snapshot.')
            done=apply(c,folder,plans,proofs,held)
        decisions=[{k:v for k,v in row.items() if k!='at'} for row in done]
        signature=digest(inputs,json.dumps([decisions,held],sort_keys=True))
        if archive and commit and expected!=signature:
            raise ValueError('Archive proof must match the reviewed snapshot')
        if commit:c.commit()
        else:c.rollback()
        return dict(version=VERSION,signature=signature,at=now(),counts=counts,committed=commit,applied=done,held=held)



def before_inference(folder,cache=None):
    """Only new pending VK posts, never a blanket rewrite of existing families."""
    from mlhub_link import Deferred
    from nsfw_visual_learning import atomic_json
    workspace=folder/'nsfw-vision'
    marker=workspace/'source-alignment.enabled'
    if not marker.is_file():return
    after_id=int(marker.read_text('utf8').strip())
    if after_id<0:raise ValueError('Invalid activation boundary')
    try:
        report=run(folder/'personal.sqlite',commit=True,after_id=after_id,cache=cache)
    except Deferred:
        return
    atomic_json(workspace/'source-alignment-latest.json',report)
