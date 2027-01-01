"""Presentation of owner-confirmed repeated quotes. All source lots remain in the journal."""
import json
from collections import defaultdict

from domain import digest, dispatch_origin


def quote_signature(item):
    fields=('url','lot','key','shop_id','name','variant','scale','height_cm','source_fingerprint',
            'condition','defects','currency','price','deposit','status','date','expected_by',
            'preorder_bonus','rate','fee','shipping','total','total_range','gallery_urls','photos',
            'gallery_cache','photo_scope','shared_photos','source_photo_count','availability','production','days',
            'deadline','released_on','raw_costs','costs','jan','evidence','vendor')
    data={key:item.get(key) for key in fields}
    return digest(json.dumps(data,sort_keys=True,ensure_ascii=False),dispatch_origin(item))


def _attach(primary,items):
    for d in items:
        if d is primary:continue
        d['repeated_offer_of']=primary['lot']
        source={key:d.get(key) for key in ('url','vendor','dispatch_label','lot','name','history','history_count')}
        primary.setdefault('repeated_sources',[]).append(source)


def _choice_snapshot(items):
    return {d['lot']:[d['variant_id'],d.get('variant_label'),d.get('family_nsfw_status'),quote_signature(d)]
            for d in items}


def remember_shared_offer(c,groups,lot,case_ids,label):
    """One seller quote covers all reviewed options. Keep one physical listing."""
    from storage import remember
    offers={d['lot']:d for group in groups for d in group['offers']}
    shared=offers[lot]
    family=shared['family_id']
    items=[d for d in offers.values() if d['family_id']==family]
    variants={d['variant_id'] for d in items if d['lot']!=lot}
    if (len(variants)!=2 or shared['variant_id'] not in variants or not label or not case_ids
            or not shared.get('shop_id') or not shared.get('price') or shared.get('repeated_offer_of')
            or shared.get('photo_scope')=='assigned'
            or any(not d.get('variant_label') or not d.get('photos')
                   or d.get('family_nsfw_status') not in ('adult','excluded') for d in items)):
        raise ValueError('Нужны подтверждённые варианты и полное предложение продавца')
    remember(c,'owner-shared-quote:'+lot,dict(family=family,lot=lot,variants=sorted(variants),
             label=label,cases=sorted(case_ids),snapshot=_choice_snapshot(items)))


def _annotate_choices(c,offers):
    for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'owner-shared-quote:%'"):
        record=json.loads(row[0])
        shared=offers.get(record['lot'])
        if not shared or shared['family_id']!=record['family'] or shared.get('confirmed_quote_member'):continue
        items=[d for d in offers.values() if d['family_id']==record['family']]
        if _choice_snapshot(items)!=record['snapshot']:continue
        shared.update(shared_variant_ids=record['variants'],shared_choice_label=record['label'])


def reviewed_choice_cases(c,case_ids):
    from storage import library
    closed=set()
    for row in c.execute("SELECT value FROM metadata WHERE key GLOB 'owner-shared-quote:*'"):
        record=json.loads(row[0])
        relevant=case_ids.intersection(record['cases'])
        if not relevant:continue
        groups=library(c,family_ids={record['family']})
        if any(d['lot']==record['lot'] and d.get('shared_variant_ids') for g in groups for d in g['offers']):
            closed.update(relevant)
    return closed


def _reviewed_reparse(c,items):
    """Show the detailed quote only for a directly reviewed, verified reimport."""
    if len(items)!=2:return
    old,new=sorted(items,key=lambda d:d.get('source_photo_count') or 0)
    if (old.get('source_photo_count')!=0 or not new.get('source_photo_count')
            or not old.get('key') or not new.get('key') or old['key']==new['key']
            or not old.get('source_fingerprint') or old['source_fingerprint']!=new.get('source_fingerprint')
            or not new.get('price') or not new.get('currency')
            or any(d.get(k) for d in items for k in ('identity_ambiguous','source_superseded',
                  'shared_photos','source_replaced','photo_scope','source_disabled'))
            or any(old.get(k)!=new.get(k) for k in ('raw_costs','availability'))):return
    from storage import meta
    import review_media
    album=meta(c,'review-original-album:'+digest(new['url']),{})
    if (album.get('only_price')!=new['price'] or new['currency']!='RUB'
            or album.get('fingerprint')!=new['source_fingerprint']
            or not album.get('version') or album['version']!=review_media.feed_version(c,new)
            or len(new['photos'])!=new['source_photo_count']
            or sorted(f.removeprefix('/api/media/') for f in new['photos'])!=album.get('files')):return
    try:_validate([new,old])
    except ValueError:return
    keys=sorted([old['key'],new['key']])
    if not c.execute("SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=? AND decision='same'",keys).fetchone():return
    if not c.execute("PRAGMA table_info(duplicate_review_derived)").fetchone():return
    if not c.execute("""SELECT 1 FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d USING(case_id)
                       WHERE d.case_id IS NULL AND a.status='applied' AND a.decision='same'
                         AND json(a.keys_json) IN (json_array(?,?),json_array(?,?)) LIMIT 1""",
                     keys+keys[::-1]).fetchone():return
    return new


