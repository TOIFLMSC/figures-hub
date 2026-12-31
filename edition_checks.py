"""Availability and edition resolution. Never use fuzzy search as proof of identity."""
from collections import defaultdict
from datetime import date, datetime
import json
import re
from urllib.parse import urlsplit
from domain import MOSCOW, compatible_title, digest, norm, dispatch_origin

LABELS={'preview':'Анонс','ended':'Предзаказ завершён','sold':'Нет в наличии',
        'check':'Требует проверки','preorder':'Предзаказ','stock':'В наличии','order':'Под заказ'}


def availability(d,today=None):
    today=today or datetime.now(MOSCOW).date()
    source=d.get('evidence','').lower()
    tags={norm(t) for t in d.get('tags',[])}
    def result(code,reason):
        return dict(code=code,label=LABELS[code],reason=reason)

    if 'публикация больше недоступна' in source:
        return result('check','Исходный пост недоступен. Наличие у продавца неизвестно.')
    # Free-form notes often mention other conditions or a previous preorder.
    # Keep the seller's structured live offer unless this lot is explicitly marked sold.
    if d['status'] in ('stock','order') and 'нет в наличии' not in tags:
        return result(d['status'],'Статус выбранного предложения на момент проверки.')
    if 'нет в наличии' in tags or re.search(r'нет в наличии|распродан[аоы]?\b|снят[ао]? с продажи|\bsold out\b',source):
        return result('sold','В источнике указано, что товара больше нет.')
    if 'предзаказ завершен' in tags or re.search(r'предзаказ[ыа]?\s+(?:закрыт|заверш)|при[её]м (?:пред)?заказов (?:закрыт|заверш)|pre-?orders? closed',source):
        return result('ended','Продавец сообщил о завершении приёма заказов.')
    if d['status'] in ('archive','preorder'):
        for field,text in [('deadline','Прошёл указанный срок приёма заказов'),
                           ('released_on','Релиз состоялся')]:
            if d.get(field) and (d[field]<today.isoformat() or field=='released_on' and d[field]==today.isoformat()):
                return result('ended',text+' · '+d[field]+'. Наличие после релиза проверяется отдельно.')
        if d.get('expected_by'):
            dt=date.fromisoformat(d['expected_by'])
            from domain import since
            if dt.isoformat()<since(6,today):
                return result('check','С планового релиза прошло более полугода. Нужна свежая проверка.')
    if d['status']=='archive':
        if not d.get('price') and (tags & {'анонс','фото производства','прототип'} or
                                    re.search(r'анонс|прототип|фото производства',source)):
            return result('preview','Есть данные об издании, открытие продаж не подтверждено.')
        return result('check','Сохранилась цена из публикации. Доступность сейчас неизвестна.' if d.get('price')
                      else 'Есть справочная информация, возможность покупки пока не подтверждена.')
    if d['status']=='preorder':
        return result('preorder','На дату публикации объявлен предзаказ. Актуальность приёма заявок уточните у магазина.')
    return result(d['status'],'Статус по данным продавца на момент проверки.')


def annotate(d):
    d['availability']=availability(d)
    if d['availability']['code'] not in ('preorder','stock','order'):
        d['status']='archive'
    return d


def source_revisions(c):
    """An empty set marks a known publication awaiting its new composition report."""
    import feed_queue
    from storage import meta

    revisions = defaultdict(set)
    for row in c.execute("SELECT value FROM metadata WHERE key GLOB 'feed-composition:*'"):
        report = json.loads(row[0])
        if not report.get('url') or not report.get('fingerprint'):
            continue
        latest = meta(c, feed_queue.latest_key(report))
        if latest is None:
            continue
        fingerprints = revisions[report['url']]
        if latest == report['fingerprint'] and report.get('source_fingerprint'):
            fingerprints.add(report['source_fingerprint'])
    return revisions


def jan(value):
    value=str(value or '').replace('-','').replace(' ','')
    if not re.fullmatch(r'(?:[0-9]{8}|[0-9]{13})',value) or len(set(value))==1:
        return ''
    return value if sum(int(n)*(3 if i%2 else 1) for i,n in enumerate(reversed(value)))%10==0 else ''


def barcode(d):
    return jan(d.get('jan')) or next((jan(m) for m in re.findall(
        r'\b(?:jan(?: code)?|ean(?:-13)?)\s*[:№#-]?\s*([0-9]{13}|[0-9]{8})\b',d.get('evidence',''),re.I) if jan(m)),'')


def manufacturer(d):
    value=norm(d.get('maker',''))
    return 'good smile company' if value in ('gsc','goodsmile company','good smile co ltd') else value


def parts(text):
    return {norm(v) for v in text.split(' / ') if v.strip()}


def seller_catalog_sku(d):
    url=urlsplit(d.get('url',''))
    if url.hostname!='yumegram.ru' or not url.path.startswith('/catalog/'):return ''
    match=re.search(r'-(\d+(?:-\d{2})?)/?$',url.path)
    return match[1] if match else ''


