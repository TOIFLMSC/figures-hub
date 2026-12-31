"""Owner-confirmed category decisions and a bounded set of examples for shared extraction."""
from domain import Item, digest, norm, now
import storage as s
import sale_policy
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

REVIEW_KIND='nsfw_reviews'
ADULT_TELEGRAM_CHANNELS={'sugoitoysuncensored','bookarinsfw'}
SOURCE_RULE_KEY='nsfw:source-default-approved-v1'
SOURCE_RULE_REASON='Категория NSFW по подтверждённому владельцем правилу специализированного Telegram-канала.'
MODEL_RULE_REASON='Категория по контрольной выборке пакета автоматической сверки.'
OWNER_CATEGORY_REASON='Категория NSFW подтверждена владельцем'
OWNER_EXCLUSION_REASON='Не соответствует категории'


def explicit_age_conflict(item):
    """Detect concrete contradictory evidence while allowing an unspecified age."""
    for field in ('nsfw_reason', 'evidence'):
        reason = str(item.get(field) or '').casefold()
        reason = re.sub(r'(?<!\w)сведений о несовершеннолетнем персонаже или изображении нет(?=\s*[.!?]|\s*$)', '', reason)
        reason = re.sub(r'(?<!\w)в публикации нет указаний на несовершеннолетнее изображение(?=\s*[.!?]|\s*$)', '', reason)
        if (any(word in reason for word in ('несовершеннолет', 'малолет', 'underage', 'детский персонаж', 'ребёнок', 'ребенок'))
                or re.search(r'\b(?:[0-9]|1[0-7])\s*(?:лет|год(?:а)?)\b', reason)):
            return True
    return False


def source_default(item,post=None):
    """Owner-designated specialist channels provide an explicit positive prior."""
    def username(url):
        try:parsed=urlsplit(url or '')
        except ValueError:return ''
        if parsed.scheme not in ('http','https') or parsed.hostname not in ('t.me','telegram.me'):return ''
        parts=parsed.path.strip('/').casefold().split('/')
        return parts[1] if len(parts)>1 and parts[0]=='s' else parts[0]
    explicit=(post or {}).get('source') or item.get('source_url')
    origin=username(item.get('url'));source=username(explicit) if explicit else origin
    return source in ADULT_TELEGRAM_CHANNELS and origin==source


def apply_source_prior(c,item,post=None):
    """Use the approved specialist-channel category rule, retaining manual decisions."""
    if not source_default(item,post) or not sale_policy.supported(item,post):return item
    key=identity(item);feedback=s.meta(c,'nsfw:feedback:'+key,{})
    if explicit_age_conflict(item):return dict(item,nsfw=False,nsfw_status='review')
    if item.get('nsfw_status') in ('adult','excluded') or s.meta(c,'nsfw:veto:'+key) or s.meta(c,'nsfw:conflict:'+key) or feedback.get('decision') in ('adult','excluded') and not feedback.get('sale_unverified'):
        return item
    existing=s.meta(c,'nsfw:review:'+key)
    if existing:
        previous=s.get(c,REVIEW_KIND,existing)
        if previous.get('state')=='family-resolved':
            import family_category
            try:candidate=review_candidate(item,post)
            except ValueError:return item
            if family_category.review_still_covered(c,previous,candidate):
                return dict(item,nsfw=False,nsfw_status='review')
    if s.meta(c,SOURCE_RULE_KEY,{}).get('approved') is True:return dict(item,nsfw=True,nsfw_status='adult',nsfw_reason=SOURCE_RULE_REASON)
    if item.get('nsfw_status')=='review':return item
    return dict(item,nsfw=False,nsfw_status='review',nsfw_reason='Специализированный Telegram-канал NSFW: категория предполагается по источнику.')


def source_review_eligible(c,row):
    if row['state']!='pending' or not sale_policy.supported(row['item']):return False
    if any(s.meta(c,prefix+row['key']) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):return False
    items=[item for item in row.get('items',[row['item']]) if sale_policy.supported(item)]
    return bool(items and not any(item.get('nsfw_status')=='excluded' for item in items)
                and any(source_default(item) for item in items))


def model_signature(c,item,post=None):
    import albums
    import discovery
    source=(post or {}).get('source') or item.get('source_url') or item['url'].rsplit('/',1)[0]
    latest=s.meta(c,'feed:latest:'+digest(source,item['url']),'')
    if post and 'text' in post and 'url' in post:latest=discovery.fingerprint(post)
    fingerprint=digest(post['text']) if post and 'text' in post else item.get('source_fingerprint','')
    urls=(post or {}).get('images') or item.get('gallery_urls') or []
    count=len((post or {}).get('photo_ids') or urls) or item.get('source_photo_count') or 0
    return digest(item['url'],identity(item),fingerprint or item.get('evidence',''),latest,str(count),*sorted(albums.photo_url_key(url) for url in urls))


class ModelMediaIndex(dict):
    """Media bound to this read transaction and its per-batch historical checks."""
    def __init__(self):
        super().__init__()
        self.files = {}
        self.assignments = {}
        self.legacy = {}


