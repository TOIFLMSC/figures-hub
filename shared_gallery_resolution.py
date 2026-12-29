"""Determine whether an original shared album belongs to one verified product family."""
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
from pathlib import Path
import json
import re
import sqlite3
import time

import albums
from domain import compatible_title, digest, norm, now, preorder_bonus
import edition_checks
import families
import identity_merge
import duplicate_review_pilot as pilot
import nsfw_policy
import nsfw_shadow
import review_media
import sale_policy
import storage
import nsfw_visual_learning as visual
import duplicate_review_queue as queue


def same_model_entities(items):
    items=list(items)
    if not items:return False
    def comparable_title(a,b):
        if not a or not b:return True
        compact=lambda value:{norm(part).replace(' ','') for part in value.split(' / ') if norm(part)}
        return compatible_title(a,b) or bool(compact(a)&compact(b))
    if any(not item.get('character') or not families.producer_identity(item) for item in items):return False
    return all(identity_merge.same_character(a,b) and families.producer_identity(a)==families.producer_identity(b)
               and comparable_title(a.get('franchise'),b.get('franchise')) for a,b in combinations(items,2))


def base_title(item):
    title=item.get('model_family') or item.get('name') or ''
    suffix=families.version_suffix(title)
    if suffix:title=title[:suffix.start()]
    # Explicit version delimiters and scale differences preserve the underlying title.
    title=re.split(r'\s*[-—·]\s+(?=(?:верси[яи]|вариант|комплект|набор|standard|regular|deluxe|exclusive|bonus|cast-off|обычн\w*|стандартн\w*|расширенн\w*|бонусн\w*|эксклюзивн\w*|цветн\w*|монохромн\w*)\b)',title,flags=re.I)[0]
    title=re.sub(r'(?<!\d)1\s*[/：:]\s*\d+(?:\.\d+)?','',title)
    return norm(title)


def clearly_distinct_options(items):
    options={(families.option(item),item.get('scale') or '') for item in items}
    if len(options)!=len(items):return False
    scales={item.get('scale') for item in items if item.get('scale')}
    explicit=all(families.option(item) or item.get('scale') for item in items)
    return explicit and (len(scales)>1 or all(families.option(item).startswith('code:') for item in items) or any(re.search(r'(?i)standard|regular|deluxe|exclusive|bonus|обычн|стандарт|расшир|бонус|сменн|дополнитель|набор|комплект|цветн|монохром',str(item.get('variant') or '')+' '+item.get('name','')) for item in items))


def conflicting_product_codes(items):
    articles=set()
    for item in items:
        evidence=' '.join([item.get('evidence') or '',*(item.get('tags') or [])])
        articles.update(re.findall(r'(?i)\b(?:артикул|арт\.?|sku)\s*[:№#-]?\s*([a-zа-я0-9]+(?:[-/][a-zа-я0-9]+)*)',evidence.casefold()))
    return len(articles)>1 or len({code for item in items if (code:=edition_checks.barcode(item))})>1


def paid_appearance_options(items,labels):
    """Recognize complementary paid variants without treating a store gift as an edition."""
    if len(items)!=2 or not all(d.get('price') and d.get('status') in sale_policy.LIVE for d in items):
        return False
    if not all(d.get('photo_scope')=='shared' and d.get('model_family') for d in items):return False
    if any(items[0].get(k)!=items[1].get(k) for k in ('scale','height_cm','currency','maker','character','franchise','status')):
        return False
    if not items[0].get('height_cm') and not items[0].get('scale'):return False
    for item,label in zip(items,labels,strict=True):
        name=norm(re.sub(r'(?<!\d)1\s*[/：:]\s*\d+(?:\.\d+)?','',item.get('name') or ''))
        title=base_title(item)
        if name==title:continue
        if not name.startswith(title+' '):return False
        suffix=name[len(title):].strip().removeprefix('версия ').removesuffix(' версия')
        if suffix==label or (label=='фигурка с гобеленом' and suffix=='с гобеленом'):continue
        if label.endswith('ые глаза'):
            form=label.removesuffix('ые глаза')+'ыми глазами'
            if suffix in ('с '+form,'со '+form):continue
        if label=='глаза декали' and suffix=='с глазами декалями':continue
        if label.endswith(' волосы') and suffix in ('альтернативная расцветка','оригинальная расцветка'):continue
        if label.endswith(' платье'):
            form=label.removesuffix(' платье').removesuffix('е')+'м платье'
            if suffix=='в '+form:continue
        return False
    normalized={label.replace('ё','е') for label in labels}
    if len(normalized)!=2:return False
    if normalized in ({'с открыткой','без открытки'},{'фигурка','фигурка с гобеленом'}):
        extra='с открыткой' if 'с открыткой' in labels else 'фигурка с гобеленом'
        prices={label:item['price'] for label,item in zip(labels,items,strict=True)}
        return prices[extra]>min(prices.values())
    if normalized in ({'без связывания','со связанными руками'},{'с челкой','без челки'},
                      {'стеклянные глаза','глаза декали'},{'открытые глаза','закрытые глаза'},
                      {'босая','в чулках'},{'с подсветкой','без подсветки'},
                      {'tf edition','simple edition'},{'transparent','electroplating'}):
        return True
    colors=r'(?:черн|красн|син|голуб|фиолетов|светл|темн|сер|бел|розов|зелен|желт)(?:ое|ее|ый|ая|ие|ые|ой)'
    return any(all(re.fullmatch(colors+' '+attribute,label) for label in normalized)
               for attribute in ('платье','наряд','волосы','накидка','облик'))


def complete_character_set(items):
    """Require a complete, separately priced set with one unique character per single."""
    bundles=[d for d in items if pilot.explicit_figure_bundle(d)]
    if len(bundles)!=1 or len(items) not in (3,4):return False
    bundle=bundles[0]
    singles=[d for d in items if d is not bundle]
    label=' '.join([bundle.get('name',''),bundle.get('variant') or ''])
    counts=re.findall(r'(?i)\b(?:набор|комплект|set|bundle)\s+(?:из\s+|of\s+)?(двух|тр[её]х|2|3|two|three)\b',label)
    if any((2 if count.casefold() in ('двух','two','2') else 3)!=len(singles) for count in counts):return False
    if re.search(r'(?i)\bпарный набор\b',label) and len(singles)!=2:return False
    if any(identity_merge.same_character(a,b) for a,b in combinations(singles,2)):return False
    if any(len({d.get(field) for d in items if d.get(field)})>1
           for field in ('currency','scale','shop_id','vendor')):return False
    if bundle.get('height_cm') and any(d.get('height_cm') and d['height_cm']!=bundle['height_cm'] for d in singles):return False
    parts=re.split(r'\s*,\s*|\s+(?:&|и|and)\s+',bundle['character'],flags=re.I)
    return (len(parts)==len(singles) and all(pilot.bundle_contains_single(bundle,d) for d in singles)
            and all(sum(identity_merge.same_character(dict(character=part),d) for d in singles)==1 for part in parts))


