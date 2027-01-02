"""Read explicit ruble prices for variants in one seller publication."""
from dataclasses import dataclass
from math import isfinite
import re

from domain import canonical_scale, norm


_AMOUNT = r'(?:[1-9]\d*|[1-9]\d{0,2}(?:[ \u00a0\u202f]\d{3})+)'
_MONEY = re.compile(
    rf'(?P<field>полная стоимость|полная цена|депозит|аванс)\s*(?:[:—–-]\s*|\s+)'
    rf'(?P<amount>{_AMOUNT})\s*(?:₽|руб(?:лей|ля|ль)?|RUB)\.?', re.I)
_HEADER = re.compile(r'(?:предзаказ открыт|открыт предзаказ|в наличии|под заказ)\s+(.+)', re.I)
_SCALE = re.compile(r'(?<!\d)1\s*[/：:]\s*[1-9]\d*(?![\d.])')
_SIZE = re.compile(r'(\d+(?:[.,]\d+)?)\s*см', re.I)
_CM = re.compile(r'(?<![а-яёa-z])(?:см|cm)\b', re.I)
_DIMENSION_FIELDS = {'высота', 'размер', 'масштаб'}
_META = re.compile(r'(персонаж|производитель|студия|источник|тайтл|масштаб|высота|размер|'
                   r'тираж|артикул|релиз|примерная дата релиза)\s*:\s*(.+)', re.I)
_NOTE = re.compile(
    r'(?:депозит входит в полную стоимость|доставка оплачивается отдельно|'
    r'доставка в РФ и по РФ оплачивается отдельно|стоимость на момент публикации|'
    r'цена указана на день публикации|доплата\s*[-—–:]\s*по курсу на момент релиза|'
    r'предзаказ(?: открыт)?|по заказам пишите сюда или в ЛС сообщества|'
    r'поможем найти желаемую вами фигурку|для оформления заказа и по прочим вопросам писать в ВК(?: 💬)?|'
    r'#предзаказ)[.!]?', re.I)
_ROUTE = re.compile(r'доставка из (?:китая|тайваня|японии)(?: \(возможно попадание под цензуру\))?', re.I)
_VARIANT = re.compile(
    r'(?:в одежде(?:\s*\+\s*(?:голое|обнаженное|сменное) тело)?|без одежды|'
    r'в купальнике|без купальника|в платье|в нижнем белье|'
    r'(?:обычная|стандартная|базовая|расширенная|эксклюзивная|основная|одетая|обнаженная|'
    r'бонусная|упрощенная|делюкс)\s+(?:версия|комплектация)(?:\s*\+\s*DLC)?|'
    r'версия (?:с DLC|18\+|\+18|EX|DX|Deluxe|в платье|с ленточкой|в купальнике)|'
    r'(?:EX|DX|Deluxe|Standard)(?: (?:версия|вер\.?|version|edition))?|'
    r'(?:коллекционное|премиум) издание|'
    r'(?:(?:версия|вариант|комплектация)\s+)?[a-dа-г](?:\s*\+\s*[a-dа-г])?|'
    r'(?:набор|комплект)\s+[a-dа-г]\s*\+\s*[a-dа-г])'
    r'(?:\s*\((?:SFW|NSFW|18\+|в одежде|без одежды|обычное лицо|высунутый язык)\))?', re.I)
_CONFLICT = re.compile(
    r'[,&;|]|\s+(?:и|and|или|or)\s+|\b(?:другой персонаж|разные|отдельно|на выбор|'
    r'вариант(?:ы|ов)|версии|набор|комплект|аксессуар|скидка|доставка|доплата|депозит|'
    r'подарок|за пару)\b', re.I)
_ALIASES = {'студия': 'производитель', 'тайтл': 'источник'}
_CLOTHING_LABEL = re.compile(
    r'\bв\s+одежде(?:\s*\+\s*(?:голое|дополнительное)\s+тело|'
    r'\s+с\s+(?:голым|дополнительным)\s+телом)?\b', re.I)
_OTHER_CLOTHING = re.compile(
    r'\+|\b(?:тел(?:о|а|у|ом|е|ам|ами|ах)?|body|bodies|одежд\w*|обнаж[её]нн\w*|'
    r'купальник\w*|бель[еёя]|юбк\w*|плать\w*|костюм\w*|наряд\w*|вариант\w*|верси\w*|'
    r'голов\w*|бюст\w*|подставк\w*|поз[аеуыой]|подсвет\w*|глаз\w*|прическ\w*|'
    r'сменн\w*|аксессуар\w*|дополнительн\w*|набор\w*|dlc|deluxe|exclusive|standard|'
    r'version|edition|variant|outfit|dress|head|bust|lighting|на выбор)\b', re.I)


@dataclass
class _Post:
    title: str
    names: list[str]
    scale: str
    fields: dict[str, str]
    dimensions: set[float]
    body: list[str]
    route: str


