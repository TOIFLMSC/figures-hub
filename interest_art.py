"""Resolve and cache verified interest artwork from public catalog metadata."""
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
import json
import http.client
import re
import time

import albums
import public_media
import storage as s
from domain import norm, compatible_title

ANILIST='https://graphql.anilist.co'
IMAGES={'s4.anilist.co','s.anilist.co','anilist.co','cdn.myanimelist.net','upload.wikimedia.org'}
MEDIA_FIELDS='id title {romaji english native} synonyms coverImage {large medium} siteUrl isAdult format'
CHAR_FIELDS='id name {full native alternative} image {large medium} siteUrl media(perPage:25) {nodes {title {romaji english native} synonyms isAdult}}'


def _names(obj):
    return [v for v in obj.get('title',{}).values() if v]+[v for v in obj.get('synonyms',[]) if v]


def _terms(q):
    values=[q['query'],q.get('canonical',''),*q.get('aliases',[])]
    values=list(dict.fromkeys(v.strip() for v in values if v and len(v.strip())>=3))
    return sorted(values,key=lambda v:(not bool(re.search(r'[A-Za-z一-鿿ぁ-ヿ]',v)), -len(v)))


def _name_keys(names,character=False):
    keys=set()
    for value in names:
        token=norm(value)
        if token:
            keys.add(token)
            if character and len(token.split())==2:
                keys.add(' '.join(reversed(token.split())))
    return keys


def _graphql(query,variables):
    req=Request(ANILIST,data=json.dumps({'query':query,'variables':variables}).encode(),headers={'Content-Type':'application/json','Accept':'application/json','User-Agent':'Figures Hub interest artwork'})
    with urlopen(req,timeout=15) as response:
        if response.status!=200:
            raise ValueError('Каталог изображений временно недоступен')
        return json.loads(response.read(2_000_000)).get('data') or {}


def choose(q,candidates,character=False):
    wanted=_name_keys(_terms(q),character)
    exact=[]
    for obj in candidates:
        if character:
            names=obj.get('name',{})
            aliases=[names.get('full',''),names.get('native',''),*names.get('alternative',[])]
            media=obj.get('media',{}).get('nodes',[])
            known=q.get('franchise','')
            if known and not any(not m.get('isAdult') and compatible_title(known,' / '.join(_names(m))) for m in media):
                continue
        else:
            if obj.get('isAdult'):
                continue
            aliases=_names(obj)
        matched=wanted & _name_keys([a for a in aliases if a],character)
        if matched and (not character or q.get('franchise') or any(len(v)>=7 and ' ' in v for v in matched)):
            exact.append(obj)
    if not exact:
        return None
    if character and len({v['id'] for v in exact})!=1:
        return None
    if not character:
        exact.sort(key=lambda v:({'TV':0,'MOVIE':1,'ONA':2,'OVA':3}.get(v.get('format'),4),v['id']))
    obj=exact[0]
    image=obj.get('image' if character else 'coverImage',{})
    url=image.get('large') or image.get('medium')
    return (url,obj.get('siteUrl','')) if url and obj.get('siteUrl') else None


def _anilist(q):
    character=q['kind']=='Персонаж'
    target='characters' if character else 'media'
    fields=CHAR_FIELDS if character else MEDIA_FIELDS
    for term in _terms(q)[:3]:
        for media_type in ([None] if character else ['ANIME','MANGA']):
            argument='search:$term' + (',type:'+media_type if media_type else '')
            query='query($term:String!){Page(page:1,perPage:8){'+target+'('+argument+'){'+fields+'}}}'
            data=(_graphql(query,{'term':term}).get('Page') or {}).get(target) or []
            found=choose(q,data,character)
            if found:
                return found
    return None


