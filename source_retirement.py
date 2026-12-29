"""Retire the YumeGram web channel while retaining historical listings and prices."""
import json
from uuid import uuid4

import family_category
import nsfw_policy
import sale_policy
import storage as s
from domain import now


def disable_yumegram_website(c):
    """Run under the caller's write transaction. Keep seller history for audit."""
    if not c.in_transaction:
        raise ValueError('Требуется транзакция')
    if s.meta(c,'sources:yumegram-website-disabled'):
        return s.meta(c,'sources:yumegram-website-report')
    s.remember(c,'sources:yumegram-website-disabled',True)
    for shop in s.rows(c,'shops'):
        enabled=[src for src in shop['sources'] if not sale_policy.yumegram_site(src['url'])]
        if len(enabled)==len(shop['sources']):continue
        s.remember(c,'retired-web-shop:'+str(shop['id']),shop)
        s.save(c,'shops',dict(shop,sources=enabled,revision=uuid4().hex,
                              tariffs=[t for t in shop.get('tariffs',[]) if not sale_policy.yumegram_site(t['source'])]))
    hidden=set()
    for row in c.execute('SELECT lot,value FROM listings').fetchall():
        item=json.loads(row['value'])
        if not sale_policy.yumegram_site(item['url']):continue
        hidden.add(row['lot'])
        item['source_disabled']=True
        c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(item),row['lot']))
        s.refresh_listing_links(c,item)
        c.execute("UPDATE notices SET status='Отменено' WHERE lot=? AND status IN ('Подготовка альбома','Нужна привязка')",(row['lot'],))
    reviews=0
    for row in s.rows(c,nsfw_policy.REVIEW_KIND):
        candidates=row.get('items',[row['item']])
        keep=[i for i in candidates if not sale_policy.yumegram_site(i['url'])]
        if len(keep)==len(candidates) and not sale_policy.yumegram_site(row['item']['url']):continue
        if (candidates and row['item'] not in keep and row['state'] not in ('non_sale','bulk_excluded','duplicate')
                and not sale_policy.yumegram_site(row['item']['url']) and sale_policy.supported(row['item'])):
            keep.append(row['item'])
        reviews+=1
        s.remember(c,'retired-web-review:'+str(row['id']),row)
        row['items']=keep
        if keep:
            if row['item'] not in keep:row['item']=keep[0]
        else:
            row.update(item=dict(row['item'],source_disabled=True),state='source_disabled')
        s.save(c,nsfw_policy.REVIEW_KIND,dict(row,updated=now()))
    for search in s.rows(c,'searches'):
        results=search.get('results',[])
        active=[item for item in results if not sale_policy.yumegram_site(item['url'])]
        if len(results)!=len(active):
            s.remember(c,'retired-web-search:'+str(search['id']),results)
            s.save(c,'searches',dict(search,results=active))
    # Only rebind a signed decision to an exact subset of the reviewed evidence.
    inventory=None
    retained=0
    for key,value in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'family-category-owner:%'").fetchall():
        owner=json.loads(value)
        proof=owner.get('catalog_snapshot',[])
        if not any(r['lot'] in hidden for r in proof):continue
        family=key.split(':',1)[1]
        s.remember(c,'retired-web-owner:'+family,owner)
        if inventory is None:inventory=family_category._source_inventory(c)
        current=family_category._current(c,family,inventory)
        remaining=[r for r in proof if r['lot'] not in hidden]
        updated=dict(owner,combined_gallery=True,**family_category._evidence(current))
        updated.setdefault('supplemental_reviews',[])
        if remaining and remaining==[r for _,r in current] and family_category._matches_evidence(c,updated,current):
            s.remember(c,key,dict(updated,catalog_snapshot=remaining))
            retained+=1
    report=dict(offers=len(hidden),reviews=reviews,retained=retained)
    s.remember(c,'sources:yumegram-website-report',report)
    return report
