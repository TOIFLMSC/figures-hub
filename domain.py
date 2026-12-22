"""Local catalogue rules. No network calls or model-specific behaviour."""
import calendar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import re
import unicodedata
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator
from rapidfuzz import fuzz

MOSCOW = timezone(timedelta(hours=3))


def now():
    return datetime.now(MOSCOW).isoformat(timespec="seconds")


def since(months, today=None):
    if months is None:
        return None
    d = today or datetime.now(MOSCOW).date()
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1])).isoformat()


def norm(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").replace("э", "е")
    return " ".join(re.findall(r"[^\W_]+", text))


def digest(*parts):
    return sha256("\n".join(map(str, parts)).encode()).hexdigest()[:24]


def canonical_scale(scale):
    value = unicodedata.normalize("NFKC", scale).strip()
    parts = re.fullmatch(r"1\s*[/∶:⁄]\s*([1-9][0-9]*)", value)
    return "1/" + parts[1] if parts else value


def _words(text):
    # Search may tolerate typos. Never use fuzzy equality to merge two SKUs.
    value = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"[^\W_]+|[+&]", value))


def _entity(text):
    # A bilingual caption "локальное имя / English name / 原名" can be compared
    # with its single English publication. Keep ambiguous combinations intact.
    labels = text.split(" / ")
    latin = [label for label in labels if label.isascii() and re.search("[a-zA-Z]", label)]
    # Imported multilingual catalogues use "Russian / English / romanisation".
    if len(labels)==3 and re.search("[А-Яа-яЁё]",labels[0]) and latin==labels[1:]:
        return _words(labels[1])
    return _words(latin[0] if len(latin) == 1 else text)


def edition_key(d):
    maker = _words(d["maker"])
    if maker in {"goodsmile company", "good smile company", "gsc", "good smile co ltd"}:
        maker = "good smile company"
    name = re.sub(r"\bversion\b", "ver", _words(d["name"]))
    # Sale condition, vendor and price can change without changing the edition.
    # Missing attribution is not enough to combine two sellers.
    return digest(name, maker or d["url"], _words(canonical_scale(d["scale"])),
                  _entity(d["franchise"]), _entity(d["character"]), d["nsfw"])


def price_fields(d, verified=False):
    missing = [k for k in ("price","rate","fee","shipping") if d.get(k) is None]
    if missing or d.get("total") is None:
        level = "incomplete"
    elif verified and d.get("evidence"):
        level = "confirmed"
    else:
        level = "estimate"
    return {"price_confidence":level, "missing_costs":missing}


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: int = 0
    query: str = Field(min_length=1, max_length=180)
    kind: Literal["Тема","Персонаж","Тайтл","Игра","Стиль","Категория","Производитель","NSFW"] = "Тема"
    months: int | None = Field(default=12, ge=0, le=1200)
    scales: list[str] = Field(default_factory=list, max_length=20)
    height: float | None = Field(default=None, gt=0, le=1000)
    budget: int | None = Field(default=None, gt=0, le=10**9)
    minimum: int | None = Field(default=None,gt=0,le=10**9)
    conditions:list[Literal['new','open','used','unknown']]=Field(default_factory=list,max_length=4)
    shop_ids:list[int]=Field(default_factory=list,max_length=100)
    markets:list[str]=Field(default_factory=list,max_length=50)
    web:bool=True
    types:list[Literal['official','studio','replica','unknown']]=Field(default_factory=list,max_length=4)
    alerts:list[Literal['new','drop','price','stock','preorder','change']]=Field(default_factory=list,max_length=6)
    aliases: list[str] = Field(default_factory=list, max_length=30)
    sort: Literal["relevance","price","stock","days","height"] = "relevance"
    notify: bool = False
    available: bool = False

    @field_validator("aliases","scales")
    @classmethod
    def valid_terms(cls, v):
        if any(not norm(x) or len(x)>160 for x in v):
            raise ValueError("Проверьте список названий или масштабов")
        return list(dict.fromkeys(v))


class Source(BaseModel):
    url: str = Field(pattern=r"^https://(t\.me/[a-zA-Z0-9_]{3,32}(/\d+)?|vk\.ru/[a-zA-Z0-9._-]+|[a-zA-Z0-9][a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/?)$", max_length=250)
    role: Literal["Все данные","Наличие","Предзаказы","Правила","Отзывы","Все товары"]


