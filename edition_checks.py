"""Availability and edition resolution. Never use fuzzy search as proof of identity."""
from datetime import date, datetime
import json
import re
from domain import MOSCOW, digest, norm

LABELS={'preview':'Анонс','ended':'Предзаказ завершён','sold':'Нет в наличии',
        'check':'Требует проверки','preorder':'Предзаказ','stock':'В наличии','order':'Под заказ'}


def availability(d,today=None):
    today=today or datetime.now(MOSCOW).date()
    source=d.get('evidence','').lower()
    tags={norm(t) for t in d.get('tags',[])}
    def result(code,reason):
        return dict(code=code,label=LABELS[code],reason=reason)

    if 'публикация больше недоступна' in source:
        return result('check','Исходный пост недоступен. Наличие у продавца неизвестно.')
    # Free-form notes often mention other conditions or a previous preorder.
    # Keep the seller's structured live offer unless this lot is explicitly marked sold.
    if d['status'] in ('stock','order') and 'нет в наличии' not in tags:
        return result(d['status'],'Статус выбранного предложения на момент проверки.')
    if 'нет в наличии' in tags or re.search(r'нет в наличии|распродан[аоы]?\b|снят[ао]? с продажи|\bsold out\b',source):
        return result('sold','В источнике указано, что товара больше нет.')
    if 'предзаказ завершен' in tags or re.search(r'предзаказ[ыа]?\s+(?:закрыт|заверш)|при[её]м (?:пред)?заказов (?:закрыт|заверш)|pre-?orders? closed',source):
        return result('ended','Продавец сообщил о завершении приёма заказов.')
    if d['status'] in ('archive','preorder'):
        for field,text in [('deadline','Прошёл указанный срок приёма заказов'),
                           ('released_on','Релиз состоялся')]:
            if d.get(field) and (d[field]<today.isoformat() or field=='released_on' and d[field]==today.isoformat()):
                return result('ended',text+' · '+d[field]+'. Наличие после релиза проверяется отдельно.')
        if d.get('expected_by'):
            dt=date.fromisoformat(d['expected_by'])
            from domain import since
            if dt.isoformat()<since(6,today):
                return result('check','С планового релиза прошло более полугода. Нужна свежая проверка.')
    if d['status']=='archive':
        if not d.get('price') and (tags & {'анонс','фото производства','прототип'} or
                                    re.search(r'анонс|прототип|фото производства',source)):
            return result('preview','Есть данные об издании, открытие продаж не подтверждено.')
        return result('check','Сохранилась цена из публикации. Доступность сейчас неизвестна.' if d.get('price')
                      else 'Есть справочная информация, возможность покупки пока не подтверждена.')
    if d['status']=='preorder':
        return result('preorder','На дату публикации объявлен предзаказ. Актуальность приёма заявок уточните у магазина.')
    return result(d['status'],'Статус по данным продавца на момент проверки.')


def annotate(d):
    d['availability']=availability(d)
    if d['availability']['code'] not in ('preorder','stock','order'):
        d['status']='archive'
    return d


def jan(value):
    value=str(value or '').replace('-','').replace(' ','')
    if not re.fullmatch(r'(?:[0-9]{8}|[0-9]{13})',value) or len(set(value))==1:
        return ''
    return value if sum(int(n)*(3 if i%2 else 1) for i,n in enumerate(reversed(value)))%10==0 else ''


def barcode(d):
    return jan(d.get('jan')) or next((jan(m) for m in re.findall(
        r'\b(?:jan(?: code)?|ean(?:-13)?)\s*[:№#-]?\s*([0-9]{13}|[0-9]{8})\b',d.get('evidence',''),re.I) if jan(m)),'')


def manufacturer(d):
    value=norm(d.get('maker',''))
    return 'good smile company' if value in ('gsc','goodsmile company','good smile co ltd') else value


def parts(text):
    return {norm(v) for v in text.split(' / ') if v.strip()}


def incompatible(a,b):
    for key in ('scale','jan','variant'):
        if a.get(key) and b.get(key) and a[key]!=b[key]:
            return True
    if manufacturer(a) and manufacturer(b) and manufacturer(a)!=manufacturer(b):
        return True
    if a.get('height_cm') and b.get('height_cm') and abs(a['height_cm']-b['height_cm'])>0.5:
        return True
    return False


def identity(a,b):
    if incompatible(a,b):
        return ''
    if a.get('jan') and a['jan']==b.get('jan'):
        return 'JAN'
    if not all(a.get(k) and b.get(k) for k in ('maker','height_cm','scale','character','franchise')):
        return ''
    if a.get('nsfw')!=b.get('nsfw') or not all(parts(a[k]) & parts(b[k]) for k in ('character','franchise')):
        return ''
    def version(d):
        name=' '+norm(d['name'])+' '
        for token in sorted(parts(d['character'])|parts(d['franchise'])|{norm(d['maker'])},key=len,reverse=True):
            name=name.replace(' '+token+' ',' ')
        return re.sub(r'\b(?:ver|version|версия)\b','',name).strip()
    if version(a)==version(b) and ('+' in a['name'])==('+' in b['name']):
        return 'Производитель, персонаж, версия, масштаб и высота'
    return ''


def resolve(c,d,extra=()):
    """A resolved key keeps stable edition links even if sellers spell a name differently."""
    from storage import meta
    original=d['key']
    manual=meta(c,'manual-edition:'+d['lot'])
    if manual and c.execute('SELECT 1 FROM editions WHERE key=?',(manual['key'],)).fetchone():
        d.update(key=manual['key'],lot=manual['lot'],matched_by='Связь подтверждена вручную')
        return d
    key=meta(c,'edition:'+original) or original
    rows=[json.loads(r[0]) for r in c.execute('SELECT value FROM listings')]
    rows.extend(dict(row) for row in extra)
    conflicts=set()
    candidates={}
    for other in rows:
        other['jan']=barcode(other)
        if other['url']==d['url'] and other['key']==key and not incompatible(d,other):
            continue
        if incompatible(d,other):
            conflicts.add(other['key'])
            continue
        reason=identity(d,other)
        if reason:
            candidates[other['key']]=reason
    valid={k:r for k,r in candidates.items() if k not in conflicts}
    if key in conflicts:
        key=digest(original,d.get('jan'),d.get('height_cm'),d.get('variant'))
    exact={k for k,v in valid.items() if v=='JAN'}
    keys=exact or set(valid)
    if len(keys)==1 and not any(other['key']==key for other in rows):
        key=next(iter(keys))
        d['matched_by']=valid[key]
    if key!=original:
        d.update(key=key,lot=digest(key,d['url'],norm(d['vendor'])))
    d['lot']=meta(c,'lot:'+d['lot'],d['lot'])
    return d
