"""Public storefront search for YumeGram. Fetch only its approved host."""
from html import unescape
import http.client
import json
import re
from urllib.parse import urlencode,urlsplit,urljoin

from domain import now,match_score,canonical_scale,norm

YUME='https://yumegram.ru'


class CatalogError(RuntimeError):
    pass


def _get(url):
    parsed=urlsplit(url)
    if parsed.scheme!='https' or parsed.netloc!='yumegram.ru':
        raise CatalogError('Адрес вне каталога магазина.')
    conn=http.client.HTTPSConnection(parsed.hostname,timeout=12)
    try:
        conn.request('GET',parsed.path+('?' + parsed.query if parsed.query else ''),
                     headers={'User-Agent':'Figures Hub catalog reader'})
        response=conn.getresponse()
        raw=response.read(3_000_001)
        if response.status!=200 or len(raw)>3_000_000:
            raise CatalogError('Страница каталога недоступна.')
        return raw.decode('utf8')
    except (OSError,ValueError,http.client.HTTPException):
        raise CatalogError('Не удалось прочитать каталог.') from None
    finally:
        conn.close()


def blocks(html):
    for content in re.findall(r'(?is)<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',html):
        try:
            obj=json.loads(content)
        except ValueError:
            continue
        if isinstance(obj,dict):
            yield obj


def gallery_urls(html,card):
    raw=card.get('image',[])
    raw=list(raw) if isinstance(raw,list) else [raw]
    # The storefront's main gallery links to originals. Avoid thumbnails and
    # the separate slider of other products/variant previews.
    main=re.search(r'(?is)<div[^>]+data-slider=["\']product-with-thumbs["\'][^>]*>(.*?)<div[^>]+data-slider=["\']product-thumbs["\']',html)
    if not main:
        # Some cards have the single main slider even when their JSON-LD
        # cover is a placeholder. Keep only its contiguous slide children.
        main=re.search(r'(?is)<div[^>]+class=["\']product__aside-picture product-picture["\'][^>]*>\s*<div[^>]+data-slider=["\']product["\'][^>]*>\s*<div[^>]+class=["\']swiper-wrapper["\'][^>]*>((?:\s*<div[^>]+class=["\']swiper-slide["\'][^>]*>.*?</div>)*?)\s*</div>',html)
    if main:
        originals=re.findall(r'(?i)<a[^>]+href=["\'](/upload/iblock/[^"\']+)["\']',main[1])
        if originals:
            original_names={v.rsplit('/',1)[-1] for v in originals}
            raw=originals+[v for v in raw if not isinstance(v,str) or v.rsplit('/',1)[-1] not in original_names]
    # JSON-LD and the storefront's exact product slider are authoritative.
    # A global itemprop/image scan can pick recommendations and other models.
    urls=[]
    for value in raw:
        if isinstance(value,dict):
            value=value.get('url') or value.get('contentUrl')
        if not isinstance(value,str) or not value:
            continue
        url=urljoin(YUME,value)
        if url.startswith(YUME+'/') and re.search(r'(?i)\.(?:jpe?g|png|webp)(?:\?|$)',url):
            urls.append(url)
    return list(dict.fromkeys(urls))[:100]


def photos(url,*,expected_price=None,expected_status=None):
    html=_get(url)
    card=next((v for v in blocks(html) if v.get('@type')=='Product'),{})
    if not card or card.get('offers',{}).get('url','').rstrip('/')!=url.rstrip('/'):
        raise CatalogError('Карточка магазина изменилась.')
    if expected_price is not None or expected_status is not None:
        current=product(html,url,dict(name='Каталог',id=0))
        if not current or (expected_price is not None and current['price']!=expected_price) or (expected_status is not None and current['status']!=expected_status):
            raise ValueError('Цена или наличие в каталоге изменились.')
    return gallery_urls(html,card)


