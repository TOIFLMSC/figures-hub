"""Validate and materialize a reviewed commercial family using its frozen evidence."""
import re
import sqlite3
from contextlib import closing
from hashlib import sha256
from itertools import combinations
from pathlib import Path

import albums
import duplicate_review_queue as queue
import edition_checks
import families
import family_category
import identity_merge
import nsfw_policy as policy
import nsfw_shadow
import sale_policy
import shared_gallery_resolution as shared
import storage as s
import stores
from domain import Item, accepts, digest, norm, now, score


def inventory(c):
    reviews,_,_,listings=shared.inventory(c)
    return reviews,listings,nsfw_shadow.source_items(c),nsfw_shadow.source_identities(c)


def offer_evidence(c,items,files_by_url):
    """Freeze the displayed seller terms and the original gallery of each publication."""
    shops=s.rows(c,'shops')
    offers=[s.source_quote(c,stores.prepare(item,shops)) for item in items]
    from domain import dispatch_origin
    terms={}
    for d in offers:
        key=d['url']+'|'+policy.identity(d)
        if dispatch_origin(d):key+='|'+dispatch_origin(d)
        if key in terms:raise ValueError('Предложения продавца не различаются однозначно.')
        terms[key]=[d.get(k) for k in ('shop_id','vendor','price','currency','deposit','scale','variant')]
    evidence=dict(offer_terms=terms,
                  files_by_url={url:sorted(files) for url,files in files_by_url.items()})
    return offers,evidence


def check_roster_quotes(c,items):
    for d in items:
        quoted=s.source_quote(c,d)
        if any(quoted.get(k)!=d.get(k) for k in ('price','currency','deposit','shipping','fee','rate','total','total_range')):
            raise ValueError('Исправление цены нельзя однозначно отнести к одному персонажу набора.')


def verify(c,folder,case,context=None,*,linked_lots=(),automatic=False):
    """Recompute the exact frozen gallery and commercial identities before a decision."""
    import model_family_link
    if case.get('scope')!='pending-source-family' or not case.get('review_ids'):
        raise ValueError('Нужно отдельно подтвердить состав существующего семейства.')
    reviews,listings,related,identities=context if context is not None else inventory(c)
    urls=case['source_urls'];by_url={};files_by_url={};covered=set()
    for url in urls:
        if {entry['item']['lot'] for entry in listings[url]}!=set(linked_lots) or not (albums.POST.fullmatch(url) or re.fullmatch(r'https://vk\.(?:ru|com)/wall-?\d+_\d+',url) or '/catalog/' in url):
            raise ValueError('Источник или состав каталога изменился.')
        owner=s.meta(c,'shared-gallery-owner:'+digest(url),{})
        if owner.get('outside_interest') or owner.get('grouping')=='distinct':
            raise ValueError('Ранее принято несовместимое решение по галерее.')
        commercial={}
        for item in related[url]:
            if not sale_policy.supported(item):continue
            identity=policy.identity(item)
            if identity in commercial and commercial[identity]!=item:
                raise ValueError('У одной комплектации несколько несовпадающих предложений внутри публикации.')
            commercial[identity]=item
        if any(policy.identity(item) not in commercial for item in related[url]):
            raise ValueError('Публикация содержит другие позиции.')
        items=list(commercial.values())
        standard=not shared.roster_format(items) and shared.verified_source_options(items)
        extra=len(urls)==1 and not case.get('model_group') and not standard
        valid=(standard or extra) and shared.pending_options(items)
        if not (valid or case.get('model_group') and model_family_link.six_source(items)) or len(items)==1 and not case.get('model_group'):
            raise ValueError('Комплектации объявления больше не образуют однозначную семью.')
        member_ids={rid for rid,row in reviews.items() if row['state']=='pending' and row['key'] in commercial
                    and any(item['url']==url for item in row.get('items',[row['item']]))}
        covered.update(member_ids)
        key='PF-'+digest(url,*sorted(commercial));synthetic=dict(key=key,item=items[0],items=items)
        paths,_,_=queue.category_media(c,synthetic,folder,identities)
        files=sorted({path.removeprefix('media/') for path in paths if albums.usable(folder,path.removeprefix('media/'))})
        if not files:raise ValueError('У объявления отсутствует проверенная галерея.')
        if automatic:
            from verified_source_family_link import _complete_gallery
            if any(not _complete_gallery(folder,d,files) for d in items):
                raise ValueError('Автоматической сверке нужна полная исходная галерея.')
        if extra:
            from verified_source_family_link import _complete_gallery
            if shared.roster_format(items):check_roster_quotes(c,items)
            if (not case.get('offer_terms') or len(files)<2 or any(not _complete_gallery(folder,d,files) for d in items)
                    or len(items)!=case.get('variants')):
                raise ValueError('Для новых форматов нужна полная галерея и все комплектации.')
        by_url[url]=items;files_by_url[url]=files
    items=[item for offers in by_url.values() for item in offers]
    member_keys={policy.identity(item) for item in items}
    if (not items or covered!=set(case['review_ids']) or member_keys!=set(case['member_keys'])
            or case['id']!='PF-'+digest(*sorted(urls),*sorted(member_keys)) or not case.get('model_group') and len(urls)>1 and not shared.same_model_entities(items)):
        raise ValueError('Состав ожидающих решений изменился.')
    if case.get('model_group'):
        shops=s.rows(c,'shops')
        prepared=[Item.model_validate(stores.prepare(item,shops)).normalized() for item in items]
        partition=model_family_link.pending_partition(folder,prepared,files_by_url,shops=shops)
        if not partition or len(partition)!=case['variants']:
            raise ValueError('Изменились подтверждённые связи модели или состав комплектаций.')
    elif len(urls)>1 and (len({shared.base_title(item) for item in items})!=1 or len({len(offers) for offers in by_url.values()})!=1):
        raise ValueError('Публикации требуют отдельной проверки комплектаций.')
    if any({item['url'] for item in reviews[rid].get('items',[reviews[rid]['item']]) if sale_policy.supported(item)}-set(urls) for rid in covered):
        raise ValueError('Часть вариантов связана с другими коммерческими предложениями.')
    signatures=sorted(policy.model_signature(c,item) for item in items)
    files=sorted({name for values in files_by_url.values() for name in values})
    text=nsfw_shadow.classifier_text(items)
    current=dict(evidence=digest(*signatures),media=digest(*files),input=digest(*signatures,*files),
                 text_input='text:'+sha256(text.encode('utf-8')).hexdigest(),files=files)
    if any(case.get(key)!=value for key,value in current.items()):
        raise ValueError('Текст или фотографии изменились после подготовки сверки.')
    if 'offer_terms' in case:
        _,evidence=offer_evidence(c,items,files_by_url)
        if any(case.get(key)!=value for key,value in evidence.items()):
            raise ValueError('Цена, продавец или состав галереи изменились после подготовки сверки.')
    return dict(items=items,files_by_url=files_by_url,reviews=[reviews[rid] for rid in sorted(covered)])


