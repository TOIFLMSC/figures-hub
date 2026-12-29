"""Catalogue eligibility is independent of a figure's category or appearance."""
import json
import re
from urllib.parse import urlsplit


SOCIAL={'t.me','telegram.me','vk.ru','vk.com'}
LIVE={'stock','preorder','order'}
ENDED=re.compile(r'\b(?:распродан\w*|снят\w* с продажи|был\w* в продаже|ранее продавал\w*|sold out|предзаказ\w*\s+(?:закрыт\w*|заверш[её]н\w*)|при[её]м (?:пред)?заказов\s+(?:закрыт\w*|заверш[её]н\w*)|pre[- ]?orders? closed)\b',re.I)
OPEN=re.compile(r'\b(?:предзаказ\w*\s+(?:открыт(?:ы|а|о)?|стартовал\w*)|открыт(?:ы|а|о)?\s+предзаказ\w*|принимаем\s+(?:пред)?заказы|при[её]м (?:пред)?заказов\s+открыт(?:ы|а|о)?|доступ\w* к заказу|можно (?:заказать|оформить предзаказ)|поступил\w* в продажу|pre[- ]?orders? (?:are |now )?open|in stock)\b',re.I)
FUTURE=re.compile(r'\b(?:предстоящ\w*\s+открыти\w*|скоро\s+(?:открыти\w*|старт\w*|откро\w*|предзаказ\w*)|(?:предзаказ\w*|продаж\w*|при[её]м заказов)\s+(?:пока\s+)?(?:буд[её]т\s+открыт\w*|откро\w*|старту\w*|не открыт\w*|не нача\w*|не подтвержд\w*)|продаж\w*\s+пока нет|pre[- ]?orders? (?:coming soon|will open))\b',re.I)
PREVIEW=re.compile(r'\b(?:анонс\w*|прототип\w*|prototype\w*|тизер\w*|teaser|процесс производства|фото производства|в разработке|готовится к релизу|розыгрыш\w*|giveaway)\b',re.I)
ABSENT=re.compile(r'\b(?:услови\w*\s+(?:продажи|заказа|приобретения|предзаказа)|(?:возможность|факт)\s+(?:продажи|заказа)|предложение о продаже|цена и условия продажи)\s+(?:не\s+(?:указан\w*|подтвержд\w*|объявлен\w*)|отсутству\w*)',re.I)
ESTIMATE=re.compile(r'\b(?:ориентировочн\w*|предварительн\w*|примерн\w*|ожидаем\w*)\s+(?:цена|стоимость)\b',re.I)
PRICE=re.compile(r'\b\d[\d\s\u00a0.,]*\s*(?:₽|руб(?:лей|ля|ль)?\b|RUB\b|JPY\b|CNY\b|USD\b|иен\w*|юан\w*|¥)',re.I)
FIGURE_SET=re.compile(r'\b(?:набор|комплект)\s+(?:из\s+|всех\s+)?(?:двух|тр[её]х|четыр[её]х|пяти|шести|\d+)\s+(?:фигурок|статуй|персонажей|версий)\b|\b(?:вместе|комплектом)\s+(?:или|и)\s+(?:по\s+отдельности|отдельно)\b|\b(?:по\s+отдельности|отдельно)\s+(?:или|и)\s+(?:вместе|комплектом)\b|\b(?:set|bundle)\s+of\s+(?:two|three|four|five|six|\d+)\s+(?:figures|statues|characters|versions)\b',re.I)


def social(item):
    return urlsplit(item.get('url','')).hostname in SOCIAL


def yumegram_site(url):
    host=(urlsplit(url or '').hostname or '').lower().rstrip('.')
    return host=='yumegram.ru' or host.endswith('.yumegram.ru')


def source_disabled(c,url):
    from storage import meta
    return yumegram_site(url) and bool(meta(c,'sources:yumegram-website-disabled',False))


def active_result(c,item):
    """A saved search can predate the current store configuration."""
    return supported(item) and not source_disabled(c,item.get('url')) and not bulk_excluded_item(c,item)


def text_of(item):
    return ' '.join([str(item.get(k) or '') for k in ('name','evidence')]+[str(v) for v in item.get('tags',[])])


def bookari_live_photo(post):
    url=urlsplit(post.get('url') or post.get('source') or '')
    if url.hostname not in ('t.me','telegram.me') or url.path.strip('/').split('/')[0].casefold() not in (
            'bookarinews','bookaristatue','bookarinsfw'):return False
    text=post.get('text') or post.get('evidence') or ''
    return bool(re.search(r'(?i)(?:#живые[\s_-]*фото\b|^[\W_]*живые\s+фото\b(?!\s+(?:позже|будут|скоро)))',text))


