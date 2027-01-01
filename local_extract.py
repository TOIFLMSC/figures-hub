"""Conservative parsing of structured seller cards. Ambiguous posts remain for review."""
import re
from domain import canonical_scale, digest, dispatch_origin, norm, preorder_bonus
import sale_policy
import variant_prices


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
    return (amount,currency) if 0<amount<=10**10 and currency else (None,None)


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


_TERM = re.compile(
    r'^(полная стоимость|полная цена|фулл цена|цена|депозит|аванс|комплектация)'
    r'(?:\s*[:—–-]\s*|\s+(?=\d)|$)(.*)$', re.I)
_SCOPED_PRICE = re.compile(
    r'^(?P<title>(?:(?:полная )?(?:стоимость|цена)\s+)?за\s+'
    r'(?:(?P<unit>одну|1|каждую)\s*(?:фигурку|статую|шт\.?|штуку)?|'
    r'(?P<set>(?:весь )?(?:комплект|набор|сет)|обе(?: фигурки)?|две фигурки)))'
    r'(?:\s*[:—–-]\s*|\s+(?=\d)|$)(?P<amount>.*)$', re.I)
_CHARACTER = re.compile(r'(?im)^[ \t]*[^\w\r\n]*персонаж(?:\s*[№#]?\s*\d+)?[ \t]*:[ \t]*([^\r\n]+)')
_ARTICLE = re.compile(r'(?im)^[ \t]*[^\w\r\n]*(?:артикул|арт\.?|sku)\s*[:№#-]?\s*([\w./-]+)')
_QUOTE_LINE = re.compile(r'(?im)^[ \t]*[^\w\r\n]*(?:(?:полная )?(?:цена|стоимость)|'
                         r'фулл цена|депозит|аванс|за (?:одну|1|каждую|комплект|набор))\b')
_META = re.compile(r'^(?:артикул|производитель|студия|масштаб|персонаж|источник|тайтл|'
                   r'высота|размер|релиз|примерная дата релиза)\s*:', re.I)
_NOTE = re.compile(r'^(?:цена указана на день публикации[.!]?$|'
                   r'доставка в РФ и по РФ оплачивается отдельно[.!]?$|'
                   r'(?:депозит входит в полную стоимость|доставка оплачивается отдельно|'
                   r'предзаказ открыт|предзаказ|в наличии|под заказ)\b)', re.I)
_VARIANT = re.compile(
    r'(?:обычная версия(?:\s*\+\s*DLC)?|стандартная версия|базовая версия|'
    r'эксклюзивная версия|'
    r'версия (?:[сc] DLC|[ABC]|18\+|EX|DX|Deluxe|в (?:купальнике|костюме горничной))|'
    r'делюкс[- ]версия|Deluxe(?: Version)?|EX Version|[ABC](?:\s*\+\s*[ABC])?|'
    r'(?:версия |набор )?A\s*\+\s*B|(?:стандартная|обычная|базовая) комплектация|'
    r'бонусная версия с (?:иллюстрированной )?(?:открыткой|карточкой|значком|монетой|буклетом))',
    re.I)
_ROUTE = re.compile(r'\b(?:доставк\w*|отправк\w*|из китая|из тайваня|из японии)\b', re.I)
_DISPATCH = re.compile(r'доставка из (?:китая|тайваня)(?: \(возможно попадание под цензуру\))?', re.I)
_SUGOI = re.compile(r'https://t\.me/sugoitoys(?:uncensored)?/[1-9][0-9]*')
_YUME = re.compile(r'https://t\.me/yumegram/[1-9][0-9]*', re.I)
_BUST_EDITION = 'эксклюзивная версия (+ сменный бюст без одежды)'
_ACCESSORY = re.compile(r'^(?:аксессуар\w*|набор аксессуаров|дополнени\w*|'
                        r'(?:сменная |дополнительная )?(?:голова|подставка|деталь)|'
                        r'(?:сменное |дополнительное )?тело|DLC отдельно)\b', re.I)
_UNPARSED = re.compile(r'^(?:полная стоимость|полная цена|фулл цена|цена|депозит|аванс|'
                       r'версия|вариант|комплектация)\b', re.I)
_IDENTITY_CONFLICT = re.compile(r'\b(?:персонаж\w*|друг\w* фигурк\w*|отдельно|'
                               r'артикул\w*|масштаб\w*|независим\w*)\b|1\s*[/\:]\s*\d+', re.I)


def _kind(title):
    scoped = _SCOPED_PRICE.fullmatch(title)
    if scoped and not scoped['amount']:
        return 'unit' if scoped['unit'] else 'set'
    if _ROUTE.search(title):
        return 'route'
    if _ACCESSORY.search(title):
        return 'accessory'
    if re.match(r'^(?:скидк\w*|по акции|акци\w*)\b', title, re.I):
        return 'discount'
    if re.match(r'^(?:бонус за предзаказ|подарок|preorder bonus)\b', title, re.I):
        return 'bonus'
    base = re.sub(r'\s*\([^()]+\)$', '', title)
    return 'variant' if _VARIANT.fullmatch(base) else 'unknown'


def _block(title, fields, kind=None):
    kind = kind or _kind(title)
    prices = fields.get('price', [])
    deposits = fields.get('deposit', [])
    contents = fields.get('contents', [])
    price, currency = _money(prices[0]) if len(prices) == 1 else (None, None)
    deposit, units = _money(deposits[0]) if len(deposits) == 1 else (None, None)
    route_note = fields.get('route', [''])[0]
    block = dict(title=title, kind=kind, price=price, deposit=deposit, currency=currency,
                 route=dispatch_origin(dict(variant=route_note or title)), route_note=route_note,
                 contents='; '.join(contents), status='missing', reason='Предложение не найдено.')
    if kind in ('bonus', 'discount') and not prices and not deposits:
        block.update(status='ignored', reason='Условие продавца без отдельного предложения.')
    elif not price or len(contents) > 1 or (deposits and (not deposit or units != currency or deposit > price)):
        block.update(status='incomplete', reason='Неоднозначная цена, состав или депозит.')
    elif kind in ('unknown', 'bonus', 'discount'):
        block.update(status='ambiguous', reason='Тип предложения требует проверки.')
    return block