def scale_reprints(old,new):
    """Match a full second extraction of the same print runs, never by price alone."""
    from domain import dispatch_origin,preorder_bonus
    if len(old)!=len(new) or len(old)<2 or len({d.get('scale') for d in old})!=len(old):return False
    if shared.conflicting_product_codes(old+new):return False
    for a,b in zip(sorted(old,key=lambda d:d.get('scale') or ''), sorted(new,key=lambda d:d.get('scale') or ''),strict=True):
        if any(not a.get(k) or a[k]!=b.get(k) for k in ('url','source_fingerprint','name','shop_id','maker','scale',
               'height_cm','currency','price','status','source_photo_count','date')):return False
        if any(a.get(k)!=b.get(k) for k in ('deposit','expected_by','shipping','fee','total','vendor','source_url')):return False
        if dispatch_origin(a)!=dispatch_origin(b) or preorder_bonus(a)!=preorder_bonus(b):return False
        if a.get('condition')!=b.get('condition') and {a.get('condition'),b.get('condition')}!={'unknown','new'}:return False
        if not shared.same_model_entities([a,b]):return False
        scale=re.escape(a['scale'])
        height=re.escape(str(a['height_cm']).removesuffix('.0'))
        if not re.fullmatch(rf'Версия {scale}, {height} см',a.get('variant') or '',re.I):return False
        m=re.fullmatch(rf'{scale}, {height} см, (тираж \d+ экземпляров)',b.get('variant') or '',re.I)
        if not m or norm(m[1]) not in {norm(tag) for tag in a.get('tags',[])}:return False
    return True