def incompatible(a,b):
    if a.get('url') and a['url']==b.get('url') and legacy_post(a)!=legacy_post(b):
        def numbers(item):
            return set(re.findall(r'\b\d+\.\d+\b',(item.get('name') or '')+' '+(item.get('variant') or '')))
        if numbers(a)!=numbers(b):return True
    sku_a,sku_b=seller_catalog_sku(a),seller_catalog_sku(b)
    if sku_a and sku_b and sku_a!=sku_b:return True
    for key in ('scale','jan','variant'):
        if a.get(key) and b.get(key) and a[key]!=b[key]:
            return True
    if manufacturer(a) and manufacturer(b) and manufacturer(a)!=manufacturer(b):
        return True
    if a.get('height_cm') and b.get('height_cm') and abs(a['height_cm']-b['height_cm'])>0.5:
        return True
    from shared_gallery_resolution import conflicting_product_codes
    if not conflicting_product_codes((a,b)):
        return False
    # Replaying the exact same lot cannot resolve a conflict inside the
    # publication, but must not split this lot into a second product either.
    return not (a.get('lot') and a.get('url') and all(a.get(k)==b.get(k) for k in (
        'lot','key','url','vendor','shop_id','source_fingerprint','evidence','tags',
        'name','variant','character','franchise','price','deposit','currency','status')))


def category_differs(a, b):
    return (bool(a.get('nsfw')), a.get('nsfw_status') or '') != (
        bool(b.get('nsfw')), b.get('nsfw_status') or '')


def same_variant(a, b):
    """Independent commercial proof for linking differently classified offers."""
    import families
    import nsfw_policy
    from shared_gallery_resolution import conflicting_product_codes

    if not a.get('url') or not b.get('url') or a['url'] == b['url']:
        return False
    if a.get('source_fingerprint') and a['source_fingerprint'] == b.get('source_fingerprint'):
        return False
    if any(d.get('identity_ambiguous') or d.get('source_superseded') or d.get('source_replaced')
           or d.get('source_disabled') or d.get('source_bulk_unattributed')
           or d.get('nsfw_status') == 'review' or nsfw_policy.explicit_age_conflict(d)
           or d.get('photo_scope') == 'shared' for d in (a, b)):
        return False
    if incompatible(a, b) or conflicting_product_codes((a, b)):
        return False
    if not all(a.get(k) and b.get(k) for k in ('maker', 'character', 'franchise', 'scale', 'height_cm')):
        return False
    if (a['height_cm'] != b['height_cm'] or not same_post_characters(a['character'], b['character'])
            or norm(a['franchise']) != norm(b['franchise'])
            or families.producer_identity(a) != families.producer_identity(b)):
        return False
    if any((a.get(k) or '').strip().casefold() != (b.get(k) or '').strip().casefold()
           for k in ('variant', 'model_family')):
        return False
    article_a, article_b = nsfw_policy.article_number(a), nsfw_policy.article_number(b)
    if article_a and article_b and article_a != article_b:
        return False
    if not _same_description(a, b):
        return False
    # Bare titles still need the normal independent JAN or trusted photo proof.
    return True


def _same_description(a, b):
    def version(d):
        name=' '+norm(d['name'])+' '
        for token in sorted(parts(d['character'])|parts(d['franchise'])|{norm(d['maker'])},key=len,reverse=True):
            name=name.replace(' '+token+' ',' ')
        return re.sub(r'\b(?:ver|version|версия)\b','',name).strip()
    return version(a)==version(b) and ('+' in a['name'])==('+' in b['name'])


def release_disagreement(a, b):
    """An explicit release or paid version must be compatible even with a common JAN."""
    from shared_gallery_resolution import base_title

    if (a.get('model_family') and b.get('model_family') and base_title(a) != base_title(b)):
        return True
    if len({a.get('production'), b.get('production')} - {None, '', 'unknown'}) > 1:
        return True
    if a.get('character') and b.get('character') and not same_post_characters(a['character'], b['character']):
        return True
    if a.get('franchise') and b.get('franchise') and not compatible_title(a['franchise'], b['franchise']):
        return True
    if bool(a.get('variant')) != bool(b.get('variant')):
        return True
    if a.get('variant') or (a.get('model_family') and b.get('model_family')):
        return not _same_description(a, b)
    return False


def identity(a,b):
    if incompatible(a,b) or release_disagreement(a, b):
        return ''
    if category_differs(a,b) and not same_variant(a,b):
        return ''
    if a.get('jan') and a['jan']==b.get('jan'):
        return 'JAN'
    if not all(a.get(k) and b.get(k) for k in ('maker','height_cm','scale','character','franchise')):
        return ''
    if not all(parts(a[k]) & parts(b[k]) for k in ('character','franchise')):
        return ''
    if _same_description(a,b):
        return 'Производитель, персонаж, версия, масштаб и высота'
    return ''