def excluded_live_photo(c,item,post=None):
    from storage import meta
    from domain import digest
    fingerprint=digest(post['text']) if post and 'text' in post else item.get('source_fingerprint')
    return bool(fingerprint and meta(c,'bookari-live-photo:'+digest(item.get('url',''),fingerprint)))


def preview_post(post):
    """Skip a clearly noncommercial publication before invoking the extraction model."""
    if bookari_live_photo(post):return True
    text=post.get('text','')
    if OPEN.search(text) or ENDED.search(text) or 'в наличии' in text.lower():return False
    if PRICE.search(text) and not ESTIMATE.search(text):return False
    return bool(FUTURE.search(text) or PREVIEW.search(text))


def numbered_album(post,count):
    """Read explicit position numbers, including inline runs and keycap numbers."""
    if count<3:return False
    text=post.get('text','').replace('\ufe0f','').replace('\u20e3',')')
    pattern=r'(?m)(?:^|\s)(?:№\s*|#)?(\d{1,2})(?:\s*[-–—]\s*(\d{1,2}))?(?:[.)\]:]|\s+[-–—])\s*(?=[^\s\d])'
    labels=[]
    for match in re.finditer(pattern,text):
        start=int(match[1])
        end=int(match[2] or start)
        if end<start or end>count:return False
        if end>start:
            names=text[match.end():].split('\n',1)[0]
            if len(re.split(r'\s*(?:,|&|\bи\b|\band\b)\s*',names,flags=re.I))<end-start+1:return False
        labels.extend(range(start,end+1))
    return labels==list(range(1,count+1))


_SALE = re.compile(r'спец[\s-]*цен|специальн\w* цен|распродаж|по акции|скидк|подборк|свободных фигур|новые прайзы|на складе|цена за (?:1|одну) шт|sale\b',re.I)
_RELATED = re.compile(r'\b(?:серия|серии|линейк[аиуе]|модельн\w+ ряд\w*|одного выпуска|общая база|парный набор|продаются вместе|комплектом|весь набор|все вместе|за комплект|за набор|set of|bundle)\b',re.I)
_OPTION = re.compile(r'^(?:версия|вариант|комплект|набор|опция|масштаб|база|тело|стандарт\w*|обычн\w*|бонус\w*|расширенн\w*|премиум|делюкс|standard|simple|bonus|deluxe|dx|ex|version|ver|set|[abcабв])\b',re.I)


def _distinct_titles(titles):
    names=[re.sub(r'^[\W_]+','',s.casefold()).strip() for s in titles]
    roots={re.split(r'\s+[-—–]\s+|\s+(?:от|из|версия|version|ver\.?|1[/：:]\d+)(?:\s|$)',s,1)[0].strip()
           for s in names if s and not _OPTION.search(s)}
    roots.discard('')
    generic={'фигурка','фигурки','статуя','статуи','bunny','girl','figure','арт','артикул','предзаказ','руб','рублей','rub','cny','jpy','штук','штука','штуки'}
    return len(roots)>=3 and not set.intersection(*(set(re.findall(r'\w{3,}',s))-generic for s in roots))