def partial_evidence(c,folder,family,*,inventory=None,reviews=None):
    """A single unchanged seller post can contain listed and still pending options."""
    import review_media
    from verified_source_family_link import _source_owner,_platform
    if s.meta(c,'family-category-owner:'+family):raise ValueError('У модели уже есть решение.')
    inventory=inventory or family_category._source_inventory(c)
    related,by_source,source_items=inventory
    rows=family_category._current(c,family,inventory)
    urls={d['url'] for d,_ in rows}
    if len(urls)!=1:raise ValueError('Состав требует проверки по нескольким источникам.')
    url=next(iter(urls));entries=by_source[url]
    if not _platform(url) or any(e['family']!=family or e['manual'] for e in entries):
        raise ValueError('Состав карточки защищён.')
    owner=s.meta(c,'shared-gallery-owner:'+digest(url),{})
    if owner or shared.source_scope(c,url,entries,related[url],owner)!=('family-gallery',family):
        raise ValueError('Нет подтверждённого общего объявления.')
    if any(d.get('nsfw_status')=='excluded' or d.get('source_superseded') for d,_ in rows):
        raise ValueError('Сохранено исключение или источник изменился.')
    old=[d for d,_ in rows]
    old_ids={policy.identity(d) for d in old}
    if len(old_ids)!=len(old) or len({b['variant'] for _,b in rows})!=len(rows):
        raise ValueError('Неоднозначный состав комплектаций.')
    pending=[];new=[]
    for review in reviews if reviews is not None else s.rows(c,policy.REVIEW_KIND):
        if review['state']!='pending':continue
        items=[d for d in review.get('items',[review['item']]) if sale_policy.supported(d)]
        if not any(d['url']==url for d in items):continue
        if len(items)!=1 or review['key']!=policy.identity(items[0]) or review['key'] in old_ids:
            raise ValueError('Позиция связана с другими объявлениями.')
        pending.append(review);new.extend(items)
    if not new:raise ValueError('Нет дополнительных комплектаций.')
    items=old+new
    keys={policy.identity(d) for d in items}
    if len(keys)!=len(items) or keys!=old_ids|{policy.identity(d) for d in source_items[url]}:
        raise ValueError('Есть дополнительные позиции.')
    fingerprints={d.get('source_fingerprint') for d in items}
    if len(fingerprints)!=1 or not next(iter(fingerprints)) or not shared.same_model_entities(items):
        raise ValueError('Разные модели или редакции объявления.')
    if len({shared.base_title(d) for d in items})!=1 or not shared.clearly_distinct_options(items):
        raise ValueError('Не подтверждены отдельные комплектации.')
    if any(s.meta(c,prefix+key) for key in keys for prefix in ('nsfw:feedback:','nsfw:conflict:','nsfw:veto:')):
        raise ValueError('Есть отдельное решение по категории.')
    if any(policy.explicit_age_conflict(d) for d in source_items[url]) or any(d.get('nsfw_status')!='review' for d in new):
        raise ValueError('Требуется отдельная сверка.')
    galleries={tuple(b['files']) for _,b in rows}
    if len(galleries)!=1 or not next(iter(galleries)):raise ValueError('Галереи расходятся.')
    files=list(next(iter(galleries)))
    if not all(albums.usable(folder,name) for name in files):raise ValueError('Часть фотографий недоступна.')
    if any(d.get('photo_scope')!='shared' or d.get('source_photo_count')!=len(files) for d in items):
        raise ValueError('Общая галерея неполная.')
    excluded=albums.promotional_frames(folder)
    for d in new:
        cached=set(review_media.cached_files(c,d))|set((d.get('gallery_cache') or {}).values())
        if cached-excluded-set(files):raise ValueError('У версии другая галерея.')
    shops=s.rows(c,'shops')
    prepared=[Item.model_validate(stores.prepare(d,shops)).normalized() for d in new]
    if any(not d.get('price') or not d.get('shop_id') or d['shop_id']!=old[0].get('shop_id')
           or _source_owner(d,shops)!=d['shop_id'] for d in prepared):
        raise ValueError('Цена или продавец не подтверждены.')
    if len({d['key'] for d in prepared})!=len(prepared):raise ValueError('Повторяющиеся версии.')
    for d in prepared:
        sku=edition_checks.seller_catalog_sku(d)
        if (d.get('identity_ambiguous') or s.meta(c,'edition:ambiguous:'+d['key'])
                or s.meta(c,'manual-edition:'+d['lot'])
                or sku and '-' in sku and s.meta(c,'owner-separated-catalog-parent:'+sku.split('-',1)[0])
                or c.execute('SELECT 1 FROM editions WHERE key=?',(d['key'],)).fetchone()):
            raise ValueError('Есть отдельное решение по модели.')
    reprint=scale_reprints(old,prepared)
    quoted=[dict(s.source_quote(c,d),preorder_bonus=s.offer_bonus(c,d)) for d in old+prepared]
    if reprint and not scale_reprints(quoted[:len(old)],quoted[len(old):]):
        raise ValueError('Изменились подтверждённые цены или бонусы.')
    for a,b in combinations(old+prepared,2):
        expected='same' if reprint and a['scale']==b['scale'] else 'variants'
        decision=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',
                           sorted((a['key'],b['key']))).fetchone()
        if decision and decision[0]!=expected:raise ValueError('Есть другое решение о комплектациях.')
    signatures=sorted(policy.model_signature(c,d) for d in items)
    text=nsfw_shadow.classifier_text(items)
    proof=dict(id='F-'+family,families=[family],source_urls=[url],variants=len(items),files=files,
               review_ids=sorted(r['id'] for r in pending),catalog_snapshot=[b for _,b in rows],
               review_evidence={str(r['id']):digest(s.dump(r['item'])) for r in pending},
               partial_source=True,text=text,text_input='text:'+sha256(text.encode('utf-8')).hexdigest(),
               evidence=digest(*signatures),media=digest(*files),input=digest(*signatures,*files))
    if reprint:
        proof.update(variants=len(old),reprint=True,
                     quoted_terms=digest(s.dump(quoted)),
                     reprint_inputs=sorted(digest(s.dump(d)) for d in new))
        return proof,quoted[:len(old)],pending
    return proof,old+prepared,pending