def annotate_repeats(c,groups):
    offers={d['lot']:d for group in groups for d in group['offers']}
    import same_post_quotes
    for proof in same_post_quotes.current(c):
        if not offers.keys() >= set(proof['lots']):
            continue
        members = [offers[lot] for lot in proof['lots']]
        primary = offers[proof['primary']]
        if not primary.get('photos') and any(d.get('photos') for d in members):
            continue
        if not primary.get('photos'):
            primary['publication_photos'] = ['/api/media/'+n for n in proof['files']]
        for item in members:
            item['confirmed_quote_member'] = True
        _attach(primary, members)
    for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'owner-quote-group:%'"):
        record=json.loads(row[0])
        for lot in record['quotes']:
            if lot in offers:offers[lot]['confirmed_quote_member']=True
        primary=offers.get(record['primary'])
        if not primary or not primary.get('shop_id'):continue
        members=[offers.get(lot) for lot in record['quotes']]
        if any(not d or (d['family_id'],d['variant_id'],d.get('shop_id'))!=
               (primary['family_id'],primary['variant_id'],primary['shop_id']) or
               quote_signature(d)!=record['quotes'][d['lot']] for d in members):continue
        _attach(primary,members)
    # A verified option may be imported more than once under slightly different headings.
    by_post=defaultdict(list)
    for d in offers.values():
        if not d.get('shop_id'):continue
        by_post[d['family_id'],d['variant_id'],d['url']].append(d)
    for items in by_post.values():
        if len(items)<2 or any(d.get('confirmed_quote_member') for d in items):continue
        primary=_reviewed_reparse(c,items)
        if primary:
            for d in items:d['confirmed_quote_member']=True
            _attach(primary,items)
            continue
        if not all(d.get('variant_label') and d.get('family_nsfw_status') in ('adult','excluded') for d in items):continue
        for d in items:d['confirmed_quote_member']=True
        if not all(d.get('source_fingerprint') and d.get('price') for d in items):continue
        if len({(d['source_fingerprint'],d['variant_label'],d['family_nsfw_status']) for d in items})!=1:continue
        if any(d.get('identity_ambiguous') or d.get('source_superseded') or d.get('shared_photos') for d in items):continue
        if any(d.get('source_photo_count')!=len(d['photos']) or not d['photos'] for d in items):continue
        first=items[0]
        if any(any(d.get(k)!=first.get(k) for k in ('condition','production','expected_by','deadline',
                'fee','shipping','rate','total','total_range','height_cm','scale','defects','date','jan',
                'released_on','days','costs','raw_costs','availability','photo_scope'))
                or dispatch_origin(d)!=dispatch_origin(first) for d in items):continue
        try:_validate(items)
        except ValueError:continue
        _attach(max(items,key=lambda d:(len(d.get('variant') or ''),d['lot'])),items)
    _annotate_choices(c,offers)


def _validate(items):
    if len(items)<2 or len({d['lot'] for d in items})!=len(items):
        raise ValueError('Повторяются идентификаторы предложений')
    if not items[0].get('shop_id') or len({(d['family_id'],d['variant_id'],d['shop_id'],d['currency'],
            d['price'],d.get('deposit'),d.get('preorder_bonus'),d['status']) for d in items})!=1:
        raise ValueError('Условия повторных предложений различаются')
    for field in ('condition','expected_by','date','scale','height_cm','defects','shipping','fee',
                  'rate','total','total_range','deadline','released_on','days','production','jan','costs'):
        known=[d.get(field) for d in items if d.get(field) not in ('',None,'unknown')]
        if field=='height_cm' and items[0].get(field) is None and len({d['url'] for d in items})==1:
            if len(set(known))<=1:continue
        if any(value!=items[0].get(field) for value in known):
            raise ValueError('Различаются сведения о предложении')
    if len({d['url'] for d in items})>1 and any(d.get(field)!=items[0].get(field)
            for d in items for field in ('fee','shipping','rate','total','total_range','deadline','expected_by')):
        raise ValueError('Различаются условия повторных публикаций')
    def gallery(d):
        # Specific photo assignments belong to the variant, even when the source quote repeats.
        return tuple(sorted(d.get('shared_photos') or d['photos']))
    if len({gallery(d) for d in items})!=1 or not gallery(items[0]):
        raise ValueError('Различаются фотографии предложений')
    if len({d['url'] for d in items})>1 and any(d.get('shared_photos') for d in items):
        raise ValueError('Раздельные привязки фотографий требуют проверки')
    if any(dispatch_origin(d) and dispatch_origin(d)!=dispatch_origin(items[0]) for d in items):
        raise ValueError('Различаются направления отправки')
    if len({d['url'] for d in items})>1 and (not dispatch_origin(items[0]) or
                                            len({dispatch_origin(d) for d in items})!=1):
        raise ValueError('Не подтверждена отправка из одной страны')


def remember_repeats(c,groups,primary,other):
    from storage import remember
    offers={d['lot']:d for group in groups for d in group['offers']}
    items=[offers[lot] for lot in (primary,*other)]
    if any(d.get('shared_variant_ids') for d in items):
        raise ValueError('Общее предложение требует отдельной сверки')
    for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'owner-quote-group:%'"):
        if set(json.loads(row[0])['quotes']).intersection(d['lot'] for d in items):
            raise ValueError('Предложение уже входит в подтверждённую группу')
    _validate(items)
    remember(c,'owner-quote-group:'+primary,dict(primary=primary,
              quotes={d['lot']:quote_signature(d) for d in items}))