def _sugoi_bust_pair(blocks):
    return (len(blocks) == 2 and all(b['kind'] == 'variant' and b['price'] for b in blocks)
            and blocks[0]['route'] == 'Китай' and blocks[1]['route'] == 'Тайвань'
            and _variant_key(blocks[0]['title']) == 'standard'
            and _variant_key(blocks[1]['title']) == _BUST_EDITION)


_YUME_TITLES = {
    'обычная версия': 'standard', 'стандартная версия': 'standard', 'версия обычная': 'standard',
    'основная версия': 'standard', 'обычная версия (sfw)': 'standard', 'стандартная версия (sfw)': 'standard',
    'обычная версия + dlc': 'dlc', 'обычная версия + dlc (nsfw)': 'dlc',
    'версия с dlc (nsfw)': 'dlc', 'обычная версия с dlc (nsfw)': 'dlc',
    'версия 18+': '18+', '18+ версия': '18+', 'версия +18': '18+',
    'ex версия': 'ex', 'расширенная версия (18+)': 'extended',
    'одетая версия': 'clothed', 'обнаженная версия': 'unclothed',
    'в купальнике': 'swimsuit', 'без купальника': 'without swimsuit',
    'версия в платье': 'dress', 'версия с ленточкой': 'ribbon',
    'коллекционное издание': 'collector', 'премиум издание': 'premium',
}
_YUME_PAIRS = {
    frozenset(pair) for pair in (('standard', 'dlc'), ('standard', '18+'), ('standard', 'ex'),
                               ('standard', 'extended'), ('clothed', 'unclothed'),
                               ('swimsuit', 'without swimsuit'), ('dress', 'ribbon'),
                               ('collector', 'premium'), ('a', 'b'))
}
_YUME_LETTER = re.compile(
    r'версия ([aаbв])(?:\s*:\s*([^:]+)| \(([^()]+)\))')
_YUME_DETAILS = {'комплектация': 'contents', 'депозит': 'deposit', 'полная стоимость': 'price'}
_YUME_FOOTER = re.compile(
    r'(?:Депозит входит в полную стоимость|Доставка оплачивается отдельно|'
    r'Цена указана на день публикации|По заказам пишите сюда или в ЛС Сообщества|'
    r'Артикул: \d{4,}|Исполним вашу мечту, привезём желаемую фигурку|'
    r'#\w+(?: +#\w+)*)', re.I)


def _yume_title(title):
    label = title.casefold().replace('ё', 'е')
    letter = _YUME_LETTER.fullmatch(label)
    if letter and (letter[2] or letter[3]) in (
            'обычная одежда', 'нижнее белье', 'обычное лицо', 'высунутый язык'):
        return letter[1].translate(str.maketrans('ав', 'ab'))
    return _YUME_TITLES.get(label)


def _yume_contents(block):
    """A paid add-on must include the figure or explicitly include its base edition."""
    contents = block['contents'].casefold().replace('ё', 'е')
    key = block['seller_edition']
    if not contents:
        return key not in ('ex', 'extended', 'collector', 'premium', 'swimsuit', 'without swimsuit')
    parts = re.split(r'\s+\+\s+(?![^()]*\))', contents)
    if key in ('swimsuit', 'without swimsuit'):
        return parts == ['статуя', 'подставка']
    if key in ('dlc', 'extended') and parts[0] in ('обычная версия', 'стандартная версия'):
        return len(parts) > 1 and all(re.fullmatch(
            r'(?:сменн(?:ое тело|ые обнаженные части тела|ая грудь)(?: \(18\+\))?|'
            r'обнаженное тело|галстук|руки|сменная голова)', part) for part in parts[1:])
    if not re.fullmatch(r'статуя(?: с персонажем| персонажа)?|тело (?:персонажа )?в (?:одежде|платье)', parts[0]):
        return False
    if key in ('ex', 'extended', 'dlc', 'collector', 'premium') and len(parts) < 2:
        return False
    return all(re.fullmatch(
        r'подставка|платформа|база|табличка с именем|голова|бутылка|бокал|'
        r'сменная голова|сменное (?:обнаженное )?тело(?: 18\+)?|сменная нижняя часть тела 18\+|'
        r'тело персонажа 18\+|голова с застенчивым выражением лица|'
        r'2 сменные головы \(застенчивое выражение лица \+ томное выражение лица\)',
        part) for part in parts[1:])