def _money(line):
    match = _MONEY.fullmatch(line)
    if not match:
        return None
    digits = ''.join(match['amount'].split())
    if len(digits) > 11:
        return None
    value = int(digits)
    if value > 10**10:
        return None
    return ('deposit' if match['field'].casefold() in ('депозит', 'аванс') else 'price', value)


def _character_names(value):
    """A bilingual credit is one character. Two unrelated names are ambiguous."""
    aliases = [part.strip() for part in value.split('/')]
    if not all(aliases) or len(aliases) > 2 or _CONFLICT.search(value) or '+' in value:
        return []
    if len(aliases) == 2:
        scripts = [bool(re.search('[а-яё]', part, re.I)) for part in aliases]
        if scripts[0] == scripts[1] or not any(re.search('[a-z]', part, re.I) for part in aliases):
            return []
    return aliases


def _heading(line, fields):
    """Remove only the named maker and the declared scale, preserving the full product title."""
    match = _HEADER.fullmatch(line)
    maker = fields.get('производитель')
    if not match or not maker:
        return None
    title = match[1].strip()
    if not title.casefold().startswith(maker.casefold()+' '):
        return None
    title = title[len(maker):].strip()
    scales = _SCALE.findall(title)
    if len(scales) != 1:
        return None
    scale = fields.get('масштаб', '')
    if scale and not _SIZE.fullmatch(scale) and canonical_scale(scale) != canonical_scale(scales[0]):
        return None
    return _SCALE.sub('', title).strip(), canonical_scale(scales[0])


def dimensions(fields: dict[str, str]) -> set[float] | None:
    """Read one scalar measurement in cm. A scale ratio is checked separately against the title."""
    values = set()
    for name, value in fields.items():
        name = name.casefold()
        value = value.strip()
        if name not in _DIMENSION_FIELDS:
            if _CM.search(value):
                return None
            continue
        if name == 'масштаб' and _SCALE.fullmatch(value):
            continue
        match = _SIZE.fullmatch(value)
        if not match:
            return None
        size = float(match[1].replace(',', '.'))
        if not isfinite(size) or size <= 0:
            return None
        values.add(size)
    return values if len(values) <= 1 else None


def _field_value(name, value):
    if name in _DIMENSION_FIELDS:
        return bool(value)
    if not value or _CONFLICT.search(value) or re.search(r'₽|(?:\d\s*(?:руб|RUB|CNY|JPY|USD))', value, re.I):
        return False
    if name == 'артикул':
        return bool(re.fullmatch(r'[\w-]+', value))
    return True