class Shop(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    id: int = 0
    name: str = Field(min_length=1,max_length=100)
    sources: list[Source] = Field(min_length=1,max_length=50)


class Item(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)
    name: str = Field(min_length=1,max_length=260)
    character: str = ""
    franchise: str = ""
    maker: str = ""
    scale: str = ""
    height_cm: float | None = Field(None, gt=0, le=3000)
    jan: str = ""
    variant: str = Field(default="",max_length=150)
    model_family: str = Field(default="",max_length=260)
    photo_scope: Literal["","shared"] = ""
    deadline: str = ""
    released_on: str = ""
    expected_by: str = ""
    nsfw: bool = False
    tags: list[str] = Field(default_factory=list)
    url: str = Field(max_length=2000)
    image: str = ""
    vendor: str = ""
    shop_id: int | None=None
    source_url:str=""
    source_fingerprint:str=""
    source_observed:str=""
    source_photo_count:int=Field(0,ge=0,le=20)
    raw_costs:dict|None=None
    weight_kg:float|None=Field(None,gt=0,le=10000)
    volume_weight_kg:float|None=Field(None,gt=0,le=10000)
    dimensions_cm:list[float]|None=Field(None,min_length=3,max_length=3)
    parcel_evidence:str=Field(default="",max_length=1000)
    parcel_locked:bool=False
    total_range:list[float]|None=Field(None,min_length=2,max_length=2)
    production: Literal["official","studio","replica","unknown"]="unknown"
    status: Literal["stock","preorder","order","archive"] = "archive"
    condition: Literal["new","open","used","unknown"] = "unknown"
    defects: str = ""
    price: float | None = Field(None,gt=0,le=10**10)
    currency: Literal["RUB","CNY","JPY","USD","EUR"] = "RUB"
    rate: float | None = Field(None,gt=0,le=100000)
    fee: float | None = Field(None,ge=0,le=10**9)
    shipping: float | None = Field(None,ge=0,le=10**9)
    deposit: float | None = Field(None,ge=0)
    days: int | None = Field(None,ge=0,le=10000)
    evidence: str = ""
    date: str = ""
    art: int | None = Field(None,ge=0,le=8)

    @field_validator("url","image")
    @classmethod
    def safe_link(cls,v,info):
        if not v and info.field_name=="image":
            return ""
        u=urlsplit(v)
        if u.scheme!="https" or not u.hostname or u.username or u.password or "\\" in v:
            raise ValueError("Нужна HTTPS-ссылка")
        return v

    @field_validator("dimensions_cm","total_range")
    @classmethod
    def valid_measurements(cls,v,info):
        if v is not None:
            if info.field_name=="dimensions_cm" and any(not 0<x<=10000 for x in v):
                raise ValueError("Проверьте размеры коробки")
            if info.field_name=="total_range" and not 0<v[0]<=v[1]<=10**12:
                raise ValueError("Проверьте диапазон")
        return v

    @field_validator("date","deadline","released_on","expected_by")
    @classmethod
    def valid_date(cls,v):
        return date.fromisoformat(v[:10]).isoformat() if v else ""

    def normalized(self):
        import edition_checks
        d=self.model_dump()
        d["jan"]=edition_checks.barcode(d)
        for tag in d['tags']:
            if tag.startswith('JAN '):
                d['jan']=d['jan'] or edition_checks.jan(tag[4:])
            for k in ('deadline','released_on','expected_by'):
                if re.fullmatch(k+r'=\d{4}-\d\d-\d\d',tag):
                    try:
                        d[k]=date.fromisoformat(tag.split('=')[1]).isoformat()
                    except ValueError:
                        pass
        edition_checks.annotate(d)
        d["scale"]=canonical_scale(self.scale)
        if self.currency=="RUB":
            d["rate"]=1
        total=None
        if all(d[k] is not None for k in ("price","rate","fee","shipping")):
            amt,rate,fee,delivery=(Decimal(str(d[k])) for k in ("price","rate","fee","shipping"))
            total=float(round(amt*rate+fee+delivery,2))
        key=edition_key(d)
        d.update(total=total,key=key,lot=digest(key,self.url,norm(self.vendor)))
        return dict(d, **price_fields(d))


def match_score(aliases,text):
    hay=norm(text)
    if not hay:
        return 0
    tokens=hay.split()
    best=0
    for alias in aliases:
        a=norm(alias)
        if not a:
            continue
        if a==hay:
            return 110
        if " "+a+" " in " "+hay+" " or (re.search(r"[一-鿿ぁ-ヿ]",a) and a in hay):
            best=max(best,100)
        elif len(a)>=4:
            # Full word windows keep short names from matching parts of unrelated words.
            k=len(a.split())
            best=max(best,max((fuzz.ratio(a," ".join(tokens[i:i+k]),score_cutoff=79)
                               for i in range(len(tokens)-k+1)),default=0))
    return best


def score(q,d,semantic=False):
    if q["kind"]=="NSFW" or norm(q["query"])=="nsfw":
        return 100 if d["nsfw"] else 0
    fields={"Персонаж":["character","name"], "Производитель":["maker"],
            "Игра":["franchise"], "Тайтл":["franchise"],
            "Стиль":["tags","name"],"Категория":["tags","name"]}
    text=" ".join(" ".join(d[k]) if k=="tags" else d[k] for k in
                  fields.get(q["kind"],["name","character","franchise","maker","tags"]))
    n=match_score([q["query"],*q.get("aliases",[])], text)
    return n or (70 if semantic and q['kind'] in ('Стиль','Категория','Тема') else 0)


def accepts(q,d):
    if q.get('markets') and not d.get('shop_id'):
        import markets
        allowed,_=markets.selection(q['markets'],q['query'])
        host=(urlsplit(d['url']).hostname or '').lower()
        if not any(host==base or host.endswith('.'+base) for base in
                   (x.removeprefix('www.') for x in allowed)):
            return False
    bounds=d.get('total_range') or ([d['total']]*2 if d.get('total') is not None else None)
    if q.get("minimum") and (bounds is None or bounds[0]<q["minimum"]):
        return False
    if q.get("conditions") and d['condition'] not in q['conditions']:
        return False
    if q.get("types") and d.get('production','unknown') not in q['types']:
        return False
    if q.get("shop_ids") and d.get('shop_id') not in q['shop_ids']:
        return False
    if q.get("height") and (not d["height_cm"] or d["height_cm"]>q["height"]):
        return False
    if q.get("scales") and canonical_scale(d["scale"]) not in {canonical_scale(v) for v in q["scales"]}:
        return False
    if q.get("available") and d["status"]=="archive":
        return False
    if q.get("budget") and (bounds is None or bounds[1]>q["budget"]):
        return False
    return True