def existing_evidence(c,folder,family,*,inventory=None,reviews=None):
    """Freeze all active offers and all unanswered rows belonging to a materialized model."""
    if s.meta(c,'family-category-owner:'+family):
        raise ValueError('У модели уже есть решение по категории.')
    rows=family_category._current(c,family,inventory)
    if rows and any(proof['protected'] for _,proof in rows):
        return partial_evidence(c,folder,family,inventory=inventory,reviews=reviews)
    if not rows or any(not proof['files'] for _,proof in rows):
        raise ValueError('Галерея модели требует проверки привязки.')
    urls={d['url'] for d,_ in rows}
    from domain import dispatch_origin
    def source_key(d):
        return d['url'],policy.identity(d),d.get('source_fingerprint'),dispatch_origin(d)
    identities={source_key(d):proof for d,proof in rows}
    if len(identities)!=len(rows):raise ValueError('Неоднозначные условия предложения продавца.')
    if any(s.meta(c,'shared-gallery-owner:'+digest(url),{}).get('category') for url in urls):
        raise ValueError('По источнику уже есть решение.')
    if any(s.meta(c,prefix+key) for _,key,_,_ in identities for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):
        raise ValueError('Есть индивидуальное решение по категории.')
    import review_media
    pending=[];review_evidence={}
    excluded=albums.promotional_frames(folder)
    for review in reviews if reviews is not None else s.rows(c,policy.REVIEW_KIND):
        if review['state']!='pending':continue
        items=[d for d in review.get('items',[review['item']]) if sale_policy.supported(d)]
        if not any(d['url'] in urls for d in items):continue
        if any(source_key(d) not in identities for d in items):
            raise ValueError('Ожидающая позиция относится к другой модели или версии публикации.')
        for d in items:
            proof=identities[source_key(d)]
            files=(set(review_media.cached_files(c,d))|set((d.get('gallery_cache') or {}).values()))-excluded
            if (policy.model_signature(c,d)!=proof['source'] or digest(nsfw_shadow.classifier_text([d]))!=proof['text']
                    or not files<=set(proof['files']) or d.get('nsfw_status')=='excluded'):
                raise ValueError('Данные ожидающей позиции отличаются от карточки продавца.')
        review_evidence[str(review['id'])]=digest(s.dump(items))
        pending.append(review)
    if not pending:raise ValueError('Нет ожидающих решений.')
    proof=[v for _,v in rows]
    files=sorted({name for v in proof for name in v['files']})
    if not all(albums.usable(folder,name) for name in files):raise ValueError('Галерея изменилась.')
    items=[d for d,_ in rows]
    evidence=family_category._evidence(rows)
    evidence.update(id='F-'+family,families=[family],files=files,review_ids=sorted(r['id'] for r in pending),
                    text=nsfw_shadow.classifier_text(items),catalog_snapshot=proof,review_evidence=review_evidence)
    evidence['offer_terms']={d['lot']:[d.get(field) for field in ('shop_id','vendor','price','currency','deposit','scale','variant')]
                             for d in items}
    return evidence,items,pending


def apply_explicit_version(c,folder,family):
    """Apply the owner's whole-model rule without manufacturing a manual label."""
    proof,items,reviews=existing_evidence(c,folder,family)
    if proof.get('partial_source') or any(d.get('nsfw_status')=='excluded' for d in items):return None
    anchors=family_category.explicit_seller_version(family_category._current(c,family))
    if not anchors:return None
    owner=dict(source='verified-seller-version',category='adult',anchor_lots=sorted(anchors),at=now(),
               note='В нескольких предложениях продавца указана одна и та же платная версия 18+.',
               **family_category.catalog_evidence(c,family))
    s.remember(c,'family-category-owner:'+family,owner)
    family_category.attach_confirmed_snapshot(c,family,proof['catalog_snapshot'])
    for row in reviews:
        s.save(c,policy.REVIEW_KIND,dict(row,state='family-resolved',family_category=family,updated=now()))
    result=dict(id=proof['id'],family=family,input=proof['input'],decision='adult',source=owner['source'],
                lots=sorted(d['lot'] for d in items),reviews=proof['review_ids'],at=now())
    s.remember(c,'pending-family-application:'+proof['id'],result)
    return result


def apply_existing(c,folder,case,answer,source):
    if source!='pending-family-review' or len(case.get('families',[]))!=1:
        raise ValueError('Нужно решение владельца по всей модели.')
    family=case['families'][0]
    proof,items,reviews=existing_evidence(c,folder,family)
    if any(case.get(k)!=v for k,v in proof.items() if k not in ('review_evidence','offer_terms') or k in case):
        raise ValueError('Состав или галерея модели изменились.')
    if answer['decision']=='excluded':
        for d in items:
            if not policy.confirmed(d):continue
            if (not proof.get('partial_source') or family_category.approved_adult(c,d)
                    or d.get('nsfw_reason') in (policy.SOURCE_RULE_REASON,policy.MODEL_RULE_REASON,policy.OWNER_CATEGORY_REASON)
                    or s.meta(c,'nsfw:model-feedback:'+policy.identity(d))):
                raise ValueError('У одной из комплектаций уже подтверждена взрослая категория.')
            # The extractor's provisional label is superseded by the owner's
            # decision on the full gallery. Preserve its original information.
            s.remember(c,'prior-family-category:'+d['lot'],dict(nsfw=d.get('nsfw'),nsfw_status=d.get('nsfw_status'),
                                                              nsfw_reason=d.get('nsfw_reason'),case=case['id']))
            for interest in s.rows(c,'interests'):
                if interest['kind']=='NSFW':s._unlink(c,interest,d)
    if proof.get('partial_source'):
        old={entry['lot']:entry for entry in proof['catalog_snapshot']}
        if proof.get('reprint'):
            # Keep the raw reviews and both listing IDs. Accept only these exact source rows.
            s.remember(c,'reviewed-reprint:'+family,dict(inputs=proof['reprint_inputs'],lots=sorted(old)))
        added=[d for d in items if d['lot'] not in old]
        s.annotate_source_photos(added)
        for d in added:
            s.store_item(c,d)
            albums.attach(c,d['lot'],proof['files'])
            for interest in s.rows(c,'interests'):
                if interest.get('paused') or interest['kind']=='NSFW':continue
                rank=score(interest,d)
                if rank and accepts(interest,d) and s.within(interest,d):s.remember_interest(c,interest,d,rank,local=True)
        current=family_category.snapshot(c,family)
        if (len(current)!=len(items) or len({v['variant'] for v in current})!=len(items)
                or any(v['protected'] or v['files']!=proof['files'] for v in current)
                or any(v['lot'] in old and any(v[key]!=old[v['lot']][key] for key in ('edition','variant','url','source','text','category')) for v in current)):
            raise ValueError('Не удалось сохранить все комплектации одной модели.')
    return record_family_decision(c,case,answer,source,dict(reviews=reviews),family,[d['lot'] for d in items])


