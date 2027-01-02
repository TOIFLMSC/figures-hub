"""Append new catalogue cases and category reviews to the local HTML queue."""
from collections import defaultdict
from contextlib import closing
from functools import cached_property
from html import escape, unescape
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.parse import quote, urlsplit
import json
import re
import sqlite3

import albums
import duplicate_review_learning as learning
import edition_checks
import feed_composition
import families
import identity_merge as im
import nsfw_policy
import photo_clarification
import review_media
import review_priority
import storage
import sale_policy
from domain import digest, now, preorder_bonus, dispatch_label, offer_channel


LABELS={'nsfw':'Сверка категории NSFW','examples':'Твои примеры','variants':'Комплектации','strong':'Вероятный дубль','review':'Нужна сверка'}
IDENTITY_OPTIONS={'same':'Одна комплектация','variants':'Разные комплектации одной фигурки','distinct':'Разные фигурки','uncertain':'Нужна дополнительная проверка'}
CATEGORY_OPTIONS={'adult':'Подтвердить категорию (взрослая фигурка)','excluded':'Исключить из категории','uncertain':'Нужна дополнительная проверка'}


class ReviewPriorities:
    """Read scheduling state once per operation, outside signed evidence and manifests."""
    def __init__(self,c,*,scope_keys=None):
        self.scope_keys=scope_keys
        self.connection=c
        self.editions=review_priority.ranks(c)

    @cached_property
    def reviews(self):
        return review_priority.review_ranks(self.connection,self.editions)

    @cached_property
    def scope(self):
        sql='SELECT edition,value FROM listings'
        args=()
        if self.scope_keys is not None:
            sql+=' WHERE edition IN (SELECT value FROM json_each(?))'
            args=(json.dumps(sorted(self.scope_keys)),)
        eligible={r[0] for r in self.connection.execute(sql,args)
                  if sale_policy.supported(json.loads(r[1]))}
        category=bool(self.connection.execute("""SELECT 1 FROM records WHERE kind='interests'
            AND json_extract(value,'$.kind')='NSFW' AND coalesce(json_extract(value,'$.paused'),0)=0""").fetchone())
        return eligible.intersection(self.editions),eligible,category

    def category(self,rid,key):
        return min(self.reviews.get(rid,3),review_priority.rank(self.editions,key))

    def case(self,spec):
        if spec.get('kind')=='nsfw':
            return self.category(spec.get('review_id'),spec.get('review_key'))
        return review_priority.rank(self.editions,spec.get('keys'))

    def family(self,row):
        keys=[*row.get('member_keys',[]),*(item.get('edition') for item in row.get('catalog_snapshot',[]))]
        return min(review_priority.rank(self.editions,keys),
                   min((self.reviews.get(rid,3) for rid in row.get('review_ids',[])),default=3))

    def proposal(self,item):
        if item['kind']=='family':return self.family(item['row'])
        if item['kind']=='nsfw':
            return self.category(item['review_id'],item.get('key'))
        return review_priority.rank(self.editions,item['keys'])

    def group(self,group):
        return min((self.proposal(item) for item in group['proposals']),default=3)


def active_interest_keys(c):
    """Use the catalogue's current interest links, including offers in an active family."""
    active,_,category=ReviewPriorities(c).scope
    return active,category


def eligible_pair(keys,active,eligible,priorities):
    # A favorite can require comparison with an otherwise untracked commercial offer.
    return set(keys)<=active or (set(keys)<=eligible and review_priority.rank(priorities.editions,keys)<2)


def archived_cases(c,cases,priorities=None,*,warnings=None,categories=None):
    from offer_groups import reviewed_choice_cases
    priorities=priorities or ReviewPriorities(c)
    keys,eligible,category=priorities.scope
    replaced={r[0].removeprefix('review-identity-replacement:') for r in c.execute("SELECT key FROM metadata WHERE key GLOB 'review-identity-replacement:*'")}
    result={case['id'] for case in cases if case['id'] in replaced or case.get('superseded') or
            (not category and priorities.case(case)>=2 if case.get('kind')=='nsfw'
             else not eligible_pair(case.get('keys',[]),keys,eligible,priorities))}
    # A family review can resolve pairs already displayed on a live page.
    members={r[0]:(r[1],r[2]) for r in c.execute('SELECT edition,family,variant FROM family_members')}
    resolved=set()
    for left,right,label in c.execute("""SELECT left_key,right_key,decision FROM duplicate_feedback
                                         WHERE note LIKE 'Сверка семейства %' OR note='Одна комплектация. Разные цены отправки из Китая и Тайваня.'"""):
        if left not in members or right not in members:continue
        a,b=members[left],members[right]
        if label==('distinct' if a[0]!=b[0] else 'same' if a==b else 'variants'):
            resolved.add((left,right))
    for case in cases:
        if tuple(sorted(case.get('keys',[]))) in resolved and case.get('kind')!='nsfw':result.add(case['id'])
    if any(case.get('kind')=='nsfw' and case['id'] not in result for case in cases):
        rows=categories.by_id if categories is not None else {
            r[0]:dict(json.loads(r[1]),id=r[0]) for r in c.execute("SELECT id,value FROM records WHERE kind='nsfw_reviews'")}
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')} if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='duplicate_review_answers'").fetchone() else set()
        for spec in cases:
            if spec.get('kind')!='nsfw':continue
            row=rows.get(spec['review_id'])
            if (spec.get('superseded') or not row or row['state'] in ('non_sale','duplicate','bulk_excluded','source_disabled')
                    or row['state']!='pending' and spec['id'] not in answered
                    or row['state']=='pending' and spec.get('media_ready') is False and spec['id'] not in answered
                    or row['state']=='pending' and not matches_category(c,row,spec)):
                result.add(spec['id'])
    result.update(reviewed_choice_cases(c,{case['id'] for case in cases}-result))
    import publication_gallery
    grouped = {key: family for family, proof in publication_gallery.current(c).items()
               for key in proof['keys']}
    for case in cases:
        pair = case.get('keys', ())
        if (case.get('kind') != 'nsfw' and len(set(pair)) >= 2 and set(pair) <= grouped.keys()
                and len({grouped[k] for k in pair}) == 1):
            result.add(case['id'])
    import same_post_quotes
    result.update(same_post_quotes.archived(c, cases, warnings=warnings, categories=categories))
    return result


def unpublished_identity_replacements(c,case_ids):
    """A replaced case is hidden, but its relationship stays unresolved until its replacement is visible."""
    return {old for key,value in c.execute("SELECT key,value FROM metadata WHERE key GLOB 'review-identity-replacement:*'")
            if (old:=key.removeprefix('review-identity-replacement:')) in case_ids and json.loads(value) not in case_ids}


def nsfw_revision(c,row):
    """One stable ID per review cycle, even if additional sellers arrive."""
    feedback=storage.meta(c,'nsfw:feedback:'+row['key'],{}) or {}
    model=storage.meta(c,'nsfw:model-feedback:'+row['key'],{}) or {}
    return 'N-'+str(row['id'])+'-'+digest(row['key'],feedback.get('at','') or model.get('at',''))[:12]


def nsfw_evidence_v1(row):
    items=row.get('items',[row['item']])
    evidence=sorted({digest(d.get('url',''),d.get('source_fingerprint',''),d.get('nsfw_status',''),d.get('nsfw_reason','') if not d.get('source_fingerprint') else '') for d in items})
    return digest(*evidence)


