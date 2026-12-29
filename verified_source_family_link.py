"""Reuse a complete, verified set of seller options across two seller platforms."""
import json
from itertools import combinations
import re

import albums
import edition_checks
import families
import identity_merge
import nsfw_policy as policy
import pending_family_resolution as pending
import sale_policy
import shared_gallery_resolution as shared
import storage as s
import stores
from tariffs import item_sources
from domain import Item, accepts, digest, norm, now, score


def option_identity(item):
    text=str(item.get('variant') or '').strip().casefold()
    if re.fullmatch(r'(?:(?:масштаб|scale)\s+)?1\s*[/ :]\s*\d+(?:\s*[,—-]\s*\d+(?:[.,]\d+)?\s*(?:см|cm))?',text) and item.get('scale'):
        return 'scale:'+item['scale']
    if re.fullmatch(r'(?:обычная|стандартная) версия|(?:standard|regular) ver(?:sion|\.)?',text):
        return 'standard'
    if re.fullmatch(r'deluxe(?: ver\.)? со (?:спящим лицом|сменным лицом с закрытыми глазами)',text):
        return 'deluxe:closed-eyes'
    match=re.match(r'^(стандартн\w*|standard|regular|обычн\w*|расширенн\w*|extended|deluxe|максимальн\w*|maximum|complete)\s*(?:верси[яи]|издани[ея]|version|edition)?\s*\(?\s*([a-zа-я])(?:\s*\+\s*([a-zа-я]))?\b',text)
    if not match:return families.option(item)
    kind=match[1]
    kind='standard' if kind.startswith(('стандарт','обычн','standard','regular')) else 'extended' if kind.startswith(('расшир','extended','deluxe')) else 'complete'
    letters=[value.translate(str.maketrans('авсекмор','abcekmop')) for value in match.groups()[1:] if value]
    return kind+':'+ '+'.join(letters)


def gallery_equivalent(folder,left,right):
    """Each source frame must have its own matching frame in the other gallery."""
    if not left or len(left)!=len(right):return False
    fingerprints={name:albums.stored_fingerprint(folder,name) for name in {*left,*right}}
    graph={name:[other for other in right if name==other or albums.same_fingerprint(fingerprints[name],fingerprints[other])] for name in left}
    matched={}
    def assign(name,seen):
        for other in graph[name]:
            if other in seen:continue
            seen.add(other)
            if other not in matched or assign(matched[other],seen):
                matched[other]=name;return True
        return False
    return all(assign(name,set()) for name in sorted(left))


def reviewed_gallery_match(folder,left,right):
    """An independently reviewed seller gallery may have a single extra frame."""
    if len(left)>len(right):left,right=right,left
    if len(left)<5 or len(right)!=len(left)+1:return False
    return any(gallery_equivalent(folder,left,[name for name in right if name!=extra]) for extra in right)


def _source_owner(item,shops):
    urls=item_sources(item)
    owners={shop['id'] for shop in shops if any(source['url'].lower() in urls and source['role'] not in ('Правила','Отзывы') for source in shop['sources'])}
    return next(iter(owners)) if len(owners)==1 else None


def _platform(url):
    if albums.POST.fullmatch(url):return 'Telegram'
    if re.fullmatch(r'https://vk\.(?:ru|com)/wall-?\d+_\d+',url):return 'VK'
    return ''


def _complete_gallery(folder,item,files):
    count=max(item.get('source_photo_count') or 0,len(set(item.get('gallery_urls') or [])))
    return count>0 and len(files)==count and all(albums.usable(folder,name) for name in files)


def _compatible_options(a,b):
    if a.get('height_cm') and b.get('height_cm') and abs(a['height_cm']-b['height_cm'])>.5:return False
    if edition_checks.barcode(a) and edition_checks.barcode(b) and edition_checks.barcode(a)!=edition_checks.barcode(b):return False
    first,second=families._qualifier(a),families._qualifier(b)
    if first and second and first!=second:return False
    colors={'red':'красн','blue':'син','white':'бел','black':'черн','green':'зелен','yellow':'желт','purple':'фиолет'}
    def color_set(item):
        label=norm(item.get('variant') or item.get('name',''))
        return {english for english,russian in colors.items() if re.search(r'\b'+english+r'\b|\b'+russian+r'\w*\b',label)}
    ca,cb=color_set(a),color_set(b)
    return not (ca and cb and ca!=cb)


