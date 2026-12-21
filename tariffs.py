"""Explicit, source-scoped tariff inputs. No formulas from posts are evaluated."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class Tariff(BaseModel):
    """Blank components mean unknown. Zero amounts must be explicitly supplied."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True)
    source: str = Field(
        max_length=250,
        pattern=r"^https://(t\.me/[a-zA-Z0-9_]{3,32}(/[1-9][0-9]*)?|vk\.ru/[a-zA-Z0-9._-]+|[a-zA-Z0-9][a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/?)$",
    )
    currency: Literal["RUB", "CNY", "JPY", "USD", "EUR"]
    evidence: str = Field(min_length=1, max_length=1000)
    valid_from: str | None = None
    valid_until: str | None = None
    rate: float | None = Field(None, gt=0, le=100000)
    fee_percent: float | None = Field(None, ge=0, le=1000)
    fee_fixed: float | None = Field(None, ge=0, le=10**9)
    shipping_fixed: float | None = Field(None, ge=0, le=10**9)
    per_kg: float | None = Field(None, ge=0, le=10**9)
    per_kg_max: float | None = Field(None, ge=0, le=10**9)
    shipping_mode: Literal['combined','split'] = 'combined'
    local_shipping: float | None = Field(None, ge=0, le=10**9)
    reference_only: bool = False
    fee_included: bool = False
    surcharge: float | None = Field(None, ge=0, le=10**9)
    volume_divisor: float | None = Field(None, ge=1, le=10**9)
    # Whether the carrier charges physical weight, volumetric weight, or the greater.
    weight_mode: Literal['max','physical','volumetric'] = 'max'
    weight_step: float | None = Field(None,gt=0,le=1000)
    minimum_weight: float | None = Field(None,ge=0,le=10000)
    # Documented lower bounds by scale, not inferred parcel weights.
    scale_minimums: dict[str,float] = Field(default_factory=dict,max_length=20)
    order_status: Literal['any','preorder','stock','order'] = 'any'

    @field_validator('valid_from', 'valid_until')
    @classmethod
    def _day(cls, value):
        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("Нужна дата в формате ГГГГ-ММ-ДД")
        return value

    @model_validator(mode='after')
    def _bounds(self):
        if self.valid_from and self.valid_until and self.valid_from > self.valid_until:
            raise ValueError("Проверьте порядок дат тарифа")
        if self.currency == 'RUB' and self.rate not in (None, 1):
            raise ValueError("Для рубля курс равен единице")
        if self.per_kg_max is not None and (self.per_kg is None or self.per_kg_max < self.per_kg):
            raise ValueError("Укажите нижнюю и верхнюю границы ставки в порядке возрастания")
        if self.shipping_mode=='combined' and self.local_shipping is not None:
            raise ValueError("Местная доставка уже входит в общий тариф")
        if any(not re.fullmatch(r'1/[1-9][0-9]*',k) or not 0<v<=10**9 for k,v in self.scale_minimums.items()):
            raise ValueError("Проверьте ориентиры по масштабу")
        return self

    def active(self, day):
        if not self.valid_from and not self.valid_until:
            return True
        try:
            day = date.fromisoformat(day).isoformat()
        except (TypeError, ValueError):
            return False
        return ((not self.valid_from or self.valid_from <= day)
                and (not self.valid_until or day <= self.valid_until))


class Parcel(BaseModel):
    """Unsaved assumptions for one offer, never a source of verified costs."""

    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    lot: str = Field(min_length=1,max_length=120)
    use_reference: bool = False
    rate: float | None = Field(None,gt=0,le=100000)
    fee: float | None = Field(None,ge=0,le=10**9)
    linehaul: float | None = Field(None,ge=0,le=10**9)
    local_shipping: float | None = Field(None,ge=0,le=10**9)
    weight_kg: float | None = Field(None,gt=0,le=10000)
    volume_weight_kg: float | None = Field(None,gt=0,le=10000)
    dimensions_cm: list[float] | None = Field(None,min_length=3,max_length=3)
    volume_divisor: float | None = Field(None,ge=1,le=10**9)
    surcharge: float | None = Field(None,ge=0,le=10**9)

    @field_validator('dimensions_cm')
    @classmethod
    def _positive_dimensions(cls, values):
        if values and any(not 0 < value <= 10000 for value in values):
            raise ValueError("Проверьте размеры упаковки")
        return values