def nsfw_evidence(row):
    evidence=[]
    for d in row.get('items',[row['item']]):
        urls=[]
        for url in [d.get('image'),*(d.get('gallery_urls') or [])]:
            if not url:continue
            parsed=urlsplit(url)
            urls.append(f'{parsed.netloc}{parsed.path}' if parsed.netloc else url)
        evidence.append(digest(d.get('url',''),d.get('source_fingerprint',''),d.get('nsfw_status',''),
                               ' '.join(str(d.get('nsfw_reason') or '').split()),d.get('photo_scope',''),
                               *sorted(set(urls)),*sorted((d.get('gallery_cache') or {}).values())))
        country=dispatch_label(d).split(' · ')[0]
        if country:evidence.append(digest('dispatch',d['url'],d.get('shop_id'),d.get('vendor'),country))
    return digest(*sorted(set(evidence)))


def matches_category(c,row,spec):
    return (not spec.get('superseded') and row['key']==spec['review_key'] and spec.get('cycle',spec['id'])==nsfw_revision(c,row)
            and spec.get('evidence_revision',nsfw_evidence(row))==nsfw_evidence(row))


def esc(value):
    return escape(str(value or ''),quote=True)


def valid_files(folder,values):
    files=[]
    for value in values:
        name=str(value or '').removeprefix('/api/media/').removeprefix('file:')
        path=folder/'media'/name
        if albums.FILE.fullmatch(name) and path.is_file() and not path.is_symlink():
            files.append('media/'+quote(name))
    return list(dict.fromkeys(files))


def category_media(c,row,folder,source_identities=None,*,warnings=None):
    import photo_attribution
    if photo_clarification.blocked_category(c, row, warnings=warnings):
        return [], False, digest('restricted')
    offers=row.get('items',[row['item']]);files=[];reference_files=[]
    shared=False
    if source_identities is None:
        from nsfw_shadow import media_identities
        source_identities=media_identities(storage.rows(c,nsfw_policy.REVIEW_KIND))
    for d in offers:
        listings=c.execute("SELECT l.value,a.files FROM listings l LEFT JOIN albums a ON a.lot=l.lot WHERE json_extract(l.value,'$.url')=?",(d['url'],)).fetchall()
        parsed=[(item,json.loads(f or '[]')) for v,f in listings
                if sale_policy.supported(item:=json.loads(v)) and
                (not d.get('source_fingerprint') or not item.get('source_fingerprint')
                 or d['source_fingerprint']==item['source_fingerprint'])]
        scoped=photo_attribution.scoped(c,[item for item,_ in parsed])
        if scoped or feed_composition.mixed_media(c,d):
            for item,_ in parsed:
                if (nsfw_policy.identity(item)==row['key'] and item.get('source_fingerprint')
                        and item['source_fingerprint']==d.get('source_fingerprint')):
                    files.extend(valid_files(folder,scoped.get(item['lot'],())))
            continue
        shared|=d.get('photo_scope')=='shared' or len(source_identities.get(d['url'],()))>1
        files.extend(valid_files(folder,[d.get('image'),*(d.get('gallery_urls') or []),*(d.get('gallery_cache') or {}).values()]))
        source_files=valid_files(folder,[*review_media.cached_files(c,d),*review_media.original_files(c,d,folder)])
        shared|=len({nsfw_policy.identity(v) for v,_ in parsed})>1
        for stored,local in parsed:
            if nsfw_policy.identity(stored)!=row['key']:continue
            shared|=stored.get('photo_scope')=='shared'
            files.extend(valid_files(folder,[stored.get('image'),*(stored.get('gallery_cache') or {}).values(),*local]))
            if not d.get('source_fingerprint') and 'скриншот' in str(d.get('evidence') or '').casefold():
                # A legacy screenshot may have been grouped with actual offers.
                # Their gallery is context for the figure, not variant-specific training data.
                for value,other_files in c.execute('''SELECT l.value,a.files FROM listings l LEFT JOIN albums a ON a.lot=l.lot
                        WHERE l.edition=? AND l.lot!=?''',(stored['key'],stored['lot'])):
                    other=json.loads(value);url=other['url']
                    if not (albums.POST.fullmatch(url) or edition_checks.seller_catalog_sku(other) or re.fullmatch(r'https://vk\.ru/wall-\d+_\d+',url)):
                        continue
                    if (not sale_policy.supported(other)
                            or photo_clarification.blocked_category(c, {'item':other}, warnings=warnings)):continue
                    selection=photo_attribution.scoped(c,[other])
                    if other['lot'] in selection:
                        reference_files.extend(valid_files(folder,selection[other['lot']]))
                        continue
                    reference_files.extend(valid_files(folder,[other.get('image'),*(other.get('gallery_cache') or {}).values(),*json.loads(other_files or '[]')]))
        if any(name not in files for name in source_files):
            shared=True
            files.extend(source_files)
    excluded=albums.promotional_frames(folder)
    shared|=bool(reference_files)
    files=[path for path in dict.fromkeys([*reference_files,*files]) if not albums.is_promotional(path,excluded)]
    shared=shared and bool(files)
    return files,shared,digest(str(shared),*sorted(files))


def gallery(paths,confirmed=None):
    if not paths:return '<div class="preview empty">Фото для этой позиции ещё не сохранены. Источник указан ниже.</div>'
    def provenance(path):
        if isinstance(confirmed,dict):return confirmed.get(path,'')
        return '' if confirmed is None else ('Фото с подтверждённой привязкой' if path in confirmed else 'Привязка кадра не подтверждена')
    result=f'<div class="preview"><a class="zoom" href="{esc(paths[0])}" data-scope="{esc(provenance(paths[0]))}" aria-label="Увеличить фото"><img loading="lazy" decoding="async" alt="Фото фигурки" src="{esc(paths[0])}"></a></div>'
    if len(paths)>1:
        result+='<div class="thumbs">'+''.join(f'<button type="button" class="thumb" data-img="{esc(v)}" data-scope="{esc(provenance(v))}" aria-label="Показать фото {i+1} {esc(provenance(v))}" aria-pressed="{str(i==0).lower()}"><img loading="lazy" decoding="async" alt="" src="{esc(v)}"></button>' for i,v in enumerate(paths))+'</div>'
    return result


def distinct_galleries(html,folder):
    """Project each gallery independently, retaining the original signed card and attribution."""
    import albums
    def replace(match):
        original=match[0]
        paths=list(dict.fromkeys(re.findall(r'(?:src|data-img)="(media/[^"<>]+)"',original)))
        names=[path.removeprefix('media/') for path in paths]
        unique=albums.distinct_files(folder,names)
        if len(unique)==len(names):return original
        confirmed=set(re.findall(r'(?:href|data-img)="(media/[^"<>]+)" data-scope="Фото с подтверждённой привязкой"',original))
        attributed='data-scope="Привязка кадра не подтверждена"' in original or bool(confirmed)
        if attributed:
            # An uncertain source must not hide an explicitly assigned photo.
            unique=albums.distinct_files(folder,sorted(names,key=lambda name:'media/'+name not in confirmed))
        return gallery(['media/'+name for name in unique],confirmed if attributed else None)
    return re.sub(r'<div class="preview"><a\b.*?</a></div>(?:<div class="thumbs">.*?</div>)?',replace,html,flags=re.S)