def _seller_option(item):
    """Preserve the entire list of accessories when a shop paraphrases a version heading."""
    raw=str(item.get('variant') or '').strip()
    if '+' in raw:
        return 'literal:'+raw.casefold()
    label=norm(raw)
    if re.match(r'^(?:базовая|стандартная|максимальная|standard|complete)\s+(?:версия |version |edition )?[а-яa-z]\s+\S',label):
        return 'coded:'+label
    match=re.fullmatch(r'(базовая|стандартная|максимальная)(?: версия)? (?:статуя )?(.+)',label)
    if match and len(match[2].split())>=2 and not re.match(r'^[а-яa-z]\b',match[2]):
        return match[1]+' '+match[2]
    return option_identity(item)


def _seller_title(item):
    title=shared.base_title(item)
    franchise=norm(item.get('franchise') or '')
    return title.removesuffix(' '+franchise) if franchise else title


def coded_option(item):
    """Match explicitly lettered options only inside a fully verified seller gallery."""
    label=str(item.get('variant') or '').strip().casefold()
    match=re.match(r'^(?:версия |version )?([a-z])(?:\b|$)',label)
    if not match:return ''
    code=match[1]
    if re.search(r'\b(?:сет|набор|комплект|set|bundle|две полноценные фигуры)\b',label):
        if not re.search(r'\ba\s*(?:\+|и|and)\s*b\b',label):return ''
        return code+'-a+b'
    if re.search(r'\b(?:белые|white)\s+(?:волосы|hair)\b',label):return code+'-white'
    if re.search(r'\b(?:т[её]мные|ч[её]рные|black)\s+(?:волосы|hair)\b',label):return code+'-black'
    return ''


def scale_option(item):
    label=str(item.get('variant') or '').strip()
    match=re.fullmatch(r'(?:версия|масштаб|scale|version)\s+1\s*[/ :]\s*(\d+)',label,re.I)
    if match and item.get('scale')=='1/'+match[1]:
        return item['scale']
    match=re.fullmatch(r'1\s*[/ :]\s*(\d+),\s*(\d+(?:[.,]\d+)?)\s*см',label,re.I)
    if match and item.get('scale')=='1/'+match[1] and item.get('height_cm')==float(match[2].replace(',','.')):
        return item['scale']
    match=re.fullmatch(r'версия высотой (\d+(?:[.,]\d+)?)\s*см',label,re.I)
    if match and item.get('height_cm')==float(match[1].replace(',','.')) and re.fullmatch(r'1/\d+',item.get('scale') or ''):
        return item['scale']
    return ''


def catalogue_covers_scale(folder,entries,offer,variant,source):
    """A parallel VK gallery can differ when the seller's SKU confirms every TG frame."""
    article=policy.article_number(offer)
    if not article:return False
    candidates=[entry['item'] for entry in entries if entry['variant']==variant
                and edition_checks.seller_catalog_sku(entry['item']).partition('-')[0]==article]
    if len(candidates)!=1:return False
    site=candidates[0]
    files=sorted(set((site.get('gallery_cache') or {}).values())-albums.promotional_frames(folder))
    return (len(source)>=5 and len(files)==len(source)+1 and _complete_gallery(folder,site,files)
            and site.get('price')==offer.get('price') and site.get('currency')==offer.get('currency')
            and shared.same_model_entities([offer,site]) and _compatible_options(offer,site)
            and (not site.get('scale') or site['scale']==offer['scale'])
            and reviewed_gallery_match(folder,source,files))