def post_heading(item):
    return item.get('evidence','').startswith('Данные публикации.') and not item.get('variant')


def _translated_pair(heading,offer):
    """A legacy flattened bilingual cast needs both names in each title."""
    if offer.get('variant') or not re.search(r'\bпарного издания\b',offer.get('evidence',''),re.I):return False
    pairs=[norm(part) for part in heading.get('character','').split('/')]
    if len(pairs)!=4 or len(set(pairs))!=4 or not all(pairs):return False
    if not all(re.fullmatch(r'[а-яё ]+',n) for n in pairs[::2]):return False
    if not all(re.fullmatch(r'[a-z ]+',n) for n in pairs[1::2]):return False
    if norm(heading['name'])!=f'{pairs[0]} и {pairs[2]} парная композиция':return False
    if norm(offer.get('character',''))!=f'{pairs[0]} и {pairs[2]}':return False
    title=offer['name'].strip()
    scale=re.search(r'\s+(1[:/]\d+)$',title)
    if scale:
        if scale.group(1).replace(':','/')!=offer.get('scale'):return False
        title=title[:scale.start()]
    cast=re.split(r'\s+&\s+',title)
    return list(map(norm,cast))==pairs[1::2]


def _source_reparse(c,heading,offer):
    # Only an unlabelled header can inherit the already approved channel prior.
    import nsfw_policy as policy
    if (not legacy_post(heading) or heading.get('nsfw') or heading.get('nsfw_status')
            or heading.get('nsfw_reason') or offer.get('nsfw_status')!='adult'
            or offer.get('nsfw_reason')!=policy.SOURCE_RULE_REASON
            or not policy.source_default(offer) or heading.get('price')!=offer.get('price')):return False
    from storage import meta
    if any(meta(c,prefix+policy.identity(d)) for d in (heading,offer) for prefix in
           ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):return False
    if meta(c,'nsfw:review:'+policy.identity(heading)):return False
    reference=meta(c,'nsfw:review:'+policy.identity(offer))
    if reference:
        from storage import get
        row=get(c,policy.REVIEW_KIND,reference)
        if row.get('state')!='adult' or row.get('decision_origin')!='source-rule':return False
    reviewed=policy.apply_source_prior(c,heading)
    return reviewed.get('nsfw_status')=='adult' and same_post_reparse(reviewed,offer)


def same_post_reparse(heading, offer):
    """A single structured headline may omit details already known for this Telegram post."""
    from domain import compatible_title, preorder_bonus
    from nsfw_policy import article_number, explicit_age_conflict
    if not post_heading(heading) or post_heading(offer) or not offer.get('source_photo_count'):
        return False
    if not all(offer.get(k) for k in ('source_fingerprint','shop_id','date','price','currency')):
        return False
    if not re.fullmatch(r'https://(?:t\.me|telegram\.me)/[\w]+/\d+/?',offer['url'],re.I):
        return False
    if any(heading.get(k)!=offer.get(k) for k in ('url','source_fingerprint','shop_id','date','currency','deposit','status','nsfw')):
        return False
    if any(d.get('identity_ambiguous') or d.get('source_superseded') or d.get('source_replaced')
           or d.get('source_bulk_unattributed') or d.get('photo_scope')
           or (d.get('nsfw_status')!='excluded' and explicit_age_conflict(d))
           for d in (heading,offer)):
        return False
    if not heading.get('price') or (heading['price']!=offer['price'] and {heading['price'],offer['price']}!=stock_prices(offer)):
        return False
    if heading.get('nsfw_status') and heading['nsfw_status']!=offer.get('nsfw_status'):
        return False
    if any(heading.get(k) and heading[k]!=offer.get(k) for k in (
            'source_photo_count','source_url','height_cm','expected_by','released_on','deadline','image','gallery_urls',
            'gallery_cache','gallery_source','model_family','days','fee','shipping','defects','raw_costs')):
        return False
    if any(heading.get(k) not in (None,'','unknown',offer.get(k)) for k in ('condition','production')):
        return False
    if not manufacturer(heading) or manufacturer(heading)!=manufacturer(offer) or incompatible(heading,offer):
        return False
    if not compatible_title(heading.get('franchise',''),offer.get('franchise','')):
        return False
    if dispatch_origin(heading) and dispatch_origin(heading)!=dispatch_origin(offer):
        return False
    if preorder_bonus(heading) and preorder_bonus(heading)!=preorder_bonus(offer):
        return False
    if any(field(heading) and field(heading)!=field(offer) for field in (barcode,article_number)):
        return False
    title=' '+norm(heading['name'])+' '
    scales={s.replace(':','/').replace(' ','') for s in re.findall(r'\b1\s*[:/]\s*\d+',heading['name'])}
    if scales and scales!={offer.get('scale')}:return False
    if not (offer.get('scale') or offer.get('height_cm')):return False
    aliases={norm(alias) for alias in re.split(r'[/()]',heading.get('character','')) if norm(alias)}
    if not any(' '+alias+' ' in title or any(len(token)>=4 and ' '+token+' ' in title for token in alias.split())
               for alias in aliases):return False
    label=norm(offer.get('variant',''))
    # Extra words can denote a paid option even when the main variant is present.
    words=set(title.split())
    allowed=set('предзаказ открыт открыты фигурка статуя статуи набор из двух персонажей от в наличии preorder figure statue by'.split())
    for field in ('character','maker','franchise'):
        allowed.update(norm(heading.get(field,'')).split())
        allowed.update(norm(offer.get(field,'')).split())
    allowed.update(norm(offer.get('scale','')).split())
    allowed.update(label.split())
    if _translated_pair(heading,offer):return True
    version=offer.get('variant') or ''
    if re.fullmatch(r'\d+\.\d+',version) and re.search(r'(?i)\bверсия\s+'+re.escape(version)+r'$',heading['name']):
        if not re.search(r'\s'+re.escape(version)+r'$',offer['name']):return False
        if any(re.findall(r'\b\d+\.\d+\b',d['name'])!=[version] for d in (heading,offer)):return False
        allowed.add('версия')
    allowed.update(norm(offer['name']).split())
    if 'eva' in words and 'evangelion' in allowed:allowed.add('eva')
    if words-allowed or re.search(r'[+|]|\b(?:или|or|на выбор|отдельно|solo)\b',heading['name'],re.I):return False
    if label=='набор из двух персонажей':
        cast=offer.get('character','').split(',')
        return (len(cast)==2 and all(norm(person) and set(norm(person).split())<=words for person in cast)
                and any(same_post_characters(heading.get('character'),person) for person in cast)
                and ' набор из двух персонажей ' in ' '+norm(offer.get('evidence',''))+' ')
    if not same_post_characters(heading.get('character'),offer.get('character')):return False
    if 'набор' in words:return False
    if label and label not in ('обычная версия','стандартная версия','базовая версия'):
        return ' '+label+' ' in title
    return True


