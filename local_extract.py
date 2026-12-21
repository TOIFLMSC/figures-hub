"""Conservative parsing of structured seller cards. Ambiguous posts remain for review."""
import re
from domain import canonical_scale,norm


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


def extract(post,shop):
    text=post.get('text','')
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
    status=('archive' if any(x in low for x in ('предзаказ закрыт','нет в наличии','распродано')) else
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