def product(html,url,shop):
    data={b.get('@type'):b for b in blocks(html) if isinstance(b.get('@type'),str)}
    card=data.get('Product',{})
    offer=card.get('offers',{})
    crumbs=data.get('BreadcrumbList',{}).get('itemListElement',[])
    if not isinstance(offer,dict) or offer.get('url','').rstrip('/')!=url.rstrip('/') or len(crumbs)<5:
        return
    title=card.get('name','')
    character=crumbs[-2].get('name','').removeprefix('Фигурки ')
    franchise=crumbs[-3].get('name','').removeprefix('Фигурки ')
    maker=card.get('brand',{}).get('name','')
    if not all((title,character,franchise,maker)):
        return
    description=card.get('description','')
    variant=title.split(maker,1)[-1].strip() if maker in title else ''
    # A product can share one description among several child SKUs. Use the
    # section whose heading names the selected option, never another section's dimensions.
    sections=[part for part in re.split(r'\n\s*\n',description.strip())
              if variant and norm(part.splitlines()[0])==norm(variant)] if description.strip() else []
    selected=sections[0] if len(sections)==1 else ''
    dimensions=selected or description
    scale=re.search(r'масштаб[а-я]*\s*(1\s*[/ :]\s*\d+)',dimensions,re.I)
    scales=re.findall(r'(?<!\d)(1\s*[/ :]\s*\d+)\b',variant)
    if len(scales)==1:scale_value=canonical_scale(scales[0])
    else:scale_value=canonical_scale(scale[1]) if scale else ''
    height=re.search(r'высот[а-я]*\s*[—–:\-]?\s*(\d+(?:[.,]\d+)?)\s*см',dimensions,re.I)
    if not height and selected:
        height=re.search(r'размер\s*:\s*В\s*/\s*Ш\s*/\s*Г\s*:\s*(\d+(?:[.,]\d+)?)\s*см',selected,re.I)
    if selected:
        heading=re.search(r'(?im)^Персонажи\s*:\s*([^\n]+)',description)
        names=[list(map(str.strip,name.split('/'))) for name in heading[1].split(',')] if heading else []
        if len(names)>1 and all(group[0] for group in names):
            choice=norm(re.sub(r'(?<!\d)1\s*[/ :]\s*\d+\b','',variant))
            matching=[group[0] for group in names if any(choice==norm(alias) or len(choice)>=3 and choice in norm(alias).split() for alias in group)]
            if len(matching)==1:character=matching[0]
            elif len(names)==2 and re.fullmatch(r'(?:сет|набор|комплект) из (?:двух|2)',choice):character=', '.join(group[0] for group in names)
    text=unescape(re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>',' ',html))
    text=re.sub(r'\s+',' ',re.sub(r'<[^>]+>',' ',text))
    # The site's JSON-LD uses OutOfStock even for open preorders. Check visible purchase state.
    purchase=re.search(r'(?i)(Предзаказ|В наличии|Под заказ|Распродано)\s+Комплектация',text)
    status={'предзаказ':'preorder','в наличии':'stock','под заказ':'order','распродано':'archive'}.get(
        purchase[1].lower() if purchase else '', 'archive')
    price=offer.get('price')
    if type(price) not in (int,float) or not price>0 or offer.get('priceCurrency')!='RUB':
        return
    images=gallery_urls(html,card)
    image=images[0] if images else ""
    # Keep the original seller spelling for stable offer/edition keys. Family
    # matching and presentation normalize collaboration and version labels.
    return dict(_catalog=True,name=title,character=character,franchise=franchise,maker=maker,variant=variant[:150],
                scale=scale_value,height_cm=float(height[1].replace(',','.')) if height else None,
                nsfw=False,url=url,image=image, gallery_urls=images,source_photo_count=len(images),
                vendor=shop['name']+' · сайт',shop_id=shop['id'],price=price,currency='RUB',
                status=status,condition='unknown',production='unknown',date=now()[:10],
                evidence='Публичная карточка магазина, актуальная цена предложения. Доставка уточняется.')


def search(shop,terms):
    """Use up to three distinct names. Report truncation of large result sets."""
    links={}
    gaps=[]
    for term in list(dict.fromkeys(v.strip() for v in terms if v.strip()))[:3]:
        html=_get(YUME+'/catalog/?'+urlencode({'q':term}))
        for link in re.findall(r'href="(/catalog/[a-zA-Z0-9_/-]+-\d{4,}(?:-\d\d)?/)"',html):
            links[YUME+link]=True
        if len(links)>24:
            gaps.append('YUMEGRAM · первые 24 карточки каталога, уточните героя или вариант.')
            break
    rows=[]
    for url in list(links)[:24]:
        try:
            d=product(_get(url),url,shop)
        except CatalogError as exc:
            gaps.append(url+' · '+str(exc))
            continue
        if d:
            rows.append(d)
    return rows,gaps


def hydrate_one(path):
    """Refresh gallery URLs of one saved, approved catalog offer without changing its price."""
    import review_priority
    import storage as s
    import time
    with s.db(path) as db:
        if not any(v['url'].rstrip('/')==YUME and v['role'] not in ('Правила','Отзывы')
                   for shop in s.rows(db,'shops') for v in shop['sources']):
            return False
        review_priority.sql_order(db)
        row=db.execute("""SELECT l.lot,l.value FROM listings l LEFT JOIN metadata m
                    ON m.key='catalog-gallery:'||l.lot
                    WHERE json_extract(l.value,'$.url') LIKE ? AND
                    coalesce(json_extract(m.value,'$.until'),0)<=?
                    AND (m.key IS NULL OR json_extract(m.value,'$.state')='retry')
                    ORDER BY fh_priority(l.edition),l.rowid DESC LIMIT 1""",(YUME+'/catalog/%',time.time())).fetchone()
        if not row:
            return False
        lot=row['lot']
        original=json.loads(row['value'])
    try:
        images=photos(original['url'])
        if not images:
            raise CatalogError('Галерея пока недоступна.')
        with s.db(path) as db:
            current=db.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
            if current:
                d=json.loads(current[0])
                d.update(gallery_urls=images,source_photo_count=len(images))
                d=s.owner_gallery_order(db,d)
                db.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(d),lot))
                s.remember(db,'catalog-gallery:'+lot,dict(state='checked',count=len(images),at=now()))
    except (CatalogError,OSError,ValueError):
        with s.db(path) as db:
            s.remember(db,'catalog-gallery:'+lot,dict(state='retry',until=time.time()+600))
    return True