def strip_promotional_galleries(html,excluded):
    """Refresh saved HTML card galleries without changing their review IDs or decisions."""
    if not excluded:return html
    def replace(match):
        original=match[0]
        paths=list(dict.fromkeys(re.findall(r'(?:src|data-img)="(media/[^"<>]+)"',original)))
        if not any(albums.is_promotional(path,excluded) for path in paths):return original
        confirmed=set(re.findall(r'(?:href|data-img)="(media/[^"<>]+)" data-scope="Фото с подтверждённой привязкой"',original))
        attributed='data-scope="Привязка кадра не подтверждена"' in original or bool(confirmed)
        return gallery([path for path in paths if not albums.is_promotional(path,excluded)],confirmed if attributed else None)
    return re.sub(r'<div class="preview"><a\b.*?</a></div>(?:<div class="thumbs">.*?</div>)?',replace,html,flags=re.S)


def safe_link(url):
    parsed=urlsplit(url or '')
    return url if parsed.scheme in ('http','https') and parsed.netloc else ''


def source_platform(url):
    try:
        parsed=urlsplit(url or '')
        host=(parsed.hostname or '').lower().rstrip('.')
    except ValueError:
        return ''
    if parsed.scheme not in ('http','https') or not host:return ''
    if any(host==domain or host.endswith('.'+domain) for domain in ('t.me','telegram.me')):return 'Telegram'
    if any(host==domain or host.endswith('.'+domain) for domain in ('vk.ru','vk.com')):return 'VK'
    return 'сайт'


def offer_source_label(vendor,url):
    from domain import seller_display
    platform=source_platform(url)
    seller=seller_display(url,str(vendor or ''))
    if not platform:return seller
    seller=re.sub(r'\s*·\s*(?:сайт|vk|вк|telegram|тг)\s*$','',seller,flags=re.I)
    if platform=='сайт' and seller.strip().casefold() in ('','сайт','website','site'):
        from markets import catalog
        host=urlsplit(url).hostname.lower().rstrip('.').removeprefix('www.')
        seller=next((m['label'] for m in catalog('') if m['domain']==host),host)
    if platform=='Telegram':
        channel=offer_channel(url)
        handle=urlsplit(url).path.strip('/').split('/')[0].lower()
        if handle in ('yumegram','yumegraminstock') and seller.strip().casefold() in ('yumegram','yumetoys'):
            seller=channel
        if not seller or seller.lower() in ('telegram','тг') or (channel!=handle and seller.lower().lstrip('@')==handle):
            seller=channel
    return ' · '.join(filter(None,(seller,platform)))


def label_saved_offer_sources(html):
    """Update source labels in saved review cards without rebuilding their evidence."""
    def label_offer(match):
        seller=unescape(match[3])
        route=re.search(r' · (?:Китай|Тайвань)(?: · возможна цензура)?$',seller)
        label=offer_source_label(seller[:route.start()] if route else seller,unescape(match[2]))
        return match[1]+esc(label+(route[0] if route else ''))+match[4]
    def label_link(match):
        platform=source_platform(unescape(match[2]))
        return match[1]+match[3]+(' · '+esc(platform) if platform else '')+match[4]

    html=re.sub(r'(<li><a href="([^"]+)"[^>]*>)([^<]*)(</a>)',label_offer,html)
    return re.sub(r'(<a href="([^"]+)"[^>]*>)(Источник \d+)(?: · (?:сайт|VK|Telegram))?( ↗</a>)',label_link,html)


def offer_price(d):
    if d.get('price') is None and d.get('status')=='archive' and 'доплат' in d.get('evidence','').casefold():
        return 'Фото после выпуска · в посте нет цены'
    return f"{d['price']:,.0f} {d.get('currency','')}".replace(',',' ') if d.get('price') is not None else 'Цена неизвестна'


def refresh_offer_rows(html,quotes):
    """Refresh display fields only, keeping the captured comparison and its photos intact."""
    def article(match):
        key=unescape(match[1])
        def offer(row):
            url=unescape(row[2])
            route=re.search(r' · (Китай|Тайвань)(?: · возможна цензура)?$',unescape(row[3]))
            country=route[1] if route else ''
            price=quotes.get((key,url,country),quotes.get((key,url)))
            if not price:return row[0]
            if isinstance(price,str):
                return row[0] if row[5]!='Цена неизвестна' else row[1]+row[3]+row[4]+esc(price)
            current=dispatch_label(price)
            if country!=current.split(' · ')[0]:return row[0]
            seller=offer_source_label(price.get('vendor'),url)
            if current:seller+=' · '+current
            return row[1]+esc(seller)+row[4]+esc(offer_price(price))
        return re.sub(r'(<li><a href="([^"]+)"[^>]*>)([^<]*)(</a> · )([^<]*?)(?= <span|</li>)',offer,match[0])
    html=label_saved_offer_sources(html)
    return re.sub(r'<article data-edition="([^"]+)"[^>]*>.*?</article>',article,html,flags=re.S)


def _add_quote(quotes,key,item):
    pair=(key,item['url'])
    quotes[pair]=None if pair in quotes else item
    country=dispatch_label(item).split(' · ')[0]
    if country:
        route=(*pair,country)
        quotes[route]=None if route in quotes else item


def live_offer_rows(c, cases):
    """Refresh dynamic cards using only their current edition and source pairs."""
    if not cases:
        return []
    keys={key for spec in cases for key in spec.get('keys',[])}
    quotes={}
    for key,value in c.execute('SELECT edition,value FROM listings WHERE edition IN (SELECT value FROM json_each(?))',
                               (json.dumps(sorted(keys)),)):
        item=json.loads(value)
        _add_quote(quotes,key,item)
    reference_quotes(c,quotes)
    for spec in cases:
        if spec.get('kind')!='nsfw':continue
        try:row=storage.get(c,nsfw_policy.REVIEW_KIND,spec['review_id'])
        except LookupError:continue
        for item in row.get('items',[row['item']]):
            _add_quote(quotes,row['key'],storage.source_quote(c,item))
    return [dict(id=spec['id'],html=refresh_offer_rows(spec['html'],quotes)) for spec in cases]


def reference_quotes(c,prices):
    for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'catalog-reference-price:%'"):
        quote=json.loads(row[0])
        key=(quote['edition'],quote['url'])
        current=prices.get(key)
        if current and current.get('price') is None and not dispatch_label(current):
            prices[key]='Цена производителя · '+offer_price(quote)


def display_quotes(folder):
    database=Path(folder)/'personal.sqlite'
    if not database.is_file():return {}
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row
        rows=c.execute('SELECT edition,value FROM listings')
        prices={}
        for key,value in rows:
            d=json.loads(value)
            _add_quote(prices,key,d)
        reference_quotes(c,prices)
        # Category cards carry a review identity, not a catalogue edition.
        for row in storage.rows(c,nsfw_policy.REVIEW_KIND):
            for item in row.get('items',[row['item']]):
                d=storage.source_quote(c,item)
                _add_quote(prices,row['key'],d)
        return prices