def repeat_match(c,folder,offered,source,groups,shops):
    """Extend a reviewed seller's price history with the same complete paid set."""
    import family_category
    first=offered[0]
    article=policy.article_number(first)
    if not article or len(offered)<2 or len(source)<4 or not first.get('scale') or not first.get('height_cm'):
        return None
    if not first.get('expected_by') or not first.get('franchise') or not first.get('date'):return None
    if any((d.get('url'),d.get('date'),d.get('source_fingerprint'))!=(first['url'],first['date'],first.get('source_fingerprint'))
           for d in offered):return None
    signature=families.descriptor(first)[0]
    alias=c.execute('SELECT family FROM family_aliases WHERE signature=?',(signature,)).fetchone()
    if not alias:return None
    family=families.resolve(c,alias[0])
    entries=groups.get(family,[])
    existing=[e['item'] for e in entries]
    if not existing or not shared.same_model_entities(offered+existing):return None
    if len({shared.base_title(d) for d in offered+existing})!=1:return None
    if any(re.search(r'[()]',d.get('variant') or '') for d in offered+existing):return None
    for d in offered+existing:
        if (not d.get('price') or not d.get('source_fingerprint') or d.get('identity_ambiguous') or d.get('source_superseded')
                or _source_owner(d,shops)!=first['shop_id'] or policy.article_number(d)!=article
                or any(d.get(k)!=first.get(k) for k in ('shop_id','source_url','scale','height_cm','currency','expected_by','status','jan','franchise','maker','character'))
                or not d.get('date') or not d.get('variant') or d.get('photo_scope')!='shared'):
            return None
        codes=re.findall(r'(?i)\b(?:артикул|sku)\s*[:№#-]?\s*(\S+)',d.get('evidence') or '')
        if not codes or any(code.rstrip('.,;:!?')!=article for code in codes):return None
    if shared.conflicting_product_codes(offered+existing):return None
    owner=family_category.confirmed_owner(c,family)
    if owner.get('category')!='adult' or owner.get('source')!='pending-family-review':return None
    def option_key(item):
        title=re.sub(r'(?<!\d)1\s*[/：:]\s*\d+(?:\.\d+)?','',item.get('name') or '')
        title=re.sub(r'\b(?:версия|version|edition)\b',' ',norm(title))
        title=re.sub(r'\bделюкс\b','deluxe',title)
        return pending.repeat_option_label(item),' '.join(title.split())
    options={option_key(d):d for d in offered}
    if len(options)!=len(offered) or '' in options:return None
    posts={}
    for entry in entries:
        item=entry['item']
        if item['date']>=first['date'] or item['url']==first['url']:return None
        post=posts.setdefault(item['url'],{})
        key=option_key(item)
        if key in post:return None
        post[key]=entry
    latest=max(posts.values(),key=lambda post:next(iter(post.values()))['item']['date'])
    for post in posts.values():
        if len({(e['item']['date'],e['item']['source_fingerprint']) for e in post.values()})!=1:return None
        if set(post)!=set(options) or any(post[k]['variant']!=latest[k]['variant'] for k in options):return None
        if len({entry['variant'] for entry in post.values()})!=len(options):return None
        if any(not _compatible_options(options[k],entry['item']) for k,entry in post.items()):return None
    files=next(iter(latest.values()))['files']
    if any(set(e['files'])!=set(files) or not _complete_gallery(folder,e['item'],files) for e in latest.values()):return None
    reviewed=owner.get('original_review',{}).get('files',[])
    original={name:albums.stored_fingerprint(folder,name) for name in reviewed}
    incoming={name:albums.stored_fingerprint(folder,name) for name in source}
    if len(identity_merge.overlap(original,incoming))<4:return None
    matches=[]
    assignments={}
    for label,offer in options.items():
        old=latest[label]
        for key in (offer['key'],old['edition']):
            if key in assignments and assignments[key]!=old['variant']:return None
            assignments[key]=old['variant']
        mapped=dict(offer,key=old['edition'],lot=digest(old['edition'],offer['url'],norm(offer['vendor'])))
        matches.append(dict(original=offer,old=old,mapped=mapped,files=files,extended=False,site_proof=False,repeat=True))
    for left,right in combinations(sorted(assignments),2):
        feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',(left,right)).fetchone()
        if feedback and feedback[0]!=('same' if assignments[left]==assignments[right] else 'variants'):return None
    return dict(family=family,entries=matches)


