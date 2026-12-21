"""Public storefront search for YumeGram. Fetch only its approved host."""
from html import unescape
import http.client
import json
import re
from urllib.parse import urlencode,urlsplit

from domain import now,match_score,canonical_scale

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
    scale=re.search(r'масштаб[а-я]*\s*(1\s*[/ :]\s*\d+)',description,re.I)
    height=re.search(r'высот[а-я]*\s*[—–:\-]?\s*(\d+(?:[.,]\d+)?)\s*см',description,re.I)
    text=unescape(re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>',' ',html))
    text=re.sub(r'\s+',' ',re.sub(r'<[^>]+>',' ',text))
    # The site's JSON-LD uses OutOfStock even for open preorders. Check visible purchase state.
    purchase=re.search(r'(?i)(Предзаказ|В наличии|Под заказ|Распродано)\s+Комплектация',text)
    status={'предзаказ':'preorder','в наличии':'stock','под заказ':'order','распродано':'archive'}.get(
        purchase[1].lower() if purchase else '', 'archive')
    price=offer.get('price')
    if type(price) not in (int,float) or not price>0 or offer.get('priceCurrency')!='RUB':
        return
    image=card.get('image','')
    if isinstance(image,list):
        image=next((v for v in image if isinstance(v,str)),'')
    variant=title.split(maker,1)[-1].strip() if maker in title else ''
    return dict(_catalog=True,name=title,character=character,franchise=franchise,maker=maker,variant=variant[:150],
                scale=canonical_scale(scale[1]) if scale else '',height_cm=float(height[1].replace(',','.')) if height else None,
                nsfw=False,url=url,image=image if isinstance(image,str) and image.startswith(YUME+'/') else '',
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
