"""An owner-confirmed shared gallery can qualify a family without relabeling offers."""
import json
import re
from hashlib import sha256
from pathlib import Path

import albums
import edition_checks
import nsfw_policy
import nsfw_shadow
import review_media
import sale_policy
import storage as s
from domain import accepts, digest, norm


def _source_inventory(c,families=None):
    import shared_gallery_resolution as shared
    sources=None
    if families is not None:
        # Include every offer on the current publications, even from other families.
        sources={r[0] for r in c.execute("""SELECT json_extract(l.value,'$.url')
            FROM family_members m JOIN listings l ON l.edition=m.edition
            WHERE m.family IN (SELECT value FROM json_each(?))""",(json.dumps(list(families)),))}
    reviews=s.rows(c,nsfw_policy.REVIEW_KIND)
    _,related,_,by_source=shared.inventory(c,reviews=reviews,sources=sources)
    return related,by_source,nsfw_shadow.source_items(c,reviews=reviews)


def _current(c,family,inventory=None,*,promotional=None):
    import shared_gallery_resolution as shared
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if promotional is None:promotional=albums.promotional_frames(folder)
    related,by_source,source_items=inventory if inventory is not None else _source_inventory(c)
    source_conflicts={};age_conflicts={}
    reprint=s.meta(c,'reviewed-reprint:'+family,{})
    rows=[]
    for row in c.execute('''SELECT l.value,l.edition,m.variant,a.files FROM family_members m
                            JOIN listings l ON l.edition=m.edition LEFT JOIN albums a ON a.lot=l.lot
                            WHERE m.family=? ORDER BY l.lot''',(family,)):
        item=json.loads(row['value'])
        if item.get('source_superseded') or not sale_policy.supported(item):continue
        url=item['url']
        if url not in source_conflicts:
            offers=by_source[url]
            owner=s.meta(c,'shared-gallery-owner:'+digest(url),{})
            scope,target=shared.source_scope(c,url,offers,related[url],owner)
            keys={nsfw_policy.identity(entry['item']) for entry in offers if not entry['item'].get('source_superseded')}
            extra=[candidate for candidate in source_items[url] if nsfw_policy.identity(candidate) not in keys]
            matched=(extra and reprint and sorted(entry['item']['lot'] for entry in offers)==reprint['lots']
                     and sorted(digest(s.dump(d)) for d in extra)==reprint['inputs']
                     and not any(s.meta(c,prefix+nsfw_policy.identity(d)) for d in extra
                                 for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')))
            source_conflicts[url]=(scope not in ('family-gallery','individual') or target!=family
                                   or bool(extra and not matched))
            age_conflicts[url]=sorted(digest(nsfw_policy.identity(candidate),candidate.get('nsfw_reason',''))
                                      for candidate in source_items[url] if nsfw_policy.explicit_age_conflict(candidate))
        key=nsfw_policy.identity(item)
        files=sorted(set([*json.loads(row['files'] or '[]'),*(item.get('gallery_cache') or {}).values(),
                          *review_media.cached_files(c,item)])-promotional)
        veto=s.meta(c,'nsfw:veto:'+key)
        conflict=s.meta(c,'nsfw:conflict:'+key)
        blocked=bool(source_conflicts[url] or veto or conflict)
        protected=blocked or bool(age_conflicts[url]) or nsfw_policy.explicit_age_conflict(item)
        proof=dict(lot=item['lot'],edition=row['edition'],variant=row['variant'],url=item['url'],
                   source=nsfw_policy.model_signature(c,item),files=files,scope=item.get('photo_scope',''),
                   text=digest(nsfw_shadow.classifier_text([item])),
                   category=item.get('nsfw_status',''),protected=protected,
                   assignment=s.meta(c,'photo-assignment:'+item['lot'],[]))
        if age_conflicts[url] and not nsfw_policy.explicit_age_conflict(item):
            proof['source_age_conflict']=digest(*age_conflicts[url])
        if blocked:proof['blocked']=True
        if (veto and not source_conflicts[url] and not conflict
                and item.get('nsfw_status')=='excluded' and nsfw_policy.explicit_age_conflict(item)):
            proof['ordinary_veto']=digest(veto)
        rows.append((item,proof))
    return rows


def snapshot(c,family):
    """Capture the current commercial family before the owner evaluates its gallery."""
    rows=_current(c,family)
    return [proof for _,proof in rows]


def _evidence(rows):
    proofs=[proof for _,proof in rows]
    signatures=sorted(row['source'] for row in proofs)
    files=sorted({name for row in proofs for name in row['files']})
    text=nsfw_shadow.classifier_text([item for item,_ in rows])
    return dict(source_urls=sorted({row['url'] for row in proofs}),variants=len({row['variant'] for row in proofs}),
                evidence=digest(*signatures),media=digest(*files),input=digest(*signatures,*files),
                text_input='text:'+sha256(text.encode('utf-8')).hexdigest())


def catalog_evidence(c,family):
    """Canonical proof for a materialized family, computed after validating the original review."""
    return _evidence(_current(c,family))


def approved_adult(c,item):
    if not nsfw_policy.confirmed(item):return False
    feedback=s.meta(c,'nsfw:feedback:'+nsfw_policy.identity(item),{})
    if feedback:return feedback.get('decision')=='adult' and not feedback.get('sale_unverified')
    return (item.get('nsfw_reason')==nsfw_policy.SOURCE_RULE_REASON and nsfw_policy.source_default(item)
            and s.meta(c,nsfw_policy.SOURCE_RULE_KEY,{}).get('approved') is True)


def explicit_seller_version(rows):
    """A paid 18+ version must agree across independent listings of the same seller."""
    verified={}
    for item,proof in rows:
        if not re.fullmatch(r'версия\s+18\+',item.get('variant','').strip(),re.I):continue
        if not item.get('shop_id') or not item.get('price') or not item.get('currency'):continue
        article=nsfw_policy.article_number(item).partition('-')[0]
        if not article:continue
        key=(proof['variant'],item['shop_id'],article,item['price'],item['currency'])
        verified.setdefault(key,[]).append(item)
    return {d['lot'] for offers in verified.values() if len({i['url'] for i in offers})>=2
            for d in offers if nsfw_policy.confirmed(d) and not nsfw_policy.explicit_age_conflict(d)}


def _matching_files(c,owner,rows):
    proofs=[proof for _,proof in rows];files={name for row in proofs for name in row['files']}
    if not proofs or not files:return set()
    if owner.get('ordinary_only') and (owner.get('category')!='excluded' or owner.get('source')!='pending-family-review'):
        return set()
    if owner.get('ordinary_only') and any(s.meta(c,'shared-gallery-owner:'+digest(url),{}).get('category')=='adult'
                                          for url in {row['url'] for row in proofs}):return set()
    if any(row.get('blocked') and not (owner.get('ordinary_only') and row.get('ordinary_veto')) for row in proofs):
        return set()
    if any(row['protected'] for row in proofs):
        # An explicit ordinary decision may close a protected gallery. It can
        # never make that gallery eligible for the adult category or training.
        if not (owner.get('ordinary_only') and any(nsfw_policy.explicit_age_conflict(item) or proof.get('source_age_conflict')
                                                  for item,proof in rows)
                and all(not nsfw_policy.confirmed(item) for item,_ in rows)):
            return set()
    if owner.get('review_invalidated'):return set()
    if owner.get('source')=='verified-model-link':
        anchors=set(owner.get('anchor_lots',[]))
        if not anchors or not anchors<={r['lot'] for r in proofs}:return set()
        if not all(approved_adult(c,item) for item,proof in rows if proof['lot'] in anchors):return set()
    elif owner.get('source')=='verified-seller-version':
        if owner.get('category')!='adult' or not owner.get('anchor_lots') or set(owner['anchor_lots'])!=explicit_seller_version(rows):return set()
    elif owner.get('source') not in ('family-review','pending-family-review','pending-family-batch'):return set()
    if any(owner.get(key)!=value for key,value in _evidence(rows).items()):return set()
    return files


def _matches_evidence(c,owner,rows):
    files=_matching_files(c,owner,rows)
    if not files:return False
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    return all(albums.usable(folder,name) for name in files)


def attach_confirmed_snapshot(c,family,reviewed,*,inventory=None):
    """Attach library provenance to a previously recorded, verified owner decision."""
    key='family-category-owner:'+family
    owner=s.meta(c,key,{})
    if owner.get('category') not in ('adult','excluded') or not owner.get('source') or not owner.get('input'):
        raise ValueError('Семейная категория ещё не подтверждена владельцем.')
    rows=_current(c,family,inventory);current=[proof for _,proof in rows]
    if current!=reviewed or not _matches_evidence(c,owner,rows):
        raise ValueError('Состав или условия сверки семейства изменились.')
    s.remember(c,key,dict(owner,catalog_snapshot=current))


def review_still_covered(c,previous,candidate):
    """A rescraped offer stays resolved only while the complete reviewed family is unchanged."""
    family=previous.get('family_category')
    if previous.get('state')!='family-resolved' or not family:return False
    owner=s.meta(c,'family-category-owner:'+family,{});reviewed=owner.get('catalog_snapshot')
    if nsfw_policy.explicit_age_conflict(candidate) and not (owner.get('ordinary_only') and owner.get('category')=='excluded'):return False
    if owner.get('category') not in ('adult','excluded') or not reviewed:return False
    signature=nsfw_policy.model_signature(c,candidate)
    if not any(row['url']==candidate['url'] and row['source']==signature for row in reviewed):return False
    candidate_text=nsfw_shadow.classifier_text([candidate])
    from domain import dispatch_origin
    gallery_fields=('image','gallery_urls','gallery_cache','photo_scope','source_photo_count')
    if not any(item['url']==candidate['url'] and norm(item.get('vendor',''))==norm(candidate.get('vendor',''))
               and dispatch_origin(item)==dispatch_origin(candidate)
               and nsfw_policy.model_signature(c,item)==signature and nsfw_shadow.classifier_text([item])==candidate_text
               and nsfw_policy.explicit_age_conflict(item)==nsfw_policy.explicit_age_conflict(candidate)
               and (candidate.get('nsfw_status')!='excluded' or item.get('nsfw_status')=='excluded')
               and all(item.get(field)==candidate.get(field) for field in gallery_fields)
               for item in previous.get('items',[previous['item']])):return False
    current=_current(c,family)
    return [proof for _,proof in current]==reviewed and _matches_evidence(c,owner,current)


def invalidate_review(c,family):
    key='family-category-owner:'+family;owner=s.meta(c,key,{})
    if owner and not owner.get('review_invalidated'):
        s.remember(c,key,dict(owner,review_invalidated=True))


def confirmed_owner(c,family,inventory=None):
    owner=s.meta(c,'family-category-owner:'+family,{});reviewed=owner.get('catalog_snapshot')
    if owner.get('category') not in ('adult','excluded') or not reviewed:return {}
    current=_current(c,family,inventory)
    return owner if [proof for _,proof in current]==reviewed and _matches_evidence(c,owner,current) else {}


def extend_covered_catalog(c,family,owner):
    """Keep the reviewed category only if every additional site photo was already seen."""
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    current=_current(c,family)
    seen={row['lot']:row for row in owner['catalog_snapshot']}
    latest={proof['lot']:proof for _,proof in current}
    if not seen or any(latest.get(lot)!=old for lot,old in seen.items()):
        raise ValueError('Изменилось подтверждённое предложение.')
    original={name for row in seen.values() for name in row['files']}
    previous={name:albums.stored_fingerprint(folder,name) for name in original}
    for item,proof in current:
        if proof['lot'] in seen:continue
        if (not edition_checks.seller_catalog_sku(item) or proof['protected'] or not proof['files']
                or proof['category'] or item.get('nsfw') or proof['variant'] not in {row['variant'] for row in seen.values()}):
            raise ValueError('Новое предложение требует отдельной проверки.')
        for name in proof['files']:
            if name in previous:continue
            fp=albums.stored_fingerprint(folder,name)
            if not fp or not any(albums.same_fingerprint(fp,old) for old in previous.values()):
                raise ValueError('В каталоге есть новый кадр.')
    updated=dict(owner,**_evidence(current))
    s.remember(c,'family-category-owner:'+family,updated)
    attach_confirmed_snapshot(c,family,list(latest.values()))


def matches(c,interests,*,statuses=None,family_ids=None,promotional=None):
    """Computed category links, independent of the individual match index."""
    categories=[q for q in interests if q['kind']=='NSFW' and q.get('nsfw_confirmed_only') and not q.get('paused') and not q.get('sfw_only')]
    if not categories and statuses is None:return {}
    result={};owners={}
    for row in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'family-category-owner:%'"):
        family=row['key'].removeprefix('family-category-owner:')
        if family_ids is not None and family not in family_ids:continue
        owner=json.loads(row['value']);reviewed=owner.get('catalog_snapshot')
        if owner.get('category') not in ('adult','excluded') or not reviewed:continue
        if owner['category']=='excluded' and statuses is None:continue
        owners[family]=owner
    if not owners:return result
    inventory=_source_inventory(c,owners)
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if promotional is None:promotional=albums.promotional_frames(folder)
    candidates=[]
    originals=set()
    for family,owner in owners.items():
        current=_current(c,family,inventory,promotional=promotional)
        if [proof for _,proof in current]!=owner['catalog_snapshot']:continue
        files=_matching_files(c,owner,current)
        if not files:continue
        candidates.append((owner,current,files))
        originals.update(files)
    usable=albums.usable_files(folder,originals)
    for owner,current,files in candidates:
        if not files<=usable:continue
        for item,_ in current:
            if statuses is not None:statuses[item['lot']]=owner['category']
            if owner['category']!='adult':continue
            item=edition_checks.annotate(dict(item))
            qualifying={q['id']:100 for q in categories if accepts(q,item) and s.within(q,item)}
            if qualifying:result[item['lot']]=qualifying
    return result