def _yume_blocks(text):
    """Read only a single statue with exactly two self-contained, fully priced editions."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith('Статуя ') or ' от ' not in lines[0]:
        return []
    blocks = []
    details = {}
    for line in lines[1:]:
        key = _yume_title(line)
        if key:
            if len(blocks) == 2 or blocks and 'price' not in details:
                return []
            blocks.append(_block(line, {}, 'variant'))
            blocks[-1]['seller_edition'] = key
            details = {}
            continue
        field = _TERM.fullmatch(line)
        if field and blocks and field[1].casefold() in _YUME_DETAILS:
            name = _YUME_DETAILS[field[1].casefold()]
            if not field[2] or name in details or 'price' in details:
                return []
            details[name] = [field[2].strip()]
            if name == 'price':
                blocks[-1].update(_block(blocks[-1]['title'], details, 'variant'))
        elif re.fullmatch(r'(?:Тираж: (?:\d+ экз|не установлен)|Размер: не установлен)', line, re.I):
            continue
        elif not blocks and (re.fullmatch(r'(?:Персонаж|Источник|Производитель|Масштаб|Размер|Высота|'
                                           r'Релиз|Примерная дата релиза)\s*:\s*.+', line, re.I)
                             or re.fullmatch(r'Предзаказ(?: открыт)?', line, re.I)):
            continue
        elif len(blocks) == 2 and 'price' in details and _YUME_FOOTER.fullmatch(line):
            continue
        else:
            return []
    if len(blocks) != 2 or frozenset(b['seller_edition'] for b in blocks) not in _YUME_PAIRS:
        return []
    if {b['seller_edition'] for b in blocks} == {'a', 'b'}:
        notes = {re.split(r'[:(]', b['title'].casefold().replace('ё', 'е'), maxsplit=1)[1].rstrip(')').strip()
                 for b in blocks}
        if notes not in ({'обычная одежда', 'нижнее белье'}, {'обычное лицо', 'высунутый язык'}):
            return []
    if not all(b['status'] == 'missing' and b['deposit'] and _yume_contents(b) for b in blocks):
        return []
    return blocks


def _seller_blocks(text, url='', *, with_spans=False):
    """Keep each paid heading, including equal quotes. Only exact repeats are redundant."""
    rejected_pair = False
    if _YUME.fullmatch(url):
        pair = _yume_blocks(text)
        if pair:
            return pair
        # A rejected two-edition caption must not regain proof via the generic
        # parser, which tolerates free text and cannot establish the contents.
        headings = {_yume_title(line.strip()) for line in text.splitlines()}
        rejected_pair = ' от ' in text.strip().partition('\n')[0] and any(
            pair <= headings for pair in _YUME_PAIRS)
    blocks = []
    title = ''
    fields = {}
    seen = set()
    start = end = None

    def finish():
        nonlocal title, fields, start
        if fields or _kind(title) in ('variant', 'discount', 'bonus', 'accessory', 'route', 'unit', 'set'):
            block = _block(title, fields)
            if with_spans:
                block['span'] = [start, end]
            key = (title, tuple((k, tuple(v)) for k, v in fields.items()))
            if key in seen and block['status'] == 'missing' and not with_spans:
                block.update(kind='repeat', status='ignored', reason='Повтор того же блока продавца.')
            seen.add(key)
            blocks.append(block)
        title, fields = '', {}
        start = None

    offset = 0
    for raw in text.splitlines(keepends=True):
        line_start = offset
        offset += len(raw)
        line = re.sub(r'^[^\w(]+', '', raw.strip()).rstrip(':').strip()
        if not line:
            if fields.get('price'):
                finish()
            continue
        if _META.match(line) or _NOTE.match(line) or (with_spans and _CHARACTER.match(line)):
            if (not fields and title.casefold() == 'доставка из китая'
                    and re.match(r'(?i)^(?:высота|размер|масштаб)\s*:', line)
                    and _SUGOI.fullmatch(url) and _sugoi_bust_pair(blocks)):
                block = _block(title, fields)
                block.update(kind='repeat', status='ignored', reason='Повтор страны после двух цен перед характеристиками.')
                blocks.append(block)
                title = ''
            finish()
            continue
        scoped = _SCOPED_PRICE.fullmatch(line)
        if scoped:
            if fields.get('price') or title and _kind(title) != 'unknown':
                finish()
            if not fields:
                start = line_start
            end = offset
            title = scoped['title']
            if scoped['amount']:
                fields['price'] = [scoped['amount'].strip()]
            continue
        found = _TERM.fullmatch(line)
        if found:
            if start is None:
                start = line_start
            end = offset
            label, value = found.groups()
            key = {'депозит': 'deposit', 'аванс': 'deposit', 'комплектация': 'contents'}.get(
                label.casefold(), 'price')
            fields.setdefault(key, []).append(value.strip())
            continue
        if not fields and _DISPATCH.fullmatch(title) and _kind(line) == 'variant':
            fields['route'] = [title]
            title = line
            end = offset
            continue
        if fields or _kind(title) != 'unknown':
            finish()
        title = line
        start, end = line_start, offset
        if _kind(title) in ('discount', 'bonus') and ':' in line:
            finish()
        elif sale_policy.PRICE.search(line):
            # A price embedded in a heading may change the terms of the offer.
            # Keep the fragment visible, but never substitute it for a full quote.
            fields['unparsed'] = [line]
            finish()
        elif _kind(title) == 'unknown' and _UNPARSED.match(line):
            fields['unparsed'] = [line]
    finish()
    if rejected_pair:
        for block in blocks:
            if block['kind'] == 'variant' and block['status'] == 'missing':
                block.update(status='ambiguous', reason='В публикации не подтверждены границы комплектаций.')
    return blocks


def _variant_key(title):
    """Match explicit aliases only. A heading's explanatory text is retained in the block."""
    label = title.casefold().strip().replace('ё', 'е')
    label = re.sub(r'\bc(?=\s+dlc\b)', 'с', label)
    label = re.sub(r'\s+[—–-]\s+(.+)$', r' (\1)', label)
    label = re.sub(r'(?<=dlc)\s*\(18\+\)$', ' 18+', label)
    if label == 'версия 18+ со съемной одеждой':
        label = 'версия 18+ (съемная одежда)'
    if re.fullmatch(r'(?:обычная|стандартная|базовая) (?:версия|комплектация)|стандарт|standard', label):
        return 'standard'
    if re.fullmatch(r'(?:обычная версия\s*\+\s*|версия с |с )?dlc(?:\s+18\+)?', label):
        return 'dlc'
    return re.sub(r'^версия\s+', '', label)


def _same_character(left, right):
    """A shared spelling can anchor a translation, but not a second named character."""
    names = [{norm(part) for part in re.split(r'[/()]', value) if norm(part)}
             for value in (left, right)]
    common = names[0] & names[1]
    if not common or any(len(parts) > 2 for parts in names):
        return False
    if names[0] == names[1]:
        return True
    anchor = next(iter(common))
    if re.fullmatch(r'[a-z0-9 ]+', anchor):
        alternate = r'[а-я0-9 ]+'
    elif re.fullmatch(r'[а-я0-9 ]+', anchor):
        alternate = r'[a-z0-9 ]+'
    else:
        return False
    return all(re.fullmatch(alternate, name) for name in names[0] ^ names[1])


def article_codes(item):
    evidence = ' '.join([item.get('evidence') or '', *(item.get('tags') or [])])
    codes = {code.rstrip('.') for code in re.findall(
        r'(?i)\b(?:артикул(?:\s+продавца)?|арт|sku)(?:\b\.?|(?=\d))\s*[:№#-]?\s*([\w./-]+)', evidence)}
    if item.get('article'):
        codes.add(str(item['article']))
    return codes


def _short_franchise(post, item, value):
    """Only a seller header and an independently recorded SKU can establish a short title."""
    text = post['text']
    short, separator, subtitle = item['franchise'].partition(':')
    if not separator or not subtitle.strip() or norm(short) != norm(value):
        return False
    article = _field(text, 'артикул')
    if not article or article_codes(item) != {article}:
        return False
    header = text.strip().splitlines()[0]
    name = _field(text, 'персонаж').split('/')[0].strip()
    maker = _field(text, 'производитель')
    if not name.isascii() or not maker or not _same_character(name, item.get('character') or ''):
        return False
    return (norm(header) == norm(f'Статуя {name} - {value} от {maker}')
            and norm(item.get('model_family') or '') in {norm(name), norm(name+' '+item.get('scale',''))})


