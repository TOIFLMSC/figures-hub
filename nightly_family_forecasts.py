"""Refresh verified pending source families from current catalogue evidence."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
import json
import re
import secrets
import shutil
import sqlite3

import nsfw_visual_learning as visual


def reserved_family_reviews(data):
    with closing(sqlite3.connect((data/'nsfw-retrained-audit.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;c.execute('BEGIN')
        return reserved_family_rows(c)


def reserved_family_rows(c):
    from family_live_review import frozen_family_plan
    from duplicate_review_pilot import pilot_signature
    rows=list(frozen_family_plan(c)['rows'])
    has_batches=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_pending_batches'").fetchone()
    batches=c.execute('SELECT signature,plan_json FROM family_pending_batches') if has_batches else []
    for stored in batches:
        plan=json.loads(stored['plan_json'])
        if stored['signature']!=pilot_signature(plan):raise ValueError('Frozen family batch was modified')
        rows.extend(row for group in plan['groups'] for row in group['rows'])
    return {row['id'] for row in rows},{rid for row in rows for rid in row.get('review_ids',[])}


def source_components(sources,links=None):
    """All source posts connected by the same review ID must remain together."""
    by_review=defaultdict(set)
    for url,entry in sources.items():
        for rid in entry['reviews']:by_review[rid].add(url)
    links=links or {}
    todo=set(sources)
    while todo:
        found=set();stack=[min(todo)]
        while stack:
            url=stack.pop()
            if url in found:continue
            found.add(url)
            stack.extend(peer for rid in sources[url]['reviews'] for peer in by_review[rid]-found)
            stack.extend(links.get(url,set())-found)
        todo-=found
        yield sorted(found)


def model_components(folder,sources,shops):
    """Group matching commercial posts before extracting any category features."""
    from itertools import combinations
    import families
    import model_family_link as link
    import stores
    from domain import Item
    buckets=defaultdict(list);links=defaultdict(set)
    prepared={}
    for url,source in sources.items():
        item=source['items'][0]
        if item.get('scale') and families.producer_identity(item) and link._platform(url):
            buckets[families.producer_identity(item),item['scale']].append(url)
            prepared[url]=[Item.model_validate(stores.prepare(d,shops)).normalized() for d in source['items']]
    for urls in buckets.values():
        for a,b in combinations(urls,2):
            partition=link.pending_partition(folder,prepared[a]+prepared[b],{url:sources[url]['files'] for url in (a,b)},shops=shops)
            if not partition:continue
            links[a].add(b);links[b].add(a)
    for urls in source_components(sources,links):
        partition=[]
        if len(urls)>1 and all(url in prepared for url in urls):
            partition=link.pending_partition(folder,[d for url in urls for d in prepared[url]],
                                            {url:sources[url]['files'] for url in urls},shops=shops)
        yield urls,len(partition)


def gallery_ledger(c,data,review_urls,related,listings,shops,rows,reserved):
    """Index whole source albums, including unresolved siblings. Never attribute a frame by position."""
    import stores,storage,review_media,nsfw_policy as policy,related_review
    from verified_source_family_link import _complete_gallery
    result={}
    covered={url:row['id'] for row in rows for url in row['source_urls']}
    for url,ids in sorted(review_urls.items()):
        offers=[];complete=True
        for item in related[url]:
            names=set(review_media.cached_files(c,item))|set((item.get('gallery_cache') or {}).values())
            if listings[url]:names.update(review_media.original_files(c,item,data))
            d=storage.source_quote(c,stores.prepare(item,shops))
            offers.append(dict(related_review.offer(d,names),identity=policy.identity(item)))
            complete=complete and _complete_gallery(data,item,names)
        existing=[dict(related_review.offer(e['item'],e['files']),edition=e['edition'],family=e['family'])
                  for e in listings[url]]
        state=('reserved' if ids&reserved else 'candidate' if url in covered else 'existing' if existing
               else 'incomplete' if not complete else 'single-source' if len(offers)==1 else 'check-options')
        result[url]=dict(state=state,review_ids=sorted(ids),candidate=covered.get(url),offers=offers,existing=existing)
    return dict(sources=result,coverage=dict(Counter(r['state'] for r in result.values())),
                groups=list(source_components({u:dict(reviews=r['review_ids']) for u,r in result.items()})))


def source_card(data,offers,files,by_url,key):
    import albums,duplicate_review_queue as queue
    index=albums.frame_index(data,files,build=True)
    origins=defaultdict(list)
    for number,url in enumerate(dict.fromkeys(d['url'] for d in offers),1):
        for name in sorted({index.get(f,f) for f in by_url.get(url,[])}):
            origins['media/'+name].append(str(number))
    scopes={path:'Общая галерея · источники '+', '.join(ids) for path,ids in origins.items()}
    paths=['media/'+f for f in files if index.get(f,f)==f]
    return queue.card(offers[0],offers,paths,'A',key=key,confirmed=scopes,separate_terms=True)


def capture(data):
    import model_family_link
    import albums
    import duplicate_review_queue as queue
    import nsfw_policy as policy
    import nsfw_shadow as shadow
    import pending_family_resolution as pending
    import shared_gallery_resolution as shared
    import storage
    import sale_policy
    from domain import digest, norm, now
    import nightly_review as nightly
    workspace=data/'nsfw-vision';snapshot=nightly.read_json(workspace/'dataset.json')
    no_files={row['id'] for row in snapshot['rows'] if row['origin']=='pending' and not row['files']}
    family_ids,reserved=reserved_family_reviews(data)
    counts=Counter();rows=[];existing_sources=set()
    with nightly.reader(data) as c:
        c.execute('BEGIN')
        _,reserved_individual,_=nightly.reserved(c);reserved|=reserved_individual
        reviews,listings,related,identities=pending.inventory(c)
        active={rid for rid,row in reviews.items() if row['state']=='pending'}
        sources={};review_urls=defaultdict(set)
        for rid in active:
            row=reviews[rid]
            for item in row.get('items',[row['item']]):
                if sale_policy.supported(item):review_urls[item['url']].add(rid)
        shops=storage.rows(c,'shops')
        by_channel={visual.channel(dict(url=src['url'])):str(shop['id']) for shop in shops for src in shop.get('sources',[])}
        by_name={shop['name'].strip().casefold():str(shop['id']) for shop in shops}
        for url,rids in sorted(review_urls.items()):
            if rids&reserved:counts['reserved_source']+=1;continue
            owner=storage.meta(c,'shared-gallery-owner:'+digest(url),{})
            scope,target=shared.source_scope(c,url,listings[url],related[url],owner)
            if scope in ('family-gallery','individual') and target:
                existing_sources.add(target);continue
            if listings[url] or owner.get('outside_interest') or owner.get('grouping')=='distinct':
                counts['other_scope']+=1;continue
            if not (albums.POST.fullmatch(url) or re.fullmatch(r'https://vk\.(?:ru|com)/wall-?\d+_\d+',url) or '/catalog/' in url):
                counts['non_product_source']+=1;continue
            commercial={};conflict=False
            for item in related[url]:
                if not sale_policy.supported(item):continue
                identity=policy.identity(item)
                if identity in commercial and commercial[identity]!=item:conflict=True;break
                commercial[identity]=item
            if conflict or any(policy.identity(item) not in commercial for item in related[url]):
                counts['mixed_source']+=1;continue
            items=list(commercial.values())
            if not shared.pending_options(items) and not model_family_link.six_source(items):
                counts['unclear_family']+=1;continue
            member_ids={rid for rid,row in reviews.items() if row['state']=='pending' and row['key'] in commercial
                        and any(item['url']==url for item in row.get('items',[row['item']]))}
            if not member_ids or member_ids&reserved or not member_ids<=active:
                counts['unavailable_member']+=1;continue
            key='PF-'+digest(url,*sorted(commercial));synthetic=dict(key=key,item=items[0],items=items)
            paths,_,_=queue.category_media(c,synthetic,data,identities)
            files=sorted({path.removeprefix('media/') for path in paths if albums.usable(data,path.removeprefix('media/'))})
            if not files:counts['no_gallery']+=1;continue
            sources[url]=dict(items=items,reviews=member_ids,keys=set(commercial),files=files)
        for urls,model_group in model_components(data,sources,shops):
            entries=[sources[url] for url in urls];items=[item for entry in entries for item in entry['items']]
            if not model_group and any(model_family_link.six_source(entry['items']) for entry in entries):continue
            rids=sorted(set().union(*(entry['reviews'] for entry in entries)))
            if not model_group and any(len(entry['items'])<2 for entry in entries):continue
            keys=sorted(set().union(*(entry['keys'] for entry in entries)))
            files=sorted(set().union(*(set(entry['files']) for entry in entries)))
            signatures=sorted(policy.model_signature(c,item) for item in items)
            identifier='PF-'+digest(*urls,*keys)
            if identifier in family_ids:counts['reserved_family']+=1;continue
            text=shadow.classifier_text(items);text_input='text:'+sha256(text.encode('utf-8')).hexdigest()
            input_revision=digest(*signatures,*files)
            offers,terms=pending.offer_evidence(c,items,{url:sources[url]['files'] for url in urls})
            row=dict(id=identifier,key=identifier,cycle=identifier,scope='pending-source-family',label='pending',
                     origin='pending-family',family_scope=True,previous='pending',owner_category='',
                     review_ids=rids,member_keys=keys,source_urls=urls,files=files,variants=model_group or len(entries[0]['items']),
                     model_group=bool(model_group),
                     families=[],characters=sorted({name for item in items for part in (item.get('character') or '').split('/') if (name:=norm(part))}),
                     shops=sorted({visual.shop(item,by_channel,by_name) for item in items}),channels=sorted({visual.channel(item) for item in items}),
                     title=items[0].get('model_family') or items[0]['name'],text=text,evidence=digest(*signatures),media=digest(*files),
                     input=input_revision,text_input=text_input,fusion_input=digest(input_revision,text_input),
                     card_html=source_card(data,offers,files,terms['files_by_url'],identifier),
                     **terms)
            try:pending.verify(c,data,row,(reviews,listings,related,identities))
            except ValueError:counts['incomplete_family']+=1;continue
            rows.append(row)
        inventory=(related,listings,shadow.source_items(c))
        for family in sorted(existing_sources):
            if 'F-'+family in family_ids:continue
            try:
                proof,items,_=pending.existing_evidence(c,data,family,inventory=inventory,reviews=reviews.values())
            except ValueError:
                counts['existing_protected']+=1;continue
            if reserved.intersection(proof['review_ids']):continue
            title=c.execute('SELECT name FROM figure_families WHERE id=?',(family,)).fetchone()
            row=dict(proof,key=proof['id'],cycle=proof['id'],scope='existing-family',label='pending',
                     provisional_adult=any(policy.confirmed(d) for d in items),
                     origin='family-audit',previous='pending',owner_category='',family_scope=True,
                     title=title[0] if title else items[0]['name'],
                     characters=sorted({norm(d.get('character') or '') for d in items}),
                     shops=sorted({visual.shop(d,by_channel,by_name) for d in items}),
                     channels=sorted({visual.channel(d) for d in items}),
                     fusion_input=digest(proof['input'],proof['text_input']),
                     card_html=source_card(data,items,proof['files'],
                         {d['url']:[f for entry in proof['catalog_snapshot'] if entry['url']==d['url']
                                    for f in entry['files']] for d in items},family))
            rows.append(row)
        ledger=gallery_ledger(c,data,review_urls,related,listings,shops,rows,reserved)
        execution_order=[row['id'] for row in sorted(rows,key=queue.ReviewPriorities(c).family)]
    counts.update(new_families=sum(row['scope']=='pending-source-family' for row in rows),existing_families=sum(row['scope']=='existing-family' for row in rows),
                  pending_reviews=len({rid for row in rows for rid in row['review_ids']}),no_individual_photo=len(active&no_files))
    result=dict(captured=now(),family_scope=True,review_only=True,rows=rows,coverage=dict(counts),
                execution_order=execution_order)
    visual.atomic_json(workspace/'shared-gallery-ledger.json',dict(ledger,captured=result['captured']))
    visual.atomic_json(workspace/'nightly-family-candidates.json',result)
    print('Family snapshot:',dict(counts),flush=True)
    return result


def forecast(data):
    import numpy as np
    workspace=data/'nsfw-vision';snapshot=json.loads((workspace/'nightly-family-candidates.json').read_text('utf-8'))
    roster=json.loads((workspace/'active-shadow-models.json').read_text('utf-8'))['models']
    # The shared cache is refreshed by the live worker. Use a separate cache
    # containing a snapshot of the required embeddings and encode missing frames there.
    inference=workspace/'nightly-family-cache';inference.mkdir(exist_ok=True)
    manifest=[model for model in json.loads((workspace/'trained-models.json').read_text('utf-8')) if model['model'] in roster]
    if {model['model'] for model in manifest}!=set(roster):raise ValueError('Incomplete current family model roster')
    for model in manifest:
        path=workspace/model['file']
        if not (inference/path.name).exists():shutil.copy2(path,inference/path.name)
    visual.atomic_json(inference/'trained-models.json',manifest)
    positions={cid:i for i,cid in enumerate(snapshot.pop('execution_order',[]))}
    ordered=sorted(snapshot['rows'],key=lambda row:positions.get(row['id'],len(positions)))
    model_rows=visual.model_rows(data,ordered,build=True)
    required=list(dict.fromkeys(name for row in model_rows for name in row['files']))
    required_names=set(required)
    cached=None
    for encoder,config in visual.ENCODERS.items():
        model=workspace/config['file']
        if not (inference/model.name).exists():shutil.copy2(model,inference/model.name)
        cache_name=encoder+'-embeddings.npz';vectors={}
        for path in (workspace/cache_name,inference/cache_name):
            if not path.exists():continue
            with np.load(path,allow_pickle=False) as stored:
                if str(stored['model'])!=config['sha']:raise ValueError('Unexpected gallery encoder revision')
                names=stored['names'].tolist();values=stored['vectors']
                vectors.update({name:values[i] for i,name in enumerate(names) if name in required_names})
        if vectors:
            cache=inference/cache_name;temporary=cache.with_suffix('.snapshot.npz')
            np.savez_compressed(temporary,model=config['sha'],names=np.asarray(list(vectors)),vectors=np.stack(list(vectors.values())))
            temporary.replace(cache)
        names=set(visual.encode_images(data,inference,encoder,required))
        cached=names if cached is None else cached&names
    # Use the full frozen gallery or defer it. The continuous shadow worker owns cache updates.
    ready_ids={row['id'] for row in model_rows if set(row['files'])<=cached}
    ready=[row for row in snapshot['rows'] if row['id'] in ready_ids]
    snapshot=dict(snapshot,rows=ready,coverage=dict(snapshot['coverage'],waiting_for_embeddings=len(snapshot['rows'])-len(ready)))
    input_path=workspace/'nightly-family-model-input.json';output_path=workspace/'nightly-family-predictions.json'
    visual.atomic_json(input_path,snapshot)
    if ready:
        execution=[row for row in ordered if row['id'] in ready_ids]
        if execution==ready:
            visual.predict_pending(input_path,inference,data,output=output_path,model_ids=roster)
        else:
            # The cache verifies the original ordered input and its full gallery.
            with NamedTemporaryFile(dir=workspace,suffix='.json',delete=False) as temporary:
                path=Path(temporary.name)
            try:
                visual.atomic_json(path,dict(snapshot,rows=execution))
                visual.predict_pending(path,inference,data,output=output_path,model_ids=roster)
            finally:path.unlink(missing_ok=True)
    else:visual.atomic_json(output_path,[])
    visual.atomic_json(workspace/'nightly-family-roster.json',dict(models=roster))
    print('Family predictions:',len(ready),'waiting for cached gallery',snapshot['coverage']['waiting_for_embeddings'],flush=True)


def report(data):
    import shared_gallery_resolution as shared
    workspace=data/'nsfw-vision'
    snapshot=json.loads((workspace/'nightly-family-model-input.json').read_text('utf-8'))
    roster=json.loads((workspace/'nightly-family-roster.json').read_text('utf-8'))['models']
    output_path=workspace/'nightly-family-predictions.json'
    modes={model:model.split('@',1)[0] for model in roster}
    modes={model:('text' if name.startswith('text-') else 'dinov2-fusion' if 'fusion' in name else 'clip-per-frame' if 'per-frame' in name else 'dinov2-image' if name.startswith('dinov2-') else 'clip-image') for model,name in modes.items()}
    if set(modes.values())!={'text','clip-image','dinov2-image','dinov2-fusion','clip-per-frame'}:raise ValueError('Incomplete family model roster')
    report=shared.family_results(data,snapshot,json.loads(output_path.read_text('utf-8')),modes,report_path=workspace/'nightly-family-results.json',render_page=False)
    print('Family forecasts:',report['summary'],'waiting for cached gallery',snapshot['coverage']['waiting_for_embeddings'],flush=True)
    return report


def preflight(data,candidates,*,manual=False,calibrated=False):
    """Use the original media directory and a disposable copy of the catalogue."""
    import nightly_review as nightly
    import pending_family_resolution as pending
    import duplicate_review_queue as queue
    if not candidates:return [],[]
    accepted=[];outcomes=[]
    with NamedTemporaryFile(prefix='nightly-family-preflight-',suffix='.sqlite',dir=data,delete=False) as temporary:
        test_path=Path(temporary.name)
    try:
        with closing(sqlite3.connect(test_path)) as test,nightly.reader(data) as source:
            test.row_factory=sqlite3.Row;source.backup(test)
            for row in sorted(candidates,key=queue.ReviewPriorities(test).family):
                test.execute('SAVEPOINT check_family')
                try:
                    decision='adult' if manual else row['decision']
                    answer=dict(decision=decision,note='Local preflight only')
                    if calibrated:
                        pending._materialize(test,data,row,answer,'pending-family-batch')
                        test.execute('ROLLBACK TO check_family')
                    result=pending.materialize(test,data,row,answer)
                    if manual:
                        test.execute('ROLLBACK TO check_family')
                        pending.materialize(test,data,row,dict(decision='excluded',note='Local preflight only'))
                    accepted.append(row);outcomes.append(dict(id=row['id'],status='ready',lots=len(result['lots'])))
                except (ValueError,LookupError) as exc:
                    outcomes.append(dict(id=row['id'],status='deferred',reason=str(exc)))
                    test.execute('ROLLBACK TO check_family')
                finally:
                    # Keep accepted cases on this disposable copy to detect collisions within the group.
                    test.execute('RELEASE check_family')
    finally:test_path.unlink(missing_ok=True)
    return accepted,outcomes


def register_unscored(data,snapshot):
    """Keep the owner's review available when the model has no current prediction."""
    report=dict(dataset_captured=snapshot['captured'],
                rows=[dict(row,decision='uncertain',method='needs-review') for row in snapshot['rows']])
    return register_controls(data,manual=True,report=report,ready_ids=set())