def materialize(c,folder,case,answer,*,model_batch=None):
    """Apply one actual owner decision without leaving partial family changes."""
    source='pending-family-review'
    if model_batch:
        approval=s.meta(c,'pending-family-batch-approved:'+model_batch,{})
        proposal=approval.get('cases',{}).get(case['id'])
        if proposal!=dict(input=case['input'],decision=answer.get('decision')):
            raise ValueError('Семейство отсутствует в подтверждённом контрольной выборкой пакете.')
        source='pending-family-batch'
    c.execute('SAVEPOINT pending_family')
    try:
        result=_materialize(c,folder,case,answer,source)
        if source=='pending-family-review' and case.get('scope')=='pending-source-family':
            import model_family_link
            result=model_family_link.connect(c,folder,result)
    except BaseException:
        c.execute('ROLLBACK TO pending_family');c.execute('RELEASE pending_family');raise
    c.execute('RELEASE pending_family')
    return result


def apply_saved_answer(c,folder,case_id):
    """Production entry point: require a signed review plan and the owner's saved answer."""
    from family_live_review import frozen_family_plan
    database=Path(folder).resolve()/'nsfw-retrained-audit.sqlite'
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)) as audit:
        audit.row_factory=sqlite3.Row
        audit.execute('BEGIN')
        plan=frozen_family_plan(audit)
        case=next((row for row in plan['rows'] if row['id']==case_id),None)
        answer=audit.execute('SELECT decision,note,updated FROM family_review_answers WHERE case_id=?',(case_id,)).fetchone()
    if not case or not answer or answer['decision'] not in ('adult','excluded'):
        raise ValueError('В сверке ещё нет подтверждённого решения по этому семейству.')
    return materialize(c,folder,case,dict(answer))


def separate_reviewed_model(c,case,items,record):
    """Respect a direct model separation even when two descriptions have the same alias."""
    keys=sorted(item['key'] for item in items)
    other=record['other_family']
    old=family_category.snapshot(c,other)
    if (record['input']!=case['input'] or record['keys']!=keys or not old
            or record['other_input']!=family_category.catalog_evidence(c,other)['input']
            or set(keys).intersection(row['edition'] for row in old)):
        raise ValueError('Изменился состав раздельно подтверждённых моделей.')
    separate=digest('reviewed-source-family',case['id'])
    families._create(c,separate,case['title'])
    for item in items:
        c.execute('INSERT INTO family_members(edition,family,variant,option,manual) VALUES(?,?,?,?,1)',
                  (item['key'],separate,item['key'],families.option(item)))
    s.remember(c,'owner-separated-families:'+case['id'],dict(families=[separate,other],input=case['input']))


def isolate_incompatible_source(c,folder,case,items,decision):
    """Keep distinct physical editions apart when the catalogue title collides."""
    import verified_source_family_link as links
    signatures={families.descriptor(item)[0] for item in items}
    if len(signatures)!=1 or not next(iter(signatures)):return
    alias=c.execute('SELECT family FROM family_aliases WHERE signature=?',(next(iter(signatures)),)).fetchone()
    if not alias:return
    family=families.resolve(c,alias[0])
    previous=family_category.confirmed_owner(c,family)
    if not previous or previous['category']==decision:return
    old=[item for item,_ in family_category._current(c,family)]
    scales={item.get('scale') for item in items}
    old_scales={item.get('scale') for item in old}
    if not scales&old_scales or scales==old_scales:return
    if not any(a.get('height_cm') and b.get('height_cm') and a['scale']==b['scale'] and abs(a['height_cm']-b['height_cm'])>5
               for a in items for b in old):return
    original={name for row in previous['catalog_snapshot'] for name in row['files']}
    if any(name in original or albums.same_fingerprint(albums.stored_fingerprint(folder,name),albums.stored_fingerprint(folder,other))
           for name in case['files'] for other in original):return
    # A dedicated identity preserves both sets of offers without changing the
    # existing title alias or creating a synthetic owner pair decision.
    separate=digest('reviewed-source-family',case['id'])
    families._create(c,separate,case['title'])
    for item in items:
        c.execute('INSERT INTO family_members(edition,family,variant,option,manual) VALUES(?,?,?,?,1)',
                  (item['key'],separate,item['key'],links.option_identity(item)))


def repeat_option_label(offer):
    """Preserve paid accessories and size when the seller rephrases the heading."""
    label=families.option(offer)
    label=re.sub(r'^(?:делюкс|deluxe) (?:с |фигурка )?', 'deluxe ',label)
    label=re.sub(r'\bакриловым\b','акриловый',label)
    label=re.sub(r'\b(магнит|гобелен)ом\b',r'\1',label)
    return re.sub(r'\bгобелен с артом (?=\d)', 'гобелен ',label)