def card(item,offers,paths,letter,link='',key='',confirmed=None,*,separate_terms=False,comparison_html=''):
    prices=[]
    for d in offers:
        value=_comparison_price(d) if comparison_html else offer_price(d)
        bonus=preorder_bonus(d)
        gift=f' <span class="offer-bonus">Бонус за предзаказ — {esc(bonus)}</span>' if bonus else ''
        source=safe_link(d.get('url'))
        label=offer_source_label(d.get('vendor'),source)
        if route:=dispatch_label(d):label+=' · '+route
        seller=f'<a href="{esc(source)}" target="_blank" rel="noreferrer">{esc(label)}</a>' if source else esc(label)
        text=f'<li>{seller} · {esc(value)}{gift}</li>'
        if separate_terms:
            description=' · '.join(str(v) for v in (d.get('name'),d.get('variant'),d.get('scale'),
                                  str(d['height_cm'])+' см' if d.get('height_cm') else '') if v)
            text='<li>'+esc(description)+' — '+text[4:]
        if separate_terms or text not in prices:prices.append(text)
    variants=' / '.join(sorted({str(d.get('variant') or '') for d in offers}-{''}))
    height=str(item['height_cm'])+' см' if item.get('height_cm') else ''
    source_links=list(dict.fromkeys(filter(None,[safe_link(d.get('url')) for d in offers])))
    links=([f'<a href="{esc(link)}" target="_blank" rel="noreferrer">Открыть в Figures Hub ↗</a>'] if link else [])
    links.extend(f'<a href="{esc(url)}" target="_blank" rel="noreferrer">Источник {i+1} · {esc(source_platform(url))} ↗</a>' for i,url in enumerate(source_links))
    summary = f'<p><strong>{comparison_html}</strong></p>' if comparison_html else ''
    if comparison_html:
        variants = ''
    return (f'<article data-edition="{esc(key)}"><div class="card-letter">Карточка {esc(letter)}</div>{gallery(paths,confirmed)}'
            f'<h3>{esc(item.get("name"))}</h3>{summary}<p>{esc(item.get("maker"))} · {esc(item.get("character"))}</p>'
            f'<p>{esc(item.get("franchise"))}</p><p>{esc(item.get("scale"))} {esc(height)} {esc(variants)}</p>'
            f'<ul>{"".join(prices)}</ul>{" ".join(links)}</article>')


def identity_card(group,folder,letter):
    # A visual match alone cannot distinguish a portrait from a group shot in an old post.
    assigned = {str((offer.get('gallery_cache') or {}).get(value, value)).removeprefix('/api/media/')
                for offer in group.offers
                for value in group.media_state.get(offer['lot'], ((), (), {}))[1]}
    trusted=valid_files(folder,[key for key in group.trusted if key.removeprefix('file:') in assigned])
    files=valid_files(folder,[*group.trusted,*group.photos])
    link=f'http://127.0.0.1:8787/#figure/{group.family}?variant={group.variant}'
    return card(group.offers[0],group.offers,files,letter,link,group.key,set(trusted))


def _album_note(album):
    item = album.item
    name = item.get('character') or item['name']
    source = offer_source_label(item.get('vendor'), item['url'])
    count = album.context.get('product_count')
    if album.legacy:
        return '<p class="reason">Для старой позиции нет редакции источника. Фото этой позиции не привязаны.</p>'
    reason = f'В исходном посте товаров: {count}.' if count else 'В публикации общая галерея.'
    price = ' Цена за одну фигурку.' if album.context.get('price_scope') == 'unit' else ''
    return (f'<p class="reason"><a href="{esc(item["url"])}" target="_blank" rel="noreferrer">'
            f'{esc(source)} ↗</a> · {esc(offer_price(item))}</p>'
            f'<p class="reason">{reason} Сравниваем только {esc(name)}.{price}</p>')


def _photo_form(album, suggestions):
    name = album.item.get('character') or album.item['name']
    options = ''.join(f'<option value="{label}">{text}</option>'
                      for label, text in photo_clarification.LABELS.items())
    frames = []
    for i, file in enumerate(album.choices, 1):
        suggestion = suggestions.get(file)
        hint = 'Подсказка Sol · ' + suggestion if suggestion else ''
        hidden = '' if hint else ' hidden'
        frames.append(
            f'<div class="photo-choice" data-frame="{esc(file)}">'
            f'<button class="photo-enlarge" type="button" aria-label="Увеличить фото {i}">'
            f'<img src="media/{esc(file)}" alt="Фото {i}" loading="lazy"></button>'
            f'<label><input type="checkbox" class="photo-check"> Фото {i} · {esc(name)}</label>'
            f'<p class="photo-advice" role="status"{hidden}>{esc(hint)}</p>'
            f'<select aria-label="Принадлежность фото {i}"><option value="">Выберите</option>'
            f'{options}</select></div>')
    return (f'<h2>На каких фото только {esc(name)}?</h2>{_album_note(album)}'
            '<form class="photo-form"><div class="cards">' + ''.join(frames) + '</div>'
            '<div class="case-actions"><p role="status" class="photo-status"></p>'
            '<button class="photo-submit" type="submit" disabled>Сохранить привязку</button></div></form>')


def _comparison_price(item):
    value = item.get('price')
    currency = item.get('currency')
    if type(value) not in (int, float) or not 0 < value <= 10**10 or currency not in ('RUB', 'CNY', 'JPY', 'USD', 'EUR'):
        return 'Цена неизвестна'
    number = f'{value:,}'.removesuffix('.0').replace(',', ' ').replace('.', ',')
    return f'{number} {currency if currency != "RUB" else "₽"}'


def _other_package(item):
    """Only an explicit, separate ruble amount can be explained outside the quoted note."""
    if item.get('currency') != 'RUB' or _comparison_price(item) == 'Цена неизвестна':
        return ''
    evidence = item.get('evidence') or ''
    matches = re.findall(r'(?:^|(?<=[.!;\n]))\s*Другая комплектация — '
                         r'([1-9][0-9]{0,9}|[1-9][0-9]{0,2}(?:[ \u00a0\u202f][0-9]{3}){1,3}) ₽(?=[.!;\n]|$)',
                         evidence)
    if len(matches) != 1:
        return ''
    amount = int(''.join(matches[0].split()))
    if amount == item['price'] or amount > 10**10:
        return ''
    return f'{amount:,} ₽'.replace(',', ' ')


def _shared_terms(spec, photos):
    items = [side[0].item for side in photos['sides']]
    blind = (spec.get('signed_pilot') or spec.get('nightly_control') or spec.get('reason') == 'Контрольная выборка.')
    price_labels = {} if blind else photos.get('price_labels') or {}
    labels = [(d.get('variant') or '').strip() for d in items]
    prices = [_comparison_price(d) for d in items]
    terms = []
    for i, (letter, item, price) in enumerate(zip('AB', items, prices)):
        derived = price_labels.get(item['lot'])
        prefix = esc(f'{letter} · {price}')
        if not labels[i] and price != 'Цена неизвестна' and isinstance(derived, str) and derived.strip():
            labels[i] = derived.strip()
            terms.append(f'<span data-package-label="{prefix}">{prefix} · {esc(labels[i])} (по цене в посте)</span>')
        else:
            terms.append(f'{prefix} · {esc(labels[i] or "Комплектация не указана")}')
    rows = [f'<strong>{term}</strong>' for term in terms]
    prior = re.search(r'<p class="shared-question">(.*?)</p>', spec.get('html', ''), re.S)
    question = unescape(prior[1]) if prior else ''
    left, right = items
    if question:
        rows.append(f'<p class="shared-question">{esc(question)}</p>')
    elif (not blind and photos['basis'] == 'Один пост. Сверьте состав и условия предложений.'
            and labels.count('') == 1 and prices[0] == prices[1] != 'Цена неизвестна'
            and im.same_character(left, right) and families.producer_identity(left)
            and families.producer_identity(left) == families.producer_identity(right)
            and (not left.get('franchise') or not right.get('franchise')
                 or edition_checks.compatible_title(left['franchise'], right['franchise']))
            and all(not left.get(k) or not right.get(k) or left[k] == right[k]
                    for k in ('scale', 'height_cm', 'model_family', 'production'))):
        empty = labels.index('')
        question = f'В {"AB"[empty]} тоже «{labels[1-empty]}»? Обе записи по {prices[0]}.'
        rows.append(f'<p class="shared-question" data-package-hint>{esc(question)}</p>')
    for letter, item in zip('AB', items):
        amount = '' if blind else _other_package(item)
        if amount:
            rows.append(f'<span data-package-hint>В примечании {letter} сумма {amount} относится к другой комплектации.</span>')
    return terms, '<aside class="shared-source">' + ''.join(rows) + '</aside>'


