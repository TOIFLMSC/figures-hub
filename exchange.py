"""Public CBR reference rates, kept separate from the seller's transaction rate."""
from datetime import datetime
from decimal import Decimal
import http.client
from xml.etree import ElementTree as ET

from domain import now
import storage as s

URL='https://www.cbr.ru/scripts/XML_daily.asp'


def parse(payload):
    root=ET.fromstring(payload)
    day=datetime.strptime(root.attrib['Date'],'%d.%m.%Y').date().isoformat()
    values={}
    for node in root.findall('Valute'):
        code=node.findtext('CharCode')
        if code in ('CNY','JPY','USD','EUR'):
            nominal=Decimal(node.findtext('Nominal'))
            rate=Decimal(node.findtext('Value').replace(',','.'))/nominal
            if not rate.is_finite() or not 0<rate<100000:
                raise ValueError('Недопустимый курс')
            values[code]=float(rate)
    if set(values)!=set(('CNY','JPY','USD','EUR')):
        raise ValueError('Неполная таблица курсов')
    return dict(date=day,values=values,source=URL)


def refresh(path):
    with s.db(path) as c:
        if s.meta(c,'exchange:attempt')==now()[:10]:
            return
        s.remember(c,'exchange:attempt',now()[:10])
    connection=http.client.HTTPSConnection('www.cbr.ru',timeout=12)
    try:
        requested=datetime.strptime(now()[:10],'%Y-%m-%d').strftime('%d/%m/%Y')
        connection.request('GET','/scripts/XML_daily.asp?date_req='+requested)
        response=connection.getresponse()
        if response.status!=200:
            raise ValueError('Таблица курсов недоступна')
        payload=response.read(1_000_001)
        if len(payload)>1_000_000:
            raise ValueError('Таблица курсов слишком велика')
        rates=parse(payload)
        if rates['date']>now()[:10]:
            raise ValueError('Курс ещё не вступил в силу')
        with s.db(path) as c:
            s.remember(c,'exchange:rates',rates)
            s.remember(c,'exchange:error','')
    except (OSError,ValueError,ArithmeticError,ET.ParseError,http.client.HTTPException):
        with s.db(path) as c:
            s.remember(c,'exchange:error','Последнюю таблицу курсов получить не удалось')
    finally:
        connection.close()


def describe(d,record):
    if (d.get('currency')=='RUB' or d.get('rate') is not None or not d.get('price') or not record
            or record.get('date','')>now()[:10]):
        return
    rate=record.get('values',{}).get(d['currency'])
    if rate:
        d['reference_fx']=dict(rate=rate,amount=round(d['price']*rate,2),date=record['date'],source=record['source'])