def verified_source_options(items):
    """One sale with paid versions, or a complete set with its individual statues."""
    if not items or not items[0].get('source_fingerprint'):
        return False
    if any((d.get('url'),d.get('source_fingerprint')) != (items[0].get('url'),items[0]['source_fingerprint']) for d in items):
        return False
    titles={base_title(d) for d in items}
    labels=[norm(d.get('variant') or '') for d in items]
    if len(items)>1 and conflicting_product_codes(items):return False
    if any(re.search(r'\b(?:бонус за предзаказ|подарок от продавца|pre order bonus|preorder bonus)\b',label) for label in labels):
        return False
    if any(label in ('с открыткой','фигурка с гобеленом') for label in labels) and any(preorder_bonus(d) for d in items):
        return False
    if any(re.search(r'\b(?:китай\w*|тайван\w*|доставк\w*|продавц\w*|магазин\w*|shipping|taiwan|china|preorder)\b',v) for v in labels):
        return False
    if complete_character_set(items):return True
    if len({d.get('scale') for d in items if d.get('scale')})<=1 and len({d.get('height_cm') for d in items if d.get('height_cm')})>1:
        return False
    if same_model_entities(items) and len(titles)==1 and '' not in titles:
        if len(items)==1 or clearly_distinct_options(items):
            return True
    # Require independent commercial terms for the additional cases. A seller
    # gift or a shipping route alone cannot define a different configuration.
    if not all(d.get('price') and d.get('currency') for d in items):
        return False
    if any(len({d.get(field) for d in items if d.get(field)})>1
           for field in ('currency','scale','height_cm','shop_id','vendor')):
        return False
    if not same_model_entities(items) or len(titles)!=1 or '' in titles or not all(d.get('model_family') for d in items):
        return False
    options=[families.option(d) for d in items]
    if len(set(options))!=len(items) or not all(d.get('variant') for d in items):
        return False
    if paid_appearance_options(items,labels):return True
    return all(re.search(r'\b(?:[abcабвс]|чул\w*|колгот\w*|гольф\w*|ног\w*|кож\w*|бель\w*|купальник\w*|костюм\w*|пеньюар\w*|подставк\w*|лиц\w*|гобелен\w*|шикиши|верси\w*|цвет\w*|рубашк\w*|shirt|leg|legs|pantyhose|stocking\w*|base|black|white|red|blue|ver|version)\b',v) for v in labels)


def coded_article_set(items):
    """Three independently priced rows, one exact seller article and explicit A + B."""
    if len(items)!=3 or any(not d.get('price') or not d.get('deposit') or not d.get('scale')
          or not d.get('source_fingerprint') or not d.get('shop_id') or not d.get('franchise')
          or not d.get('maker') or d.get('photo_scope')!='shared'
          or d.get('status') not in sale_policy.LIVE or not 0<d['deposit']<=d['price'] for d in items):return None
    codes={pilot.post_article(d) for d in items}
    if len(codes)!=1 or not next(iter(codes)) or conflicting_product_codes(items):return None
    roles={}
    for d in items:
        label=d.get('variant') or ''
        if (re.fullmatch(r'Двойной комплект, версии A и B',label,re.I)
                or re.fullmatch(r'Набор из двух экшн-фигурок, .+ в версии A и .+ в версии B',label,re.I)):
            role='pair'
        else:
            m=re.fullmatch(r'Версия ([AB]), .+',label,re.I)
            if not m or not d['name'].casefold().endswith('— версия '+m[1].lower()):return None
            role=m[1].upper()
        roles[role]=d
    if set(roles)!={'A','B','pair'}:return None
    named=re.fullmatch(r'Набор из двух экшн-фигурок, (.+) в версии A и (.+) в версии B',roles['pair']['variant'],re.I)
    if named:
        for role,name in zip(('A','B'),named.groups()):
            aliases={norm(re.sub(r'\s*\([^()]+\)$','',part)) for part in roles[role]['character'].split(' / ')}
            if not norm(name) or norm(name) not in aliases:return None
    if roles['pair']['price']>roles['A']['price']+roles['B']['price']:return None
    probe=[roles['A'],roles['B'],dict(roles['pair'],variant='Парный набор')]
    if complete_character_set(probe) and verified_source_options(probe):return roles['pair']


def _consistent_scale(d):
    scales=re.findall(r'(?<!\d)1\s*[/：:]\s*(\d+(?:\.\d+)?)',d.get('name') or '')
    return all(pilot.canonical_scale('1/'+v)==pilot.canonical_scale(d.get('scale') or '') for v in scales)


def priced_matrix(items):
    """Single listing with an explicit model title and independent paid choices."""
    from domain import dispatch_origin
    if not same_model_entities(items) or not items[0].get('model_family'):return False
    if any(len({d.get(k) for d in items})!=1 for k in ('model_family','character','scale','date')):return False
    if any(dispatch_origin(d) or not d.get('variant') or not _consistent_scale(d) for d in items):return False
    by_label={norm(d['variant']):d for d in items}
    if len(by_label)!=len(items):return False
    suffix={}
    for label,d in by_label.items():
        head,_,tail=d['name'].partition(' — ')
        if base_title(dict(name=head))!=base_title(d) or not tail:return False
        suffix[label]=norm(tail)
    if set(by_label)=={'фигурка с мерчом','фигурка без мерча'}:
        with_merch,plain=by_label['фигурка с мерчом'],by_label['фигурка без мерча']
        return (suffix=={'фигурка с мерчом':'с мерчом','фигурка без мерча':'фигурка'}
                and bool(plain.get('scale')) and plain.get('height_cm')==with_merch.get('height_cm')
                and with_merch['price']>plain['price'])
    if len(items)==3 and all(suffix[k]==k for k in by_label) and items[0].get('scale'):
        for d in items:
            match=re.fullmatch(r'([a-z]+) \+ ([a-z]+) Set',d['variant'],re.I)
            if match:
                parts={norm(name)+' form' for name in match.groups()}
                if len(parts)!=2 or parts!=by_label.keys()-{norm(d['variant'])}:return False
                prices=[by_label[k]['price'] for k in parts]
                return max(prices)<d['price']<=sum(prices)
    heights={d.get('height_cm') for d in items}
    if len(heights)==2 and all(heights) and len(items)==2:
        codes=set()
        for label,d in by_label.items():
            height=str(d['height_cm']).removesuffix('.0')
            m=re.fullmatch(r'(?:версия )?([ab]) (?:рост )?(\d+) см',label)
            if not m or m[2]!=height or suffix[label] not in (m[1],f'версия {m[1]} {height} см'):break
            codes.add(m[1])
        if codes=={'a','b'} and len({d['price'] for d in items})==2:return True
    articles={pilot.post_article(d) for d in items}
    if len(articles)!=1 or not next(iter(articles)) or not items[0].get('scale'):return False
    if any(not d.get('deposit') or d['deposit']>d['price'] for d in items):return False
    if set(suffix.values())=={'упрощенная версия','расширенная версия'} and len(items)==2:
        ascending=sorted(items,key=lambda d:d['price'])
        return (all(norm(d['variant']).startswith(tier+' версия ') for d,tier in
                    zip(ascending,['упрощенная','расширенная']))
                and all(k.startswith(v+' ') for k,v in suffix.items()) and ascending[0]['price']<ascending[1]['price'])
    if len(items)==4 and len(heights)==2 and all(heights):
        roles=set()
        for label,tail in suffix.items():
            m=re.fullmatch(r'(высокая|низкая) версия (белая|черная) одежда',tail)
            if not m:return False
            base='высокая' if m[1]=='высокая' else 'простая'
            if label!=f'{tail} две головы и {base} база':return False
            if (by_label[label]['height_cm']==max(heights))!=(m[1]=='высокая'):return False
            roles.add(m.groups())
        return len(roles)==4
    return False


