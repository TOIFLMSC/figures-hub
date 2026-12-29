"""Per-edition verification. Fetch only the specifically saved model, outside SQLite."""
import json
import discovery
import sale_policy
import re
import time
import vk_bridge
import catalog_bridge
import collection_sources
from uuid import uuid4

import storage as s
import telegram_bridge as tg
from domain import Item, now, norm, since, canonical_scale, score, digest
from edition_checks import barcode, jan, availability
from stores import prepare
from tariffs import _sources,item_sources

PREFIX='compare:'


def sources(c):
    import sale_policy
    return {v['url']:shop for shop in collection_sources.shops(c) for v in shop['sources']
            if v['role'] not in ('Отзывы','Правила') and not sale_policy.source_disabled(c,v['url'])}


def enqueue(c,key):
    if not c.execute('SELECT 1 FROM editions WHERE key=? AND favorite=1',(key,)).fetchone():
        raise LookupError()
    job=s.meta(c,PREFIX+key,{})
    job.update(run=uuid4().hex,queued=now(),pending=list(sources(c)),retry=0)
    s.remember(c,PREFIX+key,job)


def cancel(c,key):
    job=s.meta(c,PREFIX+key,{})
    if job:
        job.update(run=None,pending=[])
        s.remember(c,PREFIX+key,job)


def record(c,key,url,state,detail='',links=(),checked=None):
    job=s.meta(c,PREFIX+key,{})
    job.setdefault('checks',{})[url]=dict(state=state,detail=detail,checked=checked or now(),links=list(links))
    job['pending']=[v for v in job.get('pending',[]) if v!=url]
    s.remember(c,PREFIX+key,job)


def describe(c,groups,*,compact=False):
    shops=sources(c)
    for group in groups:
        job=s.meta(c,PREFIX+group['key'],{})
        report=[]
        offer_sources=[item_sources(d) for d in group['offers']]
        for url,shop in shops.items():
            known=sum(url.lower() in entry for entry in offer_sources)
            check=job.get('checks',{}).get(url,{}).copy()
            if url in job.get('pending',[]):
                check.update(state='pending',detail='Проверка в очереди')
            check.setdefault('state','saved' if known else 'untried')
            if compact:
                if known or check['state']!='untried' or len(check)>1:
                    report.append(dict(check,url=url,known=known))
            else:
                report.append(dict(check,url=url,shop=shop.get('name','Магазин'),known=known))
        group['coverage']=report
        group['queued']=bool(job.get('pending'))
    if compact:
        return {url:shop.get('name','Магазин') for url,shop in shops.items()}


def variants(text):
    return set(re.findall(r'\b(?:dx|deluxe|ex|standard|limited|premium|комплект|набор|эксклюзив\w*|стандарт\w*|бюст|верси[ияй]|вариант\w*)\b',norm(text)))


def compact(text):
    return norm(text).replace(' ','')


def terms(d):
    names=[x.strip() for x in d['character'].split(' / ') if x.strip()]
    if not names:
        names=[d['name'].split(' · ')[0]]
    return list(dict.fromkeys(v for v in [barcode(d),*names[:4],d['maker']] if v))[:6]


def assess(d,text):
    """Allow automatic association only when the identifiers agree."""
    found={jan(m) for m in re.findall(r'(?<!\d)(?:\d{13}|\d{8})(?!\d)',text)}-{''}
    code=barcode(d)
    if code and found and code not in found:
        return ''
    scales={canonical_scale(v) for v in re.findall(r'(?<!\d)1\s*[:/]\s*\d{1,2}(?!\d)',text)}
    heights={float(v.replace(',','.')) for v in re.findall(
        r'(?:высота|размер|height)\s*:\s*(?:В(?:/Ш/Г)?\s*[:\-]?\s*)?(\d+(?:[.,]\d+)?)\b(?!\s*[:/]\d)',text,re.I)}
    if scales and d['scale'] and d['scale'] not in scales:
        return ''
    if heights and d['height_cm'] and min(abs(d['height_cm']-x) for x in heights)>0.5:
        return ''
    maker=compact(re.sub(r'\s+studio$','',d['maker'],flags=re.I))
    names=[norm(v) for v in d['character'].split(' / ') if v]
    named=any(' '+name+' ' in ' '+norm(text)+' ' for name in names)
    if code and found=={code} and not variants(text):
        return 'JAN'
    if not maker or maker not in compact(text) or not named:
        return ''
    # A seller may use the same dimensions for two costumes. Any unrecognised
    # title tokens require review, even when the product line is identical.
    allowed=set(norm(' '.join([d['character'],d['maker'],d['franchise'],
                'от высота размер предзаказ открыт фигурка статуя в наличии studio figure'])).split())
    title=norm(re.sub(r'1\s*[:/]\s*\d{1,2}', '',text.strip().splitlines()[0]))
    if (norm(d['name']) in names and not set(title.split())-allowed and
            len(scales)==len(heights)==1 and d['height_cm'] and d['scale'] and
            len(maker)>=3 and not variants(text) and not variants(d['name']) and
            ' · ' not in d['name'] and not d.get('variant') and len(names)<=2):
        return 'Студия, персонаж, масштаб и высота'
    return 'Сверить версию'