def legacy_post(item):
    return post_heading(item) and not item.get('source_photo_count')


def same_post_characters(left,right):
    """Compare complete casts, splitting translations only inside each member."""
    def members(value):
        names=[]
        for person in re.split(r'\s*,\s*|\s+(?:&|и|and)\s+',value or '',flags=re.I):
            aliases={' '.join(sorted(norm(part).split())) for part in re.split(r'[/()]',person) if norm(part)}
            if not aliases:return []
            names.append(aliases)
        return names
    first,second=members(left),members(right)
    return (bool(first) and len(first)==len(second)
            and all(sum(bool(person & other) for other in second)==1 for person in first)
            and all(sum(bool(person & other) for other in first)==1 for person in second))


def stock_prices(item):
    """A seller lists two amounts; only the higher one has no stated condition."""
    if item.get('status')!='stock' or item.get('currency')!='RUB' or item.get('deposit'):
        return set()
    if norm(item.get('variant','')) not in ('','обычная версия','стандартная версия','базовая версия'):return set()
    if urlsplit(item.get('url','')).path.split('/')[1:2]!=['yumegraminstock']:return set()
    match=re.search(r'(?i)две полные цены\s*[—–:-]\s*(\d[\d ]*)\s+и\s+(\d[\d ]*)\s*₽\.\s*Условия получения меньшей цены не раскрыты',
                    item.get('evidence',''))
    if not match:
        match=re.search(r'(?i)две полные стоимости\s*[—–:-]\s*(\d[\d ]*)\s+и\s+(\d[\d ]*)\s*рублей\.\s*Использована меньшая указанная цена\.',item.get('evidence',''))
    if not match:return set()
    prices={int(value.replace(' ','')) for value in match.groups()}
    return prices if len(prices)==2 and item.get('price') in prices and min(prices)>0 else set()


def verified_stock_quote(item):
    from domain import price_fields
    prices=stock_prices(item)
    if not prices or item['price']==max(prices):return item
    evidence=item['evidence'].replace('Использована меньшая указанная цена.',
        'Условия получения меньшей цены не раскрыты. Для расчёта взята большая сумма.')
    result=dict(item,price=max(prices),evidence=evidence,total=None,total_range=None)
    return dict(result,**price_fields(result))