def _sources(url):
    """Resolve a public post to its exact owner, never by substring or seller name."""
    try:
        link = urlsplit(url)
    except (TypeError, ValueError):
        return set()
    host = link.netloc.lower()
    if link.scheme != 'https':
        return set()
    if host == 't.me':
        match = re.fullmatch(r'/(?:s/)?([a-z0-9_]{3,32})(/[1-9][0-9]*)?/?', link.path.lower())
        if match:
            channel = 'https://t.me/' + match[1]
            return {channel, channel + (match[2] or '')}
    if host in ('vk.ru', 'vk.com', 'm.vk.ru', 'm.vk.com') and not link.query:
        path = link.path.removesuffix('/').lower()
        result = {'https://vk.ru' + path}
        post = re.fullmatch(r'/(?:wall|product|market|album|photo)-([1-9][0-9]*)_[0-9]+', path)
        if post:
            result.update('https://vk.ru/' + prefix + post[1] for prefix in ('club','public','event'))
        return result
    if link.hostname==host and re.fullmatch(r'[a-z0-9][a-z0-9.-]+\.[a-z]{2,}',host):
        return {'https://'+host,'https://'+host+'/'}
    return set()


def _rule(item, shops):
    candidates = item_sources(item)
    matches = []
    reason='missing'
    for shop in shops:
        allowed = {s['url'].lower() for s in shop.get('sources', []) if s.get('role') not in ('Правила','Отзывы')}
        if 'sources' in shop and not allowed.intersection(candidates):
            continue
        if shop.get('tariffs') and reason=='missing':
            reason='source'
        for entry in shop.get('tariffs', []):
            try:
                tariff = Tariff.model_validate(entry)
            except ValidationError:
                continue
            if ('sources' in shop and tariff.source.lower() not in allowed) or tariff.source.lower() not in candidates:
                continue
            if tariff.currency != item.get('currency'):
                if reason!='date':
                    reason='currency'
                continue
            if tariff.order_status!='any' and tariff.order_status!=item.get('status'):
                continue
            if not tariff.active(item.get('date')):
                reason='date'
                continue
            matches.append(tariff)
    # Ambiguous terms are not permission to pick the cheapest or latest rule.
    if len(matches)!=1:
        return None, 'conflict' if matches else reason
    rule=matches[0]
    return rule, 'reference' if rule.reference_only else 'matched'


def item_sources(item):
    """source_url is assigned by the VK adapter after validating numeric wall owner."""
    candidates=_sources(item.get('url',''))
    source=item.get('source_url','')
    if source.startswith('https://vk.ru/') and re.fullmatch(r'https://vk.ru/wall-[1-9]\d*_[1-9]\d*',item.get('url','')):
        candidates.add(source.lower())
    return candidates


def _number(value):
    if type(value) not in (int, float, Decimal):
        return None
    number = Decimal(str(value))
    return number if number.is_finite() and 0 < number <= 10**10 else None


def _weight(item, rule):
    physical = _number(item.get('weight_kg'))
    volumetric = _number(item.get('volume_weight_kg'))
    dimensions = item.get('dimensions_cm')
    if not volumetric and rule.volume_divisor and isinstance(dimensions, (tuple, list)) and len(dimensions) == 3:
        length, width, height = map(_number, dimensions)
        if length and width and height:
            volumetric = length * width * height / Decimal(str(rule.volume_divisor))
    weight = (physical if rule.weight_mode=='physical' else volumetric if rule.weight_mode=='volumetric'
              else max(physical,volumetric) if physical and volumetric else None)
    if weight is None:
        return None
    if rule.minimum_weight is not None:
        weight=max(weight,Decimal(str(rule.minimum_weight)))
    if rule.weight_step:
        from decimal import ROUND_CEILING
        step=Decimal(str(rule.weight_step))
        weight=(weight/step).to_integral_value(rounding=ROUND_CEILING)*step
    return weight


