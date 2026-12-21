"""Import user-selected public addresses, preserving per-channel roles."""
import re
from urllib.parse import urlsplit
from uuid import uuid4
import storage as s
from domain import Shop,now


def parse_list(raw):
    blocks=[]
    for block in re.split(r'\n[ \t]*\n+',raw.strip().replace('\r','')):
        name=''
        addresses={}
        for line in block.splitlines():
            line=line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('@'):
                line='https://t.me/'+line[1:]
            if re.match(r'^(?:t\.me|vk\.ru|vk\.com)/',line,re.I):
                line='https://'+line
            if not line.startswith('https://'):
                if name or addresses or '://' in line:
                    raise ValueError('Проверьте название и пустые строки между магазинами.')
                name=line
                continue
            u=urlsplit(line)
            h={'t.me':'t.me','vk.com':'vk.ru','vk.ru':'vk.ru'}.get(u.netloc.lower())
            if not h:
                raise ValueError('Для магазинов поддерживаются Telegram и ВК.')
            page=u.path.strip('/').lower()
            url=f'https://{h}/{page}'
            role='Правила' if page.startswith('topic-') else 'Наличие' if page.endswith('instock') else 'Все данные'
            addresses[url]=dict(url=url,role=role)
        if addresses:
            blocks.append(Shop(name=name or next(iter(addresses)).split('/')[-1],sources=list(addresses.values())))
    if not blocks:
        raise ValueError('Нет адресов')
    return blocks


def snapshot(c,q):
    if q.get("rules") or q.get("summary"):
        s.save(c,'reports',dict(shop=q['id'],checked=q.get('checked',now()),summary=q.get('summary',''),
                                 rules=q.get('rules',[]),sources=q['sources'],gaps=q.get('gaps',[])))


def upsert(c,data,enqueue=True):
    urls={source.url for source in data.sources}
    if len(urls)!=len(data.sources):
        raise ValueError("Адрес повторяется")
    for row in s.rows(c,"shops"):
        if row['id']!=data.id and urls.intersection(v["url"] for v in row['sources']):
            raise ValueError("Источник уже связан с другим магазином")
    if data.id:
        snapshot(c,s.get(c,'shops',data.id))
    key=s.save(c,'shops',dict(data.model_dump(),revision=uuid4().hex,summary='',rules=[],gaps=[]))
    if enqueue:
        s.enqueue(c,'shops',key)
    return key