def _sugoi_alias(text, item):
    """A model alias in parentheses must be the exact name from the seller's header."""
    header = text.strip().splitlines()[0]
    maker = _field(text, 'производитель')
    name = item.get('model_family') or ''
    scale = canonical_scale(item.get('scale') or '')
    if not maker or not name or not re.fullmatch(r'1/\d+', scale):
        return False
    exact_header = re.fullmatch(r'Предзаказ открыт\s+' + re.escape(maker) + r'\s+'
                                + re.escape(scale).replace('/', r'[:/]') + r'\s+' + re.escape(name),
                                header, re.I)
    if not exact_header:
        return False
    character = _field(text, 'персонаж')
    names = re.fullmatch(r'([^/()]+)\s*/\s*([^/()]+)\s*\(([^()]+)\)', character)
    if not names or norm(name) != norm(names[3].split('/')[0]):
        return False
    original, translated = norm(names[1]), norm(names[2])
    if not re.fullmatch(r'[а-я ]+', original) or not re.fullmatch(r'[a-z ]+', translated):
        return False
    supplied = item.get('character') or ''
    return (norm(supplied) == original or norm(supplied) == norm(f'{original} / {translated}')
            or norm(supplied) == norm(f'{original} / {translated} ({name})'))


def _yume_variant(block, variant):
    title = block['title'].casefold().replace('ё', 'е')
    value = variant.casefold().replace('ё', 'е')
    if title == value:
        return True
    key = block['seller_edition']
    contents = block['contents'].casefold().replace('ё', 'е')
    if key in ('a', 'b'):
        note = re.split(r'[:(]', title, maxsplit=1)[1].rstrip(')').strip()
        alias = 'лицо с высунутым языком' if note == 'высунутый язык' else note
        return value in (f'версия {key} — {alias}', f'версия {key} — {note}')
    if key == 'dlc':
        if title.endswith('(nsfw)') and value == 'обычная версия с дополнительным dlc (nsfw)':
            return True
        if contents == 'обычная версия + сменные обнаженные части тела':
            return value == 'обычная версия со сменными частями тела dlc'
    if key == 'ex':
        if contents == 'тело персонажа в одежде + тело персонажа 18+':
            return value == 'ex — тело в одежде и дополнительное тело 18+'
        if re.fullmatch(r'статуя с персонажем \+ сменная голова \+ сменн(?:ая нижняя часть тела|ое тело) 18\+', contents):
            return value == 'ex — сменная голова и дополнительные детали 18+'
    if key == '18+' and contents == 'статуя + сменное обнаженное тело + база':
        return value == 'версия 18+ со сменным телом и базой'
    if key == 'extended' and contents == 'стандартная версия + сменное тело (18+)':
        return value == 'расширенная комплектация со сменным телом (18+)'
    if key == 'premium' and contents == 'статуя + 2 сменные головы (застенчивое выражение лица + томное выражение лица)':
        return value == 'премиум издание — две сменные головы с застенчивым и томным выражениями лица'
    if key == 'without swimsuit':
        return value == 'без купальника, статуя и подставка'
    return (_yume_title(value) == key and key in ('standard', '18+', 'ex', 'dlc')
            and ('(nsfw)' in title) == ('(nsfw)' in value)
            and ('(sfw)' in title) == ('(sfw)' in value))


def _matches(block, item, post):
    if item.get('url') != post.get('url') or item.get('identity_ambiguous'):
        return False
    if item.get('source_fingerprint') and item['source_fingerprint'] != digest(post['text']):
        return False
    if any(item.get(k) != block[k] for k in ('price', 'currency', 'deposit')):
        return False
    text = post['text']
    for field, label in (('maker', 'производитель|студия'), ('character', 'персонаж'),
                         ('franchise', 'источник|тайтл'), ('scale', 'масштаб')):
        value = _field(text, label)
        if not value or not item.get(field):
            continue
        if field == 'character':
            if not _same_character(item[field], value) and not (
                    _SUGOI.fullmatch(post['url']) and _sugoi_alias(text, item)) and not (
                    block.get('seller_edition') and item[field] == value.split('/')[0].strip()):
                return False
        elif field == 'scale':
            if canonical_scale(value) != canonical_scale(item[field]):
                return False
        elif field == 'franchise' and norm(value) != norm(item[field]):
            if _SUGOI.fullmatch(post['url']):
                if norm(item[field]) not in {norm(part) for part in value.split(' / ')}:
                    return False
            elif not _short_franchise(post, item, value):
                return False
        elif norm(value) != norm(item[field]):
            return False
    article = _field(text, 'артикул')
    if article and article_codes(item) - {article}:
        return False
    title = block['title']
    variant = item.get('variant') or ''
    if block['kind'] == 'route':
        route = dispatch_origin(dict(variant=title))
        return bool(route and route == dispatch_origin(item))
    if not variant:
        return False
    if block.get('seller_edition'):
        return _yume_variant(block, variant)
    if block['route']:
        route_text = ' '.join([item.get(key) or '' for key in ('variant', 'name', 'evidence')]
                              + (item.get('tags') or []))
        if block['route'] != dispatch_origin(dict(evidence=route_text)):
            return False
    if (_SUGOI.fullmatch(post['url']) and block['route'] == 'Тайвань'
            and _variant_key(title) == 'эксклюзивная версия (+ сменная грудь)'
            and _variant_key(variant) == 'эксклюзивная версия со сменной деталью тела'):
        return True
    if _SUGOI.fullmatch(post['url']) and block['route'] == 'Тайвань' and _variant_key(title) == _BUST_EDITION:
        return (_variant_key(variant) == _BUST_EDITION or
                (_sugoi_alias(text, item) and _variant_key(variant) in (
                    'эксклюзивная версия со сменным бюстом', 'exclusive со сменной деталью')))
    if _variant_key(title) == _variant_key(variant):
        return True
    base = re.sub(r'\s*\([^()]+\)$', '', title)
    return _variant_key(base) == _variant_key(variant)


