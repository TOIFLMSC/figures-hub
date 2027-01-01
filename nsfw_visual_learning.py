"""Local, supervised transfer-learning experiment for owner-reviewed category decisions."""
from argparse import ArgumentParser
from collections import Counter,defaultdict
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
import json
import re
import sqlite3


LABELS={'excluded':0,'adult':1}


def channel(item):
    parsed=urlsplit(item.get('source_url') or item['url'])
    first=parsed.path.strip('/').split('/')[0]
    if parsed.hostname in ('vk.ru','vk.com') and first.startswith('wall'):
        first=first.split('_',1)[0]
    return f'{parsed.hostname}/{first}'.casefold()


def shop(item,by_channel,by_name):
    value=item.get('shop_id')
    name=str(item.get('vendor','')).split(' · ',1)[0].strip().casefold()
    return str(value) if value is not None else by_channel.get(channel(item),by_name.get(name,name))


def connected_groups(rows,base_groups,fingerprints,similar):
    """Keep aliases and identical/near-identical photos in the same evaluation fold."""
    parents={row['id']:row['id'] for row in rows}
    def find(key):
        while parents[key]!=key:
            parents[key]=parents[parents[key]];key=parents[key]
        return key
    def join(a,b):parents[find(a)]=find(b)
    seen_groups={};seen_names={};seen_files={};seen_families={}
    for row in rows:
        ident=row['id'];group=base_groups[ident]
        if group in seen_groups:join(ident,seen_groups[group])
        else:seen_groups[group]=ident
        for name in row['characters']:
            if name in seen_names:join(ident,seen_names[name])
            else:seen_names[name]=ident
        for family in row.get('families',[]):
            if family in seen_families:join(ident,seen_families[family])
            else:seen_families[family]=ident
        for filename in row['files']:
            if filename in seen_files:join(ident,seen_files[filename])
            else:seen_files[filename]=ident
    import albums
    from heapq import merge
    # A matching pair can differ by at most 18 in every channel. Index one
    # channel and preserve insertion order for the union-find representative.
    buckets = defaultdict(list)
    previous=[]
    indexed = similar is albums.same_fingerprint and all(
        not fp or (isinstance(fp[1],str) and len(fp[1]) == 384 and
                   all(ch in '0123456789abcdefABCDEF' for ch in fp[1][:2]))
        for fp in fingerprints.values())
    for filename,ident in seen_files.items():
        fingerprint=fingerprints.get(filename)
        if not fingerprint:continue
        if indexed:
            channel_value = int(fingerprint[1][:2], 16)
            low, high = (channel_value-18)//19, (channel_value+18)//19
            possible = merge(*(buckets[i] for i in range(low, high+1)))
            candidates = (previous[i] for i in possible)
        else:
            candidates = previous
        for other,other_id in candidates:
            if find(ident)!=find(other_id) and similar(fingerprint,other):join(ident,other_id)
        if indexed:
            buckets[channel_value//19].append(len(previous))
        previous.append((fingerprint,ident))
    return {ident:find(ident) for ident in parents}


def _gallery_inputs(c,folder,identities,source_items,*,urls=None):
    """Use the same attribution rules for model input and live batch protection."""
    import albums
    import nsfw_policy
    import review_media
    import sale_policy
    import storage
    excluded=albums.promotional_frames(folder)
    source_items=defaultdict(list,{url:list(items) for url,items in source_items.items()
                                   if urls is None or url in urls})
    listings=defaultdict(list)
    sql='''SELECT l.value,m.family,m.variant,a.files FROM listings l
            JOIN family_members m ON m.edition=l.edition LEFT JOIN albums a ON a.lot=l.lot'''
    args=()
    if urls is not None:
        sql+=" WHERE json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))"
        args=(json.dumps(sorted(urls)),)
    for row in c.execute(sql,args):
        item=json.loads(row[0])
        if item.get('source_replaced') or item.get('source_superseded') or item.get('source_disabled'):continue
        listings[item['url']].append((item,(row[1],row[2]),json.loads(row[3] or '[]')));source_items[item['url']].append(item)

    import photo_attribution
    attributed=photo_attribution.scoped(c,(d for values in listings.values() for d,_,_ in values))

    def files_for(row,items):
        names=set();matched_families=set()
        def add(values,blocked=()):
            for value in values:
                name=str(value or '').removeprefix('/api/media/')
                if name not in blocked and name not in excluded and albums.FILE.fullmatch(name) and (folder/'media'/name).is_file():names.add(name)
        for item in items:
            source=item['url'];stored=listings[source]
            matching=[(d,variant,local) for d,variant,local in stored if nsfw_policy.identity(d)==row['key'] and sale_policy.supported(d)]
            matched_families.update(variant[0] for _,variant,_ in matching)
            if any(d['lot'] in attributed for d,_,_ in stored):
                for d,_,_ in matching:
                    if d.get('source_fingerprint') and d['source_fingerprint']==item.get('source_fingerprint'):
                        add(attributed.get(d['lot'],()))
                continue
            shared=(item.get('photo_scope')=='shared' or len(identities[source])>1 or len({variant for _,variant,_ in stored})>1
                    or any(d.get('photo_scope')=='shared' for d,_,_ in stored) or bool(stored and not matching))
            accessory_only=shared and nsfw_policy.shared_base_gallery(source_items[source])
            blocked=set()
            for listing,_,_ in matching:
                cache=listing.get('gallery_cache') or {}
                paired=storage.meta(c,'owner-gallery-order:'+listing['lot'],{}).get('shared',[])
                blocked.update(cache[url].removeprefix('/api/media/') for url in paired if url in cache)
            if not shared or accessory_only:
                add([item.get('image'),*(item.get('gallery_urls') or []),*(item.get('gallery_cache') or {}).values()],blocked)
                add(review_media.cached_files(c,item),blocked);add(review_media.original_files(c,item,folder),blocked)
            elif row.get('state')=='pending' and not stored:
                import source_gallery_proof
                add(source_gallery_proof.gallery(c,row,item,identities),blocked)
            for listing,_,local in matching:
                cache=listing.get('gallery_cache') or {}
                selected=storage.meta(c,'photo-assignment:'+listing['lot'],[])
                if selected:
                    current=storage.assignment_frames(listing,['/api/media/'+name for name in local],selected)
                    add([cache.get(value,value) for value in selected if value in current],blocked)
                elif accessory_only or not shared and listing.get('photo_scope')!='shared':
                    add([*local,*cache.values()],blocked)
        return sorted(names),sorted(matched_families)

    return listings,files_for


def current_gallery(c,row,folder,identities,source_items):
    import sale_policy
    items=[item for item in row.get('items',[row['item']]) if sale_policy.supported(item)]
    urls={item['url'] for item in items}
    _,files_for=_gallery_inputs(c,folder,identities,source_items,urls=urls)
    return files_for(row,items)[0]


def training_fingerprints(folder, names, memo=None):
    import albums
    result = {}
    for name in sorted(names):
        payload = albums.cached(folder, name)
        if not payload:
            continue
        # The content-addressed name is verified on every pass. Reuse only
        # a derived signature whose source sidecar still has the same generation.
        sidecar = folder / 'media' / '.fingerprints' / (name + '.json')
        try:
            stat = sidecar.stat()
            revision = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        except FileNotFoundError:
            revision = None
        if memo is not None and name in memo and memo[name][0] == revision:
            result[name] = memo[name][1]
        else:
            if memo is not None:
                stored = albums._read_fingerprint(folder, name, build=False, write=False)
            else:
                stored = albums.stored_fingerprint(folder, name)
            result[name] = stored or albums.fingerprint(payload)
            if memo is not None:
                memo[name] = (revision, result[name])
    return result


def build_dataset(database,output,*,channel_weak=False,held_keys=(),audit_only=False,fingerprint_memo=None):
    """Capture only current owner labels; retain pending cases separately for predictions."""
    import albums
    import duplicate_review_queue as queue
    from domain import digest,norm,now
    import nsfw_policy
    import nsfw_shadow
    import nsfw_review_learning as learning
    import sale_policy
    import storage

    folder=database.resolve().parent
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;c.execute('BEGIN')
        all_rows=storage.rows(c,nsfw_policy.REVIEW_KIND)
        import review_priority
        priorities=review_priority.review_ranks(c,rows=[r for r in all_rows if r['state']=='pending'])
        shops=storage.rows(c,'shops')
        by_channel={channel(dict(url=source['url'])):str(shop_row['id']) for shop_row in shops for source in shop_row.get('sources',[])}
        by_name={shop_row['name'].strip().casefold():str(shop_row['id']) for shop_row in shops}
        identities=defaultdict(set);queue_identities=defaultdict(set);source_items=defaultdict(list)
        for row in all_rows:
            for item in row.get('items',[row['item']]):queue_identities[item['url']].add(row['key'])
            for item in [*row.get('items',[row['item']]),*row.get('non_sale_items',[])]:
                if item.get('source_disabled'):continue
                identities[item['url']].add(row['key'])
                source_items[item['url']].append(item)
        listings,files_for=_gallery_inputs(c,folder,identities,source_items)

        if audit_only:
            resolved=[row for row in all_rows if row['state'] in LABELS]
            classified=[row for row in resolved if any(sale_policy.supported(item) for item in row.get('items',[row['item']]))]
            skipped=len(resolved)-len(classified)
            resolved_pairs={(row['key'],row['state']) for row in classified}
            listing_only=defaultdict(list)
            for values in listings.values():
                for item,_,_ in values:
                    key=nsfw_policy.identity(item);label=item.get('nsfw_status')
                    if (key,label) not in resolved_pairs and label in LABELS and sale_policy.supported(item):
                        listing_only[key,label].append(item)
            classified.extend(dict(id='L-'+key+'-'+label,key=key,state=label,item=items[0],items=items,
                                   decision_origin='listing',updated=max((d.get('date') or '' for d in items),default=''))
                              for (key,label),items in listing_only.items())
            samples=[];coverage=Counter();usable={}
            if skipped:coverage['without_commercial_evidence']=skipped
            for row in classified:
                items=[item for item in row.get('items',[row['item']]) if sale_policy.supported(item)]
                if not items:
                    coverage['without_commercial_evidence']+=1;continue
                items=[item for item in items if not (storage.meta(c,'shared-gallery-owner:'+digest(item['url']),{}) or {}).get('outside_interest')]
                if not items:
                    coverage['outside_owner_interest']+=1;continue
                current=dict(row,item=items[0],items=items)
                feedback=storage.meta(c,'nsfw:feedback:'+row['key'],{}) or {}
                prior_model=storage.meta(c,'nsfw:model-feedback:'+row['key'],{}) or {}
                origin=row.get('decision_origin') or ('owner' if feedback.get('decision')==row['state'] else 'legacy')
                prior_source=storage.meta(c,'nsfw:source-rule:'+row['key'],{}) or {}
                answered_at=row.get('updated','');date_basis='listing_publication' if origin=='listing' else 'review_updated'
                if origin=='owner' and feedback.get('decision')==row['state'] and feedback.get('at'):answered_at=feedback['at'];date_basis='owner_answer'
                elif origin=='model-rule' and prior_model.get('decision')==row['state'] and prior_model.get('at'):answered_at=prior_model['at'];date_basis='model_answer'
                elif origin=='source-rule' and prior_source.get('at'):answered_at=prior_source['at'];date_basis='source_rule'
                names,families=files_for(current,items)
                for name in names:
                    if name not in usable:usable[name]=albums.usable(folder,name)
                names=[name for name in names if usable[name]]
                photos,shared,media=queue.category_media(c,current,folder,queue_identities)
                characters=sorted({name for item in items for part in (item.get('character') or '').split('/') if (name:=norm(part)) not in ('','original character','оригинальный персонаж','unknown')})
                sample=dict(id=row['id'],key=row['key'],label='pending',origin='audit',previous=row['state'],previous_origin=origin,
                            answered_at=answered_at,date_basis=date_basis,
                            files=names,characters=characters,families=families,text=nsfw_shadow.classifier_text(items),
                            shops=sorted({shop(item,by_channel,by_name) for item in items}),channels=sorted({channel(item) for item in items}),
                            cycle=queue.nsfw_revision(c,current),evidence=queue.nsfw_evidence(current),media=media,
                            input=nsfw_shadow.model_input_revision(c,current,identities,source_items),text_input=nsfw_shadow.text_revision(current),
                            displayed_photos=len(photos),shared=shared,card_html=queue.card(items[0],items,photos,'A',key=row['key']))
                samples.append(sample);coverage[origin]+=1
            atomic_json(output,dict(captured=now(),audit_only=True,coverage=dict(coverage),rows=samples))
            print('Classified audit rows',len(samples),'with model photos',sum(bool(r['files']) for r in samples),
                  'with displayed photos',sum(bool(r['displayed_photos']) for r in samples),'coverage',dict(coverage),flush=True)
            return

        explicit=re.compile(r'(?i)(?<!\w)(?:18\s*\+|r\s*18\b|nsfw\b)')
        human_keys={row['key'] for row in all_rows if row['state'] in LABELS and row.get('decision_origin') not in ('source-rule','model-rule')}
        human_keys.update(row['key'] for row in all_rows if row['state']=='family-resolved' and row.get('family_category'))
        weak_items=defaultdict(list)
        for values in listings.values():
            for item,_,_ in values:
                key=nsfw_policy.identity(item)
                label=' '.join([item.get('name',''),item.get('variant') or '',*item.get('tags',[])])
                if key in human_keys or not sale_policy.supported(item) or not explicit.search(label) or item.get('nsfw_status')=='excluded':continue
                if storage.meta(c,'nsfw:feedback:'+key) or storage.meta(c,'nsfw:veto:'+key) or storage.meta(c,'nsfw:conflict:'+key):continue
                weak_items[key].append(item)
        weak_rows=[dict(id='W-'+key,key=key,state='adult',item=items[0],items=items,weak=True) for key,items in weak_items.items()]
        if channel_weak:
            channel_items=defaultdict(list)
            def weak_channel(item,key):
                if key in human_keys or key in weak_items or not sale_policy.supported(item) or not nsfw_policy.source_default(item):return
                if item.get('nsfw_status')=='excluded' or s_feedback(key):return
                if item not in channel_items[key]:channel_items[key].append(item)
            def s_feedback(key):return (storage.meta(c,'nsfw:feedback:'+key) or storage.meta(c,'nsfw:veto:'+key) or storage.meta(c,'nsfw:conflict:'+key))
            for row in all_rows:
                if row['state']=='pending' or row['state']=='adult' and row.get('decision_origin')=='source-rule':
                    for item in row.get('items',[row['item']]):weak_channel(item,row['key'])
                    for item in row.get('source_classified_items',[]):weak_channel(item,row['key'])
            for values in listings.values():
                for item,_,_ in values:weak_channel(item,nsfw_policy.identity(item))
            weak_rows.extend(dict(id='C-'+key,key=key,state='adult',item=items[0],items=items,weak=True,channel_weak=True) for key,items in channel_items.items())

        samples=[];label_rows=[];coverage=Counter();capture=now()
        for row in [*all_rows,*weak_rows]:
            state=row['state']
            if state not in (*LABELS,'pending'):continue
            items=[item for item in row.get('items',[row['item']]) if sale_policy.supported(item)]
            if not items:continue
            feedback=storage.meta(c,'nsfw:feedback:'+row['key'],{})
            weak=row.get('weak',False)
            if state in LABELS and not weak and (feedback.get('decision')!=state or feedback.get('sale_unverified')):continue
            if state in LABELS and not weak and feedback.get('scope'):
                # A release answer cannot become a training label for its first offer.
                if feedback['scope']!='variant':continue
                import family_category
                matched=[(d,variant) for item in items for d,variant,_ in listings[item['url']]
                         if nsfw_policy.identity(d)==row['key'] and sale_policy.supported(d)]
                scopes={scope for _,scope in matched}
                if len(scopes)!=1:continue
                family,variant=next(iter(scopes))
                if not family_category._scoped_answer(feedback,variant,family_category.snapshot(c,family)):
                    continue
                statuses=family_category.project(c,family_ids={family})
                if any(statuses.get(d['lot'])=='review' for d,_ in matched):
                    continue
            origin='seller-channel' if row.get('channel_weak') else 'seller-18plus' if weak else 'owner' if state in LABELS else 'pending'
            coverage[origin if weak else state]+=1
            current=dict(row,items=items)
            if state in LABELS or row['key'] in held_keys:label_rows.append(current)
            characters=sorted({name for item in items for part in (item.get('character') or '').split('/') if (name:=norm(part)) not in ('','original character','оригинальный персонаж','unknown')})
            description=nsfw_shadow.classifier_text(items)
            files,matched_families=files_for(row,items)
            comment=(feedback.get('reason') or '').strip() if origin=='owner' else ''
            if comment in (nsfw_policy.OWNER_CATEGORY_REASON,nsfw_policy.OWNER_EXCLUSION_REASON,
                           'Взрослый персонаж и признаки NSFW подтверждены владельцем'):comment=''
            sample=dict(id=row['id'],key=row['key'],label=state,answered_at=feedback.get('at',''),owner_comment=comment,
                                origin=origin,source_prior=any(nsfw_policy.source_default(item) for item in items),
                                files=files,characters=characters,families=matched_families,text=description,
                                shops=sorted({shop(item,by_channel,by_name) for item in items}),channels=sorted({channel(item) for item in items}))
            if state=='pending':
                sample.update(priority=priorities.get(row['id'],3),cycle=queue.nsfw_revision(c,row),evidence=queue.nsfw_evidence(row),
                              media=queue.category_media(c,row,folder,queue_identities)[2],input=nsfw_shadow.model_input_revision(c,row,identities,source_items),
                              text_input=nsfw_shadow.text_revision(row))
            samples.append(sample)
    # Do not access raw source URLs. File integrity is verified by albums.cached.
    labelled=[r for r in samples if r['label'] in LABELS]
    grouped=[r for r in samples if r['label'] in LABELS or r['key'] in held_keys]
    file_names={name for row in grouped for name in row['files']}
    fingerprints=training_fingerprints(folder,file_names,fingerprint_memo)
    for row in grouped:row['files']=[name for name in row['files'] if name in fingerprints]
    grouping=connected_groups(grouped,learning.groups(label_rows),fingerprints,albums.same_fingerprint)
    held_groups={grouping[row['id']] for row in grouped if row['key'] in held_keys}
    for row in grouped:
        row['group']=grouping[row['id']];row['pilot_held']=row['group'] in held_groups
    atomic_json(output,dict(captured=capture,coverage=dict(coverage),rows=samples))
    direct=[r for r in labelled if r['origin']=='owner' and r['files']]
    print('Captured labels',dict(coverage),'owner visual labels',dict(Counter(r['label'] for r in direct)),
          'independent owner visual groups',len({r['group'] for r in direct}),
          'seller-marked visual samples',sum(r['origin']=='seller-18plus' and bool(r['files']) for r in labelled),flush=True)


ENCODERS={
    'clip':dict(file='vision_model_quantized.onnx',sha='583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299',
                resize=224,mean=(.48145466,.4578275,.40821073),std=(.26862954,.26130258,.27577711)),
    'dinov2':dict(file='dinov2-small-quantized.onnx',sha='3afdc8bc63b50558d6e5770f5b799bb82455c2311183a2de43803f343a29d917',
                  resize=256,mean=(.485,.456,.406),std=(.229,.224,.225)),
}


def atomic_json(path,value):
    from mlhub_release import OWNER_INPUTS, lock, replace_snapshot
    if path.name not in OWNER_INPUTS and path.name != 'nightly-family-candidates.json':
        temporary=path.with_suffix('.tmp');temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),'utf-8');temporary.replace(path)
        return
    # Only the final rename competes with regression publication.
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=path.parent,delete=False) as file:
        temporary=Path(file.name)
    try:
        temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),'utf-8')
        with lock(path.parent,'owner-inputs',wait=True):
            replace_snapshot(temporary,path)
    finally:
        temporary.unlink(missing_ok=True)