def model_media_index(c, rows, *, promotional=None):
    """One read of original files and assignments per projection, scoped to its offers."""
    from pathlib import Path
    import albums
    import review_media
    import photo_attribution
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if promotional is None:
        promotional = albums.promotional_frames(folder)
    indexed = {}
    originals = set()
    rows = list(rows)
    attributed = photo_attribution.scoped(c, (item for item, _, _ in rows if item.get('lot')))
    for item, local, selection in rows:
        key = (item['url'], identity(item))
        files, assignments = indexed.setdefault(key, (set(), []))
        if item.get('lot') in attributed:
            selected = attributed[item['lot']]
            files.update(selected)
            assignments.append((item['lot'], selected, 'individual'))
        else:
            files.update(review_media.cached_files(c, item))
            files.update((item.get('gallery_cache') or {}).values())
            files.update(local)
        if selection or item.get('photo_scope'):
            assignments.append((item.get('lot', ''), selection, item.get('photo_scope', '')))
        originals.update(files)
    usable = albums.usable_files(folder, originals - promotional)
    result = ModelMediaIndex()
    for key, (files, assignments) in indexed.items():
        products = files - promotional
        result.files[key] = tuple(sorted(products))
        result.assignments[key] = tuple(sorted(assignments))
        if not files and not assignments:
            result[key] = ''
        elif not products or not products <= usable:
            result[key] = None
        else:
            result[key] = digest(sorted(files), sorted(products), sorted(assignments))
    return result


def _model_media(c, item, *, return_index=False):
    """The write path and isolated checks need evidence only from this publication."""
    key = (item['url'], identity(item))
    rows = []
    for row in c.execute("""SELECT l.value,a.files,m.value AS assignment FROM listings l
                            LEFT JOIN albums a ON a.lot=l.lot
                            LEFT JOIN metadata m ON m.key='photo-assignment:'||l.lot
                            WHERE json_extract(l.value,'$.url')=?""", (item['url'],)):
        saved = json.loads(row['value'])
        if identity(saved) == key[1] and not saved.get('source_superseded'):
            rows.append((saved, json.loads(row['files'] or '[]'), json.loads(row['assignment'] or '[]')))
    if not rows:
        rows.append((item, [], []))
    index = model_media_index(c, rows)
    return index if return_index else index[key]


def model_matches(c, item, model, post=None, *, media_index=None):
    signature = model_signature(c, item, post)
    if signature not in model.get('signatures', []):
        return False
    # Legacy feedback without a batch still protects conflicting decisions.
    # It cannot qualify a release because that requires a confirmed batch.
    if not model.get('batch'):
        return True
    if media_index is None:
        media_index = _model_media(c, item, return_index=True)
    media = media_index.get((item['url'], identity(item)))
    if media is None:
        return False
    if 'media' in model:
        return media == model['media'].get(signature)
    import legacy_batch_media
    return legacy_batch_media.matches(c, item, model, signature, index=media_index)


def model_review_eligible(c,row):
    if row['state']!='pending' or not sale_policy.supported(row['item']) or any(s.meta(c,prefix+row['key']) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):return False
    for item in row.get('items',[row['item']]):
        if item.get('nsfw_status')=='excluded':return False
        old=existing_offer(c,item)
        if old and item.get('source_fingerprint') and old.get('source_fingerprint') and item['source_fingerprint']!=old['source_fingerprint']:return False
    return True


def identity(item):
    parts=[norm(str(item.get(k) or '')) for k in ('character','franchise','maker','name','variant','scale')]
    return digest(*parts, item.get('url','') if not all(parts[:4]) else '')


def article_number(item):
    articles=set(re.findall(r'(?i)\b(?:артикул|sku)\s*[:№#-]?\s*(\d{4,}(?:-\d{2})?)\b',str(item.get('evidence') or '')))
    from edition_checks import seller_catalog_sku
    catalog=seller_catalog_sku(item)
    if catalog:articles.add(catalog)
    return next(iter(articles)) if len(articles)==1 else ''


def accessory_gallery_variant(item):
    label=str(item.get('variant') or '').strip().casefold()
    if re.fullmatch(r'(?:обычная|стандартная|базовая) версия',label):return 'base'
    if re.fullmatch(r'бонусная версия с (?:иллюстрированной )?(?:открыткой|карточкой|значком|монетой|буклетом)',label):return 'bonus'
    return ''


def shared_base_gallery(items):
    """Reuse a commercial album only when explicit versions differ by a separate printed/merchandise extra."""
    if len({identity(item) for item in items})<2:return False
    articles={article_number(item) for item in items}
    if len(articles)!=1 or '' in articles:return False
    for field in ('character','franchise','maker','scale'):
        values={norm(str(item.get(field) or '')) for item in items}
        if len(values)!=1 or '' in values:return False
    return {accessory_gallery_variant(item) for item in items}=={'base','bonus'}


def same_seller(c,a,b):
    if a.get('source_url') and a['source_url']==b.get('source_url') and a.get('vendor') and norm(a['vendor'])==norm(b.get('vendor','')):return True
    from tariffs import item_sources
    shops=s.rows(c,'shops')
    def owners(item):
        urls=item_sources(item)
        return {shop['id'] for shop in shops if any(v['url'].lower() in urls and v['role'] not in ('Правила','Отзывы') for v in shop['sources'])}
    left=owners(a);return len(left)==1 and left==owners(b)


def duplicate_promotion(c,item):
    """An unpriced promotional mention adds no new offer to an exact verified article."""
    alias=s.meta(c,'nsfw:review-alias:'+identity(item),{})
    return bool(alias and alias.get('url')==item.get('url') and alias.get('article')==article_number(item)
                and not item.get('price') and not item.get('deposit'))


