"""Cross-source whole-component proof. Sol can veto, never authorise by itself."""
from itertools import combinations
from collections import defaultdict
import json
import math
import albums
import comparison_advice as advice
import edition_checks
import families
import identity_merge as identity
import related_review as related
import storage
import batch_review as batch
import nsfw_policy


def partition(keys,rows,options):
    by_option=defaultdict(list)
    if len(options)!=sum(len(row['offers']) for row in rows):return
    offset=0
    for key,row in zip(keys,rows,strict=True):
        end=offset+len(row['offers'])
        labels=set(options[offset:end])
        if len(labels)!=1:return
        by_option[labels.pop()].append(key)
        offset=end
    return list(by_option.values())


def extend(parts,historical,membership):
    """Carry retired siblings only with their previously recorded variant."""
    result=[list(part) for part in parts]
    for key in historical:
        targets=[part for part in result if any(membership[k]==membership[key] for k in part)]
        if len(targets)!=1:return
        targets[0].append(key)
    return result


def local_support(row,decision):
    scores=row.get('predictions',[])
    return (row.get('stable') and not any(row.get(k) for k in ('owner_feedback','protected','mixed','existing'))
            and row.get('case_size')==2 and len(scores)==2 and {v['model'] for v in scores}=={'logistic','forest'}
            and all(v['decision']==decision and math.isfinite(v['confidence']) and .8<=v['confidence']<=1 for v in scores))


def evidence(groups,keys):
    return [dict(family=g.family,variant=g.variant,
                 offers=[related.offer(d,g.media_state[d['lot']][0]) for d in g.offers])
            for g in (groups[k] for k in keys)]


def plain_title(left,right):
    # Only remove known catalogue boilerplate. Keep all sculpt/edition qualifiers.
    import re
    from domain import norm
    def clean(d):
        title=re.sub(r'(?i)^(?:предзаказ открыт|статуя|фигурка)\s+','',d['name'])
        title=norm(re.sub(r'(?<!\d)1[:/]\d+\b','',title))
        for key in ('maker','franchise'):
            term=norm(d.get(key) or '')
            if term:title=re.sub(r'\b(?:от )?'+re.escape(term)+r'\b','',title).strip()
        return norm(title)
    return bool(clean(left) and clean(left)==clean(right))


def _compatible_partition(groups, parts):
    """A mixed component must independently identify every paid option."""
    offers = [d for part in parts for key in part for d in groups[key].offers]
    if not any(edition_checks.category_differs(offers[0], d) for d in offers[1:]):
        return True
    if len(parts) > 1:
        signatures = {families.descriptor(d)[0] for d in offers}
        if len(signatures) != 1 or None in signatures or not all(d.get('variant') for d in offers):
            return False
        codes = [{families.option(d) for key in part for d in groups[key].offers} for part in parts]
        if any(len(code) != 1 or not next(iter(code)) for code in codes):
            return False
        if len(set.union(*codes)) != len(parts):
            return False
    for part in parts:
        rows = [d for key in part for d in groups[key].offers]
        if not all(edition_checks.same_variant(a,b) for a,b in combinations(rows,2)):
            return False
    return True