def find_complete_match(c,folder,case,verified,*,category=None,covered=False):
    """Find a single existing family with full option, quote and gallery agreement."""
    if len(case['source_urls'])!=1:return None
    url=case['source_urls'][0];source=verified['files_by_url'][url]
    offered=[];shops=s.rows(c,'shops')
    for item in verified['items']:
        prepared=policy.apply_feedback(c,stores.prepare(item,shops))
        if (prepared.get('nsfw'),prepared.get('nsfw_status'))!=(item.get('nsfw'),item.get('nsfw_status')):return None
        if not _source_owner(prepared,shops) or not _complete_gallery(folder,prepared,source):return None
        offered.append(s.source_quote(c,Item.model_validate(prepared).normalized()))
    shop_ids={item.get('shop_id') for item in offered}
    if len(shop_ids)!=1 or not next(iter(shop_ids)):return None
    coded=covered and all(coded_option(item) for item in offered)
    scaled=category is None and all(scale_option(item) for item in offered)
    option=coded_option if coded else scale_option if scaled else _seller_option if category is None else option_identity
    title=_seller_title if category is None else shared.base_title
    options={option(item):item for item in offered}
    if '' in options or len(options)!=len(offered) or len(options)!=case['variants']:return None
    _,related,_,by_source=shared.inventory(c);groups={}
    for entries in by_source.values():
        for entry in entries:groups.setdefault(entry['family'],[]).append(entry)
    if covered and category=='adult':
        repeat=repeat_match(c,folder,offered,source,groups,shops)
        if repeat:return repeat
    matches=[];promotional=albums.promotional_frames(folder)
    for family,all_entries in groups.items():
        if category is None:
            # A complete VK post can be the counterpart of a Telegram post even
            # when the same editions already have separate web catalogue offers.
            posts={entry['item']['url'] for entry in all_entries if _platform(entry['item']['url'])}
            if len(posts)!=1:continue
            entries=[entry for entry in all_entries if entry['item']['url'] in posts]
            if {entry['variant'] for entry in entries}!={entry['variant'] for entry in all_entries}:continue
            if any(entry['item'].get('shop_id') not in shop_ids for entry in all_entries) and (
                    not scaled or len(all_entries)!=len(entries)):continue
        else:entries=all_entries
        if len(entries)!=len(offered) or len({entry['variant'] for entry in entries})!=len(offered):continue
        existing=[entry['item'] for entry in entries]
        old_shops={_source_owner(item,shops) for item in existing}
        if (len(old_shops)!=1 or None in old_shops or any(item.get('shop_id') not in old_shops for item in existing)
                or not shared.same_model_entities([*offered,*existing])
                or len({title(item) for item in [*offered,*existing]})!=1
                or any(item.get('source_superseded') or item.get('identity_ambiguous') for item in existing)):continue
        same_retailer=old_shops==shop_ids
        prior=s.meta(c,'family-category-owner:'+family,{})
        if category is None:
            if prior or not same_retailer and not scaled:continue
        else:
            import family_category
            if not prior or prior.get('category')!=category or not family_category.confirmed_owner(c,family):continue
            if covered and (prior.get('source') not in ('pending-family-review','family-review') or same_retailer):continue
        sources={item['url'] for item in existing}
        if len(sources)!=1 or url in sources:continue
        other_url=next(iter(sources));known=s.meta(c,'shared-gallery-owner:'+digest(other_url),{})
        if not _platform(url) or not _platform(other_url) or same_retailer and _platform(url)==_platform(other_url):continue
        scope,target=shared.source_scope(c,other_url,by_source[other_url],related[other_url],known)
        if scope!='family-gallery' or target!=family:continue
        old_options={option(entry['item']):entry for entry in entries}
        if len(old_options)!=len(entries) or set(options)!=set(old_options):continue
        matching=[]
        for code,offer in options.items():
            entry=old_options[code];old=entry['item'];files=sorted((set(entry['files'])|set((old.get('gallery_cache') or {}).values()))-promotional)
            if len(all_entries)>len(entries) and (len(source)<2 or not offer.get('height_cm')
                    or offer['height_cm']!=old.get('height_cm') or offer.get('franchise')!=old.get('franchise')):break
            articles=(policy.article_number(offer),policy.article_number(old))
            extended=category is not None and not same_retailer and reviewed_gallery_match(folder,source,files)
            if coded and (len(source)<5 or not offer.get('franchise') or offer.get('franchise')!=old.get('franchise')
                    or offer.get('scale')!=old.get('scale') or not gallery_equivalent(folder,source,files)):break
            if scaled and (not offer.get('height_cm') or offer['height_cm']!=old.get('height_cm')
                    or same_retailer and offer.get('deposit')!=old.get('deposit') or offer.get('franchise')!=old.get('franchise')):break
            same_gallery=gallery_equivalent(folder,source,files)
            if scaled and not same_retailer and (len(source)<3 or not same_gallery or not offer.get('franchise')
                    or offer['key']!=old['key'] or offer.get('expected_by')!=old.get('expected_by')
                    or offer.get('status')!=old.get('status') or offer.get('currency')!=old.get('currency')
                    or entry['manual'] or offer.get('identity_ambiguous') or old.get('identity_ambiguous')):
                break
            site_proof=scaled and not same_gallery and catalogue_covers_scale(folder,all_entries,offer,entry['variant'],source)
            if (not offer.get('price') or not old.get('price') or not coded and not offer.get('scale') or offer.get('scale')!=old.get('scale')
                    or not _compatible_options(offer,old) or not _complete_gallery(folder,old,files) or not (extended or same_gallery or site_proof)
                    or same_retailer and (offer['price']!=old['price'] or offer.get('currency')!=old.get('currency') or all(articles) and articles[0]!=articles[1])
                    or not same_retailer and not coded and (not offer.get('height_cm') or not old.get('height_cm')) and not (extended and code.startswith('scale:'))):
                break
            mapped=dict(offer,key=entry['edition'],lot=digest(entry['edition'],offer['url'],norm(offer['vendor'])))
            matching.append(dict(original=offer,old=entry,mapped=mapped,files=files,extended=extended,site_proof=site_proof))
        if len(matching)==len(offered):matches.append(dict(family=family,entries=matching))
    return matches[0] if len(matches)==1 else None