def register_controls(data, *, manual=False, existing_only=False, report=None, ready_ids=None):
    """Check proposed materializations on a disposable catalogue, then freeze user controls."""
    import nightly_review as nightly
    import duplicate_review_queue as queue
    import pending_family_batch as batch
    import nsfw_retrained_audit as retrained
    import storage
    from family_live_review import FamilyReview
    from domain import now

    workspace=data/'nsfw-vision'
    if report is None:report=nightly.read_json(workspace/'nightly-family-results.json')
    decisions=('uncertain',) if manual else ('adult','excluded')
    candidates=[row for row in report['rows'] if not existing_only and row['scope']=='pending-source-family' and row['decision'] in decisions]
    if not manual:
        import nsfw_shadow
        candidates=[row for row in candidates if nsfw_shadow.frame_guard(
            data,row.get('forecasts',()),row['decision'],row['files'])]
    if manual:
        import calibrated_review
        if ready_ids is None:
            modes=nightly.current_category_forecasts(data)['modes']
            candidates=[row for row in candidates if not calibrated_review.family_proposal(row,modes)]
        else:
            candidates=[dict(row,decision='uncertain',actual_decision=row['decision']) for row in report['rows']
                        if row['scope']=='pending-source-family' and row['id'] not in ready_ids]
        candidates.extend(dict(row,decision='uncertain',actual_decision=row['decision']) for row in report['rows'] if row['scope']=='existing-family')
    family_ids,reserved=reserved_family_reviews(data)
    with nightly.reader(data) as c:
        _,individual,_=nightly.reserved(c);reserved|=individual
    candidates=[row for row in candidates if row['id'] not in family_ids and not reserved.intersection(row['review_ids'])]
    if manual:
        candidates.sort(key=lambda row:(row['scope']!='existing-family',not row.get('model_group'),-len(row['review_ids']),row['id']))
    if not candidates:return dict(controls=0,rows=[])
    accepted,outcomes=preflight(data,candidates,manual=manual)
    # A small tail needs manual confirmation of every proposal. Limit each
    # legacy family group's size to its actual sample capacity (eight).
    groups=[]
    with nightly.reader(data) as c:
        priorities=queue.ReviewPriorities(c)
        for decision in decisions:
            rows=sorted((row for row in accepted if row['decision']==decision),key=priorities.family)
            for start in range(0,len(rows),8):
                subset=rows[start:start+8]
                groups.append(dict(rows=subset,decision=decision,total=len(subset),sample=[row['id'] for row in subset]))
        groups.sort(key=lambda group:priorities.family(group['rows'][0]))
    result=dict(created=now(),controls=len(accepted),rows=outcomes)
    if groups:
        retrained.configure();review=FamilyReview(retrained.RetrainedAudit(data))
        plan=dict(id='nightly-family-'+secrets.token_hex(6),created=now(),dataset_captured=report['dataset_captured'],review_only=True,groups=groups)
        # A category check may have reserved an individual case during preflight.
        # Keep the catalogue write barrier until the separate family journal is committed.
        with storage.db(data/'personal.sqlite') as c:
            _,blocked,_=nightly.reserved(c)
            if any(blocked.intersection(row['review_ids']) or
                   any(storage.get(c,'nsfw_reviews',rid)['state']!='pending' for rid in row['review_ids'])
                   for row in accepted):
                raise ValueError('Состав очереди изменился во время подготовки семейства.')
            result['plan']=plan['id'];result['registered']=batch.register(review,plan)
        review.render(retrained.audit.PORT)
    filename='nightly-family-manual-preflight.json' if manual else 'nightly-family-control-preflight.json'
    visual.atomic_json(workspace/filename,result)
    print('Family controls:',result['controls'],'registered',result.get('registered',0),'deferred',len(outcomes)-len(accepted),flush=True)
    return result


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=['capture','score','report','controls','manual']);parser.add_argument('--data',type=Path,default=Path('data'));args=parser.parse_args()
    from contextlib import nullcontext
    from mlhub_link import gate
    with gate("figures.category", until_exit=True) if args.action == "score" else nullcontext():
        {'capture':capture,'score':forecast,'report':report,'controls':register_controls,
         'manual':lambda data:register_controls(data,manual=True)}[args.action](args.data.resolve())