def mixed_sale_reason(post,items=()):
    """Use the entire listing before extraction discards unrelated products.

    Neither an advertising frame, a shared gallery nor a price alone proves a roundup.
    An individual bundle within a stock list does not bind all the other products.
    """
    if not social(post):return ''
    text=(post.get('text') or '').replace('\xa0',' ').replace('\ufe0f','').replace('\u20e3',')')
    if not _SALE.search(text):return ''
    lines=[s.strip() for s in text.splitlines() if s.strip()]
    lead='\n'.join(lines[:2])
    if _RELATED.search(lead) or FIGURE_SET.search(lead):return ''
    if re.search(r'(?im)^(?!\s*\d+[.)]).*(?:только вместе|за (?:весь )?(?:набор|комплект)|все вместе|продаются комплектом|из одной серии)',text):return ''
    # A title shared by the entire list is stronger evidence than the sale header.
    works=re.findall(r'(?i)\bиз\s+["«]([^"»\n]+)["»]',text)
    if len(works)>=3 and len({w.casefold() for w in works})==1:return ''
    # Separate catalogue blocks with their own producers and article numbers.
    records=[]
    for prev,line in zip(lines,lines[1:]):
        article=re.match(r'(?i)^арт(?:икул)?[. №:#-]*(\d{3,})\b',line)
        title,sep,maker=prev.rpartition(' от ')
        if article and sep and title and maker:
            records.append((title,maker.casefold(),article[1]))
    for line in lines:
        article=re.search(r'(?i)\bарт(?:икул)?[. №:#-]*(\d{3,})\b',line)
        if article and re.match(r'^\d{1,2}[.) ]',line):
            body=re.sub(r'^\d{1,2}[.) ]\s*','',line[:article.start()]+' '+line[article.end():])
            title,sep,maker=body.rpartition(' от ')
            if sep and title and maker:records.append((title,maker.strip().casefold(),article[1]))
    if (len({r[2] for r in records})>=3 and len({r[1] for r in records})>=2
            and _distinct_titles([r[0] for r in records])):
        return 'Разные товары с отдельными артикулами и производителями в сводной публикации.'
    # Numbered stock / prize lists, including "5–6." and a separate final row.
    numbered=re.findall(r'(?m)^\s*(?:№\s*)?\d{1,2}(?:\s*[-–—]\s*\d{1,2})?[.)]\s*([^\n]+)',text)
    if len(numbered)>=3 and _distinct_titles(numbered):
        priced=[s for s in numbered if re.search(r'\d[\d .,]*\s*(?:р\b|руб|₽|юан|йен|иен|cny|jpy|rub)',s,re.I)]
        makers={s.rsplit(' от ',1)[1].strip('. ').casefold() for s in numbered if ' от ' in s}
        if ((len(priced)>=3 and re.search(r'свободных фигур|на складе|подборк[аи] (?:разных|из наличия)|распродажа\s*(?:склада|остатков|[!:✨]*\s*$)',lines[0],re.I))
                or (len(makers)>=2 and re.search(r'прайзы|предзаказ|подборк',lead,re.I))):
            return 'Сводный перечень независимых предложений с отдельными ценами или производителями.'
    # A single unit price may apply to an assortment of unrelated products.
    if re.search(r'цена за (?:1|одну) шт',text,re.I):
        entries=re.findall(r'(?m)^([^()\n]{2,110})\s*\(([^()\n]{2,55})\)\s*:',text)
        articles=set(re.findall(r'(?i)\(арт[. :#]*(\d+)\b',text))
        prices=set(re.findall(r'(?i)обычные условия:\s*([\d ]+)\s*₽',text))
        scales={s for t,_ in entries for s in re.findall(r'\b1/\d+\b',t)}
        independent=(len({m.casefold() for _,m in entries})>=2 or (len(prices)>=2 and len(scales)>=2))
        if (len(articles)>=3 and independent
                and _distinct_titles([t for t,_ in entries])):
            return 'Акция с ценой за штуку для самостоятельных товаров с разными производителями или условиями.'
    if len(items)>=3 and not FIGURE_SET.search(text) and not _RELATED.search(text):
        from domain import norm
        works={norm(i.get('franchise') or '') for i in items}-{'','unknown','art unknown'}
        titles=[i.get('character') or '' for i in items]
        if (len(works)>=3 and _distinct_titles(titles)
                and not any(FIGURE_SET.search(text_of(i)) for i in items)
                and len({i.get('price') for i in items if i.get('price')})>=2):
            return 'Сводная продажа фигурок из нескольких произведений по отдельным ценам.'
    return ''


def bulk_publication(post,items=()):
    """Accept a mixed caption or independent single-frame assignments as evidence."""
    if any(item.get('url')!=post.get('url') for item in items):return False
    if len({item.get('source_fingerprint') for item in items})>1:return False
    if mixed_sale_reason(post,items):return True
    return _single_frame_roundup(post,items)


def _single_frame_roundup(post,items):
    if not social(post) or len(items)<3:return False
    if any(item.get('url')!=post.get('url') for item in items):return False
    if len({item.get('source_fingerprint') for item in items})!=1:return False
    from albums import photo_url_key
    from domain import norm
    from duplicate_review_pilot import explicit_figure_bundle
    from families import producer_identity
    from identity_merge import characters
    from itertools import combinations

    text=' '.join([post.get('text',''),*(text_of(item) for item in items)])
    if FIGURE_SET.search(text) or re.search(r'\b(?:парн\w*|набор\w*|сет|bundle|set|вместе|комплект\w*|за обоих|за обе|за дв[ео]их|за дв[еа]|за три|за всех|обе фигурки|обе статуи|серия|линейка)\b',text,re.I):
        return False
    if any(explicit_figure_bundle(item) or not item.get('character') or not item.get('maker') for item in items):
        return False
    if any((producer_identity(a)==producer_identity(b) and characters(a)&characters(b))
           or (a.get('model_family') and norm(a['model_family'])==norm(b.get('model_family') or ''))
           for a,b in combinations(items,2)):
        return False
    works={norm(item.get('franchise') or '') for item in items} - {'','unknown','art unknown'}
    studios={producer_identity(item) for item in items}
    if len(works)<2 and len(studios)<2:return False
    count=len(post.get('photo_ids') or post.get('images') or [])
    if count>=len(items) and numbered_album(post,count):
        # A partial extraction may omit the final listings. The caption and
        # original album must independently give the same complete sequence.
        if all(not item.get('gallery_urls') or len(item['gallery_urls'])==1 for item in items):
            return True

    # Inspect the original per-offer assignment, before the common album is copied.
    frames=set()
    for item in items:
        urls={photo_url_key(url) for url in item.get('gallery_urls') or []}
        if item.get('image'):urls.add(photo_url_key(item['image']))
        if len(urls)!=1:return False
        frame=next(iter(urls))
        cache=item.get('gallery_cache') or {}
        if len(cache)>1:return False
        if cache and photo_url_key(next(iter(cache)))!=frame:return False
        frames.add(frame)
    if len(frames)!=len(items):return False
    if post.get('images'):
        return len(post['images'])==len(items) and frames=={photo_url_key(url) for url in post['images']}
    if post.get('photo_ids'):return False
    return all(item.get('source_photo_count')==len(items) for item in items)


