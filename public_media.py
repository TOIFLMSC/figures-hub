"""Recover missing photographs from supported public product pages, without a model."""
import html
import http.client
from html.parser import HTMLParser
import json
import re
import time
from urllib.parse import urljoin,urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
from urllib.error import HTTPError, URLError

import albums

PAGE_HOSTS={'taito.co.jp','www.taito.co.jp','jp.mercari.com','www.1999.co.jp','www.goodsmile.com','goodsmile.com'}
IMAGE_HOSTS=PAGE_HOSTS|{'static.mercdn.net'}


def checked(url,hosts):
    u=urlsplit(url)
    if u.scheme!='https' or u.hostname not in hosts or u.username or u.password or u.port not in (None,443):
        raise ValueError('Ссылка вне поддерживаемого источника.')
    return u


class PublicRedirect(HTTPRedirectHandler):
    def __init__(self,hosts):
        self.hosts=hosts

    def redirect_request(self,req,fp,code,msg,headers,newurl):
        checked(newurl,self.hosts)
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def fetch(url,hosts,maximum):
    checked(url,hosts)
    request=Request(url,headers={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/133.0.0.0 Safari/537.36'})
    try:
        with build_opener(PublicRedirect(hosts)).open(request,timeout=15) as response:
            checked(response.geturl(),hosts)
            data=response.read(maximum+1)
            if len(data)>maximum:
                raise ValueError('Слишком большой ответ источника.')
            return data
    except http.client.HTTPException as exc:
        raise OSError('Соединение с источником прервано.') from exc


class PageImages(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cover=[]
        self.images=[]

    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='meta' and a.get('property')=='og:image' and a.get('content'):
            self.cover.append(a['content'])
        if tag in ('img','source','a'):
            self.images.extend(v for k,v in attrs if k in ('src','data-src','href') and v)


def product_images(url,markup):
    """Select only the exact product's identifiers or authoritative OG cover."""
    page=checked(url,PAGE_HOSTS)
    parser=PageImages()
    parser.feed(markup)
    candidates=[]
    host=page.hostname
    if host in ('taito.co.jp','www.taito.co.jp'):
        if not re.search(r'/taito-prize/\d+/?$',page.path):
            return []
        # Other product cards on this page are recommendations.
        candidates=[v for v in parser.cover if '/Content/images/zone/2/item/' in v]
    elif host=='jp.mercari.com':
        match=re.fullmatch(r'/item/(m\d+)/?',page.path)
        if not match:
            return []
        pattern=r'https://static\.mercdn\.net/item/detail/orig/photos/'+match[1]+r'_\d+\.(?:jpg|jpeg|png|webp)(?:\?\d+)?'
        candidates=re.findall(pattern,html.unescape(markup).replace('\\/','/'),re.I)
        candidates.sort(key=lambda v:int(re.search(r'_(\d+)\.',v)[1]))
    elif host=='www.1999.co.jp':
        match=re.fullmatch(r'/(\d+)/?',page.path)
        if not match:
            return []
        candidates=[v for v in parser.cover+parser.images if re.search(r'/itbig\d+/'+match[1]+r'a\d*\.jpg(?:\?|$)',v,re.I)]
    elif host in ('www.goodsmile.com','goodsmile.com'):
        match=re.search(r'/product/(\d+)(?:/|$)',page.path)
        if not match:
            return []
        prefix='/product/image/'+match[1]+'/'
        candidates=[v for v in parser.images if prefix in v]
        if not candidates:
            candidates=[v for v in parser.cover if prefix in v]
    verified=[]
    for candidate in candidates:
        value=urljoin(url,candidate)
        try:
            checked(value,IMAGE_HOSTS)
        except ValueError:
            continue
        verified.append(value)
    return list(dict.fromkeys(verified))[:100]


def recover(path,lot,source,urls=None,caption='Фото из объявления'):
    """Store confirmed photo URLs and local bytes without touching offers or notices."""
    import storage as s
    if urls is None:
        urls=product_images(source,fetch(source,PAGE_HOSTS,8_000_000).decode('utf8','replace'))
    checked(source,PAGE_HOSTS)
    urls=list(dict.fromkeys(urls))
    if not urls:
        raise ValueError('Изображения товара не найдены в источнике.')
    if len(urls)>100:
        raise ValueError('Слишком много фото.')
    for url in urls:
        checked(url,IMAGE_HOSTS)
    with s.db(path) as c:
        row=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
        if not row:
            raise LookupError('Предложение не найдено.')
        original=json.loads(row[0])
        prior=original.get('gallery_cache',{}) if original.get('gallery_source')==source else {}
    mapping={}
    for url in urls:
        cached=prior.get(url)
        if albums.cached(path.parent,cached or ''):
            mapping[url]=cached
            continue
        try:
            mapping[url]=albums.cache(path.parent,fetch(url,IMAGE_HOSTS,30_000_000))
        except (HTTPError,URLError,OSError,ValueError):
            continue
    if not mapping:
        raise ValueError('Фото источника пока недоступны.')
    names=list(dict.fromkeys(mapping.values()))
    with s.db(path) as c:
        row=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
        if not row:
            raise LookupError('Предложение не найдено.')
        d=json.loads(row[0])
        has_media=d.get('gallery_urls') or c.execute("SELECT 1 FROM albums WHERE lot=? AND json_array_length(files)>0",(lot,)).fetchone()
        if has_media and d.get('gallery_source')!=source:
            return 0
        d.update(image=urls[0],gallery_urls=urls,gallery_source=source,source_photo_count=len(urls),gallery_cache=mapping)
        c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(d),lot))
        albums.attach(c,lot,names,caption)
        s.remember(c,'public-gallery:'+lot,dict(state='checked' if len(mapping)==len(urls) else 'retry',
                                               count=len(names),at=time.time(),until=time.time()+21600))
    return len(names)


def hydrate_one(path):
    """Repair one missing supported gallery when the local worker is idle."""
    import review_priority
    import storage as s
    with s.db(path) as c:
        review_priority.sql_order(c)
        rows=c.execute("""SELECT l.lot,l.value FROM listings l LEFT JOIN albums a ON a.lot=l.lot
            LEFT JOIN metadata m ON m.key='public-gallery:'||l.lot
            WHERE ((coalesce(json_array_length(a.files),0)=0
            AND coalesce(json_array_length(json_extract(l.value,'$.gallery_urls')),0)=0
            AND coalesce(json_extract(l.value,'$.image'),'')='') OR json_extract(m.value,'$.state')='retry')
            AND coalesce(json_extract(m.value,'$.until'),0)<=?
            AND (m.key IS NULL OR json_extract(m.value,'$.state')='retry')
            ORDER BY fh_priority(l.edition),l.rowid DESC""",(time.time(),)).fetchall()
    for row in rows:
        item=json.loads(row['value'])
        url=item.get('gallery_source') or item.get('url','')
        try:
            checked(url,PAGE_HOSTS)
        except ValueError:
            continue
        try:
            known=item.get('gallery_urls') if item.get('gallery_source')==url else None
            recover(path,row['lot'],url,known,'Фото производителя' if url!=item.get('url') else 'Фото из объявления')
        except (HTTPError,URLError,OSError,ValueError):
            with s.db(path) as c:
                s.remember(c,'public-gallery:'+row['lot'],dict(state='retry',until=time.time()+21600))
        return True
    return False