def validate_linked_family(c,folder,case,verified,prior,decision):
    """Recheck every linked lot before a later owner decision on the shared gallery."""
    import family_category
    family=prior['family']
    current=family_category._current(c,family)
    if prior.get('catalog_snapshot')!=[proof for _,proof in current]:
        raise ValueError('Состав связанного семейства изменился после проверки.')
    by_lot={item['lot']:(item,proof) for item,proof in current}
    mapping=prior['mapping']
    expected={policy.identity(item):item for item in verified['items']}
    if (prior['input']!=case['input'] or prior['source_urls']!=case['source_urls']
            or len(mapping)!=len(expected) or len({m['variant'] for _,m in current})!=case['variants']
            or any(m['protected'] or decision=='excluded' and policy.confirmed(item) for item,m in current)):
        raise ValueError('Условия сверки связанного семейства изменились.')
    for pair in mapping:
        if not {pair['previous'],pair['linked']}<=by_lot.keys():
            raise ValueError('Состав предложений изменился.')
        old,old_proof=by_lot[pair['previous']]
        linked,proof=by_lot[pair['linked']]
        original=expected.pop(policy.identity(linked),None)
        same_option=_seller_option(linked)==_seller_option(old)
        if pair.get('scale'):
            same_option=scale_option(linked)==scale_option(old)==pair['scale']
        if (not original or proof['edition']!=pair['edition'] or old_proof['edition']!=pair['edition']
                or linked['url']!=original['url'] or linked['source_fingerprint']!=original['source_fingerprint']
                or old['price']!=pair.get('previous_price',pair['price']) or linked['price']!=pair['price']
                or linked['currency']!=old['currency'] or not same_option
                or not _compatible_options(linked,old) or set(proof['files'])!=set(verified['files_by_url'][linked['url']])
                or not gallery_equivalent(folder,proof['files'],old_proof['files'])):
            raise ValueError('Комплектация, цена или галерея связанного предложения изменились.')
    return family


def gallery_match(c,folder,case,verified,family):
    """Extend an unclassified catalogue family only with independently verified offers."""
    from collections import defaultdict
    import family_category
    import model_family_link as model

    if len(case['source_urls'])!=1 or s.meta(c,'family-category-owner:'+family):return None
    if any(s.meta(c,prefix+key) for key in case['member_keys'] for prefix in ('nsfw:feedback:','nsfw:conflict:','nsfw:veto:')):return None
    url=case['source_urls'][0]
    source=verified['files_by_url'][url]
    shops=s.rows(c,'shops')
    current=family_category._current(c,family)
    if not current or any(proof['protected'] or d.get('identity_ambiguous') or not proof['files']
                          or not all(albums.usable(folder,name) for name in proof['files'])
                          for d,proof in current):return None
    if c.execute('SELECT 1 FROM family_members WHERE family=? AND manual=1',(family,)).fetchone():return None
    offered=[]
    for raw in verified['items']:
        item=policy.apply_feedback(c,stores.prepare(raw,shops))
        if (item.get('nsfw'),item.get('nsfw_status'))!=(raw.get('nsfw'),raw.get('nsfw_status')):return None
        d=s.source_quote(c,Item.model_validate(item).normalized())
        if not d.get('shop_id') or _source_owner(d,shops)!=d['shop_id'] or not d.get('price') or not d.get('scale'):return None
        if not _complete_gallery(folder,d,source) or d.get('identity_ambiguous'):return None
        if s.meta(c,'manual-edition:'+d['lot']) or s.meta(c,'edition:ambiguous:'+d['key']):return None
        offered.append(d)
    if len({model.option(d) for d in offered})!=len(offered):return None
    posts=defaultdict(list)
    for d,proof in current:
        if not d.get('shop_id') or _source_owner(d,shops)!=d['shop_id'] or not d.get('price'):return None
        if d.get('nsfw_status')=='excluded' or any(s.meta(c,prefix+policy.identity(d)) for prefix in ('nsfw:feedback:','nsfw:conflict:','nsfw:veto:')):return None
        posts[d['url']].append((d,proof))
    incoming=[(d,dict(files=source)) for d in offered]
    matches=[]
    for old in posts.values():
        if any(not _complete_gallery(folder,d,proof['files']) for d,proof in old):continue
        # For a complete set of paid scales the exact edition keys and heights
        # identify each option even when the shops use different currencies.
        scaled=(len(offered)>1 and len(offered)==len(old)
                and len({scale_option(d) for d in offered})==len(offered)
                and all(scale_option(d) and d.get('height_cm') for d in offered)
                and all(scale_option(d) and d.get('height_cm') and gallery_equivalent(folder,source,proof['files'])
                        for d,proof in old))
        if not scaled and not model.product_match(folder,incoming,old):continue
        entries=[]
        for offer in offered:
            peers=[(d,proof) for d,proof in old if offer['scale']==d.get('scale') and
                   (_compatible_options(offer,d) if scaled else model.parallel_option(offer,d))]
            if len(peers)!=1:break
            peer,proof=peers[0]
            if not shared.same_model_entities([offer,peer]) or not gallery_equivalent(folder,source,proof['files']):break
            if offer['key']!=proof['edition'] and c.execute('SELECT 1 FROM editions WHERE key=?',(offer['key'],)).fetchone():break
            if s.meta(c,'edition:ambiguous:'+proof['edition']):break
            if scaled and (offer['key']!=proof['edition'] or offer['height_cm']!=peer['height_cm']
                           or not offer.get('franchise') or norm(offer['franchise'])!=norm(peer.get('franchise',''))
                           or norm(offer['name'])!=norm(peer['name']) or offer.get('status')!=peer.get('status')
                           or not families.producer_identity(offer) or families.producer_identity(offer)!=families.producer_identity(peer)):break
            if offer['shop_id']==peer['shop_id'] and (offer['currency']!=peer['currency'] or offer['price']!=peer['price']):break
            if any(other['variant']!=proof['variant'] for d,other in current
                   if (scale_option(d)==offer['scale'] if scaled else model.parallel_option(offer,d))):break
            mapped=dict(offer,key=proof['edition'],lot=digest(proof['edition'],url,norm(offer['vendor'])))
            entries.append(dict(original=offer,old=dict(item=peer,variant=proof['variant']),mapped=mapped,scaled=scaled,
                                files=proof['files'],extended=True,site_proof=False))
        if len(entries)==len(offered) and len({e['old']['variant'] for e in entries})==len(entries):
            matches.append(entries)
    if not matches or len({tuple(e['mapped']['key'] for e in entries) for entries in matches})!=1:return None
    entries=matches[0]
    assignment={proof['edition']:proof['variant'] for _,proof in current}
    for entry in entries:
        key=entry['original']['key']
        variant=entry['old']['variant']
        if assignment.setdefault(key,variant)!=variant:return None
    for left,right in combinations(sorted(assignment),2):
        prior=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',(left,right)).fetchone()
        if prior and prior[0]!=('same' if assignment[left]==assignment[right] else 'variants'):return None
    return dict(family=family,entries=entries)