def quote(d,post,reason,shop):
    """Only handle unambiguous single-price posts. Leave multi-SKU posts for review."""
    if sale_policy.bookari_live_photo(post) or sale_policy.mixed_sale_reason(post):return
    t=post['text']
    prices=re.findall(r'(?im)^\s*(?:полная стоимость|цена)\s*:\s*([\d \u00a0]+)\s*(руб|₽|йен|иен|JPY|юан|CNY)',t)
    deposits=re.findall(r'(?im)^\s*депозит\s*:\s*([\d \u00a0]+)\s*(?:руб|₽)',t)
    if (len(prices)!=1 or len(deposits)>1 or reason not in ('JAN','Студия, персонаж, масштаб и высота')
            or not re.search(r'предзаказ|в наличии',t,re.I)):
        return
    def number(v):
        return int(''.join(v.split()))
    raw,unit=prices[0]
    currency='RUB' if unit.lower() in ('руб','₽') else 'JPY' if unit.lower() in ('йен','иен','jpy') else 'CNY'
    dep=number(deposits[0]) if deposits and currency=='RUB' else None
    if dep and dep>number(raw):
        return
    day=post['date'][:10]
    status='preorder' if 'предзаказ' in t.lower() else 'stock'
    if day<since(1):
        status='archive'
    fields={k:d[k] for k in ('name','character','maker','franchise','scale','height_cm','nsfw')}
    return Item(**fields,jan=barcode(d) if reason=='JAN' else '',date=day,vendor=shop.get('name','Магазин'),url=post['url'],source_url=post.get('source',''),status=status,
                price=number(raw),deposit=dep,currency=currency,source_fingerprint=digest(post['text']),
                evidence='Цена на дату публикации. Сопоставление по признакам издания. '+t[:850]).model_dump()


def add(c,group,raw,shops,reason,post=None):
    """Attach a verified source without changing user notes or scheduling alerts."""
    if sale_policy.bookari_live_photo(post or raw):raise ValueError('Публикация с живыми фото Bookari.')
    if sale_policy.mixed_sale_reason(post or raw) or sale_policy.bulk_excluded_item(c,raw,post):
        raise ValueError('Сборная публикация исключена из каталога.')
    if not collection_sources.allows(collection_sources.policy(c),raw):raise ValueError('Источник вне разрешённого списка.')
    item=Item.model_validate(prepare(raw,shops)).normalized()
    if not item.get('shop_id') or not group['favorite']:
        raise ValueError('Нужен подключённый магазин и избранная модель')
    intended_lot=digest(group['key'],item['url'],norm(item['vendor']))
    manual=s.meta(c,'manual-edition:'+item['lot']) or s.meta(c,'manual-edition:'+intended_lot)
    if not manual:
        for row in c.execute("SELECT lot FROM listings WHERE json_extract(value,'$.url')=?",(item['url'],)):
            manual=s.meta(c,'manual-edition:'+row[0])
            if manual:
                break
    if manual and manual['key']!=group['key']:
        raise ValueError('Предложение уже привязано вручную. Требуется сверка.')
    item.update(key=group['key'],matched_by=reason,
                lot=intended_lot)
    s.store_item(c,item)
    for ident in group['matches']:
        q=s.get(c,'interests',ident)
        rank=score(q,item)
        if rank and s.accepts(q,item) and s.within(q,item):
            s.remember_interest(c,q,item,rank,live=False,local=True)
            if post:
                s.remember(c,discovery.seen_key(q,post),True)
    return item