def roster_format(items):
    labels=[norm(d.get('variant') or '') for d in items]
    return (len(items)==3 and any(label=='парный набор' and ' & ' in d.get('name','')
                                   and ' — ' not in d['name'] and not re.search(r'\b1\s*[/：:]\s*\d',d['name'])
                                   for d,label in zip(items,labels))
            or any(re.fullmatch(r'набор из (?:двух|трех|четырех|пяти|шести) персонажей',label) for label in labels))


def named_roster(items):
    """One explicit set plus a separate priced line for every named member."""
    from domain import dispatch_origin
    counts={2:'двух',3:'трех',4:'четырех',5:'пяти',6:'шести'}
    count=len(items)-1
    if count not in counts:return False
    if any(not items[0].get(k) or len({d.get(k) for d in items})!=1 for k in
           ('url','source_fingerprint','maker','vendor','scale','currency','status')):return False
    # Raw feed rows can lack a shop ID. Materialization resolves it from the channel.
    if any(len({d.get(k) for d in items})!=1 for k in ('shop_id','franchise','date','source_photo_count')):return False
    if any(d.get('photo_scope')!='shared' or d.get('status') not in sale_policy.LIVE
           or not d.get('price') or d['price']<=0 or not 0<=(d.get('deposit') or 0)<=d['price']
           or not d.get('character') or not d.get('name') or dispatch_origin(d) or preorder_bonus(d)
           or not _consistent_scale(d) for d in items):return False
    if conflicting_product_codes(items):return False
    word=counts[count]
    bundles=[d for d in items if norm(d.get('variant') or '')==f'набор из {word} персонажей'
             or count==2 and norm(d.get('variant') or '')=='парный набор']
    if len(bundles)!=1:return False
    bundle=bundles[0];singles=[d for d in items if d is not bundle]
    names=[s.strip() for s in bundle['character'].split(',')]
    if len(names)!=count or len({norm(s) for s in names})!=count:return False
    if any(not re.fullmatch(r'[^\W\d_][\w -]{2,60}',s) for s in names):return False
    if {d['character'] for d in singles}!=set(names):return False
    if not max(d['price'] for d in singles)<bundle['price']<=sum(d['price'] for d in singles):return False
    if count==2 and bundle['name']==' & '.join(names):
        return (norm(bundle['variant'])=='парный набор' and
                all(d['name']==d['character'] and norm(d.get('variant') or '')=='отдельная статуя'
                    for d in singles))
    article=pilot.post_article(bundle)
    if not article or not bundle.get('franchise') or any(pilot.post_article(d)!=article for d in singles):return False
    return (bundle['name']==f"{bundle['franchise']} — {', '.join(names)} (набор из {word})"
            and norm(bundle['variant'])==f'набор из {word} персонажей'
            and all(d['name']==f"{d['character']} {d['scale']}" and not d.get('variant') for d in singles))


def explicit_package_rows(items):
    """Recognise complete paid pairs in one source, before gallery preflight."""
    from domain import dispatch_origin
    if len(items)!=2 or conflicting_product_codes(items):return False
    if any(not items[0].get(k) or items[0].get(k)!=items[1].get(k)
           for k in ('url','source_fingerprint','maker','scale','currency','status','vendor','source_photo_count')):return False
    if any(items[0].get(k)!=items[1].get(k)
           for k in ('character','franchise','shop_id','height_cm','date','model_family')):return False
    if any(not d.get('name') or d.get('photo_scope')!='shared' or d['status'] not in sale_policy.LIVE
           or not d.get('price') or not 0<=(d.get('deposit') or 0)<d['price']
           or dispatch_origin(d) or preorder_bonus(d) or not _consistent_scale(d) for d in items):return False
    basic,extra=sorted(items,key=lambda d:d['price'])
    if not basic['price']<extra['price']:return False
    labels=basic.get('variant'),extra.get('variant')
    title=basic.get('model_family')
    if title and basic.get('height_cm'):
        if labels==('Standard Ver.','Deluxe Ver.'):
            return all(d['name']==f"{title} {d['scale']} — {d['variant']}" for d in items)
        if labels==('Фигурка без гобелена','Комплект с гобеленом'):
            return basic['name']==title and extra['name']==title+' — с гобеленом'
    if labels not in (('Одна фигурка','Парный набор'),('Одиночная фигурка','Парный набор')):return False
    if not basic.get('character') or extra['price']>2*basic['price']:return False
    prefix=basic['character']+' '+basic['scale']
    return (basic['name']==prefix+' — одиночная фигурка' and extra['name']==prefix+' — парный набор'
            and (not title or title in (prefix,basic['character'])))