def same_post_offer(a,b):
    """A repeated extraction of one commercial post, with one legacy headline."""
    from domain import preorder_bonus
    import families
    import nsfw_policy
    if bool(a.get('nsfw'))!=bool(b.get('nsfw')) and any(nsfw_policy.source_default(d) for d in (a,b)):return False
    if legacy_post(a)==legacy_post(b) or not a.get('source_fingerprint') or not a.get('shop_id'):
        return False
    if not a.get('price') or not a.get('date') or urlsplit(a['url']).hostname not in ('t.me','telegram.me'):
        return False
    if any(a.get(k)!=b.get(k) for k in ('url','source_fingerprint','shop_id','date','deposit','currency','status','scale')):
        return False
    if a['price']!=b['price'] and {a['price'],b['price']}!=stock_prices(b if legacy_post(a) else a):
        return False
    if any(d.get('variant') or d.get('identity_ambiguous') or d.get('source_superseded') or d.get('source_replaced')
           or d.get('photo_scope')=='shared' or families.version_suffix(d.get('name',''))
           or re.search(r'\b(?:верси\w*|вариант\w*|комплектаци\w*|version|ver|edition|type|deluxe|standard|regular|bonus|DX|EX|summer|winter|red|blue|black|white|pink|green|красн\w*|син\w*|черн\w*|бел\w*|розов\w*)\b',d.get('name',''),re.I)
           for d in (a,b)):
        return False
    if not (a.get('scale') or a.get('height_cm') and b.get('height_cm')):
        return False
    if not manufacturer(a) or manufacturer(a)!=manufacturer(b) or incompatible(a,b) or not same_post_characters(a.get('character'),b.get('character')):
        return False
    old,current=(a,b) if legacy_post(a) else (b,a)
    if dispatch_origin(a)!=dispatch_origin(b) or preorder_bonus(old) and preorder_bonus(old)!=preorder_bonus(current):
        return False
    if a.get('nsfw_status') and b.get('nsfw_status') and a['nsfw_status']!=b['nsfw_status']:
        return False
    if a.get('expected_by') and b.get('expected_by') and a['expected_by']!=b['expected_by']:
        return False
    for field in (barcode,nsfw_policy.article_number):
        if field(a) and field(b) and field(a)!=field(b):
            return False
    return True


def detailed_post_offer(a,b):
    """A single complete extraction of the same post can fill in a heading's missing option."""
    from domain import compatible_title, preorder_bonus
    from nsfw_policy import article_number
    if legacy_post(a)==legacy_post(b):return False
    old,current=(a,b) if legacy_post(a) else (b,a)
    if not current.get('variant') or not current.get('source_photo_count') or not current.get('source_fingerprint'):
        return False
    if not current.get('shop_id') or not current.get('price') or not current.get('date') or not current.get('height_cm'):
        return False
    if urlsplit(current['url']).hostname!='t.me':return False
    fields=('url','source_fingerprint','shop_id','date','price','deposit','currency','status','scale','height_cm','nsfw_status')
    if any(old.get(k)!=current.get(k) for k in fields):return False
    if any(d.get('identity_ambiguous') or d.get('source_superseded') or d.get('source_replaced')
           or d.get('photo_scope') or d.get('nsfw') for d in (old,current)):return False
    if not manufacturer(old) or incompatible(old,current) or not same_post_characters(old.get('character'),current.get('character')):
        return False
    if not compatible_title(old.get('franchise',''),current.get('franchise','')):return False
    if dispatch_origin(old)!=dispatch_origin(current) or preorder_bonus(old) and preorder_bonus(old)!=preorder_bonus(current):return False
    if any(field(old) and field(old)!=field(current) for field in (barcode,article_number)):return False
    if old.get('expected_by') and old['expected_by']!=current.get('expected_by'):return False
    label=norm(current['variant'])
    name=norm(old['name'])
    if re.search(r'\b(?:deluxe|bonus|limited|exclusive|ограниченн\w*|бонус\w*|расширенн\w*)\b',name):return False
    if label in ('rabbit ears','bunny girl','q ver'):return ' '+label+' ' in ' '+name+' '
    if label=='парная статуя':return ',' in old['character'] and ',' in current['character'].replace(' и ', ',')
    if label=='без маски':
        return not re.search(r'\b(?:маск\w*|mask|ver|верси\w*|вариант\w*)\b',name)
    if label=='обычная версия с большой подставкой':
        return not re.search(r'\b(?:подставк\w*|base|deluxe|bonus|ver|верси\w*|вариант\w*)\b',name)
    return False


def repeated_import(item,stored):
    """A second extraction of the same priced option must not create a new lot."""
    from domain import preorder_bonus, dispatch_label
    import nsfw_policy
    if not item.get('source_fingerprint') or not item.get('shop_id') or not item.get('price'):return False
    if not item.get('date') or not stored.get('source_photo_count'):return False
    if any(d.get('identity_ambiguous') or d.get('source_superseded') or d.get('source_replaced')
           or d.get('source_bulk_unattributed') or nsfw_policy.explicit_age_conflict(d) for d in (item,stored)):
        return False
    if any(item.get(field)!=stored.get(field) for field in ('url','source_fingerprint','shop_id','date',
           'currency','price','deposit','status','scale','height_cm','expected_by','deadline','defects',
           'rate','fee','shipping','total','total_range','condition','production','source_photo_count',
           'gallery_urls','gallery_cache','image','photo_scope','nsfw','nsfw_status','nsfw_reason',
           'source_url','released_on','days','raw_costs','evidence','tags','source_observed','gallery_source',
           'character','model_family')):return False
    if dispatch_label(item)!=dispatch_label(stored) or preorder_bonus(item)!=preorder_bonus(stored):return False
    if any(fn(item)!=fn(stored) for fn in (barcode,nsfw_policy.article_number,seller_catalog_sku)):return False
    if not manufacturer(item) or manufacturer(item)!=manufacturer(stored):return False
    if not same_post_characters(item.get('character'),stored.get('character')):return False
    if not item.get('franchise') or norm(item['franchise'])!=norm(stored.get('franchise','')):return False
    if not item.get('variant') or item['variant'].casefold().strip()!=(stored.get('variant') or '').casefold().strip():return False
    # A differently worded title may carry a paid option missing from the variant field.
    def heading(d):
        text=re.sub(r'\b(?:версия|version|ver)\b\.?\s*',' ',d['name'].casefold())
        return ' '.join(text.split())
    return heading(item)==heading(stored)