def link(c,folder,case,*,category=None,answer=None,covered=False,full_family=None):
    """Apply identity linkage alone, keeping the independent category question pending."""
    if covered and (category not in ('adult','excluded') or answer is not None):
        raise ValueError('Требуется ранее подтверждённая категория.')
    if s.meta(c,'owner-separated-source-family:'+case['id']):
        raise ValueError('Владелец подтвердил отдельную модель.')
    if covered and any(
            s.meta(c,prefix+identity) for identity in case['member_keys']
            for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):
        raise ValueError('Есть отдельное решение по источнику или категории.')
    key='verified-source-family-link:'+case['id'];prior=s.meta(c,key,{})
    if prior:
        if prior['input']!=case['input'] or any(not c.execute('SELECT 1 FROM listings WHERE lot=? AND edition=?',(row['linked'],row['edition'])).fetchone() for row in prior['mapping']):
            raise ValueError('Previously linked source no longer matches')
        if covered and s.meta(c,'pending-family-application:'+case['id'],{}).get('decision')==category:return prior
        if category is not None:
            if not answer or answer.get('decision')!=category:raise ValueError('No saved owner decision for linked family')
            pending.materialize(c,folder,case,answer)
        return prior
    c.execute('SAVEPOINT source_family_link')
    try:
        verified=pending.verify(c,folder,case)
        if full_family:
            if category is not None or covered or answer is not None:raise ValueError('Нужна отдельная сверка общей категории.')
            match=gallery_match(c,folder,case,verified,full_family)
        else:
            match=find_complete_match(c,folder,case,verified,category=category,covered=covered)
        if not match:raise ValueError('No complete cross-source identity proof')
        family=match['family'];mapping=[];members={row['edition']:dict(row) for row in c.execute('SELECT * FROM family_members WHERE family=?',(family,))}
        s.annotate_source_photos([entry['mapped'] for entry in match['entries']])
        for entry in match['entries']:
            original=entry['original'];old=entry['old'];candidate=entry['mapped'];sku=edition_checks.seller_catalog_sku(original)
            if full_family:
                checked=dict(original)
                if entry['scaled']:
                    checked['variant']=old['item']['variant']
                resolved=edition_checks.resolve(c,checked)
                if resolved.get('identity_ambiguous') or resolved['key']!=original['key'] or resolved['lot']!=original['lot']:
                    raise ValueError('Изменилось издание предложения.')
            manual=s.meta(c,'manual-edition:'+original['lot'],{})
            feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',sorted((original['key'],candidate['key']))).fetchone()
            if (s.meta(c,'edition:ambiguous:'+original['key']) or original.get('identity_ambiguous') or manual and (manual.get('key'),manual.get('lot'))!=(candidate['key'],candidate['lot'])
                    or sku and '-' in sku and s.meta(c,'owner-separated-catalog-parent:'+sku.split('-',1)[0]) or feedback and feedback[0]!='same'
                    or c.execute('SELECT 1 FROM listings WHERE lot=?',(candidate['lot'],)).fetchone()):
                raise ValueError('A conflicting model or source decision already exists')
            candidate['matched_by']=('Повторная публикация продавца с тем же артикулом и комплектом вариантов' if entry.get('repeat') else
                                     'Совпадение артикулов, размеров, цен и проверенных фотографий каталога' if entry['site_proof'] else
                                     'Совпадение модели, комплектаций и всей ранее проверенной галереи' if covered else
                                     'Совпадение модели, комплектаций и всех кадров меньшей галереи' if entry['extended'] else
                                     'Совпадение модели, масштаба, высоты и полной галереи' if category is not None or candidate.get('shop_id')!=old['item'].get('shop_id')
                                     else 'Совпадение комплектации, цены и полной галереи у одного продавца')
            # Preserve the established variant identifier and its option label when
            # the same edition gains an offer with another seller's wording.
            c.execute('INSERT OR IGNORE INTO duplicate_identity VALUES(?,?)',(candidate['key'],now()))
            s.store_item(c,candidate);albums.attach(c,candidate['lot'],verified['files_by_url'][candidate['url']])
            s.remember(c,'verified-source-edition:'+original['lot'],dict(original_key=original['key'],key=candidate['key'],lot=candidate['lot'],identity=policy.identity(original)))
            member=families.membership(c,candidate['key'])
            if member['family']!=family or member['variant']!=old['variant']:raise ValueError('Catalogue identity changed during linking')
            for interest in s.rows(c,'interests'):
                if interest.get('paused') or interest['kind']=='NSFW':continue
                rank=score(interest,candidate)
                if rank and accepts(interest,candidate) and s.within(interest,candidate):s.remember_interest(c,interest,candidate,rank,local=True)
            entry_map=dict(edition=candidate['key'],previous=old['item']['lot'],linked=candidate['lot'],
                           price=candidate['price'],previous_price=old['item']['price'])
            if category is None and scale_option(candidate)==scale_option(old['item']):
                entry_map['scale']=scale_option(candidate)
            mapping.append(entry_map)
        if {row['edition']:dict(row) for row in c.execute('SELECT * FROM family_members WHERE family=?',(family,))}!=members:
            raise ValueError('Existing family membership changed')
        import family_category
        result=dict(case=case['id'],family=family,source_urls=case['source_urls'],input=case['input'],mapping=mapping,at=now(),
                    catalog_snapshot=family_category.snapshot(c,family))
        s.remember(c,key,result)
        if covered:
            owner=s.meta(c,'family-category-owner:'+family)
            if any(policy.confirmed(d) and category=='excluded' or d.get('nsfw_status')=='excluded' for d in verified['items']):
                raise ValueError('Есть несовместимая категория предложения.')
            old={row['lot']:row for row in owner['catalog_snapshot']}
            current={row['lot']:row for row in result['catalog_snapshot']}
            repeat=all(e.get('repeat') for e in match['entries'])
            if (any(current.get(lot)!=row for lot,row in old.items()) or any(row['protected'] for row in current.values())
                    or (not repeat and any(not gallery_equivalent(folder,case['files'],row['files']) for row in old.values()))
                    or any(row['files']!=case['files'] for lot,row in current.items() if lot not in old)):
                raise ValueError('Изменились ранее проверенные фотографии или предложения.')
            owner.update(family_category.catalog_evidence(c,family))
            s.remember(c,'family-category-owner:'+family,owner)
            family_category.attach_confirmed_snapshot(c,family,result['catalog_snapshot'])
            for row in verified['reviews']:
                s.save(c,policy.REVIEW_KIND,dict(row,state='family-resolved',family_category=family,updated=now()))
            s.remember(c,'pending-family-application:'+case['id'],dict(id=case['id'],family=family,input=case['input'],decision=category,
                       source='verified-model-link',lots=sorted(row['linked'] for row in mapping),reviews=case['review_ids'],at=now()))
        elif category is not None:
            owner=s.meta(c,'family-category-owner:'+family);owner.update(family_category.catalog_evidence(c,family))
            supplemental=dict(id=case['id'],input=case['input'],text_input=case['text_input'],source_urls=case['source_urls'],
                              review_ids=case['review_ids'],note=answer.get('note','') if answer else '',at=answer.get('updated') if answer else now())
            supplemental['original_review']={field:value for field,value in case.items() if field in
                ('id','input','text_input','evidence','media','source_urls','review_ids','member_keys','variants','files','title','text','characters','shops','channels')}
            owner['supplemental_reviews']=[*owner.get('supplemental_reviews',[]),supplemental]
            if supplemental['note'] and supplemental['note']!=owner.get('note'):
                owner['note']='\n'.join(part for part in (owner.get('note'),supplemental['note']) if part)
            s.remember(c,'family-category-owner:'+family,owner)
            family_category.attach_confirmed_snapshot(c,family,family_category.snapshot(c,family))
            for row in verified['reviews']:
                s.save(c,policy.REVIEW_KIND,dict(row,state='family-resolved',family_category=family,updated=now()))
            s.remember(c,'pending-family-application:'+case['id'],dict(id=case['id'],family=family,input=case['input'],decision=category,
                       source='existing-family-review',lots=sorted(row['linked'] for row in mapping),reviews=case['review_ids'],at=now()))
    except BaseException:
        c.execute('ROLLBACK TO source_family_link');c.execute('RELEASE source_family_link');raise
    c.execute('RELEASE source_family_link')
    return result