def _sugoi_pair(post, items, variants):
    """Two separately priced compositions with one unambiguous origin per quote."""
    text = post['text']
    if len(variants) != 2 or not sale_policy.OPEN.search(text):
        return False
    standard, exclusive = sorted(variants, key=lambda b: b['route'])
    if (standard['route'] != 'Китай' or exclusive['route'] != 'Тайвань'
            or _variant_key(standard['title']) not in ('standard', 'обычная версия (в одежде)')
            or not re.fullmatch(r'эксклюзивная версия \(\+\s*сменн(?:ая грудь|ый бюст без одежды)\)',
                                _variant_key(exclusive['title']))
            or not standard['deposit'] or exclusive['price'] == standard['price']):
        return False
    maker = _field(text, 'производитель')
    scale = canonical_scale(_field(text, 'масштаб'))
    if scale and not re.fullmatch(r'1/\d+', scale):
        return False
    header = text.strip().splitlines()[0]
    names = _field(text, 'персонаж').split(' / ')
    for item in items:
        if (not item.get('source_fingerprint') or not item.get('franchise') or not item.get('character')
                or norm(item.get('vendor') or '').replace(' ', '') not in ('sugoitoys', 'sugoitoysuncensored')
                or item.get('source_url') not in (None, '', post['url'].rsplit('/', 1)[0])
                or not dispatch_origin(item)):
            return False
        if _sugoi_bust_pair(variants) and _sugoi_alias(text, item):
            continue
        if not scale or not any(norm(header) == norm(f'Предзаказ открыт {maker} {scale} {name}')
                   and norm(item.get('model_family') or '') in {norm(name), norm(name+' '+scale)}
                   for name in names):
            return False
    return True


def _shared_height(text, yume=False):
    """A unitless measurement is usable only in an explicit, complete H/W/D triple."""
    fields = re.findall(r'(?im)^[ \t]*(?:высота|размер)[ \t]*:[ \t]*([^\r\n]+)', text)
    heights = set()
    number = r'\d+(?:[.,]\d+)?'
    for field in fields:
        value = field.strip()
        found = re.fullmatch(r'('+number+r')\s*см', value, re.I)
        if not found:
            found = re.fullmatch(r'В/Ш/Г:\s*('+number+r')(?:\s*см)?'
                                 r'(?:\s*/\s*'+number+r'(?:\s*см)?){2}', value, re.I)
        if not found and yume:
            dimensions = re.findall(r'([ВШГ])\s*('+number+r')\s*см', value, re.I)
            if (len(dimensions) == 3 and {k.upper() for k, _ in dimensions} == {'В', 'Ш', 'Г'}
                    and re.fullmatch(r'[ВШГ]\s*'+number+r'\s*см(?:\s*/\s*[ВШГ]\s*'+number+r'\s*см){2}',
                                     value, re.I)):
                heights.add(float(next(v for k, v in dimensions if k.upper() == 'В').replace(',', '.')))
                continue
        if not found:
            return None
        heights.add(float(found[1].replace(',', '.')))
    return heights.pop() if len(heights) == 1 else None


def _yume_gallery(item, post):
    """Telegram may supply only photo IDs. A populated gallery must agree with them."""
    if item.get('gallery_source') not in (None, '', post['url']):
        return False
    urls = item.get('gallery_urls') or []
    cache = item.get('gallery_cache') or {}
    if not isinstance(urls, list) or not isinstance(cache, dict):
        return False
    if not urls:
        return not cache
    if len(urls) != len(post['photo_ids']) or any(not isinstance(url, str) or not url for url in urls):
        return False
    from albums import photo_url_key
    if len({photo_url_key(url) for url in urls}) != len(urls):
        return False
    return set(cache) <= set(urls) and (not item.get('image') or item['image'] in urls)


def _yume_anchor(post, items):
    text = post['text']
    header = text.strip().splitlines()[0]
    name = _field(text, 'персонаж').split('/')[0].strip()
    maker = _field(text, 'производитель')
    franchise = _field(text, 'источник')
    scale = canonical_scale(_field(text, 'масштаб'))
    article = _field(text, 'артикул')
    if (not re.fullmatch(r'1/\d+', scale)
            or re.search(r'[,;+/&]|\s+и\s+', name, re.I)
            or len(re.findall(r'(?im)^\s*предзаказ(?: открыт)?\s*$', text)) != 1):
        return False
    for field in ('размер', 'тираж', 'высота', 'релиз', 'примерная дата релиза'):
        values = re.findall(r'(?im)^\s*'+field+r'\s*:\s*([^\r\n]+)', text)
        if len(values) > 1 and (field not in ('размер', 'тираж') or len(values) != 2 or values[0] != values[1]):
            return False
    source = post['url'].rsplit('/', 1)[0]
    ids = post.get('photo_ids') or []
    if (post.get('source') != source or post.get('images')
            or not isinstance(ids, list) or not ids
            or any(type(i) != int or i <= 0 for i in ids) or len(set(ids)) != len(ids)):
        return False
    for item in items:
        model = (item.get('model_family') or '').removesuffix(' '+scale)
        if (item.get('source_url') != source or item.get('source_fingerprint') != digest(text)
                or not item.get('franchise') or article_codes(item) != {article}
                or header != f'Статуя {model} - {franchise} от {maker}'
                or (model != name and not model.startswith(name+' '))
                or re.search(r'[,;+/&]|\s+и\s+', model, re.I)
                or item.get('photo_scope') not in (None, '', 'shared')
                or item.get('source_photo_count') != len(ids)
                or not _yume_gallery(item, post)
                or item.get('source_superseded') or dispatch_origin(item)):
            return False
    for key in ('gallery_source', 'gallery_urls', 'gallery_cache', 'image'):
        if any(item.get(key) != items[0].get(key) for item in items):
            return False
    return True