def _shipping(item, rule, details):
    """Record a route estimate even when the final leg is still unknown."""
    split=rule.shipping_mode=='split'
    local=rule.local_shipping if split else 0
    details.update(split=split,local=rule.local_shipping)
    upper=rule.per_kg_max if rule.per_kg_max is not None else rule.per_kg
    weight=_weight(item,rule) if upper else None
    if weight:
        details['weight']=float(weight)
    if None in (rule.shipping_fixed,rule.per_kg,rule.surcharge) or (upper and not weight):
        return
    base=Decimal(str(rule.shipping_fixed))+Decimal(str(rule.surcharge))
    prices=[base+(weight or 0)*Decimal(str(rate)) for rate in (rule.per_kg,upper)]
    if max(prices)>10**9:
        return
    details['linehaul']=[float(p.quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)) for p in prices]
    if local is None or max(prices)+Decimal(str(local))>10**9:
        return
    if prices[0]!=prices[1]:
        details['shipping_range']=[float((p+Decimal(str(local))).quantize(
            Decimal('0.01'),rounding=ROUND_HALF_UP)) for p in prices]
        return
    text=f'доставка {rule.shipping_fixed:g} ₽ + доплата {rule.surcharge:g} ₽'
    if weight:
        text+=f' + {weight.normalize():f} кг × {rule.per_kg:g} ₽/кг'
    if split:
        text+=f' + по Москве {local:g} ₽'
    return prices[0]+Decimal(str(local)),text


def _calculate(item, rule, details):
    result = dict(item)
    notes = []
    if item.get('rate') is None:
        rate = 1 if rule.currency == 'RUB' else rule.rate
        if rate is not None:
            result['rate'] = rate
            notes.append(f'курс {rate:g} ₽ за 1 {rule.currency}')

    def add(field, amount, explanation):
        if amount <= 10**9:
            rounded = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            result[field] = float(rounded)
            notes.append(f'{explanation} = {rounded} ₽')

    if item.get('fee') is None and rule.fee_percent is not None and rule.fee_fixed is not None:
        price = _number(item.get('price'))
        rate = _number(result.get('rate'))
        if rule.fee_percent == 0 or (price and rate):
            fee = Decimal(str(rule.fee_fixed))
            if rule.fee_percent:
                fee += price * rate * Decimal(str(rule.fee_percent)) / 100
            add('fee', fee, f'комиссия {rule.fee_percent:g}% + {rule.fee_fixed:g} ₽')

    if item.get('shipping') is None:
        fixed=_shipping(item,rule,details)
        if fixed:
            add('shipping',*fixed)

    if notes:
        evidence = f"Тариф {rule.source} ({rule.evidence}). " + ", ".join(notes) + "."
        result['evidence'] = "\n".join(filter(None, (item.get('evidence'), evidence)))
    return result


def apply_tariffs(item: dict, shops: list[dict]) -> dict:
    """Only fixed, unambiguous charges may participate in sorting or alerts."""
    rule,state=_rule(item,shops)
    data=dict(item)
    if rule and rule.fee_included and data.get('fee') is None:
        data['fee']=0
        data['evidence']='\n'.join(filter(None,(data.get('evidence'),'Комиссия включена в цену по условиям '+rule.evidence)))
    return _calculate(data,rule,{}) if state=='matched' else data


