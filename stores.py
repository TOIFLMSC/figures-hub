"""Import user-selected public addresses, preserving per-channel roles."""
import re
from urllib.parse import urlsplit
from uuid import uuid4
import storage as s
from domain import Shop,now


def parse_list(raw):
    blocks=[]
    for block in re.split(r'\n[ \t]*\n+',raw.strip().replace('\r','')):
        name=''
        addresses={}
        for line in block.splitlines():
            line=line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('@'):
                line='https://t.me/'+line[1:]
            if re.match(r'^(?:t\.me|vk\.ru|vk\.com)/',line,re.I):
                line='https://'+line
            if not line.startswith('https://'):
                if name or addresses or '://' in line:
                    raise ValueError('Проверьте название и пустые строки между магазинами.')
                name=line
                continue
            u=urlsplit(line)
            h={'t.me':'t.me','vk.com':'vk.ru','vk.ru':'vk.ru'}.get(u.netloc.lower())
            if not h:
                if u.scheme=='https' and u.hostname==u.netloc and u.path in ('','/') and not u.query and not u.fragment:
                    url='https://'+u.hostname
                    addresses[url]=dict(url=url,role='Все данные')
                    continue
                raise ValueError('Укажите главную страницу сайта магазина.')
            page=u.path.strip('/').lower()
            url=f'https://{h}/{page}'
            role='Правила' if page.startswith('topic-') else 'Наличие' if page.endswith('instock') else 'Все данные'
            addresses[url]=dict(url=url,role=role)
        if addresses:
            blocks.append(Shop(name=name or next(iter(addresses)).split('/')[-1],sources=list(addresses.values())))
    if not blocks:
        raise ValueError('Нет адресов')
    return blocks


def snapshot(c,q):
    if q.get("rules") or q.get("summary") or q.get("tariffs"):
        s.save(c,'reports',dict(shop=q['id'],checked=q.get('checked',now()),summary=q.get('summary',''),
                                 rules=q.get('rules',[]),tariffs=q.get('tariffs',[]),sources=q['sources'],gaps=q.get('gaps',[])))


def upsert(c,data,enqueue=True):
    import sale_policy
    urls={source.url for source in data.sources}
    if any(sale_policy.source_disabled(c,url) for url in urls):
        raise ValueError('Для YumeGram используются только источники Telegram и VK.')
    if len(urls)!=len(data.sources):
        raise ValueError("Адрес повторяется")
    for row in s.rows(c,"shops"):
        if row['id']!=data.id and urls.intersection(v["url"] for v in row['sources']):
            raise ValueError("Источник уже связан с другим магазином")
    tariffs=[]
    if data.id:
        old=s.get(c,'shops',data.id)
        snapshot(c,old)
        enabled={v.url for v in data.sources if v.role not in ('Правила','Отзывы')}
        tariffs=[t for t in old.get("tariffs",[]) if t['source'] in enabled]
    key=s.save(c,'shops',dict(data.model_dump(),revision=uuid4().hex,summary='',rules=[],gaps=[],tariffs=tariffs))
    if data.id:
        prior={v['url'].lower() for v in old['sources'] if v['role'] not in ('Правила','Отзывы')}
        current={url.lower() for url in enabled}
        if prior!=current:
            _reprice(c,prior|current)
    if enqueue:
        s.enqueue(c,'shops',key)
    return key


def prepare(item,shops):
    from tariffs import apply_tariffs,item_sources,describe
    urls=item_sources(item)
    owners=[shop for shop in shops if any(v['url'].lower() in urls and v['role'] not in ('Правила','Отзывы')
                                           for v in shop['sources'])]
    if len(owners)==1:
        item=dict(item,shop_id=owners[0]['id'])
    if item.get('production','unknown')=='unknown':
        tags={t.lower() for t in item.get('tags',[])}
        for kind in ('official','replica','studio'):
            if kind in tags:
                item=dict(item,production=kind)
                break
    result=apply_tariffs(item,shops)
    if result!=item and not item.get('raw_costs'):
        result=dict(result,raw_costs={k:item.get(k) for k in ('rate','fee','shipping','evidence')})
    quote=describe(result,shops)
    result['total_range']=quote['total']
    return result


def reprice_item(item,shops):
    """Recompute tariff-derived amounts from original inputs; keep permanent IDs."""
    from domain import Item
    raw=dict(item,**(item.get('raw_costs') or {}),raw_costs=None,shop_id=None,total_range=None)
    updated=Item.model_validate(prepare(raw,shops)).normalized()
    return {**item,**updated,'key':item['key'],'lot':item['lot']}


def describe_costs(library,shops):
    from tariffs import describe
    for edition in library:
        for item in edition['offers']:
            if item.get('price'):
                item['costs']=describe(item,shops)
                item['total_range']=item['costs']['total']
    return library


def estimate(c,parcel):
    import json
    from tariffs import describe
    row=c.execute('SELECT value FROM listings WHERE lot=?',(parcel.lot,)).fetchone()
    if not row:
        raise LookupError()
    return describe(json.loads(row[0]),s.rows(c,'shops'),parcel)


def change_rules(c,shop,tariffs):
    """Re-evaluate only inputs from a matching source. Restore raw fields first."""
    allowed={v['url'] for v in shop['sources'] if v['role'] not in ('Правила','Отзывы')}
    if any(t.source not in allowed for t in tariffs):
        raise ValueError('Выберите источник товаров из этого магазина')
    snapshot(c,shop)
    shop['tariffs']=[t.model_dump() for t in tariffs]
    shop['revision']=uuid4().hex
    s.save(c,'shops',shop)
    return _reprice(c,{url.lower() for url in allowed})


def _reprice(c,allowed):
    import json
    from tariffs import item_sources
    from domain import Item
    shops=s.rows(c,'shops')
    changed=0
    for row in c.execute("SELECT value FROM listings").fetchall():
        old=json.loads(row[0])
        if old.get('source_disabled') or not item_sources(old).intersection(allowed):
            continue
        d=reprice_item(old,shops)
        if (s.signature(old)!=s.signature(d) or old['evidence']!=d['evidence']
                or old.get('shop_id')!=d.get('shop_id') or old.get('total_range')!=d.get('total_range')):
            revised={**old,**d,'lot':old['lot'],'key':old['key']}
            s.store_repriced(c,old,revised)
            s.refresh_listing_links(c,revised)
            changed+=1
    return changed