def training_scope(rows):
    return {key:sorted({value for row in rows for value in (row[key] if key!='key' else [row[key]])})
            for key in ('key','characters','families','files')}


def is_familiar(row,scope):
    return any(set(row[key] if key!='key' else [row[key]]) & set(scope[key]) for key in scope)


def head_version(encoder,coef,intercept,scope,vocabulary=None,idf=None,pooling='mean',*,encoders=None):
    metadata=scope if vocabulary is None else [scope,vocabulary,idf]
    architecture='text-tfidf-char-wb-3-5-v1' if encoder=='text' else (encoders or ENCODERS)[encoder]['sha']
    if pooling!='mean':architecture+=':'+pooling
    return sha256(architecture.encode()+coef.tobytes()+intercept.tobytes()+json.dumps(metadata,sort_keys=True).encode()).hexdigest()[:16]


def tensor_for(folder,name,config):
    import numpy as np
    from PIL import Image,ImageOps
    if not re.fullmatch(r'[a-f0-9]{64}\.(?:jpg|png|webp)',name):return None
    path=folder/'media'/name
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size>30_000_000:return None
        data=path.read_bytes()
        if sha256(data).hexdigest()!=path.stem:return None
        with Image.open(BytesIO(data)) as original:
            if original.width*original.height>50_000_000:return None
            image=ImageOps.exif_transpose(original).convert('RGB')
            factor=config['resize']/min(image.size)
            resized=tuple(max(224,round(size*factor)) for size in image.size)
            image=image.resize(resized,Image.Resampling.BICUBIC)
            x,y=((size-224)//2 for size in resized)
            image=image.crop((x,y,x+224,y+224))
            values=np.asarray(image,dtype=np.float32)/255
            values=(values-np.asarray(config['mean'],dtype=np.float32))/np.asarray(config['std'],dtype=np.float32)
            return values.transpose(2,0,1)
    except (OSError,ValueError,Image.DecompressionBombError):return None


def encode_images(folder,workspace,encoder,names):
    import numpy as np
    import onnxruntime as ort
    config=ENCODERS[encoder];model=workspace/config['file']
    actual_hash=sha256(model.read_bytes()).hexdigest()
    if actual_hash!=config['sha']:raise ValueError(f'Unexpected encoder hash: {encoder}')
    cache=workspace/(encoder+'-embeddings.npz');vectors={}
    if cache.exists():
        with np.load(cache,allow_pickle=False) as stored:
            if str(stored['model'])==actual_hash:
                vectors=dict(zip(stored['names'].tolist(),stored['vectors']))
    pending=[name for name in (sorted(names) if isinstance(names,set) else dict.fromkeys(names)) if name not in vectors]
    print(encoder,'cached',len(vectors),'new images',len(pending),flush=True)
    if not pending:return vectors
    from os import environ
    settings=ort.SessionOptions()
    settings.intra_op_num_threads=int(environ.get("MLHUB_CPU_THREADS","4"))
    settings.inter_op_num_threads=1
    session=ort.InferenceSession(str(model),settings,providers=['CPUExecutionProvider'])
    for begin in range(0,len(pending),8):
        inputs=[(name,tensor_for(folder,name,config)) for name in pending[begin:begin+8]]
        inputs=[(name,value) for name,value in inputs if value is not None]
        if not inputs:continue
        features=session.run(None,{'pixel_values':np.stack([value for _,value in inputs])})[0]
        if features.ndim==3:features=features[:,0,:]
        if features.ndim!=2:raise ValueError('Unexpected image embedding shape')
        lengths=np.linalg.norm(features,axis=1,keepdims=True)
        for (name,_),value in zip(inputs,features/np.maximum(lengths,1e-12)):vectors[name]=value.astype(np.float32)
        if begin%64==0:print(encoder,'processed',min(begin+8,len(pending)),'of',len(pending),flush=True)
    if vectors:
        from mlhub_release import merge_vectors
        merge_vectors(workspace,encoder,actual_hash,vectors)
    return vectors


def card_embeddings(rows,vectors,pooling='mean'):
    import numpy as np
    if pooling not in ('mean','max'):raise ValueError('Unknown gallery pooling')
    result={}
    for row in rows:
        available=[vectors[name] for name in row['files'] if name in vectors]
        if available:
            pooled=np.mean(available,axis=0) if pooling=='mean' else np.max(available,axis=0)
            result[row['id']]=pooled/max(np.linalg.norm(pooled),1e-12)
    return result


def score_predictions(labels,probabilities):
    import numpy as np
    from sklearn.metrics import balanced_accuracy_score,roc_auc_score
    labels=np.asarray(labels);probabilities=np.asarray(probabilities);chosen=probabilities>=.5
    result=dict(total=len(labels),correct=int(np.sum(chosen==labels)))
    if len(np.unique(labels))==2:
        result['balanced_accuracy']=float(balanced_accuracy_score(labels,chosen))
        result['auc']=float(roc_auc_score(labels,probabilities))
    result['thresholds']={}
    for threshold in (.5,.7,.8,.9,.95):
        selected=np.maximum(probabilities,1-probabilities)>=threshold
        adult=selected&chosen;excluded=selected&~chosen
        result['thresholds'][str(threshold)]=dict(covered=int(selected.sum()),correct=int((selected&(chosen==labels)).sum()),
            false_adult=int((adult&(labels==0)).sum()),false_excluded=int((excluded&(labels==1)).sum()),
            adult_suggestions=int(adult.sum()),excluded_suggestions=int(excluded.sum()))
    return result


def features(mode,rows,indices,images,vectorizer=None,*,text_cache=None):
    import numpy as np
    from scipy.sparse import csr_matrix,hstack
    from sklearn.feature_extraction.text import TfidfVectorizer
    values=[]
    if mode!='text':values.append(csr_matrix(np.stack([images[rows[i]['id']] for i in indices])))
    if mode in ('text','fusion'):
        descriptions=[rows[i]['text'] for i in indices]
        if vectorizer is None and text_cache is not None:
            result,vectorizer=text_cache(tuple(descriptions))
        elif vectorizer is None:
            vectorizer=TfidfVectorizer(analyzer='char_wb',ngram_range=(3,5),min_df=1,sublinear_tf=True)
            result=vectorizer.fit_transform(descriptions)
        else:result=vectorizer.transform(descriptions)
        values.append(result)
    return (values[0] if len(values)==1 else hstack(values,format='csr')),vectorizer


def train_head(mode,rows,train,test,images,regularization=10):
    from sklearn.linear_model import LogisticRegression
    train_features,vectorizer=features(mode,rows,train,images)
    head=LogisticRegression(C=regularization,class_weight='balanced',max_iter=1000)
    head.fit(train_features,[LABELS[rows[i]['label']] for i in train],sample_weight=[.5 if rows[i]['origin']=='seller-18plus' else 1.0 for i in train])
    test_features,_=features(mode,rows,test,images,vectorizer)
    return head.predict_proba(test_features)[:,1],head


def weak_training(rows,test,field=None,domain=None):
    held={rows[i]['group'] for i in test}
    return [i for i,r in enumerate(rows) if r['origin']=='seller-18plus' and r['group'] not in held and (not field or domain not in r[field])]


def grouped_eval(mode,rows,images,with_weak=False):
    import numpy as np
    from sklearn.model_selection import StratifiedGroupKFold
    direct=[i for i,r in enumerate(rows) if r['origin']=='owner']
    labels=np.asarray([LABELS[rows[i]['label']] for i in direct]);groups=np.asarray([rows[i]['group'] for i in direct]);dummy=np.zeros(len(direct))
    folds=StratifiedGroupKFold(n_splits=min(5,len(set(groups))),shuffle=True,random_state=47)
    probabilities=np.full(len(direct),np.nan);weak_counts=[]
    for train,test in folds.split(dummy,labels,groups):
        if len(set(labels[train]))<2:continue
        train_ids=[direct[i] for i in train];test_ids=[direct[i] for i in test]
        if with_weak:
            weak=weak_training(rows,test_ids);train_ids.extend(weak);weak_counts.append(len(weak))
        probabilities[test],_=train_head(mode,rows,train_ids,test_ids,images)
    valid=~np.isnan(probabilities)
    metrics=score_predictions(labels[valid],probabilities[valid]);metrics['groups']=len(set(groups[valid]));metrics['unscored']=int((~valid).sum())
    if weak_counts:metrics['weak_training_per_fold']=weak_counts
    metrics['outcomes']=[dict(id=rows[i]['id'],label=rows[i]['label'],probability=float(value)) for i,value in zip(direct,probabilities) if not np.isnan(value)]
    return metrics


def holdout_domain(mode,rows,images,field,with_weak=False):
    import numpy as np
    labels=np.asarray([LABELS[r['label']] for r in rows]);domains=Counter(row[field][0] for row in rows if row['origin']=='owner' and len(row[field])==1);results={}
    for domain,count in domains.most_common():
        if count<5:continue
        test=[i for i,r in enumerate(rows) if r['origin']=='owner' and r[field]==[domain]]
        held_groups={r['group'] for r in rows if domain in r[field]}
        train=[i for i,r in enumerate(rows) if r['origin']=='owner' and r['group'] not in held_groups and domain not in r[field]]
        if len(train)<10 or len(set(labels[train]))<2:continue
        if with_weak:train.extend(i for i in weak_training(rows,test,field,domain) if rows[i]['group'] not in held_groups)
        probability,_=train_head(mode,rows,train,test,images)
        results[domain]=score_predictions(labels[test],probability)
        results[domain]['train']=len(train)
    return results


def temporal_eval(mode,rows,images):
    ordered=sorted((i for i,r in enumerate(rows) if r['origin']=='owner' and r['answered_at']),key=lambda i:(rows[i]['answered_at'],str(rows[i]['id'])))
    possible=[i for i in range(1,len(ordered)) if rows[ordered[i-1]]['answered_at']<rows[ordered[i]]['answered_at']]
    if not possible:return dict(train=0,total=0,unavailable='No distinct chronological groups of answers')
    boundary=min(possible,key=lambda i:abs(i-.6*len(ordered)));test=ordered[boundary:]
    held={rows[i]['group'] for i in test};train=[i for i in ordered[:boundary] if rows[i]['group'] not in held]
    labels=[LABELS[rows[i]['label']] for i in train]
    if len(train)<10 or len(set(labels))<2:return dict(train=len(train),total=len(test),unavailable='Insufficient independent earlier labels')
    probabilities,_=train_head(mode,rows,train,test,images)
    return dict(train=len(train),**score_predictions([LABELS[rows[i]['label']] for i in test],probabilities))


def model_rows(folder,rows,*,build=False):
    """Use unique frames for inference while preserving the full signed evidence."""
    import albums
    return [dict(row,files=albums.distinct_files(folder,row['files'],build=build)) for row in rows]


def evaluate_encoders(dataset,workspace,folder,encoders,include_pending=False):
    import numpy as np
    snapshot=json.loads(dataset.read_text('utf-8'));rows=model_rows(folder,snapshot['rows'],build=True);labels=[r for r in rows if r['label'] in LABELS and r['files']]
    available_by_model={}
    for encoder in encoders:
        selected=rows if include_pending else labels
        vectors=encode_images(folder,workspace,encoder,{name for row in selected for name in row['files']})
        available_by_model[encoder]=card_embeddings(selected,vectors)
    shared=[r for r in labels if all(r['id'] in available_by_model[e] for e in encoders)]
    human=[r for r in shared if r['origin']=='owner'];weak=[r for r in shared if r['origin']=='seller-18plus']
    if len(human)<15 or len(set(r['label'] for r in human))!=2 or len({r['group'] for r in human})<5:
        raise ValueError('Too few independently attributed owner labels with images')
    model_manifest=[]
    report=dict(captured=snapshot['captured'],coverage=snapshot['coverage'],visual_labels=dict(Counter(r['label'] for r in human)),weak_visual_labels=len(weak),
                groups=len({r['group'] for r in human}),models={},protocol='Five stratified grouped folds, fixed C=10; separate pure-channel, pure-shop and temporal holdout. All tests use owner labels only. Seller-marked samples have half weight in the optional training augmentation.')
    for mode,encoder in [('text',encoders[0]),*((mode,encoder) for encoder in encoders for mode in ('image','fusion'))]:
        name='text' if mode=='text' else encoder+'-'+mode;images=available_by_model[encoder]
        metrics=grouped_eval(mode,human,images)
        report['models'][name]=dict(grouped=metrics,channels=holdout_domain(mode,human,images,'channels'),shops=holdout_domain(mode,human,images,'shops'),temporal=temporal_eval(mode,human,images))
        print(name,'grouped',metrics['correct'],'/',metrics['total'],'selective @.8',metrics['thresholds']['0.8'],flush=True)
        if mode=='image':
            from sklearn.linear_model import LogisticRegression
            variants=[(name,human)]
            if weak:
                weak_name=name+'+seller-18plus';metrics=grouped_eval(mode,shared,images,with_weak=True)
                report['models'][weak_name]=dict(grouped=metrics,channels=holdout_domain(mode,shared,images,'channels',with_weak=True),shops=holdout_domain(mode,shared,images,'shops',with_weak=True))
                print(weak_name,'grouped',metrics['correct'],'/',metrics['total'],'selective @.8',metrics['thresholds']['0.8'],flush=True)
                variants.append((weak_name,shared))
            for model_name,training in variants:
                x=np.stack([images[r['id']] for r in training]);y=np.asarray([LABELS[r['label']] for r in training]);weights=[.5 if r['origin']=='seller-18plus' else 1.0 for r in training]
                head=LogisticRegression(C=10,class_weight='balanced',max_iter=1000).fit(x,y,sample_weight=weights)
                scope=training_scope(training)
                version=head_version(encoder,head.coef_,head.intercept_,scope)
                model_id=model_name+'@'+version;filename=model_id+'-head.npz'
                np.savez_compressed(workspace/filename,coef=head.coef_,intercept=head.intercept_,encoder=encoder)
                model_manifest.append(dict(model=model_id,encoder=encoder,file=filename,scope=scope,training=len(training)))
                if include_pending:
                    candidates=[r for r in rows if r['label']=='pending' and r['id'] in images]
                    if candidates:
                        probs=head.predict_proba(np.stack([images[r['id']] for r in candidates]))[:,1]
                        report['models'][model_name]['pending']=[dict(id=r['id'],key=r['key'],probability=float(value)) for r,value in zip(candidates,probs)]
        elif mode=='fusion':
            from sklearn.linear_model import LogisticRegression
            x,vectorizer=features(mode,human,range(len(human)),images)
            head=LogisticRegression(C=10,class_weight='balanced',max_iter=1000).fit(x,[LABELS[r['label']] for r in human])
            scope=training_scope(human)
            vocabulary={word:int(index) for word,index in vectorizer.vocabulary_.items()}
            idf=vectorizer.idf_.tolist()
            version=head_version(encoder,head.coef_,head.intercept_,scope,vocabulary,idf)
            model_id=name+'@'+version;filename=model_id+'-head.npz'
            np.savez_compressed(workspace/filename,coef=head.coef_,intercept=head.intercept_,encoder=encoder)
            model_manifest.append(dict(model=model_id,encoder=encoder,file=filename,scope=scope,training=len(human),vocabulary=vocabulary,idf=idf))
    atomic_json(workspace/'visual-evaluation.json',report)
    atomic_json(workspace/'trained-models.json',model_manifest)


def predict_pending(dataset,workspace,folder,*,output=None,ids=None,model_ids=None,require_gallery=False):
    rows=[row for row in json.loads(dataset.read_text('utf-8'))['rows'] if row['label']=='pending' and row.get('media') and row.get('input') and (ids is None or row['id'] in ids)]
    rows.sort(key=lambda r:r.get('priority',3))
    if require_gallery:
        rows=[row for row in rows if row['files']]
    rows=model_rows(folder,rows,build=True)
    from mlhub_release import prediction_records
    models=list(prediction_records(workspace,model_ids).values()) if model_ids is not None else json.loads((workspace/'trained-models.json').read_text('utf-8'))
    if model_ids is not None and len(models)!=len(set(model_ids)):raise ValueError("Missing pinned models")
    names=list(dict.fromkeys(name for row in rows for name in row['files']))
    predictions=score_rows(rows,models,lambda model:workspace/model['file'],
                           lambda encoder:encode_images(folder,workspace,encoder,names))
    atomic_json(output or workspace/'shadow-predictions.json',predictions)
    print('Prospective predictions',len(predictions),'cases',len({r['id'] for r in predictions}),flush=True)


def score_rows(rows,models,open_head,embeddings,*,encoders=None,diagnostics=None):
    """Score deduplicated rows using only the supplied heads and vectors."""
    import numpy as np
    from scipy.special import expit
    from sklearn.feature_extraction.text import TfidfVectorizer
    predictions=[]
    for encoder in sorted({model['encoder'] for model in models}):
        vectors={} if encoder=='text' else embeddings(encoder)
        complete=rows if encoder=='text' else _complete_galleries(rows,vectors)
        pooled={}
        for model in (m for m in models if m['encoder']==encoder):
            pooling=model.get('pooling','mean')
            from nsfw_gallery_learning import POOLING,predict_bags
            per_frame=pooling==POOLING
            if per_frame:
                candidates=complete
            else:
                if pooling not in pooled:pooled[pooling]=card_embeddings(complete,vectors,pooling)
                images=pooled[pooling]
                candidates=complete
            if not candidates and encoders is None:continue
            vectorizer=None;mode='image'
            if 'vocabulary' in model:
                mode='text' if encoder=='text' else 'fusion';vectorizer=TfidfVectorizer(analyzer='char_wb',ngram_range=(3,5),min_df=1,sublinear_tf=True,vocabulary=model['vocabulary'])
                vectorizer.idf_=np.asarray(model['idf'])
            if candidates and not per_frame:matrix,_=features(mode,candidates,range(len(candidates)),images,vectorizer)
            if diagnostics:diagnostics.stage=3
            with np.load(open_head(model),allow_pickle=False) as head:
                version=head_version(encoder,head['coef'],head['intercept'],model['scope'],model.get('vocabulary'),model.get('idf'),pooling,encoders=encoders)
                if model['model'].split('@')[-1]!=version or str(head['encoder'])!=encoder:
                    raise ValueError('Unexpected frozen head hash: '+model['model'])
                if diagnostics:diagnostics.stage=5
                if not candidates:continue
                scores=predict_bags(candidates,vectors,head['coef'],head['intercept']) if per_frame else expit((matrix@head['coef'].T+head['intercept']).ravel())
                for row,probability in zip(candidates,scores,strict=True):
                    predictions.append(dict(id=row['id'],cycle=row['cycle'],evidence=row['evidence'],media=row['media'],
                                            input=row.get('text_input',row['input']) if encoder=='text' else
                                            row.get('fusion_input',row['input']) if mode=='fusion' else row['input'],
                                            model=model['model'],score=float(probability),familiar=is_familiar(row,model['scope'])))
                    if per_frame and row.get('label')=='pending':
                        # Raw logits are diagnostic signals, not per-image probabilities.
                        predictions[-1]['frame_logits']={
                            name:float((vectors[name] @ head['coef'].T).item()+head['intercept'].item())
                            for name in row['files']}
    return predictions


def _complete_galleries(rows,vectors):
    """Never attach a full-gallery revision to a score computed on a subset."""
    return [row for row in rows if row['files'] and all(name in vectors for name in row['files'])]


def train_text_baseline(dataset,workspace):
    """Compare all available owner decisions, including cards with shared images."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    snapshot=json.loads(dataset.read_text('utf-8'))
    rows=[r for r in snapshot['rows'] if r['origin']=='owner' and r['label'] in LABELS]
    if len(rows)<15 or len({r['group'] for r in rows})<5 or len({r['label'] for r in rows})!=2:
        raise ValueError('Too few independent owner decisions for the text baseline')
    grouped=grouped_eval('text',rows,{})
    report=dict(captured=snapshot['captured'],labels=dict(Counter(r['label'] for r in rows)),
                grouped=grouped,channels=holdout_domain('text',rows,{},'channels'),shops=holdout_domain('text',rows,{},'shops'),
                temporal=temporal_eval('text',rows,{}))
    x,vectorizer=features('text',rows,range(len(rows)),{})
    head=LogisticRegression(C=10,class_weight='balanced',max_iter=1000).fit(x,[LABELS[r['label']] for r in rows])
    scope=training_scope(rows);vocabulary={word:int(index) for word,index in vectorizer.vocabulary_.items()};idf=vectorizer.idf_.tolist()
    version=head_version('text',head.coef_,head.intercept_,scope,vocabulary,idf)
    model_id='text-owner@'+version;filename=model_id+'-head.npz'
    np.savez_compressed(workspace/filename,coef=head.coef_,intercept=head.intercept_,encoder='text')
    manifest_path=workspace/'trained-models.json'
    models=json.loads(manifest_path.read_text('utf-8')) if manifest_path.exists() else []
    models=[model for model in models if model['model']!=model_id]
    models.append(dict(model=model_id,encoder='text',file=filename,scope=scope,training=len(rows),vocabulary=vocabulary,idf=idf))
    report['model']=model_id
    atomic_json(workspace/('text-baseline-evaluation-'+version+'.json'),report)
    atomic_json(workspace/'text-baseline-evaluation.json',report)
    atomic_json(manifest_path,models)
    print('Text baseline:',grouped['correct'],'/',grouped['total'],'on',grouped['groups'],'groups',flush=True)


def train_max_pooling(dataset,workspace):
    """Stage a new gallery aggregation experiment without replacing frozen heads."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    snapshot=json.loads(dataset.read_text('utf-8'));rows=[r for r in snapshot['rows'] if r['origin']=='owner' and r['files']]
    manifest_path=workspace/'trained-models.json';models=json.loads(manifest_path.read_text('utf-8'));available={}
    for encoder,config in ENCODERS.items():
        with np.load(workspace/(encoder+'-embeddings.npz'),allow_pickle=False) as stored:
            if str(stored['model'])!=config['sha']:raise ValueError('Unexpected cached encoder version')
            vectors=dict(zip(stored['names'].tolist(),stored['vectors']))
        available[encoder]={pool:card_embeddings(rows,vectors,pool) for pool in ('mean','max')}
    rows=[r for r in rows if all(r['id'] in value['mean'] for value in available.values())]
    if len(rows)<15 or len({r['label'] for r in rows})!=2 or len({r['group'] for r in rows})<5:
        raise ValueError('Too few independent owner gallery labels')
    report=dict(captured=snapshot['captured'],visual_labels=dict(Counter(r['label'] for r in rows)),groups=len({r['group'] for r in rows}),models={})
    for encoder,images_by_pool in available.items():
        for pool,images in images_by_pool.items():
            name=encoder+'-'+pool+'-image';report['models'][name]=dict(grouped=grouped_eval('image',rows,images),shops=holdout_domain('image',rows,images,'shops'),temporal=temporal_eval('image',rows,images))
            score=report['models'][name]['grouped'];print(name,score['correct'],'/',score['total'],flush=True)
        x=np.stack([images_by_pool['max'][r['id']] for r in rows]);head=LogisticRegression(C=10,class_weight='balanced',max_iter=1000).fit(x,[LABELS[r['label']] for r in rows]);scope=training_scope(rows)
        identifier=encoder+'-max-image@'+head_version(encoder,head.coef_,head.intercept_,scope,pooling='max');filename=identifier+'-head.npz'
        np.savez_compressed(workspace/filename,coef=head.coef_,intercept=head.intercept_,encoder=encoder)
        models=[model for model in models if model['model']!=identifier]
        models.append(dict(model=identifier,encoder=encoder,file=filename,scope=scope,training=len(rows),pooling='max'))
    atomic_json(workspace/'max-pooling-evaluation.json',report)
    atomic_json(manifest_path,models)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=['dataset','train','train-text','train-max-pooling','predict']);parser.add_argument('--data',type=Path,default=Path('data'));parser.add_argument('--encoders',nargs='+',choices=tuple(ENCODERS),default=list(ENCODERS));parser.add_argument('--include-pending',action='store_true');parser.add_argument('--model-id',action='append')
    args=parser.parse_args();workspace=args.data/'nsfw-vision';workspace.mkdir(exist_ok=True);dataset=workspace/'dataset.json'
    from contextlib import nullcontext
    from mlhub_link import gate
    if args.action=='predict':
        from category_inference import run
        run(args.data,ids=args.model_id)
        raise SystemExit(0)
    with nullcontext() if args.action == "dataset" else gate("figures.category", "train", until_exit=True):
        if args.action=='dataset':build_dataset(args.data/'personal.sqlite',dataset)
        elif args.action=='train':evaluate_encoders(dataset,workspace,args.data,args.encoders,args.include_pending)
        elif args.action=='train-text':train_text_baseline(dataset,workspace)
        elif args.action=='train-max-pooling':train_max_pooling(dataset,workspace)