def _photo_comparison(spec, photos):
    cards = []
    notes = []
    shared = photos.get('gallery')
    terms = []
    if shared and len(photos['sides']) == 2 and all(len(side) == 1 for side in photos['sides']):
        terms, note = _shared_terms(spec, photos)
        notes.append(note)
    for i, side in enumerate(photos['sides']):
        paths = {}
        for album in side:
            if shared:
                if not terms and album.item.get('evidence'):
                    notes.append(f'<p class="reason">{chr(65 + i)} · {esc(album.item["evidence"])}</p>')
                continue
            if album.mixed:
                notes.append(_album_note(album))
            for name in album.shown:
                if name in album.assigned:
                    paths['media/' + name] = 'Фото с подтверждённой привязкой'
                elif name in photos['references'].get(album.lot, ()):
                    paths['media/' + name] = 'Точная копия привязанного кадра другого продавца'
                elif name in album.common:
                    paths.setdefault('media/' + name, 'Совместный кадр')
                elif not album.mixed:
                    paths.setdefault('media/' + name, 'Привязка кадра не подтверждена')
        if shared and not i:
            paths = {'media/' + name: 'Общая галерея публикации' for name in shared}
        item = side[0].item
        rendered = card(item, [a.item for a in side], list(paths), chr(65 + i), key=side[0].key,
                        confirmed=paths, separate_terms=True, comparison_html=terms[i] if terms else '')
        if terms and item.get('evidence'):
            details = (f'<details class="offer-details"><summary>Примечание {chr(65+i)}</summary>'
                       f'<div style="white-space: pre-wrap">{esc(item["evidence"])}</div></details>')
            rendered = rendered.replace('</article>', details + '</article>', 1)
        if shared and i:
            rendered = rendered.replace(gallery([]), '<div class="preview">Общий альбом A и B</div>', 1)
        elif not paths and any(a.legacy for a in side):
            rendered = rendered.replace(gallery([]), '<div class="preview empty">Для старой записи нет '
                                        'отпечатка публикации. Общий альбом не подтверждён.</div>', 1)
        cards.append(rendered)
    basis = photos['basis'] or 'Сравните привязку кадров и условия предложений.'
    html = section(dict(spec, reason=basis, warnings=[]), cards)
    banner = re.search(r'<div class="pilot-proposal">.*?</div>', spec.get('html', ''), re.S)
    if banner:
        notes.append(banner[0])
    return html.replace('<div class="cards">', ''.join(notes) + '<div class="cards">', 1)


def photo_card(spec, photos, revision):
    """Only a fresh projection may render a mixed gallery, including saved report pages."""
    spec = dict({'kind': 'review'}, **spec)
    step = photos['step']
    if step == 'comparison':
        html = _photo_comparison(spec, photos)
    else:
        content = (_photo_form(photos['album'], photos['suggestions'] if revision else {}) if step == 'photos'
                   else f'<p class="reason" role="status">{esc(photos["reason"])}</p>')
        html = (f'<section hidden class="case" data-kind="{esc(spec["kind"])}" data-id="{esc(spec["id"])}">'
                f'<header><b>Привязка фото</b><span class="caseid">{esc(spec["id"])}</span></header>'
                f'{content}</section>')
    html = html.replace('<section hidden class="case"',
                        f'<section hidden class="case" data-step="{step}" data-question-revision="{revision}"', 1)
    return dict(spec, html=html)


def unavailable_questions(index):
    """Keep worker-only questions in the journal, but hide them from owner queues."""
    return {cid for cid, question in index.questions.items()
            if question['state'] in ('blocked', 'recovery', 'stale')}


def display_cases(c, cases, *, warnings=None):
    """Project reports that were generated before the photo step existed."""
    keys = {key for spec in cases if not spec.get('family_review') for key in spec.get('keys', [])}
    projection = photo_clarification.Projection(c, keys, warnings=warnings)
    for spec in cases:
        if spec.get('family_review'):
            yield spec
            continue
        if spec.get('media_ready') is False:
            continue
        if spec.get('kind') == 'nsfw' and spec.get('review_id') is not None:
            try:
                row = storage.get(c, nsfw_policy.REVIEW_KIND, spec['review_id'])
            except LookupError:
                row = None
            if not row or photo_clarification.blocked_category(c, row, warnings=warnings):
                continue
        photos = photo_clarification.project(projection, spec)
        if photos and photos['step'] == 'waiting':
            continue
        if photos:
            yield photo_card(spec, photos, '')
        else:
            yield spec


def identity_revision(groups,keys):
    fields=('lot','url','name','maker','character','franchise','scale','height_cm','variant','jan','photo_scope')
    evidence=[]
    for key in sorted(set(keys)):
        group=groups[key]
        offers=sorted(([d.get(field) for field in fields] for d in group.offers),key=lambda values:str(values[0]))
        evidence.append((key,offers,sorted(group.photos),sorted(group.trusted)))
    return digest(json.dumps(evidence,sort_keys=True,ensure_ascii=False))


def section(spec,cards):
    category=spec['kind']=='nsfw'
    options=CATEGORY_OPTIONS if category else IDENTITY_OPTIONS
    decisions='<option value="">Без решения</option>'+''.join(f'<option value="{k}">{v}</option>' for k,v in options.items())
    warnings=' · '.join(spec.get('warnings',[]))
    warning=f'<p class="warn">{esc(warnings)}</p>' if warnings else ''
    return (f'<section hidden class="case" data-kind="{spec["kind"]}" data-id="{spec["id"]}">'
            f'<header><div><b>{LABELS[spec["kind"]]}</b><span class="caseid">{spec["id"]} · {len(cards)} карточки</span></div>'
            f'<select class="decision" aria-label="Решение">{decisions}</select></header><p class="reason">{esc(spec["reason"])}</p>{warning}'
            f'<div class="cards">{"".join(cards)}</div><label class="note">Комментарий перед выбором (необязательно)'
            '<input class="comment" placeholder="Что подтверждает решение?"></label></section>')