def _verified_model(post, items, blocks):
    """Commercial proof is narrower than a count of matched prices."""
    text = post.get('text') or ''
    url = post.get('url') or ''
    sugoi = _SUGOI.fullmatch(url)
    if not sugoi and not re.fullmatch(r'https://t\.me/yumegram/\d+', url, re.I):
        return False
    if (sale_policy.preview_post(post) or sale_policy.bulk_publication(post, items)
            or sale_policy.ENDED.search(text) or sale_policy.FUTURE.search(text)):
        return False
    if not re.search(r'(?im)^\s*депозит входит в полную стоимость\b', text):
        return False
    if not sugoi and not re.fullmatch(r'\d{4,}', _field(text, 'артикул')):
        return False
    required = ('персонаж', 'производитель', 'источник')
    if not sugoi or _field(text, 'масштаб'):
        required += ('масштаб',)
    if not sugoi:
        required += ('артикул',)
    for key in required:
        if len(re.findall(r'(?im)^\s*'+key+r'\s*:', text)) != 1 or not _field(text, key):
            return False
    if any(re.search(r'(?i)[+&,;]|\s+и\s+', value)
           for value in [_field(text, 'персонаж')] + [item.get('character') or '' for item in items]):
        return False
    if any(b['kind'] not in ('variant', 'repeat') for b in blocks):
        return False
    variants = [b for b in blocks if b['kind'] == 'variant']
    if len(variants) < 2 or any(b['currency'] != 'RUB' for b in variants):
        return False
    if sugoi:
        if not _sugoi_pair(post, items, variants):
            return False
    elif any(not b['deposit'] or b['route'] for b in variants):
        return False
    yume = bool(variants[0].get('seller_edition'))
    if yume:
        if not _YUME.fullmatch(url) or not _yume_anchor(post, items):
            return False
    elif any(_IDENTITY_CONFLICT.search(b['title']) or
             (_IDENTITY_CONFLICT.search(b['contents']) and not re.fullmatch(
                 r'статуя с персонажем\s*\+\s*сменное тело 18\+', b['contents'], re.I))
             for b in variants):
        return False
    headings = [re.sub(r'\s*\([^()]+\)$', '', b['title']) for b in variants]
    if len({_variant_key(title) for title in headings}) != len(variants):
        return False
    for item in items:
        if (not all(item.get(k) for k in ('model_family', 'maker', 'character', 'scale', 'variant'))
                or item.get('preorder_bonus') or item.get('identity_ambiguous')
                or item.get('status') != 'preorder' or not sale_policy.supported(item, post)):
            return False
        if item.get('height_cm') and item['height_cm'] != _shared_height(text, yume):
            return False
    for key in ('model_family', 'maker', 'character', 'franchise', 'scale', 'shop_id', 'vendor', 'height_cm'):
        if len({item.get(key) for item in items}) > 1:
            return False
    # Item defaults to an empty JAN, while a new edition has no JAN field.
    return len({item.get('jan') or '' for item in items}) <= 1


_PRODUCT_FIELDS = (('maker', 'производитель|студия', norm),
                   ('franchise', 'источник|тайтл', norm),
                   ('scale', 'масштаб', canonical_scale))


def _product_fields(body, header):
    """Prefer the local label. A shared label is usable only if it is unambiguous."""
    fields = {}
    for key, label, normalize in _PRODUCT_FIELDS:
        pattern = r'(?im)^[ \t]*[^\w\r\n]*(?:' + label + r')[ \t]*:[ \t]*([^\r\n]+)'
        values = re.findall(pattern, body) or re.findall(pattern, header)
        if len({normalize(value) for value in values}) > 1:
            fields['ambiguous_metadata'] = True
        elif values:
            fields[key] = values[0].strip()
    return fields


def publication_products(text):
    """Find source boundaries before applying any interest or category restrictions.

    Offsets refer to the original Python string. Names and articles in this
    intermediate result are only for matching, never for direct display.
    """
    markers = list(_CHARACTER.finditer(text))
    if len(markers) < 2:
        return []
    header = text[:markers[0].start()]
    products = []
    for index, marker in enumerate(markers):
        start = marker.start()
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        section = text[start:end]
        price = _QUOTE_LINE.search(section)
        if price:
            end = start + price.start()
        body = text[start:end]
        codes = _ARTICLE.findall(body)
        products.append(dict(span=[start, end], character=marker[1].strip(),
                             article=codes[0] if len(codes) == 1 else '',
                             height_cm=_shared_height(body, yume=True), **_product_fields(body, header)))
    return products


def _product_match(product, item, post):
    """Match a person independently of the order of the seller's price rows."""
    if item.get('url') != post.get('url') or item.get('identity_ambiguous'):
        return False
    if item.get('source_fingerprint') and item['source_fingerprint'] != digest(post['text']):
        return False
    if not _same_character(product['character'], item.get('character') or ''):
        return False
    if article_codes(item) - {product['article']}:
        return False
    if item.get('height_cm') and product['height_cm'] and product['height_cm'] != item['height_cm']:
        return False
    if product.get('ambiguous_metadata'):
        return False
    for key, _, normalize in _PRODUCT_FIELDS:
        if product.get(key) and item.get(key) and normalize(product[key]) != normalize(item[key]):
            return False
    return True


def _product_quotes(products, blocks):
    """A shared price must explicitly be per unit. Otherwise use only local quotes."""
    unit = [i for i, b in enumerate(blocks) if b['kind'] == 'unit']
    plain = [i for i, b in enumerate(blocks) if b['kind'] == 'unknown' and not b['title']]
    if len(unit) == 1 and not plain:
        start = blocks[unit[0]]['span'][0]
        if start < products[0]['span'][0] or start >= products[-1]['span'][1]:
            return [unit.copy() for _ in products]
    indices = []
    for n, product in enumerate(products):
        end = products[n+1]['span'][0] if n+1 < len(products) else float('inf')
        local = [i for i in unit + plain if product['span'][1] <= blocks[i]['span'][0] < end]
        indices.append(local if len(local) == 1 else [])
    return indices if all(indices) else [[] for _ in products]


def _set_match(post, products, quote, item):
    names = re.split(r'\s*,\s*|\s+(?:и|&|and)\s+', item.get('character') or '', flags=re.I)
    if len(names) != len(products) or not all(
            sum(_same_character(p['character'], name) for name in names) == 1 for p in products):
        return False
    return (item.get('url') == post['url'] and not item.get('identity_ambiguous')
            and item.get('source_fingerprint') in (None, '', digest(post['text']))
            and not article_codes(item) - {p['article'] for p in products}
            and all(quote[k] == item.get(k) for k in ('price', 'deposit', 'currency')))


def _mentions(product, text):
    """A sibling's name or SKU in a free-text field is not safe evidence for this row."""
    names = [norm(name) for name in re.split(r'[/()]', product['character']) if norm(name)]
    value = ' ' + norm(text) + ' '
    return any(' ' + name + ' ' in value for name in names) or bool(
        product['article'] and re.search(r'(?<!\w)' + re.escape(product['article']) + r'(?!\w)', text))


def _restricted_products(post, products, offers, rejected, restricted_spans):
    import nsfw_policy

    blocked = [*rejected, *(item for item in offers if nsfw_policy.explicit_age_conflict(item))]
    result = []
    for product in products:
        start, end = product['span']
        if (product['span'] in restricted_spans
                or nsfw_policy.explicit_age_conflict(dict(evidence=post['text'][start:end]))
                or any(_same_character(product['character'], item.get('character') or '')
                       or product['article'] in article_codes(item) for item in blocked)):
            result.append(product)
    return result