def _separated(c,first,second):
    import families
    keys=(first,second)
    return families.separation_reason(c,keys) or families.separation_reason(
        c,[families.membership(c,k)['family'] for k in keys])


def same_single_post(a, b):
    """Compare a complete single-product headline and its detailed extraction."""
    import nsfw_policy
    from shared_gallery_resolution import conflicting_product_codes
    if post_heading(a) == post_heading(b):
        return False
    heading, offer = (a, b) if post_heading(a) else (b, a)
    if any(d.get('variant') or not d.get('source_photo_count') or not d.get('scale')
           or not d.get('height_cm') or not d.get('vendor') or not d.get('source_url')
           or nsfw_policy.explicit_age_conflict(d) for d in (a, b)):
        return False
    if norm(a['vendor']) != norm(b['vendor']) or a['source_url'] != b['source_url']:
        return False
    if any(a.get(k) != b.get(k) for k in ('price', 'deposit', 'scale', 'height_cm',
                                           'source_photo_count', 'gallery_urls')):
        return False
    if any((a.get(k) or '') != (b.get(k) or '') for k in ('image', 'expected_by')):
        return False
    if conflicting_product_codes((a, b)) or dispatch_origin(a) != dispatch_origin(b):
        return False
    if not same_post_characters(a.get('character'), b.get('character')):
        return False
    # The shorter title must be the complete common suffix, not a sequel or side story.
    first, second = sorted((norm(a.get('franchise', '')), norm(b.get('franchise', ''))), key=len)
    if not first or (first != second and not second.endswith(' ' + first)):
        return False
    # Check both headings. Additional words in the detailed title can denote a paid option.
    allowed = set(norm(offer['scale']).split())
    for field in ('character', 'franchise', 'maker'):
        allowed.update(norm(offer.get(field, '')).split())
    if set(norm(offer['name']).split()) - allowed or re.search(r'[+|&]', offer['name']):
        return False
    if any(d.get('nsfw_status') == 'excluded' for d in (a, b)):
        return False
    # Category decisions are checked independently before reusing an existing lot.
    return same_post_reparse(dict(heading, nsfw=offer.get('nsfw'),
                                  nsfw_status=offer.get('nsfw_status')), offer)


def single_post_protected(c, d, old):
    """Check independent owner decisions before applying a commercial match."""
    import nsfw_policy
    from storage import meta
    from domain import Item
    d = d if d.get('key') and d.get('lot') else Item.model_validate(d).normalized()
    old = old if old.get('key') and old.get('lot') else Item.model_validate(old).normalized()
    keys = sorted((d['key'], old['key']))
    if (_separated(c, *keys) or c.execute(
            "SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=? AND decision!='same'", keys).fetchone()
            or any(meta(c, 'edition:ambiguous:' + key) for key in keys)
            or any(meta(c, 'manual-edition:' + item['lot']) for item in (old, d))
            or any(meta(c, prefix + nsfw_policy.identity(item)) for item in (d, old)
                   for prefix in ('nsfw:veto:', 'nsfw:conflict:', 'nsfw:model-feedback:'))):
        return True
    # A decision on either representation must not be silently moved to a
    # different identity or overwrite a distinct prior response.
    return any(meta(c, prefix + nsfw_policy.identity(d)) for prefix in ('nsfw:feedback:', 'nsfw:review:')) and any(
        meta(c, prefix + nsfw_policy.identity(old)) for prefix in ('nsfw:feedback:', 'nsfw:review:'))


def single_post_disagreement(d, old):
    """A repeated reading of the same revision may contradict prior commercial facts."""
    import nsfw_policy
    if (d.get('url') != old.get('url') or not d.get('source_fingerprint')
            or d['source_fingerprint'] != old.get('source_fingerprint')
            or not d.get('shop_id') or d['shop_id'] != old.get('shop_id')
            or nsfw_policy.identity(d) != nsfw_policy.identity(old)):
        return False
    route, previous_route = dispatch_origin(d), dispatch_origin(old)
    if route != previous_route:
        return False
    # Contradictory readings of one paid option must not replace the saved terms.
    if d.get('price') is None and old.get('price') is not None:
        return True
    if nsfw_policy.explicit_age_conflict(d) or incompatible(d, old):
        return True
    # Within a known route only the price may change without a new revision.
    if any(d.get(k) != old.get(k) for k in ('currency', 'deposit')):
        return True
    # A previously archived legacy headline may be restored as a live quote.
    if d.get('status') != old.get('status') and not (
            old.get('status') == 'archive' and not route and not previous_route
            and legacy_post(old) and legacy_post(d)):
        return True
    if route:
        return False
    return d.get('price') != old.get('price') and {d.get('price'), old.get('price')} != stock_prices(old)