def _cross_channel_scales(offers,files_by_url,folder,shops):
    """Match two complete scale tables from one shop across VK and Telegram."""
    from domain import dispatch_label
    from model_family_link import parallel_scale_quotes
    from verified_source_family_link import _complete_gallery,_source_owner,gallery_equivalent

    if folder is None or not shops or len(files_by_url)!=2:return []
    sources=list(files_by_url)
    posts=[[d for d in offers if d['url']==url] for url in sources]
    if any(len(post)<2 or len({d.get('source_fingerprint') for d in post})!=1 for post in posts):return []
    if sum(map(len,posts))!=len(offers):return []
    if any(not d.get('source_fingerprint') or d.get('source_superseded') or d.get('identity_ambiguous')
           or policy.explicit_age_conflict(d) or d.get('source_disabled')
           or not d.get('shop_id') or _source_owner(d,shops)!=d['shop_id']
           or not _complete_gallery(folder,d,files_by_url[d['url']]) for d in offers):return []
    # A Russian seller can write either «артикул» or «по артикулу».
    code_pattern=r'(?i)\b(?:артикул(?:у)?|sku)\s*[:№#-]?\s*(\S+(?:\s*[-/.]\s*\d+)?)'
    articles=[{code.rstrip('.,;:!?') for code in re.findall(code_pattern,d.get('evidence') or '')}
              for d in offers]
    if len(articles[0])!=1 or any(codes!=articles[0] for codes in articles):return []
    article=next(iter(articles[0]))
    if not re.fullmatch(r'\d{4,}',article) or any(policy.article_number(d) not in ('',article) for d in offers):return []
    if any(code.rstrip('.,;:!?')!=article for d in offers for tag in d.get('tags',[])
           for code in re.findall(code_pattern,tag)):return []
    left,right=posts
    if not parallel_scale_quotes(left,[(d,{}) for d in right]):return []
    pairs=[(d,next(peer for peer in right if peer['scale']==d['scale'])) for d in left]
    if any(not families._compatible(d,peer) or dispatch_label(d)!=dispatch_label(peer)
            or any(d.get(k)!=peer.get(k) for k in
            ('maker','character','name','variant','jan','condition','preorder_bonus','defects','production',
             'availability','deadline','released_on','days','raw_costs','costs','nsfw_status',
             'shipping','fee','rate','total','total_range'))
            for d,peer in pairs):return []
    first,second=files_by_url.values()
    if len(first)<5 or not gallery_equivalent(folder,first,second):return []
    for gallery in (first,second):
        frames={f:albums.stored_fingerprint(folder,f) for f in gallery}
        if len(identity_merge.unique_frames(frames))!=len(gallery):return []
    partition=[sorted({d['key'],peer['key']}) for d,peer in pairs]
    if len({key for group in partition for key in group})!=sum(map(len,partition)):return []
    return partition


def repeated_options(offers, files_by_url, *, folder=None, shops=None):
    """Match complete repeat advertisements from one shop, keeping both price histories."""
    if len(files_by_url)<2 or any(not url.startswith(('https://t.me/','https://vk.com/','https://vk.ru/')) for url in files_by_url):return []
    if len({d.get('scale') for d in offers})>1:
        return _cross_channel_scales(offers,files_by_url,folder,shops)
    first=offers[0]
    article=policy.article_number(first)
    if not article or not first.get('shop_id') or not first.get('scale') or not first.get('height_cm'):return []
    if any(not offer.get('price') or policy.article_number(offer)!=article or
           any(offer.get(k)!=first.get(k) for k in ('shop_id','maker','character','franchise','scale','height_cm','currency','jan'))
           for offer in offers):return []
    # A numeric prefix of a seller SKU is not an identifier for its lettered variants.
    for offer in offers:
        codes=re.findall(r'(?i)\b(?:артикул|sku)\s*[:№#-]?\s*(\S+)',str(offer.get('evidence') or ''))
        if not codes or any(code.rstrip('.,;:!?')!=article for code in codes):return []
    galleries=list(files_by_url.values())
    if len(galleries[0])<2 or any(set(files)!=set(galleries[0]) for files in galleries[1:]):return []
    by_source={url:{} for url in files_by_url}
    for offer in offers:
        label=repeat_option_label(offer)
        # The catalogue code can omit a colour or accessory from the title or variant.
        title=str(offer.get('name') or '').casefold()
        title=re.sub(r'\bделюкс\b','deluxe',title)
        title=' '.join(re.sub(r'\b(?:версия|version|edition)\b',' ',title).split())
        qualifier=tuple(re.findall(r'\([^)]*\)',str(offer.get('variant') or '').casefold()))
        options=by_source[offer['url']]
        if not label or (label,title,qualifier) in options:return []
        options[label,title,qualifier]=offer
    columns=list(by_source.values())
    if any(set(options)!=set(columns[0]) for options in columns[1:]):return []
    partition=[]
    for label in sorted(columns[0]):
        matches=[options[label] for options in columns]
        if any(not families._compatible(a,b) for a,b in combinations(matches,2)):return []
        partition.append(sorted({offer['key'] for offer in matches}))
    if len({key for group in partition for key in group})!=sum(map(len,partition)):return []
    return partition