def _safe_product_offer(item, restricted):
    text = ' '.join([item.get(k) or '' for k in
                     ('name', 'evidence', 'nsfw_reason', 'preorder_bonus', 'variant', 'model_family')]
                    + (item.get('tags') or []))
    return not any(_mentions(p, text) for p in restricted)


def _product_coverage(post, products, blocks, offers, rejected, restricted_spans):
    import nsfw_policy

    scopes = {b['kind'] for b in blocks if b['kind'] in ('unit', 'set')}
    scope = 'mixed' if len(scopes) > 1 else next(iter(scopes), 'unknown')
    indices = _product_quotes(products, blocks)
    if all(indices) and scope == 'unknown':
        scope = 'unit'
    articles = {p['article'] for p in products if p['article']}
    distinct = (len(articles) == len(products) and not any(p.get('ambiguous_metadata') for p in products) and
                len({norm(p['character']) for p in products}) == len(products))
    restricted = _restricted_products(post, products, offers, rejected, restricted_spans)
    for block in blocks:
        for field in ('title', 'contents', 'route_note'):
            if any(_mentions(p, block[field]) for p in restricted):
                block[field] = ''
    if restricted:
        offers = [item for item in offers if _safe_product_offer(item, restricted)]
    rows = []
    for product, quotes in zip(products, indices):
        row = dict(span=product['span'], quote_indices=quotes, state='unresolved')
        quote = blocks[quotes[0]] if quotes else None
        matches = [item for item in offers if _product_match(product, item, post)]
        if product in restricted:
            row['state'] = 'restricted'
        elif (distinct and len(matches) == 1 and quote and quote['status'] in ('missing', 'ambiguous')
              and all(quote[k] == matches[0].get(k) for k in ('price', 'deposit', 'currency'))):
            row.update(product, state='matched')
        rows.append(row)
    for i in {i for quotes in indices for i in quotes}:
        quote = blocks[i]
        if quote['status'] not in ('missing', 'ambiguous'):
            continue
        matched = all(p['state'] == 'matched' for p in rows if i in p['quote_indices'])
        quote.update(status='matched' if matched else 'ambiguous',
                     reason='Цена за одну позицию. Сопоставление проверяется отдельно для каждого товара.')
    sets = [i for i, b in enumerate(blocks) if b['kind'] == 'set']
    bundle = False
    if (distinct and len(sets) == 1 and blocks[sets[0]]['status'] == 'missing'
            and not any(p['state'] == 'restricted' for p in rows)):
        quote = blocks[sets[0]]
        candidates = [item for item in offers if not nsfw_policy.explicit_age_conflict(item)
                      and _set_match(post, products, quote, item)]
        if len(candidates) == 1:
            bundle = True
            quote.update(status='matched', reason='Совпали состав и отдельная цена комплекта.')
            for row, product in zip(rows, products):
                row['quote_indices'].extend(sets)
                if row['state'] != 'matched':
                    row.update(product, state='set_member')
    count = sum(p['state'] == 'matched' for p in rows) + int(bundle)
    complete = (count > 0 and len(offers) == count
                and all(p['state'] in ('matched', 'set_member') for p in rows)
                and all(b['status'] in ('matched', 'ignored') for b in blocks))
    return dict(complete=complete, verified_variants=False, blocks=blocks, products=rows,
                mixed_reason='' if complete and bundle and count == 1 else 'multiple_products',
                price_scope=scope,
                reason='Подтверждены товары и условия продажи.' if complete else
                       'В публикации несколько товаров. Требуется сверка состава.')


def matched_products(post, report, offers):
    """Pass through only real rows whose source boundary and price were established."""
    products = report['products']
    matched = [p for p in products if p['state'] == 'matched']
    blocked = [p['span'] for p in products if p['state'] == 'restricted']
    if blocked:
        restricted = [p for p in publication_products(post['text']) if p['span'] in blocked]
        offers = [item for item in offers if _safe_product_offer(item, restricted)]
    bundle = next((b for b in report['blocks'] if b['kind'] == 'set' and b['status'] == 'matched'), None)
    return [item for item in offers if any(_product_match(p, item, post) for p in matched)
            or (bundle and _set_match(post, products, bundle, item))]


def _clothing_terms(item, label, route):
    """Do not reinterpret a deposit, a second route, or a conflicting price as this quote."""
    text = sale_policy.text_of(item)
    origins = {v.casefold() for v in re.findall(r'\bиз\s+(китая|тайваня|японии)\b', text, re.I)}
    if origins and origins != {route.split()[2].casefold()}:
        return False
    if re.search(r'\b(?:депозит|аванс|задаток|предоплата)\s*[:—–-]?\s*\d', text, re.I):
        return False
    for match in sale_policy.PRICE.finditer(text):
        if _money(match[0]) != (item['price'], item['currency']):
            return False
    return variant_prices.equivalent(item.get('variant') or label, label)