def _media_offer_key(item):
    import json
    from domain import digest, Item
    fields=Item.model_validate(item).model_dump(exclude={'source_observed','nsfw','nsfw_reason','nsfw_status'})
    return digest(json.dumps(fields,sort_keys=True))


def _has_review_media(c,item):
    from pathlib import Path
    import duplicate_review_queue,nsfw_policy
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    row=dict(item=item,key=nsfw_policy.identity(item))
    return bool(duplicate_review_queue.category_media(c,row,folder,{})[0])


def archive_unpictured(c,number,version,reason):
    """Retire an explicitly checked review, never its other seller offers or owner labels."""
    import storage as s
    import review_media,nsfw_policy
    from domain import now
    row=s.get(c,nsfw_policy.REVIEW_KIND,number)
    item=row['item']
    if (not version or row['state']!='pending' or row.get('decision_origin')
            or row.get('items',[item])!=[item] or not item.get('source_fingerprint')
            or nsfw_policy.identity(item)!=row['key'] or review_media.feed_version(c,item)!=version
            or s.meta(c,'nsfw:review:'+row['key'])!=number):
        raise ValueError('Изменились состав или статус сверки')
    if _has_review_media(c,item):
        raise ValueError('У позиции уже появились фотографии')
    stamp=now()
    key='review-media-archive:'+s.digest(item['url'])
    markers=s.meta(c,key,{})
    markers[_media_offer_key(item)]=dict(version=version,review_id=number,at=stamp,reason=reason)
    s.remember(c,key,markers)
    archived=[*row.get('bulk_excluded_items',[]),item]
    s.save(c,nsfw_policy.REVIEW_KIND,dict(row,state='bulk_excluded',items=[],bulk_excluded_items=archived,
                                         reason=reason,updated=stamp))


def media_archived(c,item,post=None):
    """Apply only to category review, never to searches or sale eligibility."""
    import storage as s,review_media
    markers=s.meta(c,'review-media-archive:'+s.digest(item['url']))
    if not markers:return False
    marker=markers.get(_media_offer_key(item))
    if not marker or review_media.feed_version(c,item)!=marker['version']:return False
    if post and 'text' in post:
        import discovery
        if post.get('images') or post.get('url')!=item['url'] or discovery.fingerprint(post)!=marker['version']:return False
    return not _has_review_media(c,item)


def bulk_excluded_item(c,item,post=None):
    from storage import meta
    from domain import digest
    if excluded_live_photo(c,item,post):return True
    known=meta(c,'bulk-source:'+digest(item.get('url','')),{})
    if not known or known.get('reopened_at'):return False
    if meta(c,'shared-gallery-owner:'+digest(item.get('url','')),{}):return False
    if item.get('lot') and (meta(c,'photo-assignment:'+item['lot'],[]) or meta(c,'owner-photo-scope:'+item['lot'],{})):return False
    fingerprint=digest(post['text']) if post and 'text' in post else item.get('source_fingerprint')
    return not fingerprint or known.get('fingerprint')==fingerprint


