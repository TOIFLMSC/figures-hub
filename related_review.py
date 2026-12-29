"""Resolve whole commercial components using existing transactional proofs.

The graph decides what to inspect together. It never provides merge evidence.
"""
from collections import Counter, defaultdict
from itertools import combinations
import json

import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import review_priority
import identity_merge
import shared_gallery_resolution as shared
import storage
from domain import dispatch_origin, now, preorder_bonus


def components(specs, membership):
    by_family=defaultdict(set)
    edges={}
    members=defaultdict(set)
    for key,family in membership.items():members[family].add(key)
    for spec in specs:
        refs={membership[key] for key in spec['keys'] if key in membership}
        edges[spec['id']]=refs
        for family in refs:by_family[family].add(spec['id'])
    unseen=set(edges)
    while unseen:
        stack=[min(unseen)];families=set();ids=set()
        while stack:
            cid=stack.pop()
            if cid not in unseen:continue
            unseen.remove(cid);ids.add(cid)
            for family in edges[cid]-families:
                families.add(family);stack.extend(by_family[family]-ids)
        yield sorted(ids),sorted(families),sorted(k for f in families for k in members[f])


def offer(d,files):
    terms={k:d.get(k) for k in ('lot','url','vendor','shop_id','name','variant','character','maker','scale',
                                'height_cm','price','deposit','currency','status','source_fingerprint','source_photo_count')}
    return dict(terms,origin=dispatch_origin(d),bonus=preorder_bonus(d),files=sorted(set(files)))


def structure(members):
    """Only two closed-world proofs. Complete postings, never a subset or a chain."""
    by_family=defaultdict(list)
    for g in members:
        if len(g.offers)!=1:return None
        by_family[g.family].append(g.offers[0])
    if len(by_family)==3 and len(members)==3:
        items=[g.offers[0] for g in members]
        if len({d['url'] for d in items})==1 and (shared.coded_article_set(items) or
                shared.complete_character_set(items) and shared.verified_source_options(items)):
            return 'set',[[g.key] for g in members]
    if len(by_family)==2 and len(members)==6:
        partition=pilot.repost_partition(*by_family.values())
        if partition:return 'repost',partition


def retired_members(c,missing):
    """Only explicitly retired channels may be omitted from commercial matching."""
    import sale_policy
    if not missing:return {}
    by_key=defaultdict(list)
    for key,value in c.execute('SELECT edition,value FROM listings WHERE edition IN (SELECT value FROM json_each(?)) ORDER BY lot',
                               (json.dumps(sorted(missing)),)):
        by_key[key].append(json.loads(value))
    return {k:pilot.pilot_signature(rows) for k,rows in by_key.items()
            if all(d.get('source_disabled') is True and sale_policy.source_disabled(c,d['url']) for d in rows)}


def scan(c,manifest,groups):
    from nightly_review import reserved
    archived=queue.archived_cases(c,manifest['cases'])
    status=dict(c.execute('SELECT case_id,status FROM duplicate_review_answers'))
    specs={s['id']:s for s in manifest['cases'] if s['kind']!='nsfw' and s['id'] not in archived
           and status.get(s['id'])!='applied'}
    membership=dict(c.execute('SELECT edition,family FROM family_members'))
    retired=retired_members(c,membership.keys()-groups.keys())
    active,_,pairs=reserved(c)
    unpublished=queue.unpublished_identity_replacements(c,{s['id'] for s in manifest['cases']})
    priorities=review_priority.ranks(c)
    ordered=sorted(components(specs.values(),membership),key=lambda component:review_priority.rank(priorities,component[2]))
    for ids,families,keys in ordered:
        item=dict(cases=ids,families=families,keys=keys)
        hidden={k:retired[k] for k in keys if k in retired}
        if hidden:item['retired']=hidden
        commercial=[k for k in keys if k not in hidden]
        if any(cid in status for cid in ids):reason='saved-answer'
        elif active.intersection(ids) or any(pair in pairs for pair in combinations(keys,2)):reason='control'
        elif (not set(commercial)<=groups.keys() or any(len(specs[cid]['keys'])!=2 or
                not set(specs[cid]['keys'])<=set(commercial) for cid in ids)):reason='incomplete'
        elif unpublished.intersection(ids) or any(pilot.protected_model(c,groups[k]) for k in commercial):reason='protected'
        elif hidden:reason='investigate'
        elif len(ids)==1 and len(keys)==2:reason='independent'
        else:
            action=structure([groups[k] for k in keys])
            if action:
                reason,partition=action
                item['partition']=partition
            else:reason='investigate'
        yield dict(item,state=reason)


def snapshot(c,keys):
    return [tuple(r) for r in c.execute('''SELECT l.edition,l.lot,l.value,a.files FROM listings l
        LEFT JOIN albums a ON a.lot=l.lot WHERE l.edition IN (SELECT value FROM json_each(?)) ORDER BY l.lot''',
        (json.dumps(keys),))]


def apply(c,review,job,groups):
    from nightly_review import owner_anchors
    keys=job['keys'];members=[groups[k] for k in keys]
    if not identity_merge.snapshot_unchanged(c,groups,members):raise ValueError('Изменились предложения.')
    before=snapshot(c,keys);anchors=owner_anchors(c)
    if len(before)!=len(keys):raise ValueError('Изменилось число предложений.')
    if job['state']=='set':
        closed=review.apply_explicit_set(c,members[0].offers[0]['url'])
    elif job['state']=='repost':
        first,second=job['families']
        if storage.meta(c,'family-category-owner:'+second):first,second=second,first
        closed=review.apply_repost(c,first,second)
    else:raise ValueError('Нет доказательства совместимости.')
    after={r[0]:(r[1],r[2]) for r in c.execute('SELECT edition,family,variant FROM family_members') if r[0] in keys}
    if (set(closed)!=set(job['cases']) or snapshot(c,keys)!=before or anchors!=owner_anchors(c)
            or set(after)!=set(keys) or len({f for f,v in after.values()})!=1
            or {frozenset(k for k in keys if after[k]==v) for v in after.values()}!=
               {frozenset(part) for part in job['partition']}):
        raise ValueError('Не совпали комплектации, предложения, фотографии или ответы.')
    return closed


def reconcile(data,manifest,groups):
    import nightly_review as nightly
    from duplicate_review_live import Review
    with nightly.reader(data) as c:
        c.execute('BEGIN')
        jobs=list(scan(c,manifest,groups))
    changed=[];review=None
    for job in jobs:
        if 'partition' not in job:continue
        if review is None:review=Review(data/'personal.sqlite',manifest)
        try:
            with storage.db(review.database) as c:
                current=next((j for j in scan(c,manifest,groups) if j['cases']==job['cases']),None)
                if current!=job:raise ValueError('Изменилось связанное сравнение.')
                closed=apply(c,review,job,groups)
                if nightly.read_json(data/'duplicate-review-current.json')!=manifest:
                    raise ValueError('Очередь изменилась во время проверки.')
            changed.extend(closed);job['state']='applied'
        except ValueError as exc:
            job.update(state='deferred',reason=str(exc))
    evidence={k:dict(family=g.family,variant=g.variant,
                offers=[offer(d,g.media_state[d['lot']][0]) for d in g.offers])
              for k in sorted({k for j in jobs for k in j['keys']}) if (g:=groups.get(k))}
    result=dict(captured=now(),states=dict(Counter(j['state'] for j in jobs)),closed=changed,
                groups=jobs,editions=evidence)
    queue.replace_report(data/'nsfw-vision'/'related-review-plan.json',json.dumps(result,ensure_ascii=False))
    return changed