def resolve_single_post(c, d, rows):
    """Reuse the first lot only when there is exactly one current, compatible offer."""
    import nsfw_policy
    from storage import meta
    if any(single_post_disagreement(d, old) for old in rows):
        d.update(identity_ambiguous=True, identity_issue='Различаются условия, артикул или возрастные сведения публикации.')
        return True
    if d.get('variant') or not d.get('source_photo_count'):
        return False
    candidates = [old for old in rows if not old.get('variant') and old.get('source_photo_count')
                  and post_heading(old) != post_heading(d)
                  and same_post_characters(old.get('character'), d.get('character'))]
    if not candidates:
        return False
    old = candidates[0]
    if len(rows) != 1 or not same_single_post(d, old):
        d.update(identity_ambiguous=True, identity_issue='Сверьте редакцию, продавца, параметры и состав предложения.')
        return True
    if single_post_protected(c, d, old):
        d.update(identity_ambiguous=True, identity_issue='Есть отдельное решение по товару или категории. Нужна сверка.')
        return True
    # Keep the original lot. A review already recorded against the headline
    # also fixes its identity, so a later extraction cannot orphan the answer.
    detail = old if post_heading(d) else d
    old_identity = nsfw_policy.identity(old)
    protected = any(meta(c, prefix + old_identity) for prefix in ('nsfw:feedback:', 'nsfw:review:'))
    current = dict(old if protected else detail, key=old['key'], lot=old['lot'])
    if not protected and not post_heading(d):
        current['post_original_key'] = d['key']
    if protected and not old.get('nsfw_status') and d.get('nsfw_status'):
        current.update(nsfw=d.get('nsfw'), nsfw_status=d.get('nsfw_status'), nsfw_reason=d.get('nsfw_reason'))
    if old.get('nsfw_status') or old.get('nsfw'):
        current.update(nsfw=old.get('nsfw'), nsfw_status=old.get('nsfw_status'), nsfw_reason=old.get('nsfw_reason'))
    d.update(current, matched_by='Одна публикация и подтверждённая комплектация')
    return True


