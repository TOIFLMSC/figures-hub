"""Ordinary owner review. A forecast that abstains is never an automatic proposal."""
from html import escape
from pathlib import Path
import json
import re
from collections import defaultdict

import albums
import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import nsfw_policy as policy
import nsfw_shadow as shadow
import sale_policy
import storage
from domain import digest, norm, dispatch_label


def revision(entry):
    return pilot.pilot_signature({key:value for key,value in entry.items() if key!='priority'})


def ordinary(c,specs,blocked,reserved_reviews,priorities,*,archived=None):
    """Offer favorite cases from the normal review queue while forecasts are pending."""
    candidates={cid:spec for cid,spec in specs.items() if cid not in blocked and spec.get('html')
                and spec.get('review_id') not in reserved_reviews and priorities.case(spec)<2}
    if not candidates:return {}
    if archived is None:
        archived=queue.archived_cases(c,candidates.values(),priorities)
    return {cid:spec for cid,spec in candidates.items() if cid not in archived}


def ordinary_revision(spec):
    return 'ordinary-'+pilot.pilot_signature(spec)


def _category_proof(c,row):
    items=row.get('items',[row['item']])
    return sorted(policy.model_signature(c,item) for item in items)


def _protected_source(c,row):
    items=row.get('items',[row['item']])
    return any(not sale_policy.supported(d) or d.get('source_superseded') or d.get('identity_ambiguous')
           or policy.explicit_age_conflict(d) or storage.meta(c,'shared-gallery-owner:'+digest(d['url']),{}).get('category')
           for d in items)


def category_candidate(c,folder,spec,row,scores):
    if (not spec.get('html') or not spec.get('media_ready') or not row.get('files')
            or not all(albums.usable(folder,name) for name in row['files'])):
        return None
    actual=storage.get(c,policy.REVIEW_KIND,spec['review_id'])
    if not actual or not policy.model_review_eligible(c,actual) or not queue.matches_category(c,actual,spec):
        return None
    if _protected_source(c,actual):return None
    values=[v['score'] for v in scores.values()]
    entry=dict(kind='nsfw',review_id=spec['review_id'],key=actual['key'],media=spec['media_revision'],
                signatures=_category_proof(c,actual),input=row['input'],priority=max(values)-min(values) if values else 0)
    frames=shadow.frame_evidence(folder,scores.values(),row['files'])
    if frames and len(frames['signals'])==1:
        entry['frame_review']=frames
    return entry


def _identity_proof(c,keys):
    members=c.execute("""SELECT edition,family,variant,manual FROM family_members
                         WHERE family IN (SELECT family FROM family_members WHERE edition IN (?,?))
                         ORDER BY edition""",keys).fetchall()
    if len(members)!=2 or len({r['family'] for r in members})!=2:return None
    if any(r['manual'] or storage.meta(c,'family-category-owner:'+r['family'])
           or storage.meta(c,'owner-family-presentation:'+r['family'])
           or storage.meta(c,'owner-variant-label:'+r['edition']) for r in members):return None
    if c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=?',keys).fetchone():return None
    listings=[]
    for row in c.execute("""SELECT l.edition,l.value,a.files FROM listings l LEFT JOIN albums a ON a.lot=l.lot
                            WHERE l.edition IN (?,?) ORDER BY l.lot""",keys):
        d=json.loads(row['value'])
        if not sale_policy.supported(d):continue
        sku=pilot.catalog_offer(d)
        if '-' in sku and storage.meta(c,'owner-separated-catalog-parent:'+pilot.root(sku)):return None
        if (d.get('source_superseded') or d.get('identity_ambiguous') or policy.explicit_age_conflict(d)
                or storage.meta(c,'shared-gallery-owner:'+digest(d['url']))):return None
        listings.append((row['edition'],d,row['files'],storage.meta(c,'photo-assignment:'+d['lot']),
                         storage.meta(c,'owner-gallery-order:'+d['lot'])))
    if {row[0] for row in listings}!=set(keys):return None
    return pilot.pilot_signature([list(map(tuple,members)),listings])


def shared_basis(a,b):
    """Explain an option split to the reviewer. Never evidence for automatic merging."""
    if not a.get('franchise') or any(a.get(k)!=b.get(k) for k in
            ('url','maker','franchise','scale','currency','condition','status','expected_by')):return None
    if dispatch_label(a)!=dispatch_label(b):return None
    if pilot.bundle_contains_single(a,b) or pilot.bundle_contains_single(b,a):return 'bundle'
    if any(pilot.explicit_figure_bundle(d) for d in (a,b)):return None
    if (pilot.im.same_character(a,b) or a.get('price')!=b.get('price') or a.get('deposit')!=b.get('deposit')
            or a.get('variant')!=b.get('variant') or not a.get('height_cm') or not b.get('height_cm')
            or abs(a['height_cm']-b['height_cm'])>.5):return None
    markers=set(a.get('tags') or []) & set(b.get('tags') or [])
    if a.get('variant'):markers.add(a['variant'])
    titles=[' '+norm(d['name'])+' ' for d in (a,b)]
    for marker in sorted(markers,key=lambda text:(-len(text),text)):
        label=norm(marker)
        if (label and label not in {norm(a['maker']),norm(a['franchise'])}
                and set(label.split())-{'standard','regular','deluxe','limited','edition','version','версия','обычная','стандартная'}
                and any(letter.isalpha() for letter in label)
                and (len(label.split())>=2 or marker==a.get('variant') and len(label)>=5)
                and all(' '+label+' ' in title for title in titles)
                and len({title.replace(' '+label+' ',' ').strip() for title in titles})==2):
            return 'marker:'+marker