def process(path):
    import review_priority
    with s.db(path) as c:
        review_priority.sql_order(c)
        pending=c.execute("""SELECT key,value FROM metadata WHERE key GLOB 'compare:*'
            AND json_array_length(value,'$.pending')>0 AND coalesce(json_extract(value,'$.retry'),0)<=?
            ORDER BY fh_priority(substr(key,?)),json_extract(value,'$.queued') LIMIT 1""",
            (time.time(),len(PREFIX)+1)).fetchone()
        if not pending:
            return
        key=pending[0][len(PREFIX):]
        entry=json.loads(pending[1])
        url=entry['pending'][0]
        shop=sources(c).get(url)
        group=next((g for g in s.library(c) if g['key']==key and g['favorite']),None)
        if not group:
            cancel(c,key)
            return
        is_vk=url.startswith('https://vk.ru/')
        rule=collection_sources.policy(c)
        is_tg=url.startswith('https://t.me/')
        is_yume=url==catalog_bridge.YUME
        if not shop or not ((is_tg and tg.reader_enabled()) or (is_vk and vk_bridge.enabled()) or is_yume):
            reason='Для ВК нужен отдельный веб-поиск' if url.startswith('https://vk.') else 'Источник не подключён'
            record(c,key,url,'blocked',reason)
            return
        d=max(group['offers'],key=lambda v:(bool(barcode(v)),bool(v.get('scale')),bool(v.get('height_cm'))))
        known={item['url'] for item in group['offers']}
        links=[v['url'] for v in group['offers'] if url.lower() in item_sources(v)]
        ids=[int(link.rsplit('/',1)[1]) for link in links if is_tg and link.rsplit('/',1)[1].isdecimal()]
    if is_yume:
        try:
            cards,issues=catalog_bridge.search(shop,terms(d))
        except catalog_bridge.CatalogError as exc:
            cards,issues=[],[str(exc)]
        with s.db(path) as c:
            if s.meta(c,PREFIX+key,{}).get('run')!=entry['run'] or sources(c).get(url)!=shop:
                return
            choices=[v['url'] for v in cards if norm(v['maker'])==norm(d['maker']) and
                     norm(v['character']) in {norm(x) for x in d['character'].split(' / ')}]
            record(c,key,url,'review' if choices else 'partial' if issues else 'empty',
                   'Каталог магазина: сверить комплектации. '+(' '.join(issues) if issues else ''),choices[:10])
        return
    try:
        if is_vk:
            owner=rule['walls'][url] if rule else None
            current=vk_bridge.recheck(url,links,expected_owner=owner)
            gone=[]
            posts,more,bounded=vk_bridge.search(url,terms(d),since(12),expected_owner=owner)
        else:
            current,gone=tg.recheck(url,ids[:50]) if ids else ([],[])
            posts=tg.search(url,terms(d),since(12),limit=100)
            more=len(posts)>=100
            bounded=False
        candidates=[(p,assess(d,p['text'])) for p in posts if p['url'] not in known and not sale_policy.bookari_live_photo(p)
                    and not sale_policy.mixed_sale_reason(p)]
        choices=[(p,r) for p,r in candidates if r]
    except (tg.TelegramError,vk_bridge.VKError) as e:
        with s.db(path) as c:
            active=s.meta(c,PREFIX+key,{})
            if active.get('run')==entry['run']:
                if getattr(e,'retry_after',None):
                    active['retry']=time.time()+e.retry_after+1
                    s.remember(c,PREFIX+key,active)
                else:
                    record(c,key,url,'blocked',str(e))
        return
    with s.db(path) as c:
        if s.meta(c,PREFIX+key,{}).get('run')!=entry['run'] or sources(c).get(url)!=shop:
            return
        group=next((g for g in s.library(c) if g['key']==key and g['favorite']),None)
        if not group:
            cancel(c,key)
            return
        added=False
        if len(choices)==1 and len(posts)<100:
            p,reason=choices[0]
            try:
                raw=quote(d,p,reason,shop)
                if raw and not any(x['url']==p['url'] for x in group['offers']):
                    add(c,group,raw,[shop],reason,p)
                    choices=[]
                    added=True
            except (ValueError,OverflowError):
                pass  # A malformed quote remains a review link, never a zero price.
        corrections=[]
        live={p['url']:p for p in current}
        for item in group['offers']:
            link=item['url']
            if url.lower() not in item_sources(item):
                continue
            stored=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(item['lot'],)).fetchone()[0])
            post=live.get(link)
            if not post:
                if is_tg and link.rsplit('/',1)[1].isdecimal() and int(link.rsplit('/',1)[1]) in gone:
                    stored.update(status='archive',evidence='Публикация больше недоступна. '+stored['evidence'])
                    if 'публикация больше недоступна' not in item['evidence'].lower():
                        s.store_item(c,stored)
                    corrections.append(link)
                continue
            text=post['text']
            state=availability(dict(stored,status='archive',evidence=text,tags=[]))
            if state['code'] in ('sold','ended') and stored['status']!='archive':
                stored.update(status='archive',tags=stored['tags']+[state['label']],
                              evidence=state['reason']+' '+stored['evidence'])
                s.store_item(c,stored)
            elif item.get('price') and re.search(r'(?im)^\s*(?:цена|фулл цена|полная стоимость)\s*:',text):
                quoted=re.findall(r'(?im)^\s*(?:цена|фулл цена|полная стоимость)\s*:\s*([0-9 \u00a0]+)',text)
                if quoted and str(int(item['price'])) not in {''.join(n.split()) for n in quoted}:
                    corrections.append(link)
                    if stored['status']!='archive':
                        stored.update(status='archive',evidence='Цена в публикации изменилась. Сверьте комплектацию. '+stored['evidence'])
                        s.store_item(c,stored)
        found=added or bool(current)
        outcome='review' if choices or corrections else 'partial' if more or bounded or len(ids)>50 else 'found' if found else 'empty'
        note='Изменились цена или доступность. ' if corrections else ''
        record(c,key,url,outcome,note+'За 12 месяцев просмотрено публикаций — '+str(len(posts)),
               (corrections+[p['url'] for p,_ in choices])[:10])