def link_promotional_review(c,source_id,target_id,article):
    """Merge a product in a promotional collage into its exact independent seller offer."""
    source=s.get(c,REVIEW_KIND,source_id);target=s.get(c,REVIEW_KIND,target_id);a=source['item'];b=target['item']
    if source['state']!='pending' or target['state']!='pending' or source_id==target_id:
        raise ValueError('Состав карточек для сверки изменился.')
    if (not article or article_number(a)!=article or article_number(b)!=article or a.get('photo_scope')!='shared'
        or b.get('photo_scope')=='shared' or a['url']==b['url'] or not same_seller(c,a,b)
        or a.get('price') or a.get('deposit') or not b.get('price')
        or any(not a.get(field) or norm(a[field])!=norm(b.get(field,'')) for field in ('character','maker'))
        or any(a.get(field) and b.get(field) and norm(a[field])!=norm(b[field]) for field in ('franchise','variant','scale'))
        or (not a.get('franchise') and norm(a['name'])!=norm(b['name']))
        or len(source.get('items',[a]))!=1 or not sale_policy.supported(a) or not sale_policy.supported(b)):
        raise ValueError('Тождество позиции в подборке с отдельным предложением не подтверждено.')
    if any(s.meta(c,prefix+row['key']) for row in (source,target) for prefix in ('nsfw:feedback:','nsfw:veto:','nsfw:conflict:')):
        raise ValueError('Есть прежняя разметка категории, нужна отдельная проверка.')
    alias=dict(url=a['url'],article=article,key=target['key'],target_id=target_id)
    s.remember(c,'nsfw:review-alias:'+source['key'],alias)
    s.save(c,REVIEW_KIND,dict(source,state='duplicate',duplicate_of=target_id,reason=f'Один артикул {article} у одного продавца; отдельная публикация содержит точную комплектацию.',updated=now()))
    return target_id


def confirmed(item):
    return bool(item.get('nsfw') and item.get('nsfw_status')=='adult')


def apply_feedback(c,item,post=None):
    item=dict(item)
    key=identity(item)
    decision=s.meta(c,'nsfw:feedback:'+key,{})
    if decision.get('saved_case'):
        # Replayed answers only cover the exact seller offer that was verified.
        # The read-time release projection checks the full current snapshot.
        saved=decision.get('catalog_snapshot',[])
        if (len(saved)!=1 or saved[0]['url']!=item['url']
                or saved[0]['source']!=model_signature(c,item,post)):
            decision={}
    if decision.get('scope')=='family':decision={}
    if decision.get('sale_unverified'):decision={}
    veto=s.meta(c,'nsfw:veto:'+key)
    model=s.meta(c,'nsfw:model-feedback:'+key,{})
    state=item.get('nsfw_status')
    model_matches_current=bool(model and model_matches(c,item,model,post))
    if model and not model_matches_current and not decision and not veto and item.get('nsfw_reason')!=SOURCE_RULE_REASON:
        item.update(nsfw=False,nsfw_status='review',nsfw_reason='Новые сведения после автоматической сверки требуют новой проверки.');state='review'
    if state=='excluded' or veto:
        item.update(nsfw=False,nsfw_status='excluded',nsfw_reason=veto or item.get('nsfw_reason',''))
    elif explicit_age_conflict(item):
        item.update(nsfw=False,nsfw_status='review')
    elif decision.get('decision')=='excluded':
        item.update(nsfw=False,nsfw_status='excluded',nsfw_reason=decision.get('reason',''))
    elif s.meta(c,'nsfw:conflict:'+key) and state not in ('excluded',):
        item.update(nsfw=False,nsfw_status='review',nsfw_reason=item.get('nsfw_reason') or 'Новая сверка противоречит прежней классификации')
    elif decision.get('decision')=='adult' and state!='review':
        item.update(nsfw=True,nsfw_status='adult',nsfw_reason=decision.get('reason') or 'Категория подтверждена владельцем')
    elif model and not decision and item.get('nsfw_reason')!=SOURCE_RULE_REASON:
        if model_matches_current:
            item.update(nsfw=model['decision']=='adult',nsfw_status=model['decision'],nsfw_reason=MODEL_RULE_REASON)
        else:item.update(nsfw=False,nsfw_status='review',nsfw_reason='Новые сведения после автоматической сверки требуют новой проверки.')
    elif state=='adult' and (not item.get('nsfw') or not item.get('nsfw_reason')):
        item.update(nsfw=False,nsfw_status='review')
    elif state=='review':
        item['nsfw']=False
    return item


def existing_offer(c,item):
    """Category changes never create a second listing for an exact seller variant."""
    from domain import dispatch_origin
    import edition_checks
    key=identity(item)
    matches=[]
    active = 0
    for row in c.execute("SELECT value FROM listings WHERE json_extract(value,'$.url')=?",(item['url'],)):
        current=json.loads(row[0])
        if current.get('source_replaced') or current.get('source_superseded') or not sale_policy.supported(current):continue
        active += 1
        if identity(current)==key and norm(current.get('vendor',''))==norm(item.get('vendor','')) and dispatch_origin(current)==dispatch_origin(item):
            matches.append(current)
        elif (item.get('source_photo_count') and not item.get('variant')
              and edition_checks.same_single_post(current, item)
              and not edition_checks.single_post_protected(c, current, item)):
            matches.append(current)
    if len(matches) == 1 and active > 1 and identity(matches[0]) != key:
        return None
    return matches[0] if len(matches)==1 else None