def pending_options(items):
    """Additional single-post formats for complete gallery review only."""
    if any(d.get('scale') and not _consistent_scale(d) for d in items):return False
    for d in items:
        for label in (d.get('variant') or '',(d.get('name') or '').partition(' — ')[2]):
            m=re.fullmatch(r'(?:версия )?([ab]) (?:рост )?(\d+) см',norm(label))
            if m and d.get('height_cm') and d['height_cm']!=int(m[2]):return False
    tiers={norm(d.get('variant') or '').split(' версия')[0]:d.get('price') for d in items}
    if (len(items)==2 and set(tiers)=={'упрощенная','расширенная'}
            and (not all(tiers.values()) or tiers['упрощенная']>=tiers['расширенная'])):return False
    if roster_format(items):return named_roster(items)
    if verified_source_options(items):return True
    if explicit_package_rows(items):return True
    if not 2<=len(items)<=4 or conflicting_product_codes(items):return False
    if any(not items[0].get(k) or len({d.get(k) for d in items})!=1
           for k in ('maker','franchise','vendor','url','source_fingerprint','currency','status')):return False
    if any(d.get('photo_scope')!='shared' or not d.get('price') or d['price']<=0
           or d['status'] not in sale_policy.LIVE or preorder_bonus(d)
           or re.search(r'(?i)достав|поставк|тайван|кита[йя]|shipping|taiwan|china|подар|предзаказ|preorder|бонус',
                        d.get('variant') or '') for d in items):return False
    if len({d.get('shop_id') for d in items})!=1:return False
    if priced_matrix(items):return True
    if len(items)==3:
        # Normalize only the bundle predicate. Preserve the full original terms everywhere else.
        for i,d in enumerate(items):
            label=norm(d.get('variant') or '')
            if (label in {'парный комплект','парный набор с общей подставкой'}
                    or re.fullmatch(r'версия c обе фигурки(?: с .+)?',label)
                    or label.startswith('набор из ') and ' и ' in label and ' + ' in d.get('name','')
                    and not re.search(r'\b(?:тр[её]х|3|четыр[её]х|4)\b',label)):
                probe=[dict(x,variant='Парный набор') if j==i else x for j,x in enumerate(items)]
                if complete_character_set(probe):return True
    if not same_model_entities(items) or not items[0].get('scale') or any(
            len({d.get(k) for d in items})!=1 for k in ('scale','height_cm','model_family')):return False
    codes=set()
    for d in items:
        title=base_title(d)
        if not d.get('model_family'):return False
        match=re.fullmatch(r'(.+?)\s+—\s+(?:version\s+)?([A-D])(?:\s+.*)?',d.get('name',''),re.I)
        if not title or not match or norm(match[1])!=title:return False
        if any(scale!=d['scale'] for scale in re.findall(r'(?<!\d)1/\d+',d['name'])):return False
        code=match[2].upper()
        label=re.fullmatch(r'(?:(\d+\.\d+),\s*)?([A-D])(?:,\s*.+)?',d.get('variant') or '',re.I)
        if not label or label[2].upper()!=code or label[1] and not title.endswith(' '+norm(label[1])):return False
        codes.add(code)
    return len(codes)==len(items)


def single_gallery_evidence(c, offers, related):
    """Fingerprint aliases of one paid edition, including the exact source version."""
    items = [entry['item'] for entry in offers]
    if len(items) < 2 or len({entry['variant'] for entry in offers}) != 1:
        return None
    if any(not entry.get('files') or entry.get('manual') for entry in offers):
        return None
    if any(not sale_policy.supported(item) or item.get('identity_ambiguous') or item.get('source_superseded')
           for item in items):
        return None
    fields = ('shop_id','date','price','deposit','currency','height_cm','scale')
    first = items[0]
    if not all(first.get(field) for field in fields) or any(
            any(item.get(field) != first[field] for field in fields)
            or families.producer_identity(item)!=families.producer_identity(first) for item in items):
        return None
    if any(nsfw_policy.identity(item) not in {nsfw_policy.identity(d) for d in items} for item in related):
        return None
    return digest(*sorted(digest(entry['item']['lot'],entry['edition'],entry['variant'],
                                 nsfw_policy.model_signature(c,entry['item']),
                                 json.dumps(entry['item'],sort_keys=True,ensure_ascii=False),
                                 *sorted(entry['files'])) for entry in offers))


def bust_and_statues(first,second):
    """Only split homogeneous busts from a different character's statue line."""
    def description(item):
        return ' '.join(item.get(field) or '' for field in ('name','variant','evidence','model_family'))
    def bust(item):
        return bool(re.search(r'\b(?:бюст\w*|busts?)\b',description(item),re.I))
    if not first or not second or any(not d.get('character') or not d.get('variant') or not d.get('model_family')
                                     for d in first+second):return False
    if all(bust(d) for d in second):
        first,second=second,first
    if not all(bust(d) for d in first) or any(bust(d) for d in second):return False
    def statue(item):
        return re.search(r'\b(?:стату(?:я|и|ю|е|й|ям|ями|ях|ей)|statues?)\b',description(item),re.I)
    if any(statue(d) for d in first) or not any(statue(d) for d in second):return False
    # Individual hair variants can be identified by the set naming both variants.
    set_labels=[norm(d['variant']) for d in second if statue(d)]
    for item in second:
        if statue(item):continue
        hair=re.fullmatch(r'(короткие|длинные) волосы',norm(item['variant']))
        if not hair or not any(hair[1] in label and 'волосы' in label for label in set_labels):return False
    if identity_merge.same_character(first[0],second[0]):return False
    for group,other in ((first,second),(second,first)):
        names=set(norm(other[0]['character']).split()+norm(other[0]['model_family']).split())-{'бюст','bust'}
        for item in group:
            if names.intersection(norm(description(item)).split()):return False
    return all(len({d['character'] for d in group})==len({d['model_family'] for d in group})==1
               for group in (first,second))


def reviewed_revisions(c,offers,related):
    """Bind reviewed duplicate imports to the exact original gallery and source versions."""
    items=[entry['item'] for entry in offers]
    versions={review_media.feed_version(c,item) for item in [*items,*related]}
    if len(versions)!=1 or not next(iter(versions)):return ''
    galleries={tuple(sorted(entry['files'])) for entry in offers}
    if len(galleries)!=1 or not next(iter(galleries)):return ''
    if len({item.get('shop_id') for item in items})!=1 or not items[0].get('shop_id'):return ''
    if {nsfw_policy.identity(item) for item in related}-{nsfw_policy.identity(item) for item in items}:return ''
    proof=sorted(digest(entry['item']['lot'],entry['edition'],entry['variant'],
                        nsfw_policy.model_signature(c,entry['item']),entry['item'].get('source_fingerprint'),
                        json.dumps(entry['item'],sort_keys=True,ensure_ascii=False),
                        entry.get('manual'),storage.meta(c,'photo-assignment:'+entry['item']['lot'],[]),
                        *sorted(entry['files'])) for entry in offers)
    return digest(*proof,*sorted(versions),*sorted(json.dumps(d,sort_keys=True,ensure_ascii=False) for d in related))