def _clothing_coverage(post, offers, rejected, restricted_spans):
    """A two-price clothing table with a single common seller and no accessory-only row."""
    text = post.get('text') or ''
    prices, route = variant_prices.clothing_table(text)
    if not prices:
        return None
    import nsfw_policy
    blocks = [_block(label, {'price': [f'{amount} RUB'], 'route': [route]}, 'variant')
              for label, amount in prices.items()]
    report = dict(complete=False, verified_variants=False, blocks=blocks,
                  reason='Не подтверждены состав или условия предложения.')
    if (not offers or rejected or restricted_spans or sale_policy.ENDED.search(text)
            or sale_policy.FUTURE.search(text) or sale_policy.preview_post(post)
            or sale_policy.bulk_publication(post, offers) or nsfw_policy.explicit_age_conflict({'evidence': text})):
        return report
    first = offers[0]
    fingerprint = digest(text)
    source = post.get('source')
    article = _field(text, 'артикул')
    used = set()
    for item in offers:
        if (item.get('source_fingerprint') != fingerprint or item.get('status') != 'preorder'
                or item.get('deposit') is not None or not item.get('model_family')
                or item.get('source_url') and source and item['source_url'] != source
                or item.get('photo_scope') not in ('', None, 'shared')
                or item.get('identity_ambiguous') or item.get('identity_issue') or item.get('source_superseded')
                or item.get('source_replaced') or item.get('source_non_sale') or item.get('source_bulk_unattributed')
                or any(item.get(key) for key in ('source_restricted', 'source_private', 'private', 'restricted',
                                                 'age_restricted', 'source_disabled', 'source_issue'))
                or item.get('source_text') and item['source_text'] != text
                or preorder_bonus(item) or item.get('nsfw_status') == 'excluded'
                or nsfw_policy.explicit_age_conflict(item)):
            return report
        label = variant_prices.resolve(prices, item.get('price'), item.get('currency'))
        if not label or label in used or not _clothing_terms(item, label, route):
            return report
        if (not variant_prices.matches(text, dict(item, variant=label)) or not sale_policy.supported(item, post)
                or article_codes(item) - {article} or item.get('jan')
                or any(item.get(k) != first.get(k) for k in ('shop_id', 'vendor', 'model_family', 'character',
                    'franchise', 'maker', 'scale', 'height_cm', 'production', 'condition', 'date', 'source_url'))):
            return report
        used.add(label)
    for block in blocks:
        if block['title'] in used:
            block.update(status='matched', reason='Совпали полная цена и вариант публикации.')
    complete = len(used) == len(prices) and all(d.get('variant') for d in offers)
    report.update(variant_prices=prices, complete=complete, verified_variants=complete,
                  reason='Все предложения сопоставлены.' if complete else 'Есть несопоставленные варианты.')
    return report


def offer_coverage(post, items, *, products=None, rejected=(), restricted_spans=()):
    """Explain seller blocks without changing the source or the extracted items."""
    offers = [item for item in items if item.get('url') == post.get('url')]
    if products is None:
        products = publication_products(post.get('text') or '')
    if not products:
        clothing = _clothing_coverage(post, offers, rejected, restricted_spans)
        if clothing is not None:
            return clothing
    blocks = _seller_blocks(post.get('text') or '', post.get('url') or '', with_spans=bool(products))
    if products:
        return _product_coverage(post, products, blocks, offers, rejected, restricted_spans)
    used = set()
    for block in blocks:
        if block['status'] != 'missing':
            continue
        matches = [i for i, item in enumerate(offers) if _matches(block, item, post)]
        if len(matches) == 1 and matches[0] not in used:
            used.add(matches[0])
            block.update(status='matched', reason='Совпали версия, цена, депозит и валюта.')
        elif matches:
            block.update(status='ambiguous', reason='Нет однозначного соответствия предложению.')
    paid = [b for b in blocks if b['status'] != 'ignored']
    unlabelled = (len(paid) == 1 and paid[0]['kind'] == 'unknown' and
                  not paid[0]['title'] and paid[0]['price'] is not None)
    complete = None if not paid or unlabelled else (len(used) == len(offers) and
                                                    all(b['status'] == 'matched' for b in paid))
    reason = ('Нет явных блоков продажи.' if complete is None else
              'Все предложения сопоставлены.' if complete else
              'Есть несопоставленные предложения или неполные данные.')
    return dict(complete=complete, blocks=blocks, reason=reason,
                verified_variants=bool(complete and _verified_model(post, offers, blocks)))


def _recover_versions(post, offers):
    report = offer_coverage(post, offers)
    if report.get('products'):
        return []
    blocks = report['blocks']
    if (blocks and blocks[0].get('seller_edition') and post.get('source')
            and isinstance(post.get('photo_ids'), list)):
        # The feed checks prices before it stamps the source and album size.
        # Use the exact observation only for absent fields, never to replace a conflict.
        offers = [dict(item, source_url=item.get('source_url') or post['source'],
                       source_photo_count=item.get('source_photo_count') or len(post['photo_ids']))
                  for item in offers]
    prices = report.get('variant_prices')
    if (report['complete'] is not False or not (prices or _verified_model(post, offers, blocks))
            or any(b['status'] not in ('matched', 'missing', 'ignored') for b in blocks)
            or len(offers) != sum(b['status'] == 'matched' for b in blocks)):
        return []
    article = _field(post['text'], 'артикул')
    original = offers[0]
    result = [dict(item, photo_scope='shared') for item in offers]
    if prices:
        for item in result:
            if not item.get('variant'):
                item['variant'] = variant_prices.resolve(prices, item['price'], item['currency'])
    for block in blocks:
        if block['status'] != 'missing':
            continue
        title, price, deposit, contents = (block[k] for k in ('title', 'price', 'deposit', 'contents'))
        name = original['model_family'] + ' — ' + title
        if len(name) > 260 or len(title) > 150:
            return []
        item = {k: original[k] for k in ('model_family', 'character', 'franchise', 'maker', 'scale', 'height_cm',
                'url', 'vendor', 'shop_id', 'source_url', 'source_fingerprint', 'source_observed',
                'source_photo_count', 'gallery_urls', 'gallery_source', 'gallery_cache', 'image',
                'date', 'status', 'currency', 'production', 'condition', 'expected_by', 'deadline')
                if k in original}
        evidence = [f'Артикул {article}'] if article else []
        evidence.extend([title, f'Полная стоимость {price:g} руб'])
        if contents:
            evidence.append('Комплектация: '+contents)
        if deposit:
            evidence.append(f'Депозит {deposit:g} руб. включён')
        if block['route_note']:
            evidence.append(block['route_note'])
            if 'цензур' in block['route_note'].casefold():
                evidence.append('Возможна цензура')
        item.update(name=name, variant=title, price=price, deposit=deposit, photo_scope='shared',
                    evidence='. '.join(evidence),
                    nsfw=False, nsfw_status='review', nsfw_reason='', tags=[], total=None, total_range=None,
                    raw_costs=None, fee=None, shipping=None, rate=None)
        result.append(item)
    return result if offer_coverage(post, result)['verified_variants'] else []


def versioned_preorder(post, original):
    """Recover missing paid editions when every seller price has an explicit heading."""
    return _recover_versions(post, [original])


def recover_quotes(posts,items):
    by_url={}
    for item in items:by_url.setdefault(item['url'],[]).append(item)
    for url,offers in by_url.items():
        post=posts.get(url)
        if not post:continue
        versions = _recover_versions(post, offers)
        if versions:
            for offer, version in zip(offers, versions):
                offer.update(version)
            items.extend(versions[len(offers):])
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
    if publication_products(text):
        return None,'Несколько товаров: нужна сверка состава'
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