def propose(data,job,groups,forecasts):
    if job['state'] not in ('investigate','independent'):return
    hidden=job.get('retired',{})
    keys=[k for k in job['keys'] if k not in hidden]
    rows=evidence(groups,keys)
    offers=[o for row in rows for o in row['offers']]
    if len(keys)<2 or not offers:return
    key=advice.advice_key(advice.brief(offers),[job['keys'],rows])
    result=advice.read(data/'nsfw-vision'/'comparison-advice'/(key+'.json'))
    if result.get('state')!='done' or result.get('model')!=advice.MODEL:return
    answer=result['answer']
    if answer['verdict'] not in ('single','family'):return
    parts=partition(keys,rows,answer['options'])
    if not parts:return
    slot={k:i for i,part in enumerate(parts) for k in part}
    for cid in job['cases']:
        row=forecasts.get(cid)
        if not row or len(row['keys'])!=2 or not set(row['keys'])<=slot.keys():return
        a,b=row['keys']
        if row['revision']!=batch.identity_revision(groups,[a,b]):return
        if not local_support(row,'same' if slot[a]==slot[b] else 'variants'):return
    # Multiple configurations require a full, unambiguous matrix from each family.
    if len(parts)>1:
        for part in parts:
            if {groups[k].family for k in part}!=set(job['families']):return
        if any(len({groups[k].variant for k in part if groups[k].family==family})!=1
               for family in job['families'] for part in parts):return
    from verified_source_family_link import _complete_gallery
    import duplicate_review_pilot as pilot
    if not _compatible_partition(groups, parts):return
    for k in keys:
        for d in groups[k].offers:
            if not d.get('shop_id') or pilot.explicit_figure_bundle(d):return
            if not _complete_gallery(data,d,set(groups[k].media_state[d['lot']][0])):return
            if (not d.get('price') or not d.get('currency') or not d.get('character') or not d.get('maker')
                    or d.get('source_replaced') or nsfw_policy.explicit_age_conflict(d)):return
        if not all(albums.usable(data,name.removeprefix('file:')) for name in groups[k].trusted):return
    for a,b in combinations(keys,2):
        x,y=groups[a],groups[b]
        if slot[a]!=slot[b] and x.family!=y.family:
            alternative=identity.pair_evidence(x,y)
            if alternative and alternative['strong'] and alternative['trusted']>=3:return
    for part in parts:
        for a,b in combinations(part,2):
            x,y=groups[a],groups[b]
            if x.family==y.family:
                if x.variant!=y.variant:return
                continue
            proof=identity.pair_evidence(x,y)
            if not proof or proof['warnings'] or not proof['strong'] or proof['trusted']<3:return
            for left in x.offers:
                for right in y.offers:
                    if not ((left.get('height_cm') and left['height_cm']==right.get('height_cm'))
                            or (left.get('scale') and left['scale']==right.get('scale'))):return
                    if left['url']==right['url'] or pilot.commercial_option(left)!=pilot.commercial_option(right):return
                    if not plain_title(left,right):return
    return parts


def commit(c,review,groups,job,parts):
    import nightly_review as nightly
    keys=job['keys']
    members={k:(family,variant) for k,family,variant,manual in c.execute(
        'SELECT edition,family,variant,manual FROM family_members') if k in keys and not manual}
    if set(members)!=set(keys):raise ValueError('Manual or changed membership')
    full=extend(parts,job.get('retired',{}),members)
    if not full:raise ValueError('Unrepresented historical option')
    if any(storage.meta(c,'owner-variant-label:'+k) for k in keys):raise ValueError('Protected variant')
    offers = [d for k in keys if k in groups for d in groups[k].offers]
    if identity.protected_category(c, offers, job['families']):raise ValueError('Protected category')
    before=related.snapshot(c,keys)
    anchors=nightly.owner_anchors(c)
    closed=review._apply_partition(c,full,None,{},lambda:None,'verified-commercial-component',
                  'Полная сверка предложений, параметров и привязанных фото каждой комплектации.')
    actual=defaultdict(set)
    for k,f,v in c.execute('SELECT edition,family,variant FROM family_members'):
        if k in keys:actual[f,v].add(k)
    if (set(closed)!=set(job['cases']) or len({f for f,v in actual})!=1
            or set(map(frozenset,full))!=set(map(frozenset,actual.values()))
            or related.snapshot(c,keys)!=before or anchors!=nightly.owner_anchors(c)):
        raise ValueError('Component changed during merge')
    return closed


def run(data,manifest,groups,report,*,database=None,preview=False):
    from duplicate_review_live import Review
    import nightly_review as n
    db=database or data/'personal.sqlite'
    if preview and db.resolve()==(data/'personal.sqlite').resolve():raise ValueError('Preview needs a copy')
    w=data/'nsfw-vision'
    forecasts={r['case_id']:r for r in report['rows']}
    with storage.db(db,read_only=True) as c:jobs=list(related.scan(c,manifest,groups))
    candidates=[(j,p) for j in jobs if (p:=propose(data,j,groups,forecasts))]
    if not candidates:return [],[]
    review=Review(db,manifest)
    done=[];blocked=[]
    for job,parts in candidates:
        try:
            with storage.db(db) as c:
                if (n.read_json(w/'auto-identity-learning-report.json')['scope']!=report['model_scope']
                    or not identity.snapshot_unchanged(c,groups,[groups[k] for k in job['keys'] if k in groups])
                    or job not in list(related.scan(c,manifest,groups))
                    or propose(data,job,groups,forecasts)!=parts):raise ValueError('Stale proof')
                closed=commit(c,review,groups,job,parts)
                if n.read_json(data/'duplicate-review-current.json')!=manifest:raise ValueError('New manifest')
                if preview:c.rollback()
            done.extend(closed)
        except ValueError as exc:blocked.append((job['cases'],str(exc)))
    return done,blocked