def reconcile_before_scoring(folder,rows):
    """Only attach verified offers. Rebuild the snapshot before scoring the full gallery."""
    import nightly_family_forecasts as forecasts
    import nightly_review as nightly
    linked=[]
    with nightly.reader(folder) as c:
        inventory=pending.inventory(c)
        reviews,_,related,_=inventory
        candidates=[]
        for row in rows:
            if row['scope']!='pending-source-family' or len(row['source_urls'])!=1:continue
            items=related[row['source_urls'][0]]
            if not items:continue
            signature=families.descriptor(items[0])[0]
            alias=families._active_alias(c,signature)
            if not alias:continue
            family=families.resolve(c,alias[0])
            owner=s.meta(c,'family-category-owner:'+family,{})
            category=owner.get('category')
            if category and not all(coded_option(d) for d in items) and not (category=='adult' and all(policy.article_number(d) for d in items)):continue
            if not all(reviews[rid]['state']=='pending' for rid in row['review_ids']):continue
            full=False
            if not category:
                try:verified=pending.verify(c,folder,row,inventory)
                except ValueError:continue
                full=not all(scale_option(d) for d in items) or not find_complete_match(c,folder,row,verified)
                if full and not gallery_match(c,folder,row,verified,family):continue
            candidates.append((row,family,category,full))
    for row,family,category,full in candidates:
        with s.db(folder/'personal.sqlite') as c:
            family_ids,previous=forecasts.reserved_family_reviews(folder)
            _,individual,pairs=nightly.reserved(c)
            reserved=individual|previous
            if 'F-'+family in family_ids or reserved.intersection(row['review_ids']):continue
            editions={r[0] for r in c.execute('SELECT edition FROM family_members WHERE family=?',(family,))}
            if any(editions.intersection(pair) for pair in pairs):continue
            try:
                result=link(c,folder,row,category=category,covered=bool(category),full_family=family if full else None)
                if result['family']!=family:raise ValueError('Изменилось семейство объявления.')
                if not category:
                    proof,_,_=pending.existing_evidence(c,folder,family)
                    if reserved.intersection(proof['review_ids']):raise ValueError('Семейство уже на сверке.')
            except ValueError:
                c.rollback()
                continue
            linked.append(row['id'])
    return linked


def apply_saved_link(c,folder,case_id):
    """Require an actual owner answer for extending an already reviewed category."""
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    from family_live_review import frozen_family_plan
    database=Path(folder).resolve()/'nsfw-retrained-audit.sqlite'
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)) as audit:
        audit.row_factory=sqlite3.Row;audit.execute('BEGIN')
        plan=frozen_family_plan(audit);case=next((r for r in plan['rows'] if r['id']==case_id),None)
        answer=audit.execute('SELECT decision,note,updated FROM family_review_answers WHERE case_id=?',(case_id,)).fetchone()
    if not case or not answer or answer['decision'] not in ('adult','excluded'):
        raise ValueError('No saved owner decision for linked family')
    return link(c,folder,case,category=answer['decision'],answer=dict(answer))