def _rows(text):
    """Check all lines. Unbound commercial terms or a second product invalidate the table."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    fields, body = {}, []
    route = ''
    closed = False
    for line in lines[1:]:
        meta = _META.fullmatch(line)
        if meta:
            name = meta[1].casefold()
            name = _ALIASES.get(name, name)
            if name in fields or not _field_value(name, meta[2].strip()):
                return None
            fields[name] = meta[2].strip()
            closed = bool(body)
        elif _ROUTE.fullmatch(line):
            if route:
                return None
            route = line
            closed = bool(body)
        elif not _NOTE.fullmatch(line):
            if closed:
                return None
            body.append(line)
    sizes = dimensions(fields)
    if sizes is None:
        return None
    names = _character_names(fields.get('персонаж', ''))
    heading = _heading(lines[0], fields)
    if not heading:
        return None
    title, scale = heading
    if not names or not title or _CONFLICT.search(title) or '+' in title or '/' in title:
        return None
    if not any(re.search(r'(?<!\w)'+re.escape(name)+r'(?!\w)', title, re.I) for name in names):
        return None
    return _Post(title, names, scale, fields, sizes, body, route)


def _quote(body, index):
    """A price belongs only to the immediately preceding heading and optional deposit."""
    deposit = None
    if index < len(body) and (amount := _money(body[index])) and amount[0] == 'deposit':
        deposit = amount[1]
        index += 1
    if index >= len(body) or not (amount := _money(body[index])) or amount[0] != 'price':
        return None
    if deposit and deposit > amount[1]:
        return None
    return amount[1], deposit, index+1


def parse(text: str) -> dict[str, int]:
    """Return the exact paid headings and whole-ruble prices, including equal prices."""
    return _table(_rows(text))


def _table(parsed):
    if not parsed:
        return {}
    if not any(norm(parsed.title) == norm(name) for name in parsed.names):
        return {}
    body = parsed.body
    table, seen = {}, set()
    index = 0
    while index < len(body):
        label = body[index]
        normalized = label.casefold().replace('ё', 'е')
        if not _VARIANT.fullmatch(normalized):
            return {}
        key = re.sub(r'\s+', '', normalized).translate(str.maketrans('авс', 'abc'))
        if key in seen:
            return {}
        seen.add(key)
        quote = _quote(body, index+1)
        if not quote:
            return {}
        table[label], _, index = quote
    return table if len(table) >= 2 else {}


def clothing_table(text: str) -> tuple[dict[str, int], str]:
    """Only this exact pair with one shared delivery route and no separate deposits."""
    parsed = _rows(text)
    if not parsed or not parsed.route or len(parsed.body) != 4:
        return {}, ''
    prices = _table(parsed)
    if ({label.casefold() for label in prices} != {'в одежде', 'в одежде + голое тело'}
            or len(set(prices.values())) != 2):
        return {}, ''
    return prices, parsed.route


def resolve(table: dict[str, int], price: int | float, currency: str) -> str:
    """Only an exact, uniquely priced RUB entry can identify a variant."""
    if currency != 'RUB' or type(price) not in (int, float) or not 0 < price <= 10**10:
        return ''
    matches = [label for label, amount in table.items() if amount == price]
    return matches[0] if len(matches) == 1 else ''


def equivalent(label_a: str, label_b: str) -> bool:
    """Keep the plus sign and all other qualifiers significant."""
    def key(label):
        value = re.sub(r'\s*\+\s*', ' + ', ' '.join(label.casefold().split()))
        if value == 'в одежде + дополнительное тело':
            return 'в одежде + голое тело'
        return value

    return bool(label_a and label_b and key(label_a) and key(label_a) == key(label_b))


def _same_credit(source, saved):
    """An exact title or an explicit bilingual spelling, never a shared word or substring."""
    left = {norm(part) for part in source.split(' / ') if norm(part)}
    right = {norm(part) for part in saved.split(' / ') if norm(part)}
    common = left & right
    if not common or len(left) > 2 or len(right) > 2:
        return False
    if left == right:
        return True
    anchor = next(iter(common))
    other_script = r'[а-я0-9 ]+' if anchor.isascii() else r'[a-z0-9 ]+'
    return len(left ^ right) == 1 and bool(re.fullmatch(other_script, next(iter(left ^ right))))


def _model(value, parsed):
    scales = _SCALE.findall(value)
    if any(canonical_scale(scale) != parsed.scale for scale in scales):
        return False
    heading = _SCALE.sub('', value).strip(' —-')
    return norm(heading) in {norm(name) for name in parsed.names}


def matches(text: str, item: dict) -> bool:
    """Check model identity and any explicit option in the title or the saved evidence."""
    parsed = _rows(text)
    if not parsed or not any(norm(parsed.title) == norm(name) for name in parsed.names):
        return False
    fields = parsed.fields
    if (not fields.get('источник') or not item.get('franchise') or not item.get('character')
            or not item.get('maker') or canonical_scale(item.get('scale') or '') != parsed.scale
            or norm(item['maker']) != norm(fields['производитель'])
            or not _same_credit(fields['источник'], item['franchise'])
            or not _same_credit(' / '.join(parsed.names), item['character'])):
        return False
    if item.get('model_family') and not _model(item['model_family'], parsed):
        return False
    name, _, suffix = (item.get('name') or '').partition(' — ')
    parenthesized = re.fullmatch(r'(.+?)\s+\(([^()]+)\)', name)
    if parenthesized and not suffix:
        name, suffix = parenthesized.groups()
    if not _model(name, parsed):
        return False
    evidence = ' '.join([item.get('evidence') or '', *(item.get('tags') or [])])
    labels = ['В одежде + голое тело' if 'телом' in value.casefold() else value
              for value in _CLOTHING_LABEL.findall(evidence)]
    if suffix:
        labels.append(suffix)
    if labels:
        variant = item.get('variant') or resolve(_table(parsed), item.get('price'), item.get('currency'))
        if not all(equivalent(variant, label) for label in labels):
            return False
    # Only confirmed labels may consume a plus sign or a body mention.
    if _OTHER_CLOTHING.search(_CLOTHING_LABEL.sub(' ', evidence)):
        return False
    if item.get('height_cm') and item['height_cm'] not in parsed.dimensions:
        return False
    return True


def single(text: str, label: str, price: int | float, deposit: int | float | None) -> bool:
    """Confirm an existing label against one explicit heading and its full seller quote."""
    if not isinstance(label, str) or not label.strip() or _CONFLICT.search(label):
        return False
    parsed = _rows(text)
    if not parsed:
        return False
    title, names, body = parsed.title, parsed.names, parsed.body
    label = label.strip().casefold()
    index = 0
    if body and _VARIANT.fullmatch(body[0]):
        if body[0].casefold() != label or not any(norm(title) == norm(name) for name in names):
            return False
        index = 1
    else:
        prefix, separator, suffix = title.partition(':')
        if separator:
            if ':' in suffix or suffix.strip().casefold() != label or not any(
                    re.search(r'(?<!\w)'+re.escape(name)+r'$', prefix.strip(), re.I) for name in names):
                return False
        elif not any(title.casefold() == label+' '+name.casefold() for name in names):
            return False
    quote = _quote(body, index)
    return quote == (price, deposit, len(body))