def shared_pair(c,folder,keys,*,sources=None):
    """Prove the post's scope for display only. No frames become trusted pair evidence."""
    from verified_source_family_link import _complete_gallery
    rows=c.execute("""SELECT l.edition,l.value,a.files FROM listings l JOIN albums a USING(lot)
                      WHERE l.edition IN (?,?) ORDER BY l.edition""",keys).fetchall()
    if [r['edition'] for r in rows]!=keys:return None
    items=[json.loads(r['value']) for r in rows]
    for k in ('url','shop_id','source_fingerprint','maker','currency','status'):
        if not items[0].get(k) or items[0][k]!=items[1].get(k):return None
    url=items[0]['url']
    if not (albums.POST.fullmatch(url) or re.fullmatch(r'https://vk\.(?:ru|com)/wall-?\d+_\d+',url)):return None
    if c.execute("SELECT count(*) FROM listings WHERE json_extract(value,'$.url')=?",(url,)).fetchone()[0]!=2:return None
    files=sorted(set(json.loads(rows[0]['files'])))
    if len(files)<2 or files!=sorted(set(json.loads(rows[1]['files']))):return None
    import review_media
    verified=storage.meta(c,'review-original-album:'+digest(url),{})
    original=(verified.get('version') and verified['version']==review_media.feed_version(c,items[0])
              and verified.get('fingerprint')==items[0]['source_fingerprint']
              and verified.get('files')==files and all(albums.usable(folder,name) for name in files)
              and any(_complete_gallery(folder,d,files) for d in items)
              and all(d.get('source_photo_count') in (0,len(files)) for d in items))
    if any(not sale_policy.supported(d) or not d.get('character')
           or not d.get('price') or d['price']<=0 or not d.get('name') or storage.meta(c,'photo-assignment:'+d['lot'])
           or not original and (d.get('photo_scope')!='shared' or not _complete_gallery(folder,d,files)) for d in items):return None
    identities={policy.identity(d) for d in items}
    if len(identities)!=2:return None
    if sources is None:sources=shadow.source_items(c)
    if any(policy.identity(d) not in identities or d.get('source_fingerprint')!=items[0]['source_fingerprint']
           or not sale_policy.supported(d) for d in sources.get(url,())):return None
    repeated=original and verified.get('only_price')==items[0]['price']==items[1]['price']
    return dict(url=url,files=files,basis='repeat' if repeated else shared_basis(*items),
                seller=queue.offer_source_label(items[0].get('vendor'),url))


def shared_card(spec,entry):
    """Leave both offer lists intact and show the post's gallery once."""
    paths=['media/'+name for name in entry['files']]
    gallery=queue.gallery(paths,{name:'Общая галерея публикации' for name in paths})
    replacements=iter((gallery,'<div class="preview">Общий альбом A и B</div>'))
    html,count=re.subn(r'<div class="preview"><a\b.*?</a></div>(?:<div class="thumbs">.*?</div>)?',
                       lambda _:next(replacements,''),spec['html'],flags=re.S)
    if count!=2 or html.count('<div class="cards">')!=1:return None
    basis=entry.get('basis') or ''
    if basis=='repeat':
        question='Обе записи ведут на один пост с одной ценой. Совпадают ли комплектации?'
    elif basis.startswith('marker:'):
        question=f'В обоих названиях «{escape(basis[7:])}», цена одинаковая. Показать персонажей как варианты одной карточки?'
    elif basis=='bundle':
        question='Одиночная фигурка входит в комплект. Показать её и набор как два варианта одной карточки?'
    else:
        question='Собрать A и B на одной странице с выбором варианта или оставить отдельными фигурками?'
    url=entry['url']
    seller=entry.get('seller') or queue.offer_source_label('',url)
    note=('<aside class="shared-source" aria-label="Общая галерея публикации">'
          '<strong>Один пост · общие фото A и B</strong>'
          f'<a href="{escape(url)}" target="_blank" rel="noreferrer">{escape(seller)} · Открыть пост ↗</a>'
          f'<p class="shared-question">{question}</p></aside>')
    return dict(spec,html=html.replace('<div class="cards">',note+'<div class="cards">'))