def _materialize(c,folder,case,answer,source):
    decision=answer.get('decision')
    if decision not in ('adult','excluded'):raise ValueError('Требуется решение о категории семейства.')
    key='pending-family-application:'+case['id'];previous=s.meta(c,key,{})
    if previous:
        if previous.get('input')==case['input'] and previous.get('decision')==decision and family_category.confirmed_owner(c,previous['family']):return previous
        raise ValueError('Семейство уже обработано по другому решению.')
    if case.get('scope')=='existing-family':
        return apply_existing(c,folder,case,answer,source)
    linked=s.meta(c,'verified-source-family-link:'+case['id'],{})
    linked_lots=[entry['linked'] for entry in linked.get('mapping',[])]
    verified=verify(c,folder,case,linked_lots=linked_lots,automatic=source=='pending-family-batch')
    items=verified['items'];keys={policy.identity(item) for item in items}
    if any(s.meta(c,prefix+identity) for identity in keys for prefix in ('nsfw:veto:','nsfw:conflict:','nsfw:feedback:')):
        raise ValueError('Есть индивидуальные решения, требующие согласования с семейной категорией.')
    if decision=='adult' and any(policy.explicit_age_conflict(item) for item in items):
        raise ValueError('Семейная категория требует дополнительной проверки конкретных сведений.')
    if any(policy.confirmed(item) for item in items) and decision=='excluded':
        raise ValueError('Одна из комплектаций уже имеет подтверждённую категорию.')
    if linked:
        if source!='pending-family-review':
            raise ValueError('Для связанного семейства требуется ручное решение.')
        from verified_source_family_link import validate_linked_family
        family=validate_linked_family(c,folder,case,verified,linked,decision)
        return record_family_decision(c,case,answer,source,verified,family,linked_lots)
    prepared=[];shops=s.rows(c,'shops')
    existing_editions={row[0] for row in c.execute('SELECT key FROM editions')}
    for item in items:
        if item.get('source_superseded') or item.get('source_disabled'):
            raise ValueError('Публикация заменена или отключена.')
        refreshed=policy.apply_feedback(c,stores.prepare(item,shops))
        if (refreshed.get('nsfw'),refreshed.get('nsfw_status'))!=(item.get('nsfw'),item.get('nsfw_status')):
            raise ValueError('Индивидуальная категория предложения изменилась.')
        candidate=Item.model_validate(refreshed).normalized()
        edition_checks.resolve(c,candidate)
        sku=edition_checks.seller_catalog_sku(candidate)
        if candidate.get('identity_ambiguous') or sku and '-' in sku and s.meta(c,'owner-separated-catalog-parent:'+sku.split('-',1)[0]):
            raise ValueError('Есть защитная отметка о разделении моделей.')
        if candidate['key'] in existing_editions:
            raise ValueError('Есть существующая карточка модели, требуется сверка связи.')
        prepared.append(candidate)
    s.annotate_source_photos(prepared)
    if len({item['lot'] for item in prepared})!=len(prepared):
        raise ValueError('Идентификаторы коммерческих предложений пересекаются.')
    if case.get('model_group'):
        import model_family_link
        partition=model_family_link.pending_partition(folder,prepared,verified['files_by_url'],shops=shops)
    elif len(verified['files_by_url'])==1 and (shared.roster_format(items) or not shared.verified_source_options(items)):
        if len({d['key'] for d in prepared})!=len(items) or any(not d.get('shop_id') for d in prepared):
            raise ValueError('Не удалось проверить все предложения источника.')
        if shared.roster_format(items):
            check_roster_quotes(c,prepared)
            if len({d['shop_id'] for d in prepared})!=1 or not shared.named_roster(prepared):
                raise ValueError('Изменились продавец или состав именного набора.')
        partition=[[d['key']] for d in prepared]
    else:
        partition=repeated_options(prepared,verified['files_by_url'],folder=folder,shops=shops)
        if partition and len({item.get('scale') for item in prepared})>1:
            if any(s.meta(c,'shared-gallery-owner:'+digest(url),{}).get('category') for url in verified['files_by_url']):
                raise ValueError('По источнику уже есть решение.')
            quoted=[dict(s.source_quote(c,item),preorder_bonus=s.offer_bonus(c,item)) for item in prepared]
            if any(any(d.get(field)!=original.get(field) for field in
                       ('price','deposit','preorder_bonus','shipping','fee','rate','total','total_range'))
                   for d,original in zip(quoted,prepared)):
                raise ValueError('Условия продавца уточнены. Требуется отдельная сверка комплектаций.')
    if len(verified['files_by_url'])>1 and not partition:
        raise ValueError('Повторные публикации требуют проверки артикула, комплектаций и галереи.')
    groups={key:index for index,group in enumerate(partition) for key in group}
    for left,right in combinations(sorted({item['key'] for item in prepared}),2):
        feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',(left,right)).fetchone()
        expected='same' if partition and groups[left]==groups[right] else 'variants'
        if feedback and feedback[0]!=expected:raise ValueError('Ранее принято другое решение по комплектациям.')
    separation=s.meta(c,'owner-separated-source-family:'+case['id'])
    if separation:
        if source!='pending-family-review':raise ValueError('Для новой модели требуется собственная категория.')
        separate_reviewed_model(c,case,prepared,separation)
    elif source=='pending-family-review':isolate_incompatible_source(c,folder,case,prepared,decision)
    for item in prepared:
        s.store_item(c,item)
        albums.attach(c,item['lot'],verified['files_by_url'][item['url']])
    editions={item['key'] for item in prepared};members=[families.membership(c,key) for key in editions]
    family_ids={member['family'] for member in members}
    if {row['edition'] for row in c.execute('SELECT edition,family FROM family_members') if row['family'] in family_ids}!=editions:
        raise ValueError('Существующее семейство содержит дополнительные предложения.')
    def matches_partition(rows):
        return all((left['variant']==right['variant'])==(groups[left['edition']]==groups[right['edition']])
                   for left,right in combinations(rows,2))
    if len(editions)>1 and (len(family_ids)>1 or partition and not matches_partition(members)):
        family=identity_merge.merge(c,editions,preserve_variants=True,owner_confirmed=True,confirmed_variants=partition)
    else:family=next(iter(family_ids))
    assignments=[families.membership(c,item['key']) for item in prepared]
    if len({member['variant'] for member in assignments})!=case['variants'] or partition and not matches_partition(assignments):
        raise ValueError('Не удалось сохранить все отдельные комплектации.')
    if case.get('model_group') and len(prepared)==12 and len(partition)==6:
        for url in verified['files_by_url']:
            items=[d for d in prepared if d['url']==url]
            if not model_family_link.six_source(items):continue
            key='verified-six-gallery:'+digest(url)
            if s.meta(c,key):raise ValueError('Галерея уже привязана к другой модели.')
            s.remember(c,key,dict(family=family,lots=sorted(d['lot'] for d in items),
                       fingerprint=items[0]['source_fingerprint'],files=sorted(verified['files_by_url'][url])))
    for item in prepared:
        for interest in s.rows(c,'interests'):
            if interest.get('paused') or interest['kind']=='NSFW':continue
            rank=score(interest,item)
            if rank and accepts(interest,item) and s.within(interest,item):s.remember_interest(c,interest,item,rank,local=True)
    return record_family_decision(c,case,answer,source,verified,family,[item['lot'] for item in prepared])