def invalidate_matches(c,item,state):
    """Suspend a prior adult classification when the same offer is contradicted."""
    nsfw_ids=[q['id'] for q in s.rows(c,'interests') if q['kind']=='NSFW']
    affected=False
    for row in c.execute("SELECT lot,value FROM listings WHERE json_extract(value,'$.url')=?",(item['url'],)).fetchall():
        old=json.loads(row['value'])
        if identity(old)!=identity(item) or not confirmed(old):continue
        affected=True
        old.update(nsfw=False,nsfw_status=state,nsfw_reason=item.get('nsfw_reason',''))
        c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(old),row['lot']))
        for interest in nsfw_ids:
            c.execute('DELETE FROM matches WHERE lot=? AND interest=?',(row['lot'],interest))
            c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND interest=? AND status='Ожидает'",(row['lot'],interest))
    return affected


def merge_candidates(old,candidate):
    from domain import dispatch_origin
    def quote_key(d):return d['url'],norm(d.get('vendor','')),dispatch_origin(d)
    source=quote_key(candidate)[:2]
    revision=candidate.get('source_fingerprint')
    by_source={quote_key(d):d for d in old if quote_key(d)[:2]!=source or not revision or d.get('source_fingerprint')==revision}
    by_source[quote_key(candidate)]=candidate
    return list(by_source.values())


def review_candidate(item,post=None):
    candidate=Item.model_validate(item).model_dump()
    if item.get('sale_history_verified'):candidate['sale_history_verified']=True
    if post:
        candidate['source_url']=post.get('source','')
        candidate['source_fingerprint']=digest(post['text'])
        if post.get('date'):candidate['date']=post['date'][:10]
        candidate['gallery_urls']=post.get('images',[])
        candidate['source_photo_count']=len(post.get('images',[]) or post.get('photo_ids',[]))
    return candidate


def single_post_review(c, item):
    """A pending review can precede the first saved listing for this revision."""
    import edition_checks
    if item.get('variant') or not item.get('source_photo_count') or not item.get('source_fingerprint'):
        return None
    index = 'nsfw:single-post:' + digest(item['url'], item['source_fingerprint'])
    number = s.meta(c, index)
    if not number:
        return None
    try:
        row = s.get(c, REVIEW_KIND, number)
    except LookupError:
        return None
    if row['state'] not in ('pending', 'adult', 'excluded'):
        return None
    candidates = [d for d in row.get('items', [row['item']]) if d['url'] == item['url']]
    if (len(candidates) == 1 and edition_checks.same_single_post(item, candidates[0])
            and not edition_checks.single_post_protected(c, item, candidates[0])):
        return candidates[0]
    return None