def bulk_source_protected(c,url,existing=None):
    import storage as s
    import nsfw_policy
    from domain import digest
    if s.meta(c,'shared-gallery-owner:'+digest(url),{}):return True
    if existing is None:
        existing=[(dict(r),json.loads(r['value'])) for r in c.execute('''SELECT l.value,e.favorite,e.manual,e.note,m.family
            FROM listings l JOIN editions e ON e.key=l.edition JOIN family_members m ON m.edition=l.edition
            WHERE json_extract(l.value,'$.url')=?''',(url,))]
    for row,item in existing:
        if (row['favorite'] or row['manual'] or row['note'] or s.meta(c,'photo-assignment:'+item['lot'],[])
                or s.meta(c,'owner-photo-scope:'+item['lot'],{}) or s.meta(c,'owner-gallery-order:'+item['lot']) or s.meta(c,'nsfw:feedback:'+nsfw_policy.identity(item))
                or c.execute('SELECT 1 FROM collection_items WHERE family=?',(row['family'],)).fetchone()
                or c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? OR right_key=?',(item['key'],item['key'])).fetchone()):return True
    return False


def exclude_bulk_source(c,post,items=(),*,owner_confirmed=False):
    """Retain raw history, but remove a roundup when its commercial positions have no assigned gallery."""
    import storage as s
    import nsfw_policy
    from domain import digest,now
    known=bulk_excluded_item(c,post,post)
    if not known and not owner_confirmed and not bulk_publication(post,items):return False
    url=post['url']
    existing=[(dict(r),json.loads(r['value'])) for r in c.execute('''SELECT l.value,e.favorite,e.manual,e.note,m.family
        FROM listings l JOIN editions e ON e.key=l.edition JOIN family_members m ON m.edition=l.edition
        WHERE json_extract(l.value,'$.url')=?''',(url,))]
    fingerprint=digest(post['text']) if 'text' in post else post.get('source_fingerprint')
    if known:
        # An edited post may already have been parsed as an individual offer.
        # The recorded exclusion applies only to the old bulk version.
        existing=[entry for entry in existing if not fingerprint or entry[1].get('source_fingerprint')==fingerprint]
    elif any(item.get('source_fingerprint') not in (None,'',fingerprint) for _,item in existing):return False
    if bulk_source_protected(c,url,existing):return False
    mixed=mixed_sale_reason(post,items)
    # Closed automatic labels are history. Only detach the live sale, never
    # rewrite a verdict or promote an archived item back into pending.
    reviews=[]
    for row in s.rows(c,nsfw_policy.REVIEW_KIND):
        if not any(d.get('url')==url and (not fingerprint or not d.get('source_fingerprint') or d['source_fingerprint']==fingerprint)
                   for d in row.get('items',[row['item']])):continue
        if mixed and ((row['state']=='duplicate' and not row.get('decision_origin')) or
                      (row.get('decision_origin')=='model-rule' and row['state'] in ('adult','excluded')
                       and row['item'].get('url')!=url)):
            if not any(s.meta(c,p+row['key']) for p in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):
                continue
        if row.get('state')!='pending' or row.get('decision_origin') or any(
                s.meta(c,prefix+row['key']) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:','nsfw:model-feedback:')):
            return False
        reviews.append(row)
    reason=mixed or ('Сборная публикация с независимыми товарами.' if owner_confirmed else
                     'Сборная публикация с независимыми товарами и отдельным кадром на каждую позицию.')
    if known:reason=s.meta(c,'bulk-source:'+digest(url),{}).get('reason',reason)
    else:s.remember(c,'bulk-source:'+digest(url),dict(url=url,fingerprint=fingerprint,reason=reason,at=now(),
                    mixed_sale=bool(mixed),one_frame_per_offer=not mixed and not owner_confirmed,owner_confirmed=owner_confirmed))
    for _,item in existing:
        if not item.get('source_superseded'):
            s.archive_source_offer(c,dict(item,source_bulk_unattributed=True),reason)
        elif not item.get('source_bulk_unattributed'):
            c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(dict(item,source_bulk_unattributed=True)),item['lot']))
            c.execute('DELETE FROM matches WHERE lot=?',(item['lot'],))
            c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND status IN ('Ожидает','Подготовка альбома','Нужна привязка')",(item['lot'],))
    for row in reviews:
        candidates=row.get('items',[row['item']]);discarded=[d for d in candidates if d['url']==url and (not fingerprint or not d.get('source_fingerprint') or d['source_fingerprint']==fingerprint)]
        if not discarded:continue
        kept=[d for d in candidates if d not in discarded]
        row['bulk_excluded_items']=[*row.get('bulk_excluded_items',[]),*discarded];row['items']=kept;row['updated']=now()
        if kept:
            if row['item'] not in kept:row['item']=kept[0]
        else:row['state']='bulk_excluded'
        s.save(c,nsfw_policy.REVIEW_KIND,row)
    return True