def _jikan(q):
    character=q['kind']=='Персонаж'
    kind='characters' if character else 'anime'
    for term in _terms(q)[:3]:
        url='https://api.jikan.moe/v4/'+kind+'?'+urlencode({'q':term,'limit':8})
        data=json.loads(public_media.fetch(url,{'api.jikan.moe'},2_000_000)).get('data',[])
        wanted=_name_keys(_terms(q),character)
        matches=[]
        for result in data:
            aliases=[result.get('name',''),result.get('name_kanji',''),*result.get('nicknames',[])] if character else [t['title'] for t in result.get('titles',[]) if t.get('title')]
            matched=wanted&_name_keys([v for v in aliases if v],character)
            if matched and (not character or q.get('franchise') or any(len(v)>=7 and ' ' in v for v in matched)):
                matches.append(result)
        if len(matches)!=1:
            continue
        item=matches[0]
        if character and q.get('franchise'):
            detail=json.loads(public_media.fetch('https://api.jikan.moe/v4/characters/'+str(item['mal_id'])+'/full',{'api.jikan.moe'},2_000_000)).get('data',{})
            appearances=[v.get('anime',{}).get('title','') for v in detail.get('anime',[])]+[v.get('manga',{}).get('title','') for v in detail.get('manga',[])]
            if not any(title and compatible_title(q['franchise'],title) for title in appearances):continue
        img=item.get('images',{}).get('jpg',{})
        if img.get('image_url') and item.get('url'):
            return (img['image_url'],item['url'])
    return None


def _wiki_game(q):
    for term in _terms(q)[:3]:
        url='https://en.wikipedia.org/w/api.php?'+urlencode({'action':'query','format':'json','formatversion':2,'titles':term,'redirects':1,'prop':'pageimages|extracts','pithumbsize':300,'exintro':1,'explaintext':1})
        pages=json.loads(public_media.fetch(url,{'en.wikipedia.org'},1_000_000)).get('query',{}).get('pages',[])
        for page in pages:
            if (norm(page.get('title','')) not in _name_keys(_terms(q)) or 'video game' not in page.get('extract','').lower()):continue
            image=page.get('thumbnail',{}).get('source')
            if image:return (image,'https://en.wikipedia.org/?curid='+str(page['pageid']))
    return None


def resolve(q):
    if q['kind']=='Игра':
        return _wiki_game(q)
    if q['kind'] in ('Персонаж','Тайтл'):
        try:
            found=_anilist(q)
            if found:return found
        except (OSError,ValueError,TypeError,AttributeError,KeyError,HTTPError,URLError,http.client.HTTPException):
            pass
        return _jikan(q)
    return None


def one(path):
    with s.db(path) as c:
        pending=None
        for q in s.rows(c,'interests'):
            if q.get('paused') or q['kind'] not in ('Персонаж','Тайтл','Игра'):
                continue
            key='portrait:'+str(q['id']);old=s.meta(c,key,{})
            if old.get('query')==q['query'] and old.get('kind')==q['kind'] and old.get('file'):
                continue
            retry=s.meta(c,'portrait-retry:'+str(q['id']),{})
            if retry.get('terms')==_terms(q) and retry.get('until',0)>time.time():
                continue
            pending=q;break
        if not pending:return False
    try:
        found=resolve(pending)
        if found:
            url,source=found
            file=albums.cache(path.parent,public_media.fetch(url,IMAGES,6_000_000))
        else:file=None
    except (OSError,ValueError,TypeError,AttributeError,KeyError,HTTPError,URLError,http.client.HTTPException):
        file=None
    with s.db(path) as c:
        try:q=s.get(c,'interests',pending['id'])
        except LookupError:return True
        if (q['query'],q['kind'])!=(pending['query'],pending['kind']):return True
        if s.meta(c,'portrait:'+str(q['id']),{}).get('query')==q['query'] and s.meta(c,'portrait:'+str(q['id']),{}).get('file'):return True
        key='portrait:'+str(q['id'])
        if file:s.remember(c,key,dict(query=q['query'],kind=q['kind'],file=file,source=source))
        else:s.remember(c,'portrait-retry:'+str(q['id']),dict(query=q['query'],terms=_terms(pending),until=time.time()+3600))
    return True