def remember_review(c,item,post=None):
    if sale_policy.source_disabled(c,item.get('url')):return
    if sale_policy.replaced_heading(c,item,post):return
    if not sale_policy.supported(item,post) or sale_policy.bulk_excluded_item(c,item,post) or duplicate_promotion(c,item):return
    if item.get('nsfw_status') == 'review' and not item.get('variant'):
        try:
            candidate = review_candidate(item, post)
        except ValueError:
            return
        if candidate.get('source_photo_count') and candidate.get('source_fingerprint'):
            saved = existing_offer(c, candidate) or single_post_review(c, candidate)
            if saved and identity(saved) != identity(candidate):
                if confirmed(saved) and s.meta(c, 'nsfw:feedback:' + identity(saved), {}).get('decision') == 'adult':
                    return
                # The decision must target the saved identity, not a second
                # translation of the same single-product publication.
                item = dict(saved, nsfw=False, nsfw_status='review', nsfw_reason=item.get('nsfw_reason', ''))
    item=apply_feedback(c,apply_source_prior(c,item,post),post)
    key=identity(item);existing=s.meta(c,'nsfw:review:'+key)
    feedback=s.meta(c,'nsfw:feedback:'+key,{})
    if feedback.get('scope')=='family':feedback={}
    if feedback.get('sale_unverified'):feedback={}
    state=item.get('nsfw_status')
    previous=s.get(c,REVIEW_KIND,existing) if existing else {}
    review_key='nsfw:review:'+key
    if previous.get('state')=='family-resolved' and state=='review' and item.get('photo_scope')=='shared':
        old=previous['item']
        try:candidate=review_candidate(item,post)
        except ValueError:return
        if (candidate['url']!=old['url'] and article_number(candidate) and article_number(candidate)==article_number(old)
                and same_seller(c,candidate,old) and candidate.get('date','')>old.get('date','')
                and not explicit_age_conflict(candidate)):
            # Keep the accepted source intact until all variants of the later post are verified.
            review_key='nsfw:repeat-review:'+digest(key,item['url'])
            existing=s.meta(c,review_key)
            previous=s.get(c,REVIEW_KIND,existing) if existing else {}
    if previous.get('state')=='family-resolved':
        import family_category
        try:candidate=review_candidate(item,post)
        except ValueError:return
        if family_category.review_still_covered(c,previous,candidate):return
        if previous.get('family_category'):family_category.invalidate_review(c,previous['family_category'])
        if state not in ('adult','excluded'):
            item=dict(item,nsfw=False,nsfw_status='review',nsfw_reason=item.get('nsfw_reason') or 'Изменились данные проверенного семейства.')
            state='review'
    if item.get('nsfw_reason')==MODEL_RULE_REASON and model_matches(c,item,s.meta(c,'nsfw:model-feedback:'+key,{}),post):return
    if state=='excluded':
        affected=invalidate_matches(c,item,'excluded')
        if affected or feedback.get('decision')!='excluded':
            s.remember(c,'nsfw:veto:'+key,item.get('nsfw_reason') or 'Позиция исключена по актуальной проверке')
            if existing:
                q=s.get(c,REVIEW_KIND,existing)
                s.save(c,REVIEW_KIND,dict(q,item=Item.model_validate(item).model_dump(),state='resolved',updated=now()))
        return
    if confirmed(item):
        if existing:
            q=s.get(c,REVIEW_KIND,existing)
            if q['state']=='pending':
                if item.get('nsfw_reason')==SOURCE_RULE_REASON and source_default(item,post):
                    ordinary=[candidate for candidate in q.get('items',[q['item']]) if not source_default(candidate)]
                    if ordinary:
                        s.save(c,REVIEW_KIND,dict(q,item=ordinary[-1],items=ordinary,updated=now()))
                    else:
                        s.save(c,REVIEW_KIND,dict(q,state='adult',reason=SOURCE_RULE_REASON,decision_origin='source-rule',updated=now()))
                else:s.save(c,REVIEW_KIND,dict(q,item=Item.model_validate(item).model_dump(),state='resolved',updated=now()))
        return
    if feedback.get('decision')=='excluded':return
    if not (item.get('nsfw') or state=='review'):return
    try:candidate=review_candidate(item,post)
    except ValueError:return
    if sale_policy.media_archived(c,candidate,post):return
    if state=='review' and (invalidate_matches(c,item,'review') or feedback.get('decision')=='adult'):
        s.remember(c,'nsfw:conflict:'+key,True)
    candidates=merge_candidates([d for d in previous.get('items',[previous['item']] if previous else []) if sale_policy.supported(d)],candidate)
    row=dict(key=key,state='pending',item=candidate,items=candidates,updated=now())
    if previous.get('non_sale_items'):row['non_sale_items']=previous['non_sale_items']
    if previous.get('bulk_excluded_items'):row['bulk_excluded_items']=previous['bulk_excluded_items']
    if existing:row['id']=existing
    number=s.save(c,REVIEW_KIND,row)
    s.remember(c,review_key,number)
    if not candidate.get('variant') and candidate.get('source_fingerprint') and candidate.get('source_photo_count'):
        s.remember(c, 'nsfw:single-post:' + digest(candidate['url'], candidate['source_fingerprint']), number)
    if post and candidate.get('photo_scope')=='shared':
        import source_gallery_proof
        source_gallery_proof.remember(c,candidate,post)
    return number


def seed_existing(c):
    import json
    for row in c.execute("SELECT value FROM listings WHERE json_extract(value,'$.nsfw')=1").fetchall():
        remember_review(c,json.loads(row[0]))


def pending(c,limit=50,*,review=None):
    total=c.execute("SELECT count(*) FROM records WHERE kind=? AND json_extract(value,'$.state')='pending'",(REVIEW_KIND,)).fetchone()[0]
    if not limit or not total:return dict(total=total,items=[])
    import review_priority
    rows=[dict(json.loads(r['value']),id=r['id']) for r in c.execute("SELECT id,value FROM records WHERE kind=? AND json_extract(value,'$.state')='pending' ORDER BY id DESC",(REVIEW_KIND,))]
    priorities=review_priority.review_ranks(c,rows=rows)
    rows.sort(key=lambda row:(row['id']!=review,priorities[row['id']]))
    if limit>0:rows=rows[:limit]
    return dict(total=total,items=[dict(id=q['id'],priority=priorities[q['id']],name=q['item']['name'],character=q['item']['character'],
        franchise=q['item']['franchise'],maker=q['item']['maker'],variant=q['item']['variant'],
        url=q['item']['url'],reason=q['item'].get('nsfw_reason') or 'Нужна проверка признаков категории')
        for q in rows if sale_policy.supported(q['item'])])


def examples(c,limit=12,posts=None):
    result=[]
    rows=[row for row in s.rows(c,REVIEW_KIND) if row.get('decision_origin') not in ('source-rule','model-rule')]
    if posts:
        from nsfw_review_learning import relevant_examples
        rows=relevant_examples(rows,posts,limit)
    for row in rows:
        if row['state'] not in ('adult','excluded'):continue
        item=row['item']
        if sale_policy.source_disabled(c,item.get('url')):continue
        result.append(dict(**{k:item.get(k,'')[:160] for k in ('name','character','franchise','maker','variant')},
                           decision=row['state'],reason=row.get('reason','')[:200]))
        if len(result)>=limit:break
    return result