def cache_gallery_one(path):
    """Fingerprint one saved catalogue gallery, reusing cached images across offers."""
    from concurrent.futures import ThreadPoolExecutor
    import time
    import storage as s
    import albums
    import public_media
    import review_priority
    from domain import digest
    with s.db(path) as c:
        if not any(v['url'].rstrip('/')==YUME and v['role'] not in ('Правила','Отзывы')
                   for shop in s.rows(c,'shops') for v in shop['sources']):
            return False
        review_priority.sql_order(c)
        row=c.execute("""SELECT l.lot,l.value FROM listings l LEFT JOIN metadata m ON m.key='catalog-cache:'||l.lot
            WHERE json_extract(l.value,'$.url') LIKE ?
              AND coalesce(json_array_length(json_extract(l.value,'$.gallery_urls')),0)>0
              AND EXISTS(SELECT 1 FROM json_each(l.value,'$.gallery_urls') u
                         WHERE NOT EXISTS(SELECT 1 FROM json_each(l.value,'$.gallery_cache') g WHERE g.key=u.value))
              AND coalesce(json_extract(m.value,'$.until'),0)<=?
            ORDER BY fh_priority(l.edition),EXISTS(SELECT 1 FROM matches WHERE lot=l.lot) DESC,l.rowid DESC
            LIMIT 1""",(YUME+'/catalog/%',time.time())).fetchone()
        if not row:
            return False
        lot=row['lot']
        original=json.loads(row['value'])
        s.remember(c,'catalog-cache:'+lot,dict(until=time.time()+180))
    mapping=dict(original.get('gallery_cache',{}))
    pending=[url for url in original['gallery_urls'] if url not in mapping]
    def one(url):
        if not url.startswith(YUME+'/') or urlsplit(url).netloc!='yumegram.ru':
            return url,None
        key='catalog-photo:'+digest(url)
        with s.db(path) as c:
            entry=s.meta(c,key,{})
        name=entry.get('original')
        if name and albums.cached(path.parent,name):
            return url,name
        try:
            name=albums.cache(path.parent,public_media.fetch(url,{'yumegram.ru'},30_000_000))
            albums.file_fingerprint(path.parent,name)
            with s.db(path) as c:
                s.remember(c,key,{**s.meta(c,key,{}),'original':name})
            return url,name
        except (OSError,ValueError):
            return url,None
    with ThreadPoolExecutor(max_workers=3) as pool:
        mapping.update({url:name for url,name in pool.map(one,pending) if name})
    with s.db(path) as c:
        row=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
        if row:
            current=json.loads(row[0])
            combined={**current.get('gallery_cache',{}),**mapping}
            current['gallery_cache']={url:combined[url] for url in current.get('gallery_urls',[]) if url in combined}
            c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(current),lot))
            s.remember(c,'catalog-cache:'+lot,dict(until=time.time()+3600 if len(current['gallery_cache'])<len(current.get('gallery_urls',[])) else 0))
    return True


def delivery_photos(path,urls):
    """Cache verified catalog originals and uploadable copies, shared across variants."""
    from concurrent.futures import ThreadPoolExecutor
    import storage as s
    import albums
    import public_media
    from domain import digest
    import sale_policy
    with s.db(path,read_only=True) as c:
        if sale_policy.source_disabled(c,YUME):return {}

    def one(url):
        if not url.startswith(YUME+'/') or urlsplit(url).netloc!='yumegram.ru':
            raise CatalogError('Фотография вне каталога магазина.')
        key='catalog-photo:'+digest(url)
        with s.db(path) as db:
            cached=s.meta(db,key,{})
        data=albums.cached(path.parent,cached.get('telegram'))
        original=albums.cached(path.parent,cached.get('original'))
        if data and original:
            return data,cached['original']
        try:
            raw=original or public_media.fetch(url,{'yumegram.ru'},30_000_000)
            transport=albums.telegram_photo(raw)
            name=albums.cache(path.parent,transport)
            original_name=albums.cache(path.parent,raw)
            with s.db(path) as db:
                s.remember(db,key,dict(original=original_name,telegram=name))
            return transport,original_name
        except (ValueError,OSError) as exc:
            raise CatalogError('Не удалось подготовить оригинал фото для Telegram.') from None

    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(one,urls))
    return [v[0] for v in results],[v[1] for v in results]