def outstanding_pairs(manifest,groups,active,*,rechecks=(),priorities=None):
    def allowed(keys):
        if priorities is None:return set(keys)<=active
        return eligible_pair(keys,active,priorities.scope[1],priorities)
    covered={pair for case in manifest['cases'] if not case.get('superseded') and allowed(case.get('keys',[])) for pair in combinations(sorted(set(case.get('keys',[]))),2)}
    evidence=im.candidates(groups)
    for left,right in rechecks:
        if allowed([left,right]) and left in groups and right in groups:
            match=im.pair_evidence(groups[left],groups[right])
            if match: evidence.append(match)
    parents=defaultdict(set)
    for key,group in groups.items():
        for offer in group.offers:
            part=families.catalog_parts(offer)
            if part:parents[part[0]].add(key)
    for keys in parents.values():
        for left,right in combinations(sorted(keys),2):
            if not any(p['left']==left and p['right']==right for p in evidence):
                evidence.append(dict(left=left,right=right,strong=False,photos=0,trusted=0,same_url=False,jan=[],exact_name=False,warnings=[],catalog=True))
    for p in evidence:
        keys=sorted([p['left'],p['right']]);pair=tuple(keys)
        if pair in covered or not allowed(keys):continue
        if groups[keys[0]].family==groups[keys[1]].family and pair not in rechecks:continue
        covered.add(pair)
        yield keys,p


