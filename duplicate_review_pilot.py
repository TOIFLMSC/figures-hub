"""Review-only suggestions for seller cross-post duplicates; activation requires owner feedback."""
import json
import re
import unicodedata
from collections import defaultdict
from hashlib import sha256
from html import unescape
from itertools import combinations
from urllib.parse import urlsplit

import edition_checks
import families
import identity_merge as im
from domain import canonical_scale, compatible_title, norm, dispatch_label, dispatch_origin


def pilot_signature(proposals):
    return sha256(json.dumps(proposals,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')).hexdigest()


def freeze_pilot(c,report_id,proposals):
    """Register the generated report once, before applying its rules to the library."""
    from storage import meta,remember
    if not report_id or not proposals or len({r['case_id'] for r in proposals})!=len(proposals):
        raise ValueError('Неверный состав пилота.')
    key='duplicate-pilot-report:'+report_id
    signature=pilot_signature(proposals)
    prior=meta(c,key)
    if prior and prior!=signature:raise ValueError('Замороженный пилот изменился.')
    if not prior:remember(c,key,signature)


def require_frozen_pilot(c,report_id,proposals):
    from storage import meta
    if not report_id or meta(c,'duplicate-pilot-report:'+report_id)!=pilot_signature(proposals):
        raise ValueError('Нужно использовать полный сохранённый состав пилота.')


def pilot_validation(c,proposals):
    """Measure frozen recommendations against actual, independently saved owner answers."""
    outcomes={}
    for proposal in proposals:
        predicted=proposal['algorithm']
        if predicted['decision'] not in ('same','variants','distinct'):continue
        rule=(predicted['rule'],predicted['decision'])
        result=outcomes.setdefault(rule,dict(confirmed=0,corrected=0,pending=0))
        answer=c.execute('''SELECT a.keys_json,a.decision,a.status,d.case_id
                            FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d ON d.case_id=a.case_id
                            WHERE a.case_id=?''',(proposal['case_id'],)).fetchone()
        keys=sorted(proposal['keys'])
        # Grouping seller choices is not a judgement about product identity.
        if len(keys)!=2 or not answer or answer[3] or answer[1]=='choice' or sorted(json.loads(answer[0]))!=keys:
            result['pending']+=1
            continue
        if answer[1]!=predicted['decision']:
            result['corrected']+=1
            continue
        feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',keys).fetchone()
        members=[c.execute('SELECT family,variant FROM family_members WHERE edition=?',(key,)).fetchone() for key in keys]
        current=None
        if all(members):
            current='distinct' if members[0][0]!=members[1][0] else 'same' if members[0][1]==members[1][1] else 'variants'
        if answer[2]!='applied' or not feedback or feedback[0]!=answer[1] or current!=answer[1]:
            result['pending']+=1
        else:result['confirmed']+=1
    return outcomes


def validated_rules(c,proposals):
    results=pilot_validation(c,proposals)
    return {key for key,value in results.items() if value['confirmed'] and not value['corrected'] and not value['pending']}


def protected_model(c,group):
    from storage import meta
    if group.manual:return True
    for offer in group.offers:
        sku=catalog_offer(offer)
        if offer.get('identity_ambiguous') or offer.get('source_superseded') or ('-' in sku and meta(c,'owner-separated-catalog-parent:'+root(sku))):return True
    return False


def validated_proposals(c,proposals,cases,groups):
    """Read-only current backlog forecast. Applying a validated rule still requires owner approval."""
    import duplicate_review_queue as queue

    validated=validated_rules(c,proposals)
    if not validated:return []
    archived=queue.archived_cases(c,cases)
    answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
    feedback={(r[0],r[1]) for r in c.execute('SELECT left_key,right_key FROM duplicate_feedback')}
    membership={r[0]:(r[1],r[2]) for r in c.execute('SELECT edition,family,variant FROM family_members')}
    pending=[]
    for case in cases:
        keys=sorted(case.get('keys',[]))
        if case['id'] in archived|answered or len(keys)!=2 or tuple(keys) in feedback or not all(k in groups for k in keys):continue
        a,b=(groups[key] for key in keys)
        if a.family==b.family or any(membership.get(g.key)!=(g.family,g.variant) for g in (a,b)):continue
        if any(protected_model(c,g) for g in (a,b)):continue
        decision=propose(a,b,groups)
        if (decision['rule'],decision['decision']) in validated:
            pending.append(dict(case_id=case['id'],keys=keys,algorithm=decision))
    return pending


def proposal_components(plan,groups):
    """Keep competing family connections together until the entire component is resolved."""
    peers=defaultdict(set)
    by_family=defaultdict(list)
    for row in plan:
        a,b=(groups[k].family for k in row['keys'])
        peers[a].add(b);peers[b].add(a)
        by_family[a].append(row)
    visited=set()
    for family in peers:
        if family in visited:continue
        component=set();pending=[family]
        while pending:
            current=pending.pop()
            if current in component:continue
            component.add(current);pending.extend(peers[current]-component)
        visited.update(component)
        yield component,[r for f in sorted(component) for r in by_family[f]]


def proven_partition(members,relations):
    """Resolve a complete component of model families without collapsing a known configuration."""
    parent={g.key:g.key for g in members}
    def find(key):
        while parent[key]!=key:
            key=parent[key]
        return key
    def join(a,b):parent[find(a)]=find(b)

    separate=[]
    for i,a in enumerate(members):
        for b in members[i+1:]:
            if a.family==b.family:decision='same' if a.variant==b.variant else 'variants'
            else:decision=relations.get(tuple(sorted((a.key,b.key))))
            if decision=='same':join(a.key,b.key)
            elif decision=='variants':separate.append((a.key,b.key))
            else:return None
    if any(find(a)==find(b) for a,b in separate):return None
    partition={}
    for g in members:partition.setdefault(find(g.key),[]).append(g.key)
    return list(partition.values())


def corroborating_same(a,b):
    """Additional proof inside a component already connected by accepted same-variant links."""
    evidence=im.pair_evidence(a,b)
    if not evidence or evidence['warnings']:return ''
    shops={d.get('shop_id') for d in a.offers+b.offers}
    if len(shops)!=1 or None in shops:return ''
    smaller=min(len(im.unique_frames(a.trusted)),len(im.unique_frames(b.trusted)))
    if smaller and evidence['trusted']>=3 and evidence['trusted']/smaller>=.5:
        return 'Совпадают привязанные фотографии предложений одного магазина.'
    if evidence['same_url'] and evidence['photos'] and any(x['url']==y['url'] and x.get('price') and x['price']==y.get('price') and x.get('currency')==y.get('currency') and compatible_details(x,y) for x in a.offers for y in b.offers):
        return 'Повтор одного исходного объявления с одинаковыми параметрами и ценой.'
    return ''


def catalog_offer(d):
    return edition_checks.seller_catalog_sku(d)


def post_article(d):
    text=' '.join([d.get('evidence') or '',d.get('name') or '',*d.get('tags',[])])
    articles=set(re.findall(r'(?i)\b(?:артикул|sku)\s*[:№#-]?\s*(\d{4,}(?:-\d{2})?)\b',text))
    return next(iter(articles)) if len(articles)==1 else ''


def root(sku):
    return sku.split('-',1)[0] if sku else ''


def commercial_option(d):
    option=families.option(d)
    label=d.get('variant') or d.get('name','')
    explicit=re.match(r'(?i)^\s*(обычная|стандартная|standard|regular|расширенная|deluxe|extended)\s+(?:версия|version|комплектация|edition)\b',label)
    if explicit:
        return 'named:standard' if explicit[1].lower() in ('обычная','стандартная','standard','regular') else 'named:deluxe'
    return option if option.startswith(('code:','named:')) or re.search(r'(?i)\b(?:версия|variant|version)\s+(?:с\b|в\b|with\b|in\b)',label) else ''


def catalog_option_key(d):
    """Allow only complete, explicit paid option names on each side."""
    _,variant=families.catalog_collaboration(d)
    label=re.sub(r'\s*\(1\s*/\s*\d+\)$','',variant.strip())
    scale=canonical_scale(d.get('scale') or '')
    if scale and not re.fullmatch(r'1/\d+',scale):return None
    if re.fullmatch(r'(?i)делюкс версия со сменной головой, подставкой и сменной нижней частью тела',label):
        label='Делюкс версия'
    if re.fullmatch(r'(?i)(?:стандартная|обычная|делюкс|расширенная|standard|regular|deluxe|extended) (?:версия|version|edition)|версия 18\+',label):
        return scale,families.option(dict(d,variant=label))
    label=label.casefold().replace('ё','е')
    if re.fullmatch(r'(?:версия с )?аниме[- ]голов(?:а|ой)',label):return scale,'anime-head'
    if re.fullmatch(r'(?:версия с )?реалистичн(?:ая голова|ой головой)',label):return scale,'realistic-head'
    if label in ('набор с двумя головами','комплект с аниме-головой и реалистичной головой'):return scale,'two-heads'
    if label in ('черные чулки','версия в черных чулках'):return scale,'black-stockings'
    if label in ('белые чулки','версия в белых чулках'):return scale,'white-stockings'
    if label in ('набор из двух версий','набор из двух статуй в черных и белых чулках'):return scale,'both-stockings'
    if re.fullmatch(r'версия [aа] (?:с эффектом воды|\(с эффектом воды\))',label):return scale,'water-effect'
    if re.fullmatch(r'версия [bв] (?:в купальнике|\(в купальнике\))',label):return scale,'swimsuit'
    if re.fullmatch(r'версия [cс](?:, комплект| \(комплект\))',label):return scale,'water-set'
    return None


def catalog_partition(site,post):
    """Pair every seller SKU with exactly one explicitly advertised option."""
    if len(site)<2 or len(post)!=len(site):return []
    items=[*site,*post]
    skus=[catalog_offer(d) for d in site]
    if len(set(skus))!=len(skus) or not all('-' in sku for sku in skus):return []
    parent=root(skus[0])
    if any(root(sku)!=parent for sku in skus):return []
    if any(post_article(d)!=parent for d in post):return []
    if len({d['url'] for d in post})!=1 or not post[0].get('source_fingerprint'):return []
    if any(d.get('source_fingerprint')!=post[0]['source_fingerprint'] for d in post):return []
    if not site[0].get('shop_id') or any(d.get('shop_id')!=site[0]['shop_id'] for d in items):return []
    if not all(d.get('price') and d.get('currency') for d in items):return []
    if len({d['key'] for d in items})!=len(items):return []
    if any(not im.same_character(d,site[0]) or families.producer_identity(d)!=families.producer_identity(site[0])
           or not compatible_title(d.get('franchise',''),site[0].get('franchise','')) for d in items):return []
    a={catalog_option_key(d):d for d in site}
    b={catalog_option_key(d):d for d in post}
    if None in a or None in b or len(a)!=len(site) or len(b)!=len(post):return []
    for options in (a,b):
        labels={key[1] for key in options}
        if 'both-stockings' in labels and labels!={'black-stockings','white-stockings','both-stockings'}:return []
        if 'two-heads' in labels and labels!={'anime-head','realistic-head','two-heads'}:return []
        if labels & {'water-effect','swimsuit','water-set'} and labels!={'water-effect','swimsuit','water-set'}:return []
    if set(a)!=set(b):
        if not all(not scale for scale,_ in a) or len({scale for scale,_ in b})!=1:return []
        b={('',label):d for (_,label),d in b.items()}
        if set(a)!=set(b):return []
    partition=[]
    for d in site:
        other=b[catalog_option_key(d)]
        if d['currency']!=other['currency'] or abs(d['price']-other['price'])>min(d['price'],other['price'])*.05:return []
        if d.get('height_cm') and other.get('height_cm') and abs(d['height_cm']-other['height_cm'])>.5:return []
        if d.get('jan') and other.get('jan') and d['jan']!=other['jan']:return []
        partition.append(sorted((d['key'],other['key'])))
    return partition


def repost_partition(first,second):
    """Identify a seller's full A/B reissue, including the separately priced set."""
    import shared_gallery_resolution as shared
    if len(first)!=3 or len(second)!=3:return []
    items=first+second
    if len({d['key'] for d in items})!=6 or len({d['url'] for d in items})!=2:return []
    if not all(social_source(d) and d.get('price') and d.get('deposit') for d in items):return []
    if len({d['url'].rsplit('/',1)[0] for d in items})!=1:return []
    for field in ('shop_id','currency','scale','franchise','expected_by','status'):
        if not items[0].get(field) or any(d.get(field)!=items[0][field] for d in items):return []
    if not shared.same_model_entities(items):return []
    if any(not shared.verified_source_options(group) for group in (first,second)):return []
    if len({d.get('url') for d in first})!=1 or len({d.get('url') for d in second})!=1:return []
    if len({d.get('height_cm') for d in items if d.get('height_cm')})>1:return []
    aliases={norm(name) for d in items for name in d['character'].split('/') if norm(name)}
    titles={shared.base_title(d) for d in items}
    if any(not title for title in titles):return []
    for alias in sorted(aliases,key=len,reverse=True):
        titles={title.removeprefix(alias+' ') for title in titles}
    if len(titles)!=1 or '' in titles:return []
    def version(item):
        label=norm(item['variant'])
        if label in ('обе версии a b','комплект версий a и b'):return 'set'
        if label in ('версия a','версия b'):return label[-1]
    options=[{version(d):d for d in group} for group in (first,second)]
    if any(set(group)!={'a','b','set'} or group['set']['price']<=max(group['a']['price'],group['b']['price'])
           for group in options):return []
    pairs=[(options[0][code],options[1][code]) for code in ('a','b','set')]
    if len({code for d in items if (code:=post_article(d))})>1:return []
    for a,b in pairs:
        if len({code for d in (a,b) if (code:=edition_checks.barcode(d))})>1:return []
        if any(abs(a[field]-b[field])>min(a[field],b[field])*.05 for field in ('price','deposit')):return []
    return [sorted((a['key'],b['key'])) for a,b in pairs]


def catalogue_siblings(items):
    """Explicit paid editions under one shop SKU, including complete paired sets."""
    if len(items)<2 or not items[0].get('shop_id'):return False
    skus=[catalog_offer(d) for d in items]
    if not all('-' in sku for sku in skus) or len(set(skus))!=len(items) or len({root(sku) for sku in skus})!=1:return False
    if len({d['url'].rsplit('/',2)[0] for d in items})!=1:return False
    if any(not d.get('price') or not d.get('gallery_cache') or not d.get('variant') or d.get('identity_ambiguous')
           or not d.get('character') or d.get('source_superseded') or d.get('source_replaced') for d in items):return False
    if any(len({d.get(field) for d in items})!=1 for field in ('shop_id','currency','maker','franchise')):return False
    labels=[d['variant'].strip() for d in items]
    if len({norm(label) for label in labels})!=len(labels):return False
    names=[d['name'].removesuffix(label).strip() for d,label in zip(items,labels)]
    if len(set(names))!=1 or not names[0] or any(not d['name'].endswith(label) for d,label in zip(items,labels)):return False
    if len({families.producer_identity(d) for d in items})!=1:return False
    if ',' not in names[0].split(' от ',1)[0]:
        return (all(im.same_character(items[0],d) for d in items)
                and len({(families.option(d),canonical_scale(d.get('scale') or '')) for d in items})==len(items)
                and all(families.option(d) for d in items))
    # A pair must actually be offered jointly and individually at every scale.
    scales=defaultdict(list)
    for d in items:scales[canonical_scale(d.get('scale') or '')].append(d)
    for rows in scales.values():
        sets=[d for d in rows if re.search(r'(?i)\b(?:набор|сет|комплект)\b',d['variant'])]
        if len(rows)!=3 or len(sets)!=1:return False
        bundle=sets[0]
        singles=[d for d in rows if d is not bundle]
        if bundle['price']<=max(d['price'] for d in singles):return False
        if len({norm(d['variant']) for d in singles})!=2:return False
        if ',' in bundle['character']:
            members=bundle['character'].split(',')
            if len(members)!=2 or not all(sum(im.same_character(dict(character=m.strip()),d) for d in singles)==1 for m in members):return False
        elif not all(im.same_character(d,bundle) for d in singles):return False
    return True


def compatible_details(a,b):
    if a.get('scale') and b.get('scale') and canonical_scale(a['scale'])!=canonical_scale(b['scale']):return False
    if a.get('height_cm') and b.get('height_cm') and abs(a['height_cm']-b['height_cm'])>.5:return False
    one,two=commercial_option(a),commercial_option(b)
    return not (one and two and one!=two)


def equal_dimensions(a,b):
    return bool(a.get('scale') and b.get('scale') and canonical_scale(a['scale'])==canonical_scale(b['scale'])
                and a.get('height_cm') and a['height_cm']==b.get('height_cm'))


def similar_price(a,b,tolerance):
    one,two=a.get('price'),b.get('price')
    return bool(one and two and abs(one-two)<=max(one,two)*tolerance)


def social_source(d):
    host=urlsplit(d.get('url','')).hostname
    return 'telegram' if host=='t.me' else 'vk' if host in ('vk.ru','vk.com') else ''


def explicit_figure_bundle(d):
    label=' '.join([d.get('name',''),d.get('variant') or ''])
    if re.fullmatch(r'(?i)(?:парный набор|набор двух статуй(?: с дополнительной головой .+)?)',
                    (d.get('variant') or '').strip()):
        return len(re.split(r'\s*,\s*|\s+(?:&|и|and)\s+',d.get('character',''),flags=re.I))==2
    return bool(re.search(r'(?i)\b(?:набор|комплект)\s+из\s+(?:двух|2|тр[её]х|3)\s+(?:версий|статуй|фигурок|персонажей)\b|\b(?:set|bundle)\s+of\s+(?:two|three|2|3)\s+(?:figures|statues|versions)\b',label))


def bundle_contains_single(bundle,single):
    if bundle['url']!=single['url'] or not explicit_figure_bundle(bundle) or explicit_figure_bundle(single):return False
    if families.producer_identity(bundle)!=families.producer_identity(single):return False
    if not compatible_title(bundle.get('franchise',''),single.get('franchise','')):return False
    parts=re.split(r'\s*[,]\s*|\s+(?:&|и|and)\s+',bundle.get('character',''),flags=re.I)
    if len(parts)<2:return False
    # Split the set into characters first. A slash within one character
    # separates translations, and must not create another set member.
    members=[im.characters(dict(character=part)) for part in parts if norm(part)]
    if len(members)<2 or any(not names for names in members):return False
    if any(left & right for left,right in combinations(members,2)):return False
    if sum(bool(names & im.characters(single)) for names in members)!=1:return False
    if bundle.get('scale') and single.get('scale') and canonical_scale(bundle['scale'])!=canonical_scale(single['scale']):return False
    if bundle.get('height_cm') and single.get('height_cm') and abs(bundle['height_cm']-single['height_cm'])>.5:return False
    if bundle.get('currency')!=single.get('currency') or not bundle.get('price') or not single.get('price') or bundle['price']<=single['price']:return False
    articles=[post_article(item) for item in (bundle,single)]
    return not (all(articles) and articles[0]!=articles[1])


def _without_dispatch(value):
    """Strip only route wording, keeping every product and accessory qualifier."""
    text=unicodedata.normalize('NFKC',value or '').casefold().replace('ё','е').replace('э','е')
    text=re.sub(r'\b(?:китайская|тайваньская)\s+поставка\b','',text)
    text=re.sub(r'\b(?:поставка|доставка|отправка|версия)\s+из\s+(?:китая|тайваня)\b','',text)
    text=re.sub(r'\b(?:поставка|версия)\s+с\s+маркировкой\s+18\+','',text)
    text=re.sub(r'\b(?:поставка|версия)\s+с\s+возможной\s+цензурой\b','',text)
    text=re.sub(r'\b(?:с\s+)?возможн\w*\s+цензур\w*\b','',text)
    return re.sub(r'\b(?:версия\s+)?18\+(?:\s+(?:ver\.?|version))?(?:\s+из\s+тайваня)?','',text)


def _dispatch_tokens(text):
    """Keep symbols that can distinguish editions, including A+ and A/B."""
    return tuple(re.findall(r'\w+|[+&/]|(?<=\w)-(?=\w)',text))


def _dispatch_label(value):
    return ' '.join(_dispatch_tokens(_without_dispatch(value)))


def _dispatch_evidence(offer):
    """Remove only complete payment notes that agree with this quote and route."""
    from local_extract import _money

    route=dispatch_origin(offer)
    country='китая' if route=='Китай' else 'тайваня'
    prefix=f'для поставки из {country} указана полная стоимость '
    retained=[]
    for sentence in re.split(r'(?<=[.!?])\s+|[\r\n]+',offer.get('evidence') or ''):
        note=sentence.strip().removesuffix('.').casefold().replace('ё','е')
        if note=='доплата по курсу на момент релиза':continue
        if offer.get('deposit') and note in ('депозит включен в стоимость',
                                              f'цена и депозит указаны для поставки из {country}'):continue
        if route=='Тайвань' and note=='ниже в посте повторно указана доставка из китая':continue
        if note.startswith(prefix):
            amount=note[len(prefix):]
            if len(amount)<=32 and _money(amount)==(offer.get('price'),offer.get('currency')):continue
        retained.append(sentence)
    return ' '.join(retained)


def _dispatch_details(offer):
    """Compare all residual evidence, including symbols in codes such as A+ and A/B."""
    from local_extract import _money

    def quote(match):
        amount,currency=_money(match['amount'])
        field='deposit' if match['deposit'] else 'price'
        if (amount,currency)==(offer.get(field),offer.get('currency')):return ''
        return match[0]

    details=[]
    for value in (_dispatch_evidence(offer),*(offer.get('tags') or [])):
        text=_without_dispatch(value)
        text=re.sub(r'\b(?:из\s+(?:китая|тайваня)|китай|тайвань)\b','',text)
        text=re.sub(r'(?:(?:(?P<deposit>\bдепозит)|\bцена)\s{0,3}[:=]?\s{0,3})?'
                    r'(?P<amount>\b\d[\d \u00a0\u202f]{0,14}(?:[.,]\d{1,2})?\s{0,3}(?:руб(?:лей|ля|ль)?\b|₽|rub\b))',
                    quote,text)
        words=_dispatch_tokens(text)
        if words:details.append(words)
    return sorted(details)


def parallel_routes(left,right):
    """A common publication quotes distinct known routes, even if the option labels match."""
    return any(a['url']==b['url'] and dispatch_origin(a) and dispatch_origin(b)
               and dispatch_origin(a)!=dispatch_origin(b) for a in left for b in right)


def dispatch_pair(left,right):
    """A common post can quote two shipping routes for one commercial edition."""
    if len(left)!=1 or len(right)!=1:return False
    a,b=left[0],right[0]
    if {dispatch_origin(a),dispatch_origin(b)}!={'Китай','Тайвань'}:return False
    if not a.get('source_fingerprint') or any(a.get(field)!=b.get(field) for field in
            ('source_fingerprint','url','vendor','scale','height_cm','currency','character','franchise','maker','jan')):return False
    if not all(a.get(field) for field in ('url','maker','character','vendor')) or not all(d.get('price') for d in (a,b)):return False
    if a.get('shop_id')!=b.get('shop_id') or a.get('condition')!=b.get('condition'):return False
    if a.get('production')!=b.get('production') or (a.get('preorder_bonus') or '')!=(b.get('preorder_bonus') or ''):return False
    if edition_checks.barcode(a)!=edition_checks.barcode(b):return False
    if post_article(a)!=post_article(b) or catalog_offer(a)!=catalog_offer(b):return False
    codes=set()
    for offer in (a,b):
        details=' '.join([offer.get('evidence') or '',offer.get('variant') or '',*(offer.get('tags') or [])])
        text=' '.join([offer.get('name') or '',details])
        codes.update(re.findall(r'(?i)\b(?:артикул|арт\.?|sku)\s*[:№#-]?\s*([a-zа-я0-9]+(?:[-/][a-zа-я0-9]+)*)',text.casefold()))
        if len(codes)>1:return False
        if re.search(r'(?i)\b(?:сменн\w*|дополнительн\w*|комплект\w*|набор\w*|deluxe|exclusive|bundle|bonus|extra|alternate|swappable)\b',text):return False
        if re.search(r'(?i)\b(?:с элементами 18\+|без цензуры|цензурирован\w*|цензурн\w*|нецензурн\w*)',text):return False
        if re.search(r'(?i)цензур',text) and dispatch_label(offer)!='Китай · возможна цензура':return False
        if re.search(r'(?i)\b(?:подставк\w*|плать\w*|одежд\w*|голов\w*|аксессуар\w*|цвет\w*|поз[аы]|outfit|dress|base|head|body|accessor\w*|color|colour)\b',details):return False
        # A shared post can mention several versions in both quotes.
        if re.search(r'(?i)\b(?:dlc|стандартн\w*|обычн\w*|эксклюзив\w*|делюкс\w*|расширен\w*|standard|regular|extended|верси[яи]|вариант\w*|edition|version|ver|type)\b',_without_dispatch(details)):return False
    if _dispatch_details(a)!=_dispatch_details(b):return False
    if any(d.get('identity_ambiguous') or d.get('source_superseded') for d in (a,b)):return False
    name=_dispatch_label(a.get('name'))
    models={_dispatch_label(d['model_family']) for d in (a,b) if d.get('model_family')}
    if len(models)>1 or (models and not all(d.get('model_family') for d in (a,b)) and models!={name}):return False
    return bool(norm(name) and name==_dispatch_label(b.get('name')) and _dispatch_label(a.get('variant'))==_dispatch_label(b.get('variant')))


def named_dispatch_release(item):
    """Without a franchise, require a specific release and both exact measurements."""
    scale=canonical_scale(item.get('scale') or '')
    if not re.fullmatch(r'1/[1-9][0-9]*',scale) or not item.get('height_cm'):return False
    if not all(norm(item.get(k) or '') for k in ('maker','character')):return False
    scale_markers=re.findall(r'(?<!\d)1\s*[/∶:⁄：]\s*\d+',item.get('name') or '')
    if any(canonical_scale(value)!=scale for value in scale_markers):return False
    def title(value):
        return norm(_dispatch_label(re.sub(r'(?<!\d)1\s*[/∶:⁄：]\s*\d+','',value or '')))
    name=title(item.get('name'))
    model=title(item.get('model_family'))
    if model and model!=name:return False
    generic={'figure','statue','figurine','фигурка','статуя','фигура','модель','версия'}
    return bool(set(name.split())-generic) and (bool(model) or name!=norm(item['character']))


def propose(a,b,groups):
    evidence=im.pair_evidence(a,b)
    if not evidence:return dict(decision='uncertain',rule='insufficient',reason='Нет независимых общих признаков.')
    left,right=a.offers,b.offers
    if evidence['photos']>=2 and dispatch_pair(left,right):
        return dict(decision='same',rule='seller-dispatch',reason='Общая публикация и модель. Продавец указал разные цены для отправки из Китая и Тайваня.')
    if evidence['same_url'] and parallel_routes(left,right):
        return dict(decision='uncertain',rule='dispatch-review',reason='Для разных маршрутов одной публикации нужно подтвердить одинаковую комплектацию.')
    sku_sets=[{sku for d in offers if (sku:=catalog_offer(d))} for offers in (left,right)]
    if any(len(skus)>1 for skus in sku_sets):
        return dict(decision='uncertain',rule='mixed-card',reason='В одной карточке несколько артикулов сайта.')
    shops={d.get('shop_id') for d in left+right}
    same_shop=len(shops)==1 and None not in shops
    hard={'Производитель различается','Имя персонажа различается','Проверить перевод тайтла','Неполные сведения о персонаже или тайтле','JAN различается'}
    conflicts=hard.intersection(evidence['warnings'])
    bundle_sides=[all(explicit_figure_bundle(d) for d in offers) for offers in (left,right)]
    same_parent=(same_shop and all(len(skus)==1 for skus in sku_sets) and root(next(iter(sku_sets[0])))==root(next(iter(sku_sets[1]))) and sku_sets[0]!=sku_sets[1])
    if evidence['same_url'] and evidence['photos'] and bundle_sides[0]!=bundle_sides[1]:
        bundle,single=(left,right) if bundle_sides[0] else (right,left)
        if all(bundle_contains_single(x,y) for x in bundle for y in single):
            return dict(decision='variants',rule='explicit-multi-character-bundle',reason='Одна публикация явно предлагает комплект нескольких персонажей и отдельную фигурку, входящую в комплект.')
    if evidence['same_url'] and evidence['photos'] and not any(bundle_sides) and len(left)==len(right)==1 and not im.same_character(left[0],right[0]):
        # Two independently sold characters belong in one family when the same
        # commercial post explicitly offers a set containing both of them.
        bundles=[offer for group in groups.values() for offer in group.offers
                 if bundle_contains_single(offer,left[0]) and bundle_contains_single(offer,right[0])]
        if len(bundles)==1:
            return dict(decision='variants',rule='explicit-bundle-siblings',reason='Оба персонажа отдельно продаются в одной публикации, где явно предложен и комплект с ними.')
    if bundle_sides[0]!=bundle_sides[1] and (same_parent or evidence['same_url']) and evidence['photos'] and not conflicts and all(im.same_character(x,y) for x in left for y in right):
        return dict(decision='variants',rule='explicit-figure-bundle',reason='В одном товарном предложении явно продаются набор из нескольких фигурок и отдельная версия.')
    if conflicts:return dict(decision='uncertain',rule='identity-conflict',reason='; '.join(sorted(conflicts)))
    if not same_shop:
        if not evidence['warnings'] and (evidence['jan'] or (evidence['exact_name'] and evidence['trusted']>=3)):
            return dict(decision='same',rule='cross-seller-exact-model',reason='Независимые предложения разных магазинов подтверждаются JAN или одинаковыми точными параметрами и привязанными кадрами.')
        smaller=min(len(im.unique_frames(a.trusted)),len(im.unique_frames(b.trusted)))
        if (evidence['trusted']>=5 and smaller and evidence['trusted']/smaller>=.9
            and set(evidence['warnings'])<={'Комплектация различается или не указана'}
            and all(compatible_details(x,y) and commercial_option(x)==commercial_option(y) for x in left for y in right)):
            return dict(decision='same',rule='cross-seller-full-gallery',reason='Совпадает практически вся независимо привязанная галерея у разных продавцов, производитель и параметры модели согласуются.')
        return dict(decision='uncertain',rule='other-sellers',reason='Сравнение разных магазинов требует самостоятельной проверки.')
    sites=[d for d in left+right if catalog_offer(d)]
    cross_pairs=[(site,post) for side,other in ((left,right),(right,left)) for site in side for post in other
                 if catalog_offer(site) and urlsplit(post['url']).hostname in ('t.me','vk.ru','vk.com')]
    matched=[(site,post) for site,post in cross_pairs if post_article(post) and root(post_article(post))==root(catalog_offer(site))]
    multi_character=any(re.search(r'[,＋+]|(?<!\d)/(?!\d)|\s(?:&|и|and)\s',unescape(d.get('name','')).split(' от ',1)[0]) for d in sites if '-' in catalog_offer(d))
    if any(post_article(post) and root(post_article(post))!=root(catalog_offer(site)) for site,post in cross_pairs):
        return dict(decision='uncertain',rule='article-conflict',reason='Артикул публикации относится к другой позиции каталога.')
    if sku_sets[0] and sku_sets[1] and root(next(iter(sku_sets[0])))==root(next(iter(sku_sets[1]))) and sku_sets[0]!=sku_sets[1]:
        if multi_character:
            return dict(decision='uncertain',rule='multi-character-catalog',reason='В общем названии несколько персонажей. Нужно проверить отдельные фигурки и комплект из нескольких фигурок.')
        one,two=commercial_option(left[0]),commercial_option(right[0])
        if one and two and one!=two:return dict(decision='variants',rule='catalog-options',reason='Один родительский артикул, разные явные комплектации.')
        if evidence['trusted']>=3:return dict(decision='variants',rule='catalog-options-photos',reason='Разные дочерние артикулы одного товара, совпадают привязанные изображения и сведения о модели.')
        return dict(decision='uncertain',rule='catalog-options-review',reason='Разные позиции одного родительского артикула; уточнить модели.')
    for site,post in matched:
        if multi_character and post_article(post)!=catalog_offer(site):
            return dict(decision='uncertain',rule='multi-character-catalog',reason='Общий артикул нескольких персонажей требует проверки конкретной фигурки.')
        one,two=commercial_option(site),commercial_option(post)
        if one and two and one!=two:
            return dict(decision='variants',rule='article-options',reason='Тот же родительский артикул, в публикации указана другая комплектация.')
    if any('-' in post_article(post) and post_article(post)!=catalog_offer(site) for site,post in matched):
        return dict(decision='uncertain',rule='article-option-conflict',reason='В публикации указан другой полный артикул комплектации.')
    left_options={commercial_option(d) for d in left};right_options={commercial_option(d) for d in right}
    if evidence['same_url'] and len(left_options)==len(right_options)==1 and left_options!=right_options and all(option.startswith('named:') for option in left_options|right_options):
        return dict(decision='variants',rule='same-post-named-options',reason='Одна публикация продавца, отдельно названы стандартная и расширенная комплектации.')
    smaller=min(len(im.unique_frames(a.trusted)),len(im.unique_frames(b.trusted)))
    cross_source=bool(cross_pairs and bool(sku_sets[0])!=bool(sku_sets[1]) and not multi_character)
    item_pairs=[(site,post) for site,post in cross_pairs if '-' not in catalog_offer(site)]
    if cross_source and set(evidence['warnings'])=={'Высота различается'} and smaller and evidence['trusted']>=5 and evidence['trusted']/smaller>=.8:
        if all(site.get('height_cm') and post.get('height_cm') and abs(site['height_cm']-post['height_cm'])<=1 and similar_price(site,post,.05) for site,post in item_pairs) and item_pairs:
            return dict(decision='same',rule='height-tolerance-photos',reason='Почти вся галерея совпадает, расхождение высоты не более 1 см, цена и остальные признаки согласуются.')
    if evidence['warnings']:
        return dict(decision='uncertain',rule='conflict',reason='; '.join(evidence['warnings']))
    for site,post in matched:
        sku=catalog_offer(site)
        if not compatible_details(site,post):continue
        if '-' not in sku or post_article(post)==sku:
            return dict(decision='same',rule='exact-article',reason='Артикул в публикации совпадает с карточкой сайта.')
        siblings={catalog_offer(d) for group in groups.values() for d in group.offers
                  if d.get('shop_id')==site.get('shop_id') and root(catalog_offer(d))==root(sku) and compatible_details(d,post)}
        explicit=bool(commercial_option(site) and commercial_option(site)==commercial_option(post))
        dimensions=bool(site.get('scale') and post.get('scale') and site.get('height_cm') and post.get('height_cm'))
        if siblings=={sku} and (explicit or dimensions):
            return dict(decision='same',rule='article-unique-option',reason='Артикул и параметры однозначно указывают на одну комплектацию сайта.')
    if cross_source and evidence['trusted']>=3 and smaller and evidence['trusted']/smaller>=.5:
        return dict(decision='same',rule='seller-cross-source-photos',reason=f"Один продавец, совпали {evidence['trusted']} привязанных кадров из {smaller} меньшей галереи.")
    if not sites and evidence['trusted']>=3 and smaller and evidence['trusted']/smaller>=.5 and any(social_source(x) and social_source(y) and social_source(x)!=social_source(y) for x in left for y in right):
        return dict(decision='same',rule='seller-social-cross-source-photos',reason='Один магазин, публикации VK и Telegram совпадают по привязанным кадрам и параметрам модели.')
    if cross_source and evidence['trusted']>=1 and item_pairs and all(equal_dimensions(site,post) and similar_price(site,post,0) and not commercial_option(site) and not commercial_option(post) for site,post in item_pairs):
        ambiguous=any(group.key not in (a.key,b.key) and any(catalog_offer(other) and other.get('shop_id') in shops and im.same_character(site,other) and families.producer_identity(site)==families.producer_identity(other) and equal_dimensions(site,other) for site in sites for other in group.offers) for group in groups.values())
        if not ambiguous:
            return dict(decision='same',rule='one-photo-exact-specification',reason='Один привязанный кадр, равные масштаб, высота и цена; альтернативная позиция магазина с теми же параметрами не найдена.')
    return dict(decision='uncertain',rule='insufficient',reason='Недостаточно привязанных кадров или точного артикула.')