def identity_candidate(c,folder,spec,row,groups,*,sources=None):
    keys=sorted(spec.get('keys',[]))
    if (not spec.get('html') or len(keys)!=2 or row['keys']!=keys or not row.get('stable')
            or row.get('mixed') or row.get('existing') or row.get('owner_feedback')
            or row.get('family_sizes')!=[1,1] or any(set(ids)!={spec['id']} for ids in row['related_cases'])):
        return None
    if any(key not in groups or pilot.protected_model(c,groups[key]) for key in keys):return None
    photos=[queue.valid_files(folder,groups[key].trusted) for key in keys]
    if spec.get('identity_revision')!=queue.identity_revision(groups,keys):return None
    proof=_identity_proof(c,keys)
    if not proof:return None
    entry=dict(kind='identity',keys=keys,proof=proof,revision=spec['identity_revision'],priority=0)
    if all(photos):
        return dict(entry,files=sorted({path.removeprefix('media/') for group in photos for path in group}))
    if any(photos):return None
    common=shared_pair(c,folder,keys,sources=sources)
    if common and shared_card(spec,common):
        return dict(entry,shared=True,card=pilot.pilot_signature(spec['html']),**common)


def current(c,specs,reserved_cases,reserved_reviews,*,answered=None,priorities=None,only=None,archived=None,
            categories=None):
    """Keep evidence frozen, with the current favorite tier ahead of the original order."""
    records=storage.meta(c,'night-review:registry',{}).get('manual_queue',{})
    if not records:return {}
    if answered is None:
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    unresolved=queue.unpublished_identity_replacements(c,specs)
    neighbors=defaultdict(set)
    pairs=[spec for spec in specs.values() if spec.get('kind')!='nsfw']
    if archived is None:
        archived=queue.archived_cases(c,pairs,priorities)
    excluded=archived-unresolved
    applied={r[0] for r in c.execute("SELECT case_id FROM duplicate_review_answers WHERE status='applied'")}
    for spec in pairs:
        cid=spec['id']
        if cid in applied or cid in excluded:continue
        for key in spec.get('keys',[]):neighbors[key].add(cid)
    pending={}
    for cid,entry in records.items():
        if only is not None and cid!=only:continue
        spec=specs.get(cid)
        if cid in answered or cid in reserved_cases or not spec or spec.get('superseded'):continue
        if entry['kind']=='nsfw':
            if (spec.get('review_id') in reserved_reviews or spec.get('review_id')!=entry['review_id']
                    or spec.get('media_revision')!=entry['media'] or spec.get('review_key')!=entry['key']):continue
            row=storage.get(c,policy.REVIEW_KIND,entry['review_id'])
            if not row or row['state']!='pending' or not queue.matches_category(c,row,spec):continue
            if _protected_source(c,row):continue
            if any(storage.meta(c,prefix+entry['key']) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):continue
            if entry.get('frame_review') and recheck(c,folder,spec,entry,categories=categories):
                frames=entry['frame_review']
                name=frames['signals'][0]
                if albums.FILE.fullmatch(name) and 'media/'+name in spec['html']:
                    note=(f'<p class="warn">Сигнал модели на одном кадре. Ракурсов в галерее — {frames["views"]}. '
                          f'<a href="media/{name}" target="_blank" rel="noreferrer">Открыть кадр</a></p>')
                    spec=dict(spec,html=spec['html'].replace('<div class="cards">',note+'<div class="cards">',1))
        else:
            if spec.get('identity_revision')!=entry['revision'] or sorted(spec.get('keys',[]))!=entry['keys']:continue
            if any(neighbors[key]!={cid} for key in entry['keys']) or _identity_proof(c,entry['keys'])!=entry['proof']:continue
            if not entry.get('files') or not all((folder/'media'/name).is_file() for name in entry['files']):continue
            if entry.get('shared'):
                if c.execute("SELECT count(*) FROM listings WHERE json_extract(value,'$.url')=?",(entry['url'],)).fetchone()[0]!=2:continue
                if pilot.pilot_signature(spec.get('html',''))!=entry['card']:continue
                spec=shared_card(spec,entry)
                if not spec:continue
        pending[cid]=spec
    priorities=priorities or queue.ReviewPriorities(c)
    return dict(sorted(pending.items(),key=lambda pair:priorities.case(pair[1])))


def recheck(c,folder,spec,entry,*,categories=None):
    """Recheck the evidence inside the write transaction, before any owner label."""
    if entry['kind']=='nsfw':
        row=storage.get(c,policy.REVIEW_KIND,entry['review_id'])
        return bool(row and policy.model_review_eligible(c,row) and queue.matches_category(c,row,spec)
                    and not _protected_source(c,row)
                    and _category_proof(c,row)==entry['signatures']
                    and shadow.current_revision(c,row,Path(folder),categories=categories)[2:]==(entry['media'],entry['input']))
    if entry.get('shared'):
        current=shared_pair(c,folder,entry['keys'])
        if not current or any(entry.get(key)!=current[key] for key in ('url','files')):return False
        # Older signed queues predate the display fields. The full listing proof
        # below still binds the vendor, price, terms and both editions.
        if any(key in entry and entry[key]!=current[key] for key in ('basis','seller')):return False
    return (_identity_proof(c,entry['keys'])==entry['proof']
            and all(albums.usable(folder,name) for name in entry['files']))