def current_sections(database,manifest,groups):
    """Keep the original IDs and append only uncovered pairs or category cycles."""
    folder=Path(database).resolve().parent
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
        c.row_factory=sqlite3.Row
        priorities=ReviewPriorities(c)
        active,_,nsfw_active=priorities.scope
        favorite_reviews={rid for rid,rank in priorities.reviews.items() if rank<2}
        rechecks={tuple(json.loads(r[0])) for r in c.execute("SELECT value FROM metadata WHERE key LIKE 'dispatch-recheck:%'")}
        rechecks={pair for pair in rechecks if not c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=?',pair).fetchone()}
    known={case['id'] for case in manifest['cases']}
    result=[]
    pairs=outstanding_pairs(manifest,groups,active,rechecks=rechecks,priorities=priorities)
    for keys,p in sorted(pairs,key=lambda pair:review_priority.rank(priorities.editions,pair[0])):
        cid='D-'+digest(*keys)[:8]
        supersedes=None
        if cid in known:
            prior=sorted(case['id'] for case in manifest['cases'] if set(keys)<=set(case.get('keys',[])))
            cid='R-'+digest('review-pair',*keys,*prior)[:12]
            supersedes=next((case['id'] for case in reversed(manifest['cases']) if case['id'] in prior and case.get('superseded')),None)
        if cid in known:continue
        reason=' · '.join(filter(None,[f"Совпавших кадров: {p['photos']} (с привязкой: {p['trusted']})" if p['photos'] else '',
                     'Одна исходная публикация' if p['same_url'] else '', 'Совпадает JAN' if p['jan'] else '',
                     'Совпадает название и размер' if p['exact_name'] else '', 'Совпадает товарный номер каталога' if p.get('catalog') else '']))
        spec=dict(id=cid,kind='variants' if p.get('catalog') else 'strong' if p['strong'] else 'review',keys=keys,reason=reason,warnings=p['warnings'])
        if supersedes:spec['supersedes']=supersedes
        cards=[identity_card(groups[key],folder,chr(65+i)) for i,key in enumerate(keys)]
        spec['photo_labels']=True
        spec['identity_revision']=identity_revision(groups,keys)
        spec['html']=section(spec,cards);result.append(spec);known.add(cid)
    if not nsfw_active and not favorite_reviews:return result
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
        c.row_factory=sqlite3.Row
        rows=[dict(json.loads(r['value']),id=r['id']) for r in c.execute("SELECT id,value FROM records WHERE kind='nsfw_reviews' AND json_extract(value,'$.state')='pending' ORDER BY id")]
        rows=[row for row in rows if nsfw_active or row['id'] in favorite_reviews]
        rows.sort(key=lambda row:priorities.reviews.get(row['id'],3))
        excluded=albums.promotional_frames(folder)
        source_identities=defaultdict(set)
        for q in storage.rows(c,nsfw_policy.REVIEW_KIND):
            for d in q.get('items',[q['item']]):source_identities[d['url']].add(q['key'])
        for row in rows:
            item=row['item'];offers=row.get('items',[item])
            cycle=nsfw_revision(c,row);revision=nsfw_evidence(row)
            reason=item.get('nsfw_reason') or 'Нужно подтвердить соответствие категории.'
            existing=[spec for spec in manifest['cases'] if spec.get('kind')=='nsfw' and spec.get('review_id')==row['id']]
            files,shared,media_revision=category_media(c,row,folder,source_identities)
            matched=False
            for spec in existing:
                if spec.get('superseded') or spec.get('cycle',spec['id'])!=cycle:continue
                if (spec.get('evidence_revision') in (None,nsfw_evidence_v1(row)) and spec.get('reason')==reason
                        and not any(dispatch_label(d) for d in offers)):
                    spec.update(cycle=cycle,evidence_revision=revision)
                if not matches_category(c,row,spec):
                    spec['superseded']=True;continue
                old_files=set(re.findall(r'(?:src|data-img)="(media/[^"<>]+)"',spec.get('html','')))
                retained={path for path in old_files if not albums.is_promotional(path,excluded)}
                if retained!=old_files and retained==set(files):
                    spec['html']=strip_promotional_galleries(spec['html'],excluded)
                    spec['media_revision']=media_revision
                if 'media_revision' not in spec:
                    if old_files==set(files) and (not shared or spec.get('warnings')):spec['media_revision']=media_revision
                if spec.get('media_revision')==media_revision:
                    spec['media_ready']=bool(files)
                    matched=True
                else:spec['superseded']=True
            if matched:continue
            base_id=cycle+'-'+digest(revision,media_revision)[:12]
            cid=base_id;serial=2
            while cid in known:
                cid=base_id+'-'+str(serial);serial+=1
            spec=dict(id=cid,kind='nsfw',keys=[],review_id=row['id'],review_key=row['key'],
                      cycle=cycle,evidence_revision=revision,media_revision=media_revision,media_ready=bool(files),reason=reason,warnings=['Фотографии из общего объявления могут относиться к нескольким фигуркам. Проверьте принадлежность.'] if shared else [])
            spec['html']=section(spec,[card(item,offers,list(dict.fromkeys(files)),'A',key=row['key'])]);result.append(spec);known.add(cid)
    return sorted(result,key=priorities.case)


def materialize_sections(report,manifest,groups,folder,answered,revision_pending=()):
    path=Path(report)
    text=path.read_text('utf-8') if path.exists() else ''
    existing={}
    for match in re.finditer(r'(<section\b[^>]*class="case"[^>]*>.*?</section>)',text,re.S):
        part=match.group(1);mid=re.search(r'data-id="([^"]+)"',part)
        if mid and 'data-edition=' in part:existing[mid[1]]=re.sub(r' data-archived="(?:true|false)"','',part)
    current_photos={}
    for spec in manifest['cases']:
        if (spec.get('superseded') or spec['id'] in revision_pending) and 'html' in spec:continue
        keys=spec.get('keys',[])
        available=keys and all(key in groups for key in keys)
        bonus_revision=digest(*sorted((d['lot'],preorder_bonus(d)) for key in keys for d in groups[key].offers if preorder_bonus(d))) if available else ''
        bonus_changed=bonus_revision!=spec.get('bonus_revision','') and (spec.get('bonus_revision') or (available and any(preorder_bonus(d) for key in keys for d in groups[key].offers)))
        photo_changed=False
        if spec.get('kind')!='nsfw' and available and spec['id'] not in answered:
            if not spec.get('identity_revision'):spec['identity_revision']=identity_revision(groups,keys)
            for key in keys:
                if key not in current_photos:current_photos[key]=set(valid_files(folder,[*groups[key].trusted,*groups[key].photos]))
            shown=set(re.findall(r'(?:src|data-img)="(media/[^"<>]+)"',spec.get('html','')))
            photo_changed=shown!=set().union(*(current_photos[key] for key in keys))
        if spec.get('kind')!='nsfw' and available and spec['id'] not in answered and (bonus_changed or photo_changed or not spec.get('photo_labels')):
            spec['html']=section(spec,[identity_card(groups[key],folder,chr(65+i)) for i,key in enumerate(keys)])
            spec['photo_labels']=True
            spec['bonus_revision']=bonus_revision
            continue
        if 'html' in spec:continue
        if spec['id'] in existing:
            spec['html']=existing[spec['id']]
            continue
        cards=[]
        for i,key in enumerate(spec.get('keys',[])):
            group=groups.get(key)
            if not group:
                cards.append(card(dict(name='Запись недоступна'),[],[],chr(65+i),key=key));continue
            cards.append(identity_card(group,folder,chr(65+i)))
        if not cards:cards.append(card(dict(name='Запись недоступна'),[],[],'A'))
        spec['html']=section(spec,cards)
    excluded=albums.promotional_frames(folder)
    for spec in manifest['cases']:
        if not spec.get('offer_platform_labels'):
            spec['html']=label_saved_offer_sources(spec['html'])
            spec['offer_platform_labels']=True
        spec['html']=strip_promotional_galleries(spec['html'],excluded)


def assemble(report,manifest,token,port,archived,*,pilot=False,audit=False,api_namespace='',family_service=None):
    """Generate the live shell without depending on a previous report's template."""
    counts=defaultdict(int)
    sections=[]
    excluded=albums.promotional_frames(Path(report).parent)
    quotes=display_quotes(Path(report).parent)
    database=Path(report).parent/'personal.sqlite'
    priorities={}
    if database.is_file() and not audit and api_namespace!='family':
        with storage.db(database,read_only=True) as c:
            ranks=ReviewPriorities(c)
            priorities={case['id']:ranks.case(case) for case in manifest['cases'] if not case.get('family_review')}
            cases=list(display_cases(c,manifest['cases']))
    else:
        cases=manifest['cases']
    for case in cases:
        if 'data-step="waiting"' in case['html']:
            continue
        part=refresh_offer_rows(strip_promotional_galleries(case['html'],excluded),quotes)
        # A saved HTML report has no current route. Only the live queue may display advice.
        part=re.sub(r'<p class="photo-advice" role="status"[^>]*>.*?</p>',
                    '<p class="photo-advice" role="status" hidden></p>',part,flags=re.S)
        priority=case.get('display_priority',priorities.get(case['id'],3))
        part=part.replace('<section hidden class="case"',f'<section hidden class="case" data-priority="{priority}"',1)
        if case.get('family_review'):
            part=part.replace('<section hidden class="case"','<section hidden class="case" data-review-source="family"',1)
        if case.get('nightly_control'):
            part=part.replace('<section hidden class="case"','<section hidden class="case" data-nightly-control="true"',1)
        if case.get('signed_pilot'):
            part=part.replace('<section hidden class="case"','<section hidden class="case" data-signed-pilot="true"',1)
        if case['id'] in archived:part=part.replace('<section hidden class="case"','<section hidden class="case" data-archived="true"',1)
        else:counts[case['kind']]+=1
        sections.append(part)
    options=(f'<option value="all" selected>Все ({sum(counts.values())})</option>'
             '<option value="priority">Приоритетные (0)</option>'
             +''.join(f'<option value="{k}">{v} ({counts[k]})</option>' for k,v in LABELS.items() if counts[k]))
    path=Path(report);root=Path(__file__).parent
    css=(root/'duplicate_review_layout.css').read_text('utf-8');js=(root/'duplicate_review_live.js').read_text('utf-8')
    css += """
    .case[data-step=photos] h2 { font-size: 20px; margin: 6px 0; }
    .case[data-step=photos] .reason { max-height: none; overflow-wrap: anywhere; }
    .photo-form { display: flex; flex: 1; flex-direction: column; min-height: 0; }
    .photo-form .case-actions { flex: none; margin-top: 8px; }
    .photo-form .cards { grid-template-columns: repeat(auto-fit,minmax(min(100%,210px),1fr)); }
    .photo-choice { display: grid; gap: 8px; min-width: 0; padding: 10px; border: 1px solid var(--line); border-radius: 10px; }
    .photo-choice:has(:checked.photo-check) { border-color: var(--accent); background: #e7f3ed; }
    .photo-choice label { cursor: pointer; overflow-wrap: anywhere; }
    .photo-advice { color: #415d55; font-size: 13px; line-height: 1.4; }
    .photo-choice select { min-width: 0; }
    .photo-enlarge { padding: 0; overflow: hidden; background: #eef0ed; cursor: zoom-in; }
    .photo-enlarge img { display: block; width: 100%; height: clamp(150px,24vh,280px); object-fit: contain; }
    .photo-status { font-size: 14px; }
    .photo-submit { background: var(--accent); color: white; font-weight: 650; }
    .photo-submit:not(:disabled):hover { background: #194638; }
    """
    header=f'''<header class="top-shell"><div class="topline"><h1>Сверка совпадений и интересов</h1><div class="queue-nav"><button type="button" id="queue-previous" aria-label="Предыдущая группа">← Назад</button><span id="visible" aria-live="polite">Группа 1</span><button type="button" id="queue-next" aria-label="Следующая группа">Далее →</button></div></div><div class="toolbar"><div class="progress-panel"><span id="selection" aria-live="polite">Загружаю решения…</span><progress id="review-progress" value="0" max="{max(1,sum(counts.values()))}" aria-label="Прогресс сверки"></progress><span id="connection" role="status">Подключение к локальному сервису…</span></div><div class="filters"><select id="filter">{options}</select><input id="search" placeholder="Персонаж, студия, тайтл" aria-label="Поиск"><label><input type="checkbox" id="undecided" checked> Только без решения</label></div></div><p class="hint">Колесо над фото, клавиши ← → или свайп — листать галерею. Нажатие на фото — увеличить.</p></header><section id="empty-queue" hidden><h2>Нет групп для просмотра</h2><p>Измени фильтр или включи показ сохранённых решений.</p></section>'''
    if family_service:
        js='const reviewFamily='+json.dumps(family_service,ensure_ascii=False).replace('<','\\u003c')+';\n'+js
    elif pilot:
        header=header.replace('Сверка совпадений и интересов','Контрольная сверка алгоритма',1)
        # A temporarily hidden sample is still part of this signed report.
        ids=json.dumps([case['id'] for case in manifest['cases']]).replace('<','\\u003c')
        js='const reviewPilotIds='+ids+';\n'+js
    js='const reviewQuestionsEnabled='+json.dumps(not audit and not api_namespace and not family_service)+';\n'+js
    if audit:
        header=header.replace('Контрольная сверка алгоритма','Повторная сверка классификации',1)
        header=header.replace('</p></header>','</p><p class="hint"><a href="nsfw-classified-audit.html">Контрольная выборка</a> · <a href="nsfw-classified-audit-disagreements.html">Расхождения категорий</a> · <a href="nsfw-classified-audit-full.html">Полная сверка проблемных пакетов ↗</a></p></header>',1)
        js=js.replace(' · применено ${applied}',' · проверено ${applied}')
    html='<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Figures Hub · Сверка</title><style>\n'+css+'\n</style>'+header+''.join(sections)+'<dialog id="photo-dialog"><button type="button" id="photo-close">Закрыть</button><img alt="Увеличенное фото фигурки"></dialog><script>\nconst reviewToken='+json.dumps(token)+';\nconst reviewEndpoint='+json.dumps(f'http://127.0.0.1:{port}')+';\nconst reviewPilot='+json.dumps(pilot)+';\nconst reviewApiNamespace='+json.dumps(api_namespace)+';\n'+js+'</script></html>'
    replace_report(path,html)


def replace_report(path,text):
    """Atomically publish a report even when a browser briefly holds its old file."""
    path=Path(path)
    if path.is_file() and path.read_bytes()==text.encode('utf-8'):
        return
    with NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,suffix='.tmp',delete=False) as file:
        target=Path(file.name)
        file.write(text)
    try:
        for delay in (.1,.2,.4,.8):
            try:
                target.replace(path)
                return
            except PermissionError:
                sleep(delay)
        target.replace(path)
    finally:
        target.unlink(missing_ok=True)


