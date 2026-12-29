"""Conservative parsing of structured seller cards. Ambiguous posts remain for review."""
import re
from domain import canonical_scale,norm
import sale_policy


def _field(text,labels):
    return next((m.group(1).strip() for m in re.finditer(
        r'(?im)^\s*(?:'+labels+r')\s*:\s*([^\r\n]+)',text)), '')


def _money(value):
    found=re.fullmatch(r'(\d[\d \u00a0\u202f]*(?:[.,]\d{1,2})?)\s*(руб(?:лей|ля|ль)?\.?|₽|RUB|юан(?:ей|я|ь)|CNY|¥|иен(?:а|ы)?|йен(?:а|ы)?|JPY)',value,re.I)
    if not found:
        return None,None
    amount=float(re.sub(r'\s','',found[1]).replace(',','.'))
    units=found[2].casefold()
    currency='RUB' if units in ('₽','rub') or units.startswith('руб') else 'CNY' if units=='cny' or units.startswith('юан') else 'JPY' if units=='jpy' or units.startswith(('иен','йен')) else None
    return (amount,currency) if amount>0 and currency else (None,None)


def published_quote(post,item,offers):
    """Recover a published base amount only when the product and currency are unambiguous."""
    if item.get('price') is not None or item.get('status')!='preorder':return None
    if not re.fullmatch(r'https://t\.me/bookari(?:nsfw|news|statue)/\d+',post.get('url',''),re.I):return None
    if item.get('url')!=post['url'] or not sale_policy.supported(item,post):return None
    text=post.get('text','')
    if re.search(r'(?im)^\s*(?:депозит|аванс|фулл цена|полная стоимость|полная цена)\b',text):return None
    lines=re.findall(r'(?im)^\s*цена(?:\s+(в Японии|в Китае|1\s*[:/]\s*\d+))?\s*:\s*([^\r\n]+)',text)
    if not lines:return None
    by_scale=len(offers)>1
    if by_scale:
        scales=[canonical_scale(d.get('scale') or '') for d in offers]
        if not all(scales) or len(set(scales))!=len(offers) or {canonical_scale(k) for k,_ in lines}!=set(scales):return None
    matches=[]
    for label,value in lines:
        if by_scale and canonical_scale(label)!=canonical_scale(item.get('scale') or ''):continue
        if not by_scale and label.startswith('1') and canonical_scale(label)!=canonical_scale(item.get('scale') or ''):return None
        for part in value.split('/'):
            amount,currency=_money(part.strip())
            if not amount:return None
            if currency==item.get('currency'):matches.append(amount)
    return matches[0] if len(matches)==1 else None


def versioned_preorder(post,original):
    """Recover missing paid editions when every seller price has an explicit heading."""
    url=post.get('url','')
    if (not re.fullmatch(r'https://t\.me/yumegram/\d+',url,re.I) or original.get('url')!=url
            or original.get('status')!='preorder' or original.get('currency')!='RUB'
            or not original.get('model_family') or not original.get('scale') or not original.get('variant')
            or original.get('preorder_bonus') or original.get('identity_ambiguous')):return []
    text=post.get('text','')
    if sale_policy.preview_post(post) or sale_policy.bulk_publication(post,[original]):return []
    article=_field(text,'артикул')
    if not re.fullmatch(r'\d{4,}',article) or _field(text,'масштаб').replace(':','/')!=original['scale']:return []
    if not re.search(r'(?im)^депозит входит в полную стоимость\b',text):return []
    if not all(_field(text,key) for key in ('персонаж','производитель','источник')):return []
    if norm(_field(text,'производитель'))!=norm(original.get('maker','')):return []
    character=norm(original.get('character',''))
    if not character or character not in norm(_field(text,'персонаж')):return []
    blocks=[]
    for block in re.split(r'\n\s*\n',text.replace('\r','')):
        lines=[line.strip() for line in block.splitlines() if line.strip()]
        if not any(re.match(r'(?i)^полная стоимость\s*:',line) for line in lines):continue
        if len(lines) not in (3,4):return []
        title=lines[0]
        if not re.fullmatch(r'(?i)(?:обычная версия(?: \+ DLC)?|стандартная версия|версия (?:[ABC]|18\+|EX|DX|Deluxe|в (?:купальнике|костюме горничной))|делюкс(?:-версия| версия)|Deluxe(?: Version)?|EX Version)',title):return []
        if len(lines)==4 and not re.match(r'(?i)^комплектация\s*:',lines[1]):return []
        if not re.match(r'(?i)^депозит\s*:',lines[-2]) or not re.match(r'(?i)^полная стоимость\s*:',lines[-1]):return []
        deposit,units=_money(_field(block,'депозит'))
        price,currency=_money(_field(block,'полная стоимость'))
        if units!='RUB' or currency!='RUB' or not 0<deposit<=price:return []
        blocks.append((title,price,deposit,_field(block,'комплектация')))
    if not 2<=len(blocks)<=4 or len({norm(v[0]) for v in blocks})!=len(blocks):return []
    if len(blocks)!=len(re.findall(r'(?im)^\s*полная стоимость\s*:',text)):return []
    if len(blocks)!=len(re.findall(r'(?im)^\s*депозит\s*:',text)):return []
    matches=[v for v in blocks if (v[1],v[2])==(original.get('price'),original.get('deposit'))]
    if len(matches)!=1:return []
    result=[dict(original,photo_scope='shared')]
    for title,price,deposit,contents in blocks:
        if title==matches[0][0]:continue
        name=original['model_family']+' — '+title
        if len(name)>260:return []
        item=dict(original,name=name,variant=title,price=price,deposit=deposit,photo_scope='shared',
                  evidence=f'Артикул {article}. {title}. '+('Комплектация: '+contents+'. ' if contents else '')+
                           f'Полная стоимость {price:g} руб., депозит {deposit:g} руб. включён. Доставка отдельно.',
                  nsfw=False,nsfw_status='review',nsfw_reason='',tags=[],total=None,total_range=None,
                  raw_costs=None,fee=None,shipping=None,rate=None)
        result.append(item)
    return result