def decision_versions(c, *, lots=None, reviews=None):
    """Bind an answer to its exact question and relevant release, not unrelated activity."""
    from collections import defaultdict
    import albums
    import review_media
    if not lots and not reviews:return {}
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    promotional=albums.promotional_frames(folder)
    targets=[]
    if reviews:
        targets=[dict(json.loads(r['value']),id=r['id']) for r in c.execute("""SELECT id,value FROM records
                   WHERE kind=? AND id IN (SELECT value FROM json_each(?))""",(REVIEW_KIND,json.dumps(list(reviews))))]
    candidates=[d for row in targets for d in (row.get('items') or [row['item']])]
    selected=set(lots or ()) | {d.get('lot') for d in candidates if d.get('lot')}
    urls={d['url'] for d in candidates}
    # decide() targets all seller offers of the reviewed identity, including
    # offers from other URLs. Collect them once for the entire review page.
    if targets:
        reviewed_keys = {row['key'] for row in targets}
        selected.update(lot for lot, value in c.execute('SELECT lot,value FROM listings')
                        if identity(json.loads(value)) in reviewed_keys)
    rows=c.execute("""WITH chosen AS (
                      SELECT DISTINCT m.family FROM family_members m JOIN listings l ON l.edition=m.edition
                      WHERE l.lot IN (SELECT value FROM json_each(?))
                         OR json_extract(l.value,'$.url') IN (SELECT value FROM json_each(?))
                    ), sources AS (
                      SELECT DISTINCT json_extract(l.value,'$.url') AS url FROM listings l JOIN family_members m
                      ON l.edition=m.edition WHERE m.family IN (SELECT family FROM chosen)
                    )
                    SELECT l.value,m.family,m.variant,a.files FROM listings l
                    JOIN family_members m ON m.edition=l.edition LEFT JOIN albums a ON a.lot=l.lot
                    WHERE json_extract(l.value,'$.url') IN (SELECT url FROM sources) ORDER BY l.lot""",
                   (json.dumps(list(selected)),json.dumps(list(urls)))).fetchall()
    listings=[(row,json.loads(row['value'])) for row in rows]
    all_items=[item for _,item in listings]+candidates
    keys={identity(item) for item in all_items}
    metadata={'family-category-owner:'+row['family'] for row in rows}
    for item in all_items:
        url=item['url']
        source=item.get('source_url') or url.rsplit('/',1)[0]
        metadata.update((review_media.key(item),'feed:latest:'+digest(source,url),
                         'shared-gallery-owner:'+digest(url),'photo-assignment:'+item.get('lot',''),
                         'edition:ambiguous:'+item.get('key','')))
    metadata.update('nsfw:'+prefix+key for key in keys
                    for prefix in ('feedback:','conflict:','veto:','model-feedback:','review:'))
    meta=dict(c.execute("SELECT key,value FROM metadata WHERE key IN (SELECT value FROM json_each(?))",
                        (json.dumps(list(metadata)),)))
    by_key=defaultdict(list)
    for row in c.execute("""SELECT value FROM records WHERE kind=?
                            AND json_extract(value,'$.key') IN (SELECT value FROM json_each(?)) ORDER BY id""",
                         (REVIEW_KIND,json.dumps(list(keys)))):
        by_key[json.loads(row[0])['key']].append(row[0])
    by_source=defaultdict(list)
    by_family=defaultdict(list)
    by_identity=defaultdict(set)
    memberships={}

    def evidence(item, files=()):
        key=identity(item)
        url=item['url']
        source=item.get('source_url') or url.rsplit('/',1)[0]
        media=review_media.key(item)
        names=[*files,*(item.get('gallery_cache') or {}).values(),*json.loads(meta.get(media,'{}')).get('files',[])]
        revisions=[]
        for name in names:
            path=folder/'media'/Path(name).name
            try:
                stat=path.stat()
                revisions.append((name,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns,name in promotional))
            except OSError:
                revisions.append((name,None))
        answer=[meta.get('nsfw:'+prefix+key) for prefix in ('feedback:','conflict:','veto:','model-feedback:','review:')]
        return digest(s.dump(item),revisions,answer,by_key[key],meta.get(media),
                      meta.get('feed:latest:'+digest(source,url)),meta.get('shared-gallery-owner:'+digest(url)),
                      meta.get('photo-assignment:'+item.get('lot','')),meta.get('edition:ambiguous:'+item.get('key','')))

    for row,item in listings:
        family=row['family']
        memberships[item['lot']]=family
        by_identity[identity(item)].add(family)
        by_source[item['url']].append(digest(family,row['variant'],evidence(item,json.loads(row['files'] or '[]'))))
        by_family[family].append(item['url'])
    versions={family:digest(family,meta.get('family-category-owner:'+family),
                            *[by_source[url] for url in sorted(set(urls))])
              for family,urls in by_family.items()}
    if reviews is None:
        return {lot:digest(lot,versions[memberships[lot]]) for lot in lots if lot in memberships}
    result={}
    for row in targets:
        items=row.get('items') or [row['item']]
        related=sorted(by_identity[row['key']])
        result[row['id']]=digest(row['id'],s.dump(row),*[versions[f] for f in related],
                                *[digest(evidence(item),by_source[item['url']]) for item in items])
    return result


def _check_age(c,row,reason):
    items=[row['item'],*row.get('items',[])]
    key=row['key']
    feedback=s.meta(c,'nsfw:feedback:'+key,{})
    texts=[reason,row.get('reason'),feedback.get('reason'),s.meta(c,'nsfw:veto:'+key)]
    for item in items:
        texts.extend([item.get('nsfw_reason'),item.get('evidence')])
    if any(explicit_age_conflict({'nsfw_reason':text}) for text in texts):
        raise ValueError('Есть указание на несовершеннолетний возраст. Сохранена прежняя сверка.')