def reopen_unverified_roundups(c,reserved):
    """Return old pending-only exclusions to review without changing archived sales."""
    import storage as s
    import nsfw_policy
    from domain import now
    from collections import defaultdict
    history=defaultdict(list)
    for row in s.rows(c,nsfw_policy.REVIEW_KIND):
        for item in row.get('bulk_excluded_items',[]):
            history[item['url']].append((row,item))
    reopened=[]
    for record in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'bulk-source:%'").fetchall():
        previous=json.loads(record['value'])
        if previous.get('one_frame_per_offer') or previous.get('mixed_sale') or previous.get('owner_confirmed'):continue
        url=previous['url'];entries=history[url]
        if not entries or not previous.get('fingerprint') or bulk_source_protected(c,url):continue
        if previous.get('reopened_at') and any(r['updated']<=previous['reopened_at'] for r,_ in entries):continue
        if c.execute("SELECT 1 FROM listings WHERE json_extract(value,'$.url')=?",(url,)).fetchone():continue
        if any(r['id'] in reserved or r['state'] not in ('bulk_excluded','pending') or r.get('decision_origin')
               or d.get('source_fingerprint')!=previous['fingerprint']
               or d.get('nsfw_status')!='review' or nsfw_policy.identity(d)!=r['key']
               or s.meta(c,'nsfw:review:'+r['key'])!=r['id']
               or any(s.meta(c,prefix+r['key']) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:','nsfw:model-feedback:'))
               for r,d in entries):continue
        if bulk_publication(dict(url=url),[d for _,d in entries]):continue
        s.remember(c,record['key'],dict(previous,reopened_at=now()))
        for row,item in entries:
            items=list(row.get('items',[]))
            if item not in items:items.append(item)
            row.update(state='pending',item=items[0],items=items,updated=now())
            row['bulk_excluded_items'].remove(item)
            if not row['bulk_excluded_items']:row.pop('bulk_excluded_items')
            s.save(c,nsfw_policy.REVIEW_KIND,row)
        reopened.append(url)
    return reopened


def reconcile_pending_roundups(c,reserved):
    """Revisit historical promotions once the full set of extracted products is available."""
    from collections import defaultdict
    import storage as s
    import nsfw_policy
    by_url=defaultdict(list)
    for row in s.rows(c,nsfw_policy.REVIEW_KIND):
        for item in row.get('items',[row['item']]):
            by_url[item['url']].append((row,item))
    excluded=[]
    for url,entries in by_url.items():
        if len(entries)<3:continue
        items=[d for _,d in entries]
        versions={d.get('source_fingerprint') for d in items}
        if len(versions)!=1 or not next(iter(versions)):continue
        if not all(supported(d) for d in items):continue
        if any(FIGURE_SET.search(d.get('evidence') or '') for d in items):continue
        if any(row['state']!='pending' or row['id'] in reserved or row.get('decision_origin')
               or any(s.meta(c,prefix+row['key']) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:','nsfw:model-feedback:'))
               for row,_ in entries):continue
        if c.execute("SELECT 1 FROM listings WHERE json_extract(value,'$.url')=?",(url,)).fetchone():continue
        if not bulk_publication(dict(url=url),items):continue
        post=dict(url=url,source_fingerprint=next(iter(versions)))
        if exclude_bulk_source(c,post,items):excluded.append(url)
    return excluded


def excluded_bulk_publications(c,posts,items=()):
    by_url={}
    for item in items:by_url.setdefault(item['url'],[]).append(item)
    return {post['url'] for post in posts if exclude_bulk_source(c,post,by_url.get(post['url'],[]))}


def generic_heading(item):
    """A legacy extraction contained just the heading and a price, without a version."""
    name = str(item.get('name',''))
    if not (name.casefold().startswith('предзаказ открыт ')
            and str(item.get('evidence','')).startswith('Данные публикации.')
            and not item.get('variant') and not item.get('jan')):
        return False
    import edition_checks
    import families
    return not (edition_checks.barcode(item) or families.version_suffix(name)
                or re.search(r'\b(?:верси\w*|вариант\w*|комплектаци\w*|version|ver|edition|type|deluxe|standard|regular|bonus|DX|EX)\b',name,re.I))


def heading_key(item, post=None):
    from domain import digest, norm
    fingerprint = digest(post['text']) if post and 'text' in post else item.get('source_fingerprint')
    if not fingerprint or not generic_heading(item):
        return None
    numbers = tuple(float(item.get(k) or 0) for k in ('height_cm','price','deposit'))
    return 'replaced-heading:'+digest(item['url'],fingerprint,norm(item['name']),
        norm(item.get('maker') or ''),norm(item.get('character') or ''),*numbers,item.get('currency','RUB'))


def _heading_terms_covered(item, offer):
    from domain import dispatch_label, preorder_bonus
    return all(not term(item) or term(item)==term(offer) for term in (dispatch_label,preorder_bonus))


def replaced_heading(c, item, post=None):
    import storage as s
    import edition_checks
    if item.get('lot') and s.meta(c,'manual-edition:'+item['lot']):return False
    if edition_checks.legacy_post(item) and item.get('source_fingerprint') and item.get('shop_id'):
        offers=[json.loads(r[0]) for r in c.execute("SELECT value FROM listings WHERE json_extract(value,'$.url')=?",(item['url'],))]
        active=[other for other in offers if supported(other) and not other.get('source_superseded')]
        if len(active)==1 and _heading_terms_covered(item,active[0]) and edition_checks.same_post_offer(item,active[0]) and not s.meta(c,'manual-edition:'+active[0]['lot']):
            return True
    key = heading_key(item, post)
    if not key:
        return False
    previous = s.meta(c,key,{})
    if not previous or not previous.get('lots'):
        return False
    for lot in previous['lots']:
        row = c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
        if not row:
            return False
        current = json.loads(row[0])
        if not supported(current) or current.get('source_superseded') or current['url']!=item['url'] or (
                current.get('source_fingerprint')!=previous['fingerprint']) or not _heading_terms_covered(item,current):
            return False
    return True


def reconcile_headings(c, urls=None):
    """Retain old records and history, but show only the versioned offers from the same post."""
    import storage as s
    import nsfw_policy
    import identity_merge
    import families
    from domain import now, norm, compatible_title
    from collections import defaultdict
    from pathlib import Path
    import albums

    by_url = defaultdict(list)
    if urls is not None and not urls:
        return []
    query = '''SELECT l.value,m.family,m.manual,e.favorite,e.manual AS saved,e.note,a.files
                            FROM listings l JOIN family_members m ON l.edition=m.edition
                            JOIN editions e ON e.key=l.edition LEFT JOIN albums a ON a.lot=l.lot'''
    if urls is not None:
        query += " WHERE json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))"
    for row in c.execute(query, (json.dumps(sorted(urls)),) if urls is not None else ()):
        item = json.loads(row['value'])
        if (urls is None or item['url'] in urls) and supported(item) and not item.get('source_superseded'):
            by_url[item['url']].append((item,row))
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    replaced = []
    for url, entries in by_url.items():
        if len(entries) < 2 or not social(entries[0][0]):
            continue
        for item,row in entries:
            key = heading_key(item)
            if not key or item.get('source_photo_count') or not item.get('shop_id') or not item.get('price') or not item.get('height_cm'):
                continue
            family, lot, edition = row['family'], item['lot'], item['key']
            if row['manual'] or row['favorite'] or row['saved'] or row['note'] or item.get('identity_ambiguous'):
                continue
            if any(s.meta(c,prefix+lot) for prefix in ('manual-edition:','photo-assignment:','owner-gallery-order:',
                                                      'owner-photo-scope:','preorder-bonus:','forward-info:')):
                continue
            if any(s.meta(c,prefix+family) for prefix in ('family-category-owner:','owner-family-presentation:')):
                continue
            if any(s.meta(c,prefix+nsfw_policy.identity(item)) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:review:','nsfw:conflict:')):
                continue
            if c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? OR right_key=?',(edition,edition)).fetchone():
                continue
            if c.execute('SELECT count(*) FROM family_members WHERE family=?',(family,)).fetchone()[0]!=1:
                continue
            if c.execute('SELECT count(*) FROM listings WHERE edition=?',(edition,)).fetchone()[0]!=1:
                continue
            if any(c.execute('SELECT 1 FROM '+table+' WHERE family=?',(family,)).fetchone()
                   for table in ('collection_items','forum_posts','family_roots','family_delivery','family_sent')):
                continue
            if s.meta(c,'shared-gallery-owner:'+s.digest(url)) or s.meta(c,'owner-variant-label:'+row['family']):
                continue
            if c.execute('SELECT 1 FROM price_events WHERE lot=? LIMIT 1 OFFSET 1',(lot,)).fetchone():
                continue
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone() and c.execute(
                    'SELECT 1 FROM duplicate_review_answers, json_each(keys_json) WHERE json_each.value=?',(edition,)).fetchone():
                continue
            fields = ('source_fingerprint','shop_id','date','height_cm','currency','price','deposit')
            candidates = [(other,details) for other,details in entries if other['lot']!=lot and other.get('source_photo_count')
                          and all(other.get(field)==item.get(field) for field in fields)
                          and _heading_terms_covered(item,other)
                          and families.producer_identity(other)==families.producer_identity(item)
                          and identity_merge.same_character(item,other)
                          and compatible_title(item.get('franchise') or '',other.get('franchise') or '')
                          and (not item.get('scale') or not other.get('scale') or item['scale']==other['scale'])
                          and not other.get('identity_ambiguous')]
            if not candidates or len(candidates)>1 and len({norm(o.get('variant') or '') for o,_ in candidates})!=len(candidates):
                continue
            if any(not other.get('variant') for other,_ in candidates) and len(candidates)>1:
                continue
            if item.get('nsfw_status')=='adult' and not all(nsfw_policy.confirmed(other) for other,_ in candidates):
                continue
            if any(not details['files'] or not all(albums.usable(folder,name) for name in json.loads(details['files']))
                   for _,details in candidates):
                continue
            files = set(json.loads(row['files'] or '[]'))
            if any(not files.issubset(set(json.loads(details['files']))) for _,details in candidates):
                continue
            lots = [other['lot'] for other,_ in candidates]
            s.remember(c,key,dict(fingerprint=item['source_fingerprint'],lots=lots,old=lot,at=now()))
            c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(dict(item,source_replaced=True,replacement_lots=lots)),lot))
            c.execute('DELETE FROM matches WHERE lot=?',(lot,))
            c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND status='Ожидает'",(lot,))
            replaced.append(lot)
    return replaced



def supported(item,post=None):
    if item.get('source_disabled'):return False
    if post and mixed_sale_reason(post):return False
    if bookari_live_photo(post or item):return False
    if item.get('source_non_sale') or item.get('source_bulk_unattributed') or item.get('source_replaced'):return False
    if item.get('sale_history_verified') or not social(item):return True
    text=text_of(item)
    raw=post.get('text','') if post else ''
    if ENDED.search(text) or 'предзаказ завершён' in text.lower() or 'нет в наличии' in [str(t).lower() for t in item.get('tags',[])]:return True
    # Raw context can disprove a misleading structured status, but another product in a post cannot prove this item's sale.
    if post and preview_post(post):return False
    if (FUTURE.search(text) or (FUTURE.search(raw) and not (OPEN.search(raw) or ENDED.search(raw)))) and not OPEN.search(text):return False
    explicit_absence=ABSENT.search(text)
    if item.get('price') or item.get('deposit'):
        return not (PREVIEW.search(text) and ESTIMATE.search(text) and not OPEN.search(text))
    if explicit_absence and not OPEN.search(text):return False
    if item.get('status') in LIVE:return True
    return bool(OPEN.search(text) and not explicit_absence or item.get('deadline'))


def saved_commercial_history(c,lot):
    """Keep a previously offered model even when the latest source is merely informational."""
    for r in c.execute('SELECT value FROM price_events WHERE lot=? ORDER BY id DESC LIMIT -1 OFFSET 1',(lot,)):
        event=json.loads(r[0])
        if event.get('price') or event.get('deposit') or event.get('status') in LIVE:return True
    return False


def reconcile_existing(c,*,live_photos=None):
    """Remove noncommercial sources from active views, retaining their original records and decisions."""
    import storage as s
    import nsfw_policy
    from domain import now
    def excluded(item):
        return bool(item.get('source_fingerprint') and live_photos.get(item['url'])==item['source_fingerprint'])
    if live_photos is not None:
        from domain import digest
        for url,revision in live_photos.items():
            if revision and bookari_live_photo(dict(url=url,text='#живыефото')):
                s.remember(c,'bookari-live-photo:'+digest(url,revision),True)
    hidden=historic=0
    for r in c.execute('SELECT lot,value FROM listings').fetchall():
        d=json.loads(r['value'])
        if d.get('source_bulk_unattributed'):continue
        if live_photos is not None:
            if not excluded(d) or d.get('source_non_sale'):continue
            d['source_live_photo']=True
        elif supported(d):continue
        if live_photos is None and not d.get('source_non_sale') and saved_commercial_history(c,r['lot']):
            d['sale_history_verified']=True
            historic+=1
        elif not d.get('source_non_sale'):
            d['source_non_sale']=True
            hidden+=1
        c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(d),r['lot']))
        if d.get('source_non_sale'):
            c.execute('DELETE FROM matches WHERE lot=?',(r['lot'],))
            c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND status IN ('Ожидает','Подготовка альбома','Нужна привязка')",(r['lot'],))
    removed_rows=removed_sources=0
    for row in s.rows(c,nsfw_policy.REVIEW_KIND):
        if row['state']=='non_sale':continue
        candidates=row.get('items',[row['item']])
        if live_photos is not None:
            if any(excluded(d) for d in candidates) and not excluded(row['item']) and supported(row['item']):
                if not any((d['url'],d.get('source_fingerprint'))==(row['item']['url'],row['item'].get('source_fingerprint')) for d in candidates):
                    candidates=[*candidates,row['item']]
            kept=[d for d in candidates if not excluded(d)]
            discarded=[dict(d,source_non_sale=True,source_live_photo=True) for d in candidates if excluded(d)]
        else:
            kept=[d for d in candidates if supported(d)]
            discarded=[d for d in candidates if not supported(d)]
        if not discarded:continue
        removed_sources+=len(discarded)
        row['non_sale_items']=[*row.get('non_sale_items',[]),*discarded]
        row['items']=kept
        row['updated']=now()
        if kept:
            if row['item'] not in kept:row['item']=kept[0]
        else:
            removed_rows+=1
            row['sale_prior_state']=row['state']
            row['state']='non_sale'
            if live_photos is not None:row['item']=discarded[0]
            feedback=s.meta(c,'nsfw:feedback:'+row['key'],{})
            if feedback:s.remember(c,'nsfw:feedback:'+row['key'],dict(feedback,sale_unverified=True))
        s.save(c,nsfw_policy.REVIEW_KIND,row)
    return dict(listings=hidden,historical=historic,review_rows=removed_rows,review_sources=removed_sources)