def recover_quotes(posts,items):
    by_url={}
    for item in items:by_url.setdefault(item['url'],[]).append(item)
    for url,offers in by_url.items():
        post=posts.get(url)
        if not post:continue
        if len(offers)==1:
            versions=versioned_preorder(post,offers[0])
            if versions:
                offers[0].update(versions[0])
                items.extend(versions[1:])
        for item in offers:
            amount=published_quote(post,item,offers)
            if amount is not None:
                item.update(price=amount,rate=None,fee=None,shipping=None,total=None,total_range=None)


def extract(post,shop):
    text=post.get('text','')
    if sale_policy.preview_post(post) or (sale_policy.FUTURE.search(text) and not sale_policy.OPEN.search(text)):
        return None,'Продажа или открытый предзаказ не подтверждены'
    title=text.strip().splitlines()[0] if text.strip() else ''
    if not title or re.search(r'\b(?:брелок|брелки|значок|постер|футболка|keychain|keyring)\b', title,re.I):
        return None,'Не фигурка или отсутствует описание'
    character=_field(text,'персонаж')
    franchise=_field(text,'источник|тайтл')
    maker=_field(text,'производитель|студия')
    # A single explicit product with a single full price is required. Never guess variants.
    prices=re.findall(r'(?im)^\s*(?:полная стоимость|полная цена|фулл цена)\s*:\s*([^\r\n]+)',text)
    if len(prices)>1 or re.search(r'(?im)^\s*(?:версия|комплектация|вариант)\s+[ABАБВ12](?:\W|$)',text):
        return None,'Несколько комплектаций: нужна сверка'
    if not all((character,franchise,maker)) or not prices:
        return None,'Недостаёт характеристик или полной цены: нужна сверка'
    amount,currency=_money(prices[0])
    if amount is None:
        return None,'Неоднозначная цена или валюта'
    scale=_field(text,'масштаб')
    scale=canonical_scale(scale) if re.fullmatch(r'1\s*[:/]\s*\d+',scale) else ''
    h=_field(text,'высота')
    if not h:
        h=_field(text,'размер')
    height=re.match(r'^(?:В/Ш/Г:\s*)?(\d+(?:[.,]\d+)?)\s*(?:см|/|$)',h)
    deposit,deposit_currency=_money(_field(text,'депозит'))
    if deposit_currency!='RUB' or currency!='RUB' or deposit and deposit>amount:
        deposit=None
    low=norm(text)
    status=('archive' if sale_policy.ENDED.search(text) or any(x in low for x in ('предзаказ закрыт','нет в наличии','распродано')) else
            'preorder' if 'предзаказ' in low else 'stock' if 'в наличии' in low else
            'order' if 'под заказ' in low else 'archive')
    expected=''
    release=_field(text,'релиз|примерная дата релиза')
    quarter=re.fullmatch(r'([1-4])\s*(?:квартал|кв\.?)\s*(20\d\d)',release,re.I)
    if quarter:
        expected=quarter[2]+{'1':'-03-31','2':'-06-30','3':'-09-30','4':'-12-31'}[quarter[1]]
    return dict(name=title[:260],character=character,franchise=franchise,maker=maker,
                scale=scale,height_cm=float(height[1].replace(',','.')) if height else None,
                nsfw=bool(re.search(r'\bnsfw\b|18\s*\+',text,re.I)),
                tags=[],url=post['url'],image='',vendor=shop['name'],shop_id=shop['id'],
                source_url=post.get('source',''),status=status,condition='unknown',currency=currency,
                price=amount,deposit=deposit,production='unknown',
                expected_by=expected,evidence='Данные публикации. '+release+'; наличие и окончательная цена требуют сверки.',
                date=post['date'][:10]),'Структурированные поля публикации'