def describe(item, shops, parcel=None):
    """Derive display details from original inputs, not the already augmented quote."""
    rule,state=_rule(item,shops)
    data=dict(item,**(item.get('raw_costs') or {}))
    details=dict(state=state,rule=rule.model_dump() if rule else None,
                 missing=[],total=None,linehaul=None,local=None)
    if rule and rule.fee_included and data.get('fee') is None:
        data['fee']=0
    if rule and item.get('shipping') is None:
        floor=rule.scale_minimums.get(item.get('scale'))
        if floor is not None:
            details['scale_minimum']=floor
        reference=(item.get('weight_kg') or (item.get('parcel_reference') or {}).get('weight_kg'))
        if reference and rule.per_kg and rule.weight_mode!='volumetric':
            # Physical-weight-only example. Carrier may bill more by volume and extras.
            details['physical_shipping']=[round(reference*rule.per_kg,2),
                                          round(reference*(rule.per_kg_max or rule.per_kg),2)]
        examples=[r['weight_kg'] for r in item.get('parcel_examples',[]) if r.get('weight_kg')]
        if len(examples)>=2 and rule.per_kg and not reference and rule.weight_mode!='volumetric':
            details['analog_shipping']=[round(min(examples)*rule.per_kg,2),
                                        round(max(examples)*(rule.per_kg_max or rule.per_kg),2)]
    if state=='reference' and not (parcel and parcel.use_reference):
        rule=None
    if parcel:
        for field in ('rate','fee','weight_kg','volume_weight_kg','dimensions_cm'):
            if data.get(field) is None and getattr(parcel,field) is not None:
                data[field]=getattr(parcel,field)
        if data.get('currency')=='RUB':
            data['rate']=1
        if data.get('shipping') is None and rule:
            if parcel.linehaul is not None:
                # Manual line haul replaces, rather than augments, the route tariff.
                rule=rule.model_copy(update=dict(shipping_mode='split',shipping_fixed=parcel.linehaul,
                                                per_kg=0,per_kg_max=None,surcharge=0))
            changes={k:getattr(parcel,k) for k in ('volume_divisor','surcharge','local_shipping')
                     if getattr(parcel,k) is not None and getattr(rule,k) is None}
            if rule.shipping_mode=='combined':
                changes.pop('local_shipping',None)
            rule=rule.model_copy(update=changes)
        elif data.get('shipping') is None:
            details.update(split=True,local=parcel.local_shipping)
            if parcel.linehaul is not None:
                details['linehaul']=[parcel.linehaul]*2
                if parcel.local_shipping is not None:
                    data['shipping']=float(Decimal(str(parcel.linehaul))+Decimal(str(parcel.local_shipping)))
    if rule:
        data=_calculate(data,rule,details)
    if data.get('currency')=='RUB':
        data['rate']=1
    missing=details['missing']
    for key,label in [('price','цена'),('rate','курс'),('fee','комиссия')]:
        if data.get(key) is None:
            missing.append(label)
    shipping=details.get('shipping_range')
    if data.get('shipping') is not None:
        shipping=[data['shipping']]*2
    if not shipping:
        if not rule:
            if not parcel:
                missing.append('доставка')
            elif parcel.linehaul is None:
                missing.append('до склада в Москве')
            if parcel and parcel.local_shipping is None:
                missing.append('доставка по Москве')
        else:
            if rule.shipping_mode=='split' and rule.local_shipping is None:
                missing.append('доставка по Москве')
            if not details['linehaul']:
                if rule.shipping_fixed is None:
                    missing.append('базовая стоимость перевозки')
                if rule.surcharge is None:
                    missing.append('доплаты за перевозку')
                if rule.per_kg is None:
                    missing.append('ставка за кг')
                if (rule.per_kg_max or rule.per_kg) and not details.get('weight'):
                    if not data.get('weight_kg'):
                        missing.append('масса с упаковкой')
                    if not data.get('volume_weight_kg') and not (data.get('dimensions_cm') and rule.volume_divisor):
                        missing.append('объёмный вес или размеры и делитель')
            if not missing:
                missing.append('доставка вне диапазона расчёта')
    details.update(rate=data.get('rate'),fee=data.get('fee'),shipping=shipping)
    if not missing and shipping:
        amount=Decimal(str(data['price']))*Decimal(str(data['rate']))+Decimal(str(data['fee']))
        details['total']=[float(round(amount+Decimal(str(value)),2)) for value in shipping]
    # A documented starting price is useful even when the complete route is unknown.
    if details.get('scale_minimum') and data.get('price') is not None and data.get('rate') is not None:
        details['known_minimum']=round(data['price']*data['rate']+
                                       (data.get('fee') or 0)+details['scale_minimum'],2)
    return details