def identity_revisions(c,cases,groups,folder):
    """Never train on evidence predating the actual, updated comparison shown to the owner."""
    priorities=ReviewPriorities(c)
    active,eligible,_=priorities.scope
    answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
    captured={(r[0],r[1],r[2]):(r[3],json.loads(r[4])) for r in c.execute('''SELECT case_id,left_key,right_key,scope,features
        FROM duplicate_review_features WHERE reconstructed=0''')}
    revisions=[]
    known={case['id'] for case in cases}
    for spec in cases:
        keys=sorted(set(spec.get('keys',[])))
        if spec.get('kind')=='nsfw' or spec.get('superseded') or spec['id'] in answered or len(keys)<2:continue
        if not eligible_pair(keys,active,eligible,priorities) or not all(key in groups for key in keys):continue
        pairs=list(combinations(keys,2))
        before=[captured.get((spec['id'],*pair)) for pair in pairs]
        if any(value is None for value in before):continue
        current=[learning.review_pair_features(groups[left],groups[right]) for left,right in pairs]
        revision=identity_revision(groups,keys)
        changed=bool(spec.get('identity_revision') and spec['identity_revision']!=revision)
        if not spec.get('identity_revision') and spec.get('html'):
            # Older reports did not store an evidence revision. Compare the
            # gallery on each card, so a moved photograph is still detected.
            shown={unescape(key):set(re.findall(r'(?:src|data-img)="(media/[^"<>]+)"',body))
                   for key,body in re.findall(r'<article data-edition="([^"]+)"[^>]*>(.*?)</article>',spec['html'],re.S)}
            changed=any(key in shown and shown[key]!=set(valid_files(folder,[*groups[key].trusted,*groups[key].photos])) for key in keys)
        pending_replacement=storage.meta(c,'review-identity-replacement:'+spec['id'])
        if current==before and not changed and not pending_replacement:continue
        cid='R-'+digest('identity-evidence-v1',spec['id'],revision,json.dumps(current,sort_keys=True,ensure_ascii=False))[:12]
        if cid in known:continue
        replacement=dict(spec,id=cid,supersedes=spec['id'],identity_revision=revision,reason='Фотографии или параметры модели обновились. Проверьте актуальное сравнение.',
                         warnings=sorted({warning for _,features in current for warning in features['warnings']}),photo_labels=True,offer_platform_labels=True)
        if replacement['kind']=='strong' and not all(features['strong'] for _,features in current):replacement['kind']='review'
        replacement['html']=section(replacement,[identity_card(groups[key],folder,chr(65+i)) for i,key in enumerate(spec['keys'])])
        revisions.append((spec['id'],replacement))
    return revisions


def current_identity_keys(c,groups,keys):
    """Recheck precisely the affected offers after acquiring the write transaction."""
    expected={key:{d['lot']:(d,groups[key].media_state[d['lot']]) for d in groups[key].offers} for key in keys}
    actual=defaultdict(dict)
    for row in c.execute('''SELECT l.edition,l.value,l.checked,a.files FROM listings l
            LEFT JOIN albums a ON a.lot=l.lot'''):
        key=row['edition']
        if key not in expected:continue
        item=dict(json.loads(row['value']),checked=row['checked'])
        if not sale_policy.supported(item):continue
        lot=item['lot']
        actual[key][lot]=(item,(json.loads(row['files'] or '[]'),storage.meta(c,'photo-assignment:'+lot,[]),storage.meta(c,'owner-gallery-order:'+lot,{})))
    return {key for key in keys if actual[key]==expected[key]}


def refresh(database,report,manifest,token,port):
    path=Path(report).with_suffix('.json')
    if path.exists():
        # Recover manifest committed just before a process interruption.
        disk=json.loads(path.read_text('utf-8'))
        if len(disk['cases'])>=len(manifest['cases']):manifest=disk
    groups,_=im.read_snapshot(database)
    additions=current_sections(database,manifest,groups)
    updated=dict(manifest,cases=[*manifest['cases'],*additions])
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
        c.row_factory=sqlite3.Row
        revisions=identity_revisions(c,updated['cases'],groups,Path(database).resolve().parent)
        prepared=learning.prepare_capture(c,groups,[*updated['cases'],*(replacement for _,replacement in revisions)])
    with storage.db(database) as c:
        state={r['edition']:(r['family'],r['variant']) for r in c.execute('SELECT * FROM family_members')}
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        evidence_keys={key for _,replacement in revisions for key in replacement['keys']}
        evidence_keys.update(key for spec in additions if spec['kind']!='nsfw' for key in spec['keys'])
        evidence_keys.update(key for row in prepared for key in row[1:3])
        stable=current_identity_keys(c,groups,evidence_keys) if evidence_keys else set()
        fresh=[]
        for spec in additions:
            if spec.get('kind')=='nsfw':
                try:row=storage.get(c,nsfw_policy.REVIEW_KIND,spec['review_id'])
                except LookupError:continue
                if row['state']!='pending' or not matches_category(c,row,spec):continue
            elif not set(spec['keys'])<=stable or any(key not in state or state[key]!=(groups[key].family,groups[key].variant) for key in spec['keys']):continue
            fresh.append(spec)
        replaced=set();revision_pending=set()
        for old,replacement in revisions:
            if old in answered:continue
            storage.remember(c,'review-identity-replacement:'+old,replacement['id'])
            if not set(replacement['keys'])<=stable or any(state.get(key)!=(groups[key].family,groups[key].variant) for key in replacement['keys']):
                revision_pending.add(old);continue
            replaced.add(old);fresh.append(replacement)
        updated['cases']=[dict(spec,superseded=True) if spec['id'] in replaced else dict(spec) for spec in [*manifest['cases'],*fresh]]
        eligible={spec['id'] for spec in updated['cases']}
        if prepared:learning.save_capture(c,[r for r in prepared if r[0] in eligible and set(r[1:3])<=stable])
        archived=archived_cases(c,updated['cases'])
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        applied={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers WHERE status=\'applied\'')}
        keys={key for spec in updated['cases'] if spec['id'] not in archived|applied for key in spec.get('keys',[])}
        c.executemany('INSERT OR IGNORE INTO duplicate_baseline VALUES(?)',[(key,) for key in keys])
    materialize_sections(report,updated,groups,Path(database).resolve().parent,answered,revision_pending)
    replace_report(path,json.dumps(updated,ensure_ascii=False,indent=2))
    assemble(report,updated,token,port,archived)
    return updated
