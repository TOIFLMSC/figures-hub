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
        pattern=r"^https://(t\.me/[a-zA-Z0-9_]{3,32}(/[1-9][0-9]*)?|vk\.ru/[a-zA-Z0-9._-]+)$",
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
    surcharge: float | None = Field(None, ge=0, le=10**9)
    volume_divisor: float | None = Field(None, ge=1, le=10**9)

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
    return set()


def _rule(item, shops):
    candidates = _sources(item.get('url', ''))
    if not candidates:
        return None
    matches = []
    for shop in shops:
        allowed = {s['url'] for s in shop.get('sources', []) if s.get('role') not in ('Правила','Отзывы')}
        for entry in shop.get('tariffs', []):
            try:
                tariff = Tariff.model_validate(entry)
            except ValidationError:
                continue
            if ('sources' in shop and tariff.source not in allowed) or tariff.source.lower() not in candidates:
                continue
            if tariff.currency == item.get('currency') and tariff.active(item.get('date')):
                matches.append(tariff)
    # Ambiguous terms are not permission to pick the cheapest or latest rule.
    return matches[0] if len(matches) == 1 else None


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
    if physical and volumetric:
        return max(physical, volumetric)
    return None


def apply_tariffs(item: dict, shops: list[dict]) -> dict:
    """Fill only missing quote inputs, before Item.normalized() computes the total."""
    result = dict(item)
    rule = _rule(item, shops)
    if not rule:
        return result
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

    if item.get('shipping') is None and None not in (rule.shipping_fixed, rule.per_kg, rule.surcharge):
        weight = _weight(item, rule) if rule.per_kg else None
        if rule.per_kg == 0 or weight:
            shipping = Decimal(str(rule.shipping_fixed)) + Decimal(str(rule.surcharge))
            details = f'доставка {rule.shipping_fixed:g} ₽ + доплата {rule.surcharge:g} ₽'
            if weight:
                shipping += weight * Decimal(str(rule.per_kg))
                details += f' + {weight.normalize():f} кг × {rule.per_kg:g} ₽/кг'
            add('shipping', shipping, details)

    if notes:
        evidence = f"Тариф {rule.source} ({rule.evidence}). " + ", ".join(notes) + "."
        result['evidence'] = "\n".join(filter(None, (item.get('evidence'), evidence)))
    return result