def decide_family(c,lot,decision,reason):
    import family_category
    if decision not in ('adult','excluded'):raise ValueError('Неизвестное решение')
    found=c.execute("""SELECT l.value,m.family FROM listings l JOIN family_members m ON m.edition=l.edition
                       WHERE l.lot=?""",(lot,)).fetchone()
    if not found:raise LookupError()
    item=json.loads(found['value'])
    family=found['family']
    snapshot=family_category.snapshot(c,family)
    if not any(p['lot']==lot for p in snapshot) or any(p['protected'] for p in snapshot):
        raise ValueError('Состав или привязка фотографий требует проверки.')
    if s.meta(c,'family-category-owner:'+family):
        raise ValueError('Для выпуска уже есть решение владельца. Требуется сверка.')
    keys=set()
    for proof in snapshot:
        candidate=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(proof['lot'],)).fetchone()[0])
        key=identity(candidate)
        keys.add(key)
        _check_age(c,dict(key=key,item=candidate),reason)
        feedback=s.meta(c,'nsfw:feedback:'+key,{})
        if feedback and (feedback.get('decision')!=decision or feedback.get('scope')!='family'):
            raise ValueError('Решение конфликтует с предыдущим ответом. Требуется сверка.')
    reviews=[]
    for row in s.rows(c,REVIEW_KIND):
        if row['key'] in keys:
            _check_age(c,row,reason)
            if row['state']=='pending':reviews.append(row)
    label=reason.strip() or (OWNER_CATEGORY_REASON if decision=='adult' else OWNER_EXCLUSION_REASON)
    s.remember(c,'nsfw:feedback:'+identity(item),dict(decision=decision,reason=label,at=now(),
               scope='family',catalog_snapshot=snapshot))
    current=family_category.project(c,family_ids={family})
    if not current or set(current.values())!={decision}:
        raise ValueError('Решение конфликтует с составом или предыдущей сверкой выпуска.')
    for row in reviews:
        s.save(c,REVIEW_KIND,dict(row,state='resolved',decision_origin='owner-family',updated=now()))
    return dict(ok=True,state=decision,scope='family')