def source_scope(c,source,offers,related,owner):
    """Return an evidence-bound scope. A post by itself does not establish a shared model."""
    if owner.get('outside_interest'):return 'outside-interest',None
    if owner.get('grouping')=='distinct':return 'separate-models',None
    if not offers:return 'no-listings',None
    # The old shop landing-page URL is not a product publication.
    if not (albums.POST.fullmatch(source) or re.fullmatch(r'https://vk\.(?:ru|com)/wall-?\d+_\d+',source) or '/catalog/' in source):return 'non-product-source',None
    family_ids={entry['family'] for entry in offers};items=[entry['item'] for entry in offers]
    listing_keys={nsfw_policy.identity(item) for item in items}
    all_items={nsfw_policy.identity(item):item for item in [*items,*related]}
    fingerprints={item.get('source_fingerprint') for item in [*items,*related] if item.get('source_fingerprint')}
    revision=owner.get('reviewed_revisions')
    if revision or len(fingerprints)>1:
        if (not revision or owner.get('grouping')!='variants' or len(family_ids)!=1
                or revision!=reviewed_revisions(c,offers,related)):
            return 'changed-source',None
    if len(family_ids)==1:
        family=next(iter(family_ids))
        if len(all_items)==1:
            if owner.get('grouping')=='individual' or all(not item.get('photo_scope') for item in items):return 'individual',family
            if len(offers)==2:
                import dispatch_routes
                if dispatch_routes.single_gallery(c,source,offers,related):return 'family-gallery',family
            return 'single-requires-attribution',None
        # A manually approved multi-character set may legitimately share a family gallery.
        versions={v for item in [*items,*related] if (v:=review_media.feed_version(c,item))}
        if owner.get('grouping')=='variants' and family in owner.get('families',[]) and set(owner.get('listings',[]))=={item['lot'] for item in items} and fingerprints and set(owner.get('fingerprints',[]))==fingerprints and set(owner.get('feed_versions',[]))==versions:
            return 'family-gallery',family
        proof=storage.meta(c,'verified-single-gallery:'+digest(source),{})
        if (proof and proof.get('family')==family and proof.get('evidence')
                and proof['evidence']==single_gallery_evidence(c,offers,related)):
            return 'family-gallery',family
        proof=storage.meta(c,'verified-six-gallery:'+digest(source),{})
        if (proof.get('family')==family and len(items)==len(listing_keys)==6
                and set(all_items)==listing_keys and fingerprints=={proof.get('fingerprint')}
                and sorted(item['lot'] for item in items)==proof['lots']
                and len({entry['variant'] for entry in offers})==6
                and all(sorted(entry['files'])==proof['files'] for entry in offers)):
            import model_family_link
            if model_family_link.six_source(items):return 'family-gallery',family
        if not same_model_entities(all_items.values()):
            edition_keys=sorted({e['edition'] for e in offers})
            pair_feedback=[c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',pair).fetchone() for pair in combinations(edition_keys,2)]
            bundle=any(pilot.explicit_figure_bundle(item) for item in items)
            if (len(edition_keys)==len(items)==len({entry['variant'] for entry in offers})
                    and len(listing_keys)==len(items) and set(all_items)==listing_keys
                    and all(not entry.get('manual') and entry.get('files') for entry in offers)
                    and len({tuple(sorted(entry['files'])) for entry in offers})==1
                    and all(not row or row[0]=='variants' for row in pair_feedback)
                    and (bundle and complete_character_set(items) and verified_source_options(items)
                         or coded_article_set(items) and all(len(set(entry['files']))==entry['item'].get('source_photo_count') for entry in offers)
                         or not same_model_entities(items) and pending_options(items)
                         and all(len(set(entry['files']))==entry['item'].get('source_photo_count') for entry in offers))):
                return 'family-gallery',family
            represented=all(key in listing_keys or any(identity_merge.same_character(item,listing) or pilot.bundle_contains_single(item,listing) for listing in items) for key,item in all_items.items())
            if len(edition_keys)>1 and bundle and fingerprints and represented and all(row and row[0]=='variants' for row in pair_feedback):
                return 'family-gallery',family
            return 'multi-character-family',None
        unlinked=[item for key,item in all_items.items() if key not in listing_keys]
        if unlinked and (not base_title(items[0]) or any(base_title(item)!=base_title(items[0]) for item in unlinked)):
            return 'unlinked-model',None
        if not fingerprints:return 'unversioned-source',None
        return 'family-gallery',family
    if not same_model_entities(all_items.values()):
        return ('separate-models' if any(not identity_merge.same_character(items[0],item) for item in all_items.values()) else 'metadata-conflict'),None
    by_edition={entry['edition']:entry for entry in offers};representatives=[entry['item'] for entry in by_edition.values()]
    if len({(e['family'],e['variant']) for e in by_edition.values()})!=len(by_edition):return 'complex-family',None
    if any(item.get('identity_ambiguous') or item.get('source_superseded') or ('-' in (sku:=pilot.catalog_offer(item)) and storage.meta(c,'owner-separated-catalog-parent:'+pilot.root(sku))) for item in representatives):return 'protected-model',None
    all_members={r['edition'] for r in c.execute('SELECT edition,family FROM family_members') if r['family'] in family_ids}
    if all_members!=set(by_edition) or any(entry['manual'] for entry in offers):return 'complex-family',None
    if not fingerprints or not all(item.get('source_fingerprint') for item in representatives):return 'unversioned-source',None
    if len({base_title(item) for item in representatives})!=1 or not base_title(representatives[0]) or not clearly_distinct_options(representatives):return 'ambiguous-model',None
    if any(base_title(item)!=base_title(representatives[0]) for item in all_items.values()):return 'unlinked-model',None
    keys=sorted(by_edition)
    for left,right in combinations(keys,2):
        feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',(left,right)).fetchone()
        if feedback and feedback[0]!='variants':return 'conflicting-owner-choice',None
    return 'merge-candidate',keys


def inventory(c,*,reviews=None,sources=None):
    if reviews is None:reviews=storage.rows(c,nsfw_policy.REVIEW_KIND)
    by_id={r['id']:r for r in reviews};related=defaultdict(list);listing_keys=defaultdict(list);by_source=defaultdict(list)
    for row in reviews:
        for item in row.get('items',[row['item']]):
            if sources is not None and item['url'] not in sources:continue
            if sale_policy.supported(item):related[item['url']].append(item)
    query='''SELECT l.value,l.edition,m.family,m.variant,m.manual,a.files FROM listings l
        JOIN family_members m ON m.edition=l.edition LEFT JOIN albums a ON a.lot=l.lot'''
    args=()
    if sources is not None:
        query+=" WHERE json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))"
        args=(json.dumps(sorted(sources)),)
    for row in c.execute(query,args):
        item=json.loads(row['value'])
        if not sale_policy.supported(item):continue
        entry=dict(item=item,edition=row['edition'],family=row['family'],variant=row['variant'],manual=row['manual'],files=json.loads(row['files'] or '[]'))
        by_source[item['url']].append(entry)
        if sources is None:listing_keys[nsfw_policy.identity(item)].append(item)
    return by_id,related,listing_keys,by_source


def inspect(folder):
    plan=json.loads((folder/'nsfw-classified-audit.json').read_text('utf-8'))
    cases=[r for g in plan['groups'] for r in g['proposals'] if r['method']=='text-only' and r['displayed_photos'] and r['shared']]
    path=folder/'personal.sqlite';reports={};assignments=[];family_groups=defaultdict(list)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;by_id,related,listing_keys,by_source=inventory(c)
        for case in cases:
            rid=case['source_id'];row=by_id.get(rid) if isinstance(rid,int) else None
            items=row.get('items',[row['item']]) if row else listing_keys.get(case['key'],[])
            sources=sorted({item['url'] for item in items if sale_policy.supported(item)})
            for source in sources:
                if source in reports:continue
                owner=storage.meta(c,'shared-gallery-owner:'+digest(source),{}) or {}
                disposition,target=source_scope(c,source,by_source[source],related[source],owner)
                reports[source]=dict(source=source,disposition=disposition,target=target,owner=owner,
                                     offers=[dict(name=e['item'].get('name'),key=e['edition'],family=e['family'],variant=e['variant']) for e in by_source[source]])
            usable=[reports[source] for source in sources if reports[source]['disposition'] in ('family-gallery','individual')]
            families_found={r['target'] for r in usable}
            if len(families_found)==1:
                family=next(iter(families_found));disposition='family-gallery' if any(r['disposition']=='family-gallery' for r in usable) else 'individual'
                family_groups[family].extend((case,source) for source in sources if reports[source] in usable)
            elif len(families_found)>1:disposition='multiple-families';family=None
            elif any(reports[source]['disposition']=='merge-candidate' for source in sources):disposition='merge-candidate';family=None
            elif sources and all(reports[source]['disposition']=='outside-interest' for source in sources):disposition='outside-interest';family=None
            elif sources and all(reports[source]['disposition']=='no-listings' for source in sources):disposition='no-listings';family=None
            else:disposition='review-attribution';family=None
            assignments.append(dict(case_id=case['id'],source_id=rid,key=case['key'],previous=case['previous'],sources=sources,disposition=disposition,family=family))
    return dict(created=now(),total=len(cases),cases=assignments,sources=list(reports.values()),counts=dict(Counter(x['disposition'] for x in assignments)),source_counts=dict(Counter(x['disposition'] for x in reports.values())),families=len(family_groups))


def apply_verified_variants(folder,report):
    """Apply the user's explicit same-model/version rule only to complete unambiguous components."""
    from duplicate_review_live import Review
    path=folder/'personal.sqlite';manifest=json.loads((folder/'duplicate-review-current.json').read_text('utf-8'))
    review=Review(path,manifest);results=[]
    for proposal in report['sources']:
        if proposal['disposition']!='merge-candidate':continue
        source=proposal['source'];result=dict(source=source,status='skipped')
        for attempt in range(5):
            try:
                with storage.db(path) as c:
                    _,related,_,by_source=inventory(c);offers=by_source[source]
                    owner=storage.meta(c,'shared-gallery-owner:'+digest(source),{}) or {}
                    disposition,keys=source_scope(c,source,offers,related[source],owner)
                    model_names={norm(e['item'].get('model_family') or '') for e in offers}
                    model_titles={re.sub(r'\b1\s*/\s*\d+','',e['item'].get('model_family') or '') for e in offers}
                    unsafe_characters=any(re.search(r'[,＋+]|\s(?:&|и|and)\s',e['item'].get('character','')) or len([name for name in e['item'].get('character','').split(' / ') if name.isascii()])>1 for e in offers)
                    if disposition!='merge-candidate' or set(keys)!=set(proposal['target']) or len(model_names)!=1 or '' in model_names or any(re.search(r'[/&＋+]',name) for name in model_titles) or unsafe_characters:
                        result['reason']='Модель или состав требуют отдельного подтверждения.';break
                    model_words=set(next(iter(model_names)).split())
                    if any(not model_words<=set(norm(e['item']['name']).split()) for e in offers):
                        result['reason']='Модель или состав требуют отдельного подтверждения.';break
                    proof='Одно исходное объявление, один производитель и явно указанная модель, отдельные комплектации подтверждены описанием продавца и правилом владельца.'
                    c.execute('SAVEPOINT gallery_variants')
                    try:
                        family=identity_merge.merge(c,keys,preserve_variants=True)
                        choice_cases=[case for case in manifest['cases'] if case.get('kind')!='nsfw' and not case.get('superseded') and len(case.get('keys',[]))>=2 and set(case['keys'])<=set(keys)]
                        closed=[]
                        for case in choice_cases:
                            cid=case['id']
                            if c.execute('SELECT 1 FROM duplicate_review_answers WHERE case_id=?',(cid,)).fetchone():continue
                            review.save_derived(c,cid,sorted(case['keys']),proof,'shared-gallery-rule','variants')
                            c.execute("UPDATE duplicate_review_answers SET status='applied',detail=? WHERE case_id=?",(proof,cid));closed.append(cid)
                        result=dict(source=source,status='applied',family=family,keys=keys,closed=closed,proof=proof,at=now())
                        storage.remember(c,'shared-gallery-derived:'+digest(source),result)
                    except ValueError as error:
                        c.execute('ROLLBACK TO gallery_variants');result['reason']=str(error)
                    finally:c.execute('RELEASE gallery_variants')
                break
            except sqlite3.OperationalError as error:
                if 'locked' not in str(error) or attempt==4:raise
                time.sleep(2)
        results.append(result);print(source,result['status'],result.get('reason',''),flush=True)
    return results


def family_dataset(folder,report):
    """One visual example per verified figure family, never one copy per shared variant."""
    from hashlib import sha256
    sources={r['source']:r for r in report['sources']};groups=defaultdict(set)
    for case in report['cases']:
        if case['family'] and case['disposition'] in ('family-gallery','individual'):
            groups[case['family']].update(source for source in case['sources'] if sources[source]['target']==case['family'] and sources[source]['disposition'] in ('family-gallery','individual'))
    rows=[];folder=Path(folder);excluded=albums.promotional_frames(folder)
    with closing(sqlite3.connect((folder/'personal.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;_,related,_,by_source=inventory(c)
        shops=storage.rows(c,'shops')
        by_channel={visual.channel(dict(url=src['url'])):str(shop['id']) for shop in shops for src in shop.get('sources',[])}
        by_name={shop['name'].strip().casefold():str(shop['id']) for shop in shops}
        for family,urls in sorted(groups.items()):
            confirmed=storage.meta(c,'family-category-owner:'+family,{}) or {}
            if confirmed.get('reviewed_training'):
                confirmed=dict(confirmed,**confirmed['reviewed_training'])
                urls=set(confirmed['source_urls'])
            items=[];names=set();owner_choices=[];signatures=[]
            for url in sorted(urls):
                owner=storage.meta(c,'shared-gallery-owner:'+digest(url),{}) or {}
                scope,target=source_scope(c,url,by_source[url],related[url],owner)
                if scope not in ('family-gallery','individual') or target!=family:continue
                source_entries=by_source[url];source_items=[entry['item'] for entry in source_entries]
                all_items=[*source_items,*related[url]]
                fingerprints={item.get('source_fingerprint') for item in all_items if item.get('source_fingerprint')}
                versions={version for item in all_items if (version:=review_media.feed_version(c,item))}
                if (owner.get('category') in visual.LABELS and not owner.get('outside_interest') and family in owner.get('families',[])
                        and fingerprints and set(owner.get('fingerprints',[]))==fingerprints
                        and set(owner.get('feed_versions',[]))==versions
                        and set(owner.get('listings',[]))=={item['lot'] for item in source_items}):
                    owner_choices.append(owner)
                for entry in by_source[url]:
                    item=entry['item'];items.append(item);signatures.append(nsfw_policy.model_signature(c,item))
                    candidates=[*entry['files'],*(item.get('gallery_cache') or {}).values(),*review_media.cached_files(c,item)]
                    names.update(name for name in candidates if name not in excluded and albums.usable(folder,name))
            if not items or not names:continue
            family_rows=[entry['item'] for entries in by_source.values() for entry in entries if entry['family']==family]
            prior='adult' if any(item.get('nsfw_status')=='adult' for item in family_rows) else 'excluded'
            owner_category=('adult' if any(x['category']=='adult' for x in owner_choices) else 'excluded') if owner_choices else ''
            desc=nsfw_shadow.classifier_text(items);files=sorted(names);row_id='F-'+family
            chars=sorted({name for item in items for part in item.get('character','').split(' / ') if (name:=norm(part))})
            title=c.execute('SELECT name FROM figure_families WHERE id=?',(family,)).fetchone()
            sample=dict(id=row_id,key=row_id,label='pending',origin='family-audit',previous=prior,owner_category=owner_category,
                             owner_comment=' '.join(sorted({x['note'] for x in owner_choices})),answered_at=max((x['at'] for x in owner_choices),default=''),
                             files=files,characters=chars,families=[family],shops=sorted({visual.shop(d,by_channel,by_name) for d in items}),
                             channels=sorted({visual.channel(d) for d in items}),text=desc,cycle=row_id,evidence=digest(*sorted(signatures)),media=digest(*files),
                             input=digest(*sorted(signatures),*files),text_input='text:'+sha256(desc.encode('utf-8')).hexdigest(),source_urls=sorted(urls),
                             title=title[0] if title else items[0]['name'],variants=len({entry['variant'] for entries in by_source.values() for entry in entries if entry['family']==family}),
                             card_html=queue.card(items[0],items,['media/'+name for name in files],'A',key=family))
            sample['fusion_input']=digest(sample['input'],sample['text_input'])
            if not confirmed.get('ordinary_only') and confirmed.get('source') not in ('pending-family-batch','verified-model-link','verified-seller-version') and not confirmed.get('review_invalidated') and confirmed.get('category') in visual.LABELS and all(confirmed.get(key)==sample[key] for key in
                    ('input','text_input','evidence','media','source_urls','variants')):
                sample.update(owner_category=confirmed['category'],owner_comment=confirmed['note'],answered_at=confirmed['at'])
            elif confirmed:
                sample.update(owner_category='',owner_comment='',answered_at='')
            rows.append(sample)
    return dict(captured=now(),family_scope=True,rows=rows,coverage=dict(families=len(rows),owner=sum(bool(row['owner_category']) for row in rows)))


def augment_training(folder,base,family_data):
    """Use a single owner-confirmed label per shared family and keep related samples in one fold."""
    rows=base['rows'];added=[];family_rows=list(family_data['rows']);related_groups=[]
    database=Path(folder)/'personal.sqlite'
    if database.is_file():
        import pending_family_resolution
        with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
            c.row_factory=sqlite3.Row
            by_id={row['id']:row for row in family_rows}
            for key in list(by_id):
                owner=storage.meta(c,'family-category-owner:'+key.removeprefix('F-'),{})
                if owner.get('ordinary_only') or any(sale_policy.source_disabled(c,u) for u in by_id[key].get('source_urls',[])):
                    del by_id[key]
            for reviewed in pending_family_resolution.training_rows(c):
                if not by_id.get(reviewed['id'],{}).get('owner_category'):by_id[reviewed['id']]=reviewed
            family_rows=list(by_id.values())
            related_groups=[json.loads(row[0]) for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'training-related-family:%'")]
    for family in family_rows:
        if family['owner_category'] not in visual.LABELS:continue
        row={key:value for key,value in family.items() if key not in ('card_html','previous','owner_category')}
        row.update(label=family['owner_category'],origin='owner',family_scope=True,pilot_held=False,group=family['id'])
        added.append(row)
    rows.extend(added);grouped=[row for row in rows if row['label'] in visual.LABELS or row.get('pilot_held')]
    file_names={name for row in grouped for name in row['files']}
    fingerprints={name:albums.stored_fingerprint(folder,name) or albums.fingerprint(payload) for name in sorted(file_names)
                  if (payload:=albums.cached(folder,name))}
    base_groups={row['id']:row.get('group',row['id']) for row in grouped}
    for relationship in related_groups:
        related_families=set(relationship.get('families',[]));review_ids=set(relationship.get('review_ids',[]))
        linked={base_groups[row['id']] for row in grouped if row['id'] in review_ids or related_families.intersection(row.get('families',[]))}
        if len(linked)>1:
            representative=min(linked,key=str)
            base_groups={key:representative if group in linked else group for key,group in base_groups.items()}
    groups=visual.connected_groups(grouped,base_groups,fingerprints,albums.same_fingerprint)
    held_groups={groups[row['id']] for row in grouped if row.get('pilot_held')}
    for row in grouped:
        row['group']=groups[row['id']];row['pilot_held']=row['group'] in held_groups
    coverage=dict(base['coverage'],family_owner=len(added))
    return dict(base,captured=now(),coverage=coverage,rows=rows)


def family_category_proposal(scores,required):
    """An exclusion applies to the whole family, so conflicting evidence defers a decision."""
    from batch_review import category_proposal
    visual_decision,confidence,method=category_proposal(scores,required,strict=False)
    strict=category_proposal(scores,required,strict=True)
    text=scores['text']['score'];fusion=scores['dinov2-fusion']['score'];frame=scores['clip-per-frame']['score']
    combined=.5*text+.25*fusion+.25*frame
    suggestion='adult' if combined>=.5 else 'excluded'
    details=dict(suggested=suggestion,visual_suggestion=visual_decision,suggestion_method=method)
    if strict and ((strict[0]=='adult')==(text>=.5)):
        return dict(decision=strict[0],confidence=strict[1],method='strict',**details)
    # The owner's latest independent sample exposed two false positives with
    # only one supporting image head. Require a second visual signal before
    # treating strong text and fusion scores as an automatic family decision.
    visual_support=sorted(scores[mode]['score'] for mode in ('clip-image','clip-per-frame','dinov2-image'))[-2]
    if text>=.9 and fusion>=.8 and visual_support>=.5:
        return dict(decision='adult',confidence=min(text,fusion,visual_support),method='family-supported',**details)
    return dict(decision='uncertain',confidence=confidence,method='needs-review',**details)


def family_results(folder,dataset,predictions,modes,*,report_path=None,render_page=True):
    scores=defaultdict(dict);required=set(modes.values())-{'text'}
    for forecast in predictions:
        if forecast['model'] in modes:scores[forecast['id']][modes[forecast['model']]]=forecast
    rows=[]
    for row in dataset['rows']:
        found=scores[row['id']]
        if set(found)!=set(modes.values()) or any(f['input']!=(row['text_input'] if mode=='text' else
                row.get('fusion_input',row['input']) if mode.endswith('-fusion') else row['input']) for mode,f in found.items()):
            raise ValueError('Incomplete or stale family prediction: '+row['id'])
        proposal=family_category_proposal(found,required)
        rows.append(dict(row,**proposal,forecasts=list(found.values()),
                         needs_review=not row['owner_category'] and proposal['decision']!=row['previous']))
    flagged=[row for row in rows if row['needs_review']];summary=dict(families=len(rows),same_previous=sum(r['decision']==r['previous'] for r in rows),mixed=sum(r['suggestion_method']=='mixed' for r in rows),uncertain=sum(r['decision']=='uncertain' for r in rows),needs_review=len(flagged),owner_confirmed=sum(bool(r['owner_category']) for r in rows))
    report=dict(created=now(),dataset_captured=dataset['captured'],models=modes,summary=summary,rows=rows)
    folder=Path(folder);visual.atomic_json(report_path or folder/'shared-gallery-family-results.json',report)
    if not render_page:return report
    # Use the already reviewed gallery viewer for the small subset requiring a human.
    template=(folder/'shared-gallery-examples.html').read_text('utf-8')
    head=template.split('<section class="case example"',1)[0].replace('Общие галереи — 10 примеров','Повторная сверка семейств').replace('Для комментариев по сверке используй номера примеров.','Для комментариев используй номера семейств.')
    tail=template[template.index('<dialog id="photo-dialog"'):]
    labels={'adult':'Взрослая категория','excluded':'Обычная категория','uncertain':'Нужна дополнительная проверка'};sections=[]
    for index,row in enumerate(flagged,1):
        images=['media/'+name for name in row['files']]
        title=queue.esc(row['title']);old=labels[row['previous']];new=labels[row['decision']]
        reason='Модели не пришли к уверенной совместной оценке.' if row['decision']=='uncertain' else 'Прогноз отличается от сохранённой категории.'
        links=' '.join(f'<a href="{queue.esc(url)}" target="_blank" rel="noreferrer">Источник {i+1} ↗</a>' for i,url in enumerate(row['source_urls']))
        sections.append(f'<section class="case example" data-index="{index}" {"hidden" if index>1 else ""}><header><div><b>Семейство {index} из {len(flagged)}</b><span class="caseid">{row["variants"]} комплектаций · {len(images)} фото</span></div></header><h2>{title}</h2><div class="example-grid"><article class="gallery-panel"><h3>Галерея модели</h3>{queue.gallery(images)}<div class="photo-nav"><button type="button" class="photo-prev">←</button><span class="photo-counter">1 / {len(images)}</span><button type="button" class="photo-next">→</button></div></article><article><h3>Категория семейства</h3><ul class="related"><li><strong>Ранее: {old}</strong><span>Новый прогноз: {new}</span><small>{reason} Оценка {row["confidence"]:.2f}</small></li><li>Все коммерческие комплектации одной модели учитываются совместно.</li></ul>{links}</article></div></section>')
    if sections:(folder/'shared-gallery-family-check.html').write_text(head+''.join(sections)+tail,'utf-8')
    return report


def exact_photo_candidates(folder,report):
    """A shared frame can be attributed when another individual offer supplies the exact same file."""
    sources={source for case in report['cases'] if case['disposition']=='review-attribution' for source in case['sources']}
    folder=Path(folder);excluded=albums.promotional_frames(folder);trusted=defaultdict(set);targets=[]
    with closing(sqlite3.connect((folder/'personal.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;_,_,_,by_source=inventory(c)
        for source,offers in by_source.items():
            variants={(e['family'],e['variant']) for e in offers}
            for entry in offers:
                item=entry['item'];owner=storage.meta(c,'photo-assignment:'+item['lot'],[])
                names=[name for name in entry['files'] if name not in excluded and albums.usable(folder,name)]
                if owner:
                    cache=item.get('gallery_cache') or {}
                    names=[cache.get(value,value).removeprefix('/api/media/') for value in owner]
                elif len(variants)>1 or item.get('photo_scope')=='shared':
                    if source in sources and names:targets.append((source,entry,names))
                    continue
                for name in names:
                    if albums.usable(folder,name) and name not in excluded:trusted[name].add((entry['family'],entry['variant'],source))
        result=[]
        for source,entry,names in targets:
            identity=(entry['family'],entry['variant']);matched=[]
            for name in names:
                references=trusted[name]
                if any((family,variant)==identity and other!=source for family,variant,other in references) and {(family,variant) for family,variant,_ in references}=={identity}:
                    matched.append(name)
            if matched:result.append(dict(source=source,lot=entry['item']['lot'],family=entry['family'],variant=entry['variant'],files=names,matched=matched))
    return result


def apply_exact_photos(folder,candidates):
    path=Path(folder)/'personal.sqlite';applied=[]
    for candidate in candidates:
        with storage.db(path) as c:
            row=c.execute('''SELECT l.value,a.files,m.family,m.variant FROM listings l JOIN family_members m ON m.edition=l.edition
                LEFT JOIN albums a ON a.lot=l.lot WHERE l.lot=?''',(candidate['lot'],)).fetchone()
            if not row or (row['family'],row['variant'])!=(candidate['family'],candidate['variant']) or storage.meta(c,'photo-assignment:'+candidate['lot'],[]):continue
            item=json.loads(row['value']);local=['/api/media/'+name for name in json.loads(row['files'] or '[]')]
            local=albums.clean_product_gallery(item,local,albums.promotional_frames(Path(folder)))
            photos=storage.assignment_frames(item,local)
            if photos!=['/api/media/'+name for name in candidate['files']]:continue
            selected={ '/api/media/'+name for name in candidate['matched'] }
            positions=[i for i,value in enumerate(photos,1) if value in selected]
            if not positions:continue
            storage.assign_photos(c,candidate['lot'],digest(*photos),positions)
            storage.remember(c,'photo-assignment-origin:'+candidate['lot'],dict(method='exact-individual-offer',source=candidate['source'],files=candidate['matched'],at=now()))
            applied.append(candidate)
    return applied


if __name__=='__main__':
    folder=Path('data').resolve();report=inspect(folder);visual.atomic_json(folder/'shared-gallery-resolution.json',report)
    print('Cards',report['total'],report['counts'],'sources',report['source_counts'],'families',report['families'],flush=True)