def record_family_decision(c,case,answer,source,verified,family,lots,*,inventory=None):
    decision=answer['decision']
    current=family_category._current(c,family,inventory)
    proof=family_category._evidence(current)
    if s.meta(c,'family-category-owner:'+family):raise ValueError('У семейства уже есть сохранённое решение владельца.')
    owner=dict(category=decision,note=answer.get('note',''),at=answer.get('updated') or now(),source=source,
               original_review={field:case[field] for field in ('id','input','text_input','evidence','media','source_urls','review_ids','member_keys','variants','files','title','text','characters','shops','channels') if field in case},**proof)
    if answer.get('ordinary_only'):owner['ordinary_only']=True
    s.remember(c,'family-category-owner:'+family,owner)
    family_category.attach_confirmed_snapshot(c,family,[row for _,row in current],inventory=inventory)
    for row in verified['reviews']:
        s.save(c,policy.REVIEW_KIND,dict(row,state='family-resolved',family_category=family,updated=now()))
    applied=dict(id=case['id'],family=family,input=case['input'],decision=decision,source=source,lots=sorted(lots),
                 reviews=case['review_ids'],at=now())
    s.remember(c,'pending-family-application:'+case['id'],applied)
    return applied


def training_rows(c):
    """One current owner label per resolved source family, with its original gallery and comment."""
    import json
    result=[];source_inventory=None;shop_index=None
    for row in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'family-category-owner:%'"):
        owner=json.loads(row['value'])
        if owner.get('ordinary_only'):continue
        reviewed=next((entry for entry in reversed(owner.get('supplemental_reviews',[])) if entry.get('original_review')),None)
        if not reviewed and (owner.get('source')!='pending-family-review' or not owner.get('original_review')):continue
        family=row['key'].removeprefix('family-category-owner:')
        if source_inventory is None:source_inventory=family_category._source_inventory(c)
        if not family_category.confirmed_owner(c,family,source_inventory):continue
        merged=owner.get('combined_gallery')
        if merged and not owner.get('original_review'):continue
        case=owner['original_review'] if merged else reviewed['original_review'] if reviewed else owner['original_review']
        ids=case['review_ids']
        if merged:
            ids=[*ids,*(rid for extra in owner.get('supplemental_reviews',[]) for rid in extra['original_review']['review_ids'])]
        try:reviews=[s.get(c,policy.REVIEW_KIND,number) for number in ids]
        except LookupError:continue
        if any(not review or review.get('state')!='family-resolved' or review.get('family_category')!=family for review in reviews):continue
        # The original input is retained separately from the canonical, materialized catalogue proof.
        text=case.get('text')
        if text is None or case['text_input']!='text:'+sha256(text.encode('utf-8')).hexdigest():continue
        if merged:
            items=[item for item,_ in family_category._current(c,family,source_inventory)]
            case=dict(case,**family_category.catalog_evidence(c,family))
            case.update(files=sorted({name for proof in owner['catalog_snapshot'] for name in proof['files']}),
                        text=nsfw_shadow.classifier_text(items),review_ids=ids)
        if any(field not in case for field in ('characters','shops','channels')):
            # A manual group review may have stored the evidence before the training metadata.
            import nsfw_visual_learning as visual
            if shop_index is None:
                shops=s.rows(c,'shops')
                shop_index=({visual.channel(dict(url=src['url'])):str(shop['id'])
                             for shop in shops for src in shop.get('sources',[])},
                            {shop['name'].strip().casefold():str(shop['id']) for shop in shops})
            items=[item for item,_ in family_category._current(c,family,source_inventory)]
            case=dict(case)
            case.setdefault('characters',sorted({name for item in items for part in item.get('character','').split('/')
                                                if (name:=norm(part))}))
            case.setdefault('shops',sorted({visual.shop(item,*shop_index) for item in items}))
            case.setdefault('channels',sorted({visual.channel(item) for item in items}))
        result.append(dict(case,id='F-'+family,key='F-'+family,cycle='F-'+family,label='pending',
                           origin='pending-family',previous='pending',owner_category=owner['category'],
                           owner_comment=reviewed['note'] if reviewed and not merged else owner['note'],answered_at=reviewed['at'] if reviewed and not merged else owner['at'],families=[family],
                           fusion_input=digest(case['input'],case['text_input'])))
    return result