def resolve(c,d,extra=()):
    """A resolved key keeps stable edition links even if sellers spell a name differently."""
    from storage import meta,remember
    original=d['key']
    manual=meta(c,'manual-catalog-model:'+digest(d['url'])) if seller_catalog_sku(d) else None
    if not manual:manual=meta(c,'manual-edition:'+d['lot'])
    if manual and c.execute('SELECT 1 FROM editions WHERE key=?',(manual['key'],)).fetchone():
        d.update(key=manual['key'],lot=manual['lot'],matched_by='Связь подтверждена вручную')
        if manual.get('label'):d.update(name=manual['label'],model_family=manual['label'])
        for field in ('character','variant'):
            if field in manual:d[field]=manual[field]
        return d
    verified=meta(c,'verified-source-edition:'+d['lot'],{})
    if verified and verified.get('original_key')==original and not meta(c,'edition:ambiguous:'+original):
        from nsfw_policy import identity as source_identity
        conflict=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',sorted((original,verified['key']))).fetchone()
        saved=c.execute('SELECT value FROM listings WHERE lot=? AND edition=?',(verified['lot'],verified['key'])).fetchone()
        if saved and (not conflict or conflict[0]=='same') and verified['identity']==source_identity(d)==source_identity(json.loads(saved[0])):
            d.update(key=verified['key'],lot=verified['lot'],matched_by='Совпадение комплектации и полной галереи')
            return d
    ambiguous=bool(meta(c,'edition:ambiguous:'+original))
    key=digest('ambiguous source edition',original,d['url'],norm(d['vendor'])) if ambiguous else meta(c,'edition:'+original) or original
    rows=[json.loads(r[0]) for r in c.execute("""SELECT value FROM listings
        WHERE NOT coalesce(json_extract(value,'$.source_replaced'),0)
          AND NOT coalesce(json_extract(value,'$.source_disabled'),0)""")]
    import sale_policy
    rows.extend(dict(row) for row in extra if not row.get('source_disabled') and not sale_policy.source_disabled(c,row.get('url')))
    if d.get('source_fingerprint') and d.get('shop_id') and not ambiguous:
        same_url=[other for other in rows if other['url']==d['url'] and not other.get('source_superseded')]
        if not same_url:
            import nsfw_policy
            reviewed = nsfw_policy.single_post_review(c, d)
            if reviewed:
                for field in ('name', 'character', 'franchise', 'maker', 'scale', 'variant', 'evidence', 'tags'):
                    d[field] = reviewed[field]
                d.update(nsfw_policy.apply_feedback(c, d))
        if resolve_single_post(c, d, same_url):
            return d
        if not any(other.get('lot')==d['lot'] for other in same_url):
            equivalent=[other for other in same_url if other.get('lot') and repeated_import(d,other)]
            if len(equivalent)==1:
                old=equivalent[0]
                prior=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',
                                sorted((old['key'],original))).fetchone()
                if (key in (original,old['key']) and (not prior or prior[0]=='same')
                        and not meta(c,'manual-edition:'+old['lot']) and not meta(c,'edition:ambiguous:'+old['key'])):
                    if _separated(c,original,old['key']):return d
                    d.update(old,matched_by='Повторное предложение из того же поста')
                    return d
        if len(same_url)==1 and (same_post_reparse(d,same_url[0]) or same_post_reparse(same_url[0],d)
                or _source_reparse(c,same_url[0],d) or _source_reparse(c,d,same_url[0])
                or same_post_offer(d,same_url[0]) or (
                legacy_post(d) and detailed_post_offer(d,same_url[0])) or (
                same_url[0].get('post_original_key')==original and same_url[0].get('shop_id')==d['shop_id']
                and not incompatible(d,same_url[0]) and d.get('variant')==same_url[0].get('variant')
                and same_post_characters(d.get('character'),same_url[0].get('character'))
                and dispatch_origin(d)==dispatch_origin(same_url[0]))):
            old=same_url[0]
            veto=c.execute("SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=? AND decision!='same'",
                           sorted((old['key'],original))).fetchone()
            if (old.get('lot') and key in (original,old['key']) and not veto
                    and not meta(c,'manual-edition:'+old['lot']) and not meta(c,'edition:ambiguous:'+old['key'])):
                if _separated(c,original,old['key']):return d
                if post_heading(d):
                    d.update(verified_stock_quote(old))
                    if d['price']!=old['price']:
                        d['matched_by']='Уточнена полная цена того же объявления'
                        return d
                else:
                    d.update(verified_stock_quote(d))
                    d.update(key=old['key'],lot=old['lot'],post_original_key=original)
                d['matched_by']='Повторный разбор одного объявления'
                return d
    sku=seller_catalog_sku(d)
    if sku:
        same={(other['key'],other['lot']) for other in rows if other.get('lot') and seller_catalog_sku(other)==sku
              and other['url']==d['url'] and not incompatible(d,other)}
        if len(same)==1:
            stored_key,stored_lot=next(iter(same));d.update(key=stored_key,lot=stored_lot,matched_by='Точный артикул и ссылка магазина')
            return d
        if any(other['key']==key and seller_catalog_sku(other) and seller_catalog_sku(other)!=sku for other in rows):
            remember(c,'edition:ambiguous:'+original,True)
            key=digest('catalog SKU',original,sku);ambiguous=True
    conflicts=set()
    release_conflicts=set()
    candidates={}
    for other in rows:
        other['jan']=barcode(other)
        if release_disagreement(d, other):
            release_conflicts.add(other['key'])
            conflicts.add(other['key'])
            continue
        if incompatible(d,other):
            conflicts.add(other['key'])
            continue
        if other['url']==d['url'] and other['key']==key:
            continue
        # Cross-category matches belong in the family layer. Reusing another
        # edition here could also reuse its lot on the next import.
        if category_differs(d,other):
            continue
        reason=identity(d,other)
        if reason:
            candidates[other['key']]=reason
    valid={k:r for k,r in candidates.items() if k not in conflicts}
    if key in release_conflicts:
        # The ordinary edition key omits production and model_family. Keep the
        # split stable on reimport, even when an old alias points to a mixed key.
        key = digest('release', original, d.get('production'), d.get('model_family'),
                     d.get('variant'), d.get('franchise'), d.get('character'))
        d['identity_ambiguous'] = True
    elif key in conflicts:
        from local_extract import article_codes
        codes=sorted(code.casefold() for code in article_codes(d))
        discriminator=sku or ('|'.join(codes) if codes else '')
        key=digest(original,d.get('jan'),d.get('height_cm'),d.get('variant'),discriminator) if discriminator else digest(original,d.get('jan'),d.get('height_cm'),d.get('variant'))
    exact={k for k,v in valid.items() if v=='JAN'}
    keys=exact or set(valid)
    if len(keys)==1 and (not ambiguous or exact) and not any(other['key']==key for other in rows):
        candidate=next(iter(keys))
        if _separated(c,original,candidate):return d
        key=candidate
        d['matched_by']=valid[key]
        ambiguous=False
    if ambiguous:d['identity_ambiguous']=True
    if key!=original:
        d.update(key=key,lot=digest(key,d['url'],norm(d['vendor'])))
    d['lot']=meta(c,'lot:'+d['lot'],d['lot'])
    return d