def decide(c,number,decision,reason,*,source_rule=False,model_batch=None,listing_lot=None):
    if decision not in ('adult','excluded'):raise ValueError('Неизвестное решение')
    row=s.get(c,REVIEW_KIND,number)
    if not row:raise LookupError()
    _check_age(c,row,reason)
    if source_rule and (decision!='adult' or s.meta(c,SOURCE_RULE_KEY,{}).get('approved') is not True or not source_review_eligible(c,row)):
        raise ValueError('Карточка не соответствует подтверждённому правилу источника.')
    model_approval=s.meta(c,'nsfw:model-batch-approved:'+model_batch,{}) if model_batch else {}
    if model_batch and (source_rule or not model_review_eligible(c,row) or model_approval.get('decisions',{}).get(str(number))!=decision):
        raise ValueError('Карточка не входит в подтверждённый пакет автоматической сверки.')
    import feed_composition
    deferred=feed_composition.deferred(c,row,correction=listing_lot is not None)
    if deferred and row['state']!='pending' and listing_lot is None:
        if row['state']!=decision:
            raise ValueError('Категория уже подтверждена. Обновите карточку.')
        return dict(ok=True,id=number,state=decision,shadow=[])
    item=dict(row['item'])
    matches=[json.loads(r[0]) for r in c.execute('SELECT value FROM listings') if identity(json.loads(r[0]))==row['key']]
    for candidate in matches:
        _check_age(c,dict(key=row['key'],item=candidate),reason)
    variant_scope=None
    if not source_rule and not model_batch and matches:
        import families
        import family_category
        memberships=[families.membership(c,d['key']) for d in matches if sale_policy.supported(d)]
        scopes={(m['family'],m['variant']) for m in memberships}
        if len(scopes)>1:
            raise ValueError('Предложения относятся к разным комплектациям. Нужна отдельная сверка.')
        if scopes:
            variant_scope=next(iter(scopes))
            family=variant_scope[0]
            siblings=c.execute('''SELECT l.value FROM listings l JOIN family_members m ON m.edition=l.edition
                                  WHERE m.family=?''',(family,))
            if (s.meta(c,'family-category-owner:'+family) or
                    any(s.meta(c,'nsfw:feedback:'+identity(json.loads(r[0])),{}).get('scope')=='family'
                        for r in siblings)):
                raise ValueError('У выпуска есть прежнее решение. Проверьте категорию всей карточки.')
    if row['state']=='bulk_excluded' or sale_policy.bulk_excluded_item(c,item):
        raise ValueError('Фотографии этой позиции не привязаны к отдельной фигурке. Категория не изменена.')
    if row['state']=='non_sale' or not sale_policy.supported(item):
        raise ValueError('Продажа этой фигурки не подтверждена. Категория не изменена.')
    if decision=='adult' and (item.get('nsfw_status')=='excluded' or s.meta(c,'nsfw:veto:'+row['key'])):
        raise ValueError('Позиция исключена по возрасту или содержанию.')
    label=reason.strip()[:500] or (OWNER_CATEGORY_REASON if decision=='adult' else OWNER_EXCLUSION_REASON)
    shadow=[]
    signatures=set()
    if source_rule:
        label=SOURCE_RULE_REASON
        s.remember(c,'nsfw:source-rule:'+row['key'],dict(at=now(),sources=sorted({candidate['url'] for candidate in row.get('items',[item]) if source_default(candidate)})))
    elif model_batch:
        label=MODEL_RULE_REASON
        media={}
        for candidate in row.get('items',[item]):
            if not sale_policy.supported(candidate):continue
            old=existing_offer(c,candidate)
            for offer in (candidate,old):
                if not offer:continue
                signature=model_signature(c,offer)
                proof=_model_media(c,offer)
                if proof is None or (signature in media and media[signature]!=proof):
                    raise ValueError('Оригиналы или привязки фотографий изменились.')
                signatures.add(signature)
                media[signature]=proof
        s.remember(c,'nsfw:model-feedback:'+row['key'],dict(decision=decision,batch=model_batch,at=now(),signatures=sorted(signatures),media=media))
    else:
        import nsfw_shadow
        shadow=nsfw_shadow.record_owner_decision(c,row,decision)
        s.remember(c,'nsfw:feedback:'+row['key'],dict(decision=decision,reason=label,at=now()))
    s.remember(c,'nsfw:conflict:'+row['key'],False)
    origin='source-rule' if source_rule else 'model-rule' if model_batch else 'owner'
    s.save(c,REVIEW_KIND,dict(row,state=decision,reason=label,decision_origin=origin,updated=now()))
    item.update(nsfw=decision=='adult',nsfw_status=decision,nsfw_reason=label)
    item=apply_feedback(c,item)
    from domain import score,accepts
    interests=[q for q in s.rows(c,'interests') if q['kind']=='NSFW' and not q.get('paused')]
    # Existing sellers retain their own current price, lot, gallery and identity.
    for d in matches:
        if not sale_policy.supported(d):continue
        entry=deferred.get(d['url'])
        if entry is not None and entry.get('existing')!=d['lot'] and d['lot']!=listing_lot:continue
        if source_rule and (not source_default(d) or d.get('nsfw_status')=='excluded'):continue
        if model_batch and (model_signature(c,d) not in signatures or d.get('nsfw_status')=='excluded'):continue
        d.update(nsfw=item['nsfw'],nsfw_status=item['nsfw_status'],nsfw_reason=label)
        c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(d),d['lot']))
        for q in interests:
            rank=score(q,d)
            if rank and accepts(q,d) and s.within(q,d):
                if entry is not None and entry.get('post',{}).get('targets',{}).get(str(q['id']))!=q['revision']:continue
                s.remember_interest(c,q,d,rank,local=True)
            else:
                c.execute('DELETE FROM matches WHERE lot=? AND interest=?',(d['lot'],q['id']))
                c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND interest=? AND status='Ожидает'",(d['lot'],q['id']))
    if decision=='adult':
        import stores
        for candidate in row.get('items',[row['item']]):
            if candidate['url'] in deferred:continue
            if source_rule and not source_default(candidate):continue
            if existing_offer(c,candidate):continue
            candidate=apply_feedback(c,dict(candidate,nsfw=True,nsfw_status='adult',nsfw_reason=label))
            for q in interests:s.transfer(c,'interests',q,[stores.prepare(candidate,s.rows(c,'shops'))],live=False)
    if source_rule:
        candidates=row.get('items',[row['item']]);ordinary=[candidate for candidate in candidates if not source_default(candidate)]
        if ordinary:
            s.save(c,REVIEW_KIND,dict(row,state='pending',item=ordinary[-1],items=ordinary,
                   source_classified_items=[candidate for candidate in candidates if source_default(candidate)],updated=now()))
    if model_batch:
        remaining=dict(model_approval['decisions']);remaining.pop(str(number))
        s.remember(c,'nsfw:model-batch-approved:'+model_batch,dict(model_approval,decisions=remaining))
    if variant_scope:
        family,variant=variant_scope
        snapshot=[p for p in family_category.snapshot(c,family) if p['variant']==variant]
        if not snapshot or any(p['protected'] for p in snapshot):
            raise ValueError('Состав или привязка фотографий требует проверки.')
        key='nsfw:feedback:'+row['key']
        s.remember(c,key,dict(s.meta(c,key),scope='variant',catalog_snapshot=snapshot))
    for candidate in row.get('items',[row['item']]):
        entry=deferred.get(candidate['url'])
        if entry and not entry.get('existing') and (not source_rule or source_default(candidate)):
            feed_composition.restore(c, candidate, entry, decision, label)
    import reposts
    approved=[d for d in row.get('items',[row['item']]) if not source_rule or source_default(d)]
    reposts.on_decision(c,dict(row,items=approved,reason=label),decision)
    return dict(ok=True,id=number,state=decision,shadow=shadow)


def decide_listing(c,lot,decision,reason):
    found=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
    if not found:raise LookupError()
    item=json.loads(found[0]);key=identity(item)
    _check_age(c,dict(key=key,item=item),reason)
    if not sale_policy.supported(item):raise ValueError('Продажа этой фигурки не подтверждена.')
    number=s.meta(c,'nsfw:review:'+key)
    if not number:
        number=s.save(c,REVIEW_KIND,dict(key=key,state='pending',item=item,updated=now()))
        s.remember(c,'nsfw:review:'+key,number)
    else:
        previous=s.get(c,REVIEW_KIND,number)
        _check_age(c,previous,reason)
        if previous['state'] in ('non_sale','bulk_excluded'):
            s.save(c,REVIEW_KIND,dict(previous,state='pending',item=item,items=[item],updated=now()))
        elif previous['item'].get('nsfw_status')!='excluded':
            s.save(c,REVIEW_KIND,dict(previous,item=item,updated=now()))
    return decide(c,number,decision,reason,listing_lot=lot)
