"""Duplicate identity evidence and reversible family redirects. No external I/O."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
import json
import re
import sqlite3

import albums
import edition_checks
import families
import photo_attribution
import sale_policy
from domain import canonical_scale, compatible_title, digest, norm, now


@dataclass
class Edition:
    key: str
    family: str
    variant: str
    manual: int
    offers: list = field(default_factory=list)
    photos: dict = field(default_factory=dict)
    trusted: dict = field(default_factory=dict)
    media_state: dict = field(default_factory=dict)
    attributed: dict = field(default_factory=dict)
    ordinary: list = field(default_factory=list)


def setup(c):
    c.execute('CREATE TABLE IF NOT EXISTS duplicate_identity(edition TEXT PRIMARY KEY, confirmed TEXT NOT NULL)')
    # Existing inventory is submitted to the owner for review. New editions
    # may join proven identities automatically; the initial review is stable.
    c.execute('CREATE TABLE IF NOT EXISTS duplicate_baseline(edition TEXT PRIMARY KEY)')
    c.execute('CREATE TABLE IF NOT EXISTS duplicate_feedback(left_key TEXT,right_key TEXT,decision TEXT,note TEXT,reviewed TEXT,PRIMARY KEY(left_key,right_key))')
    if not c.execute("SELECT 1 FROM metadata WHERE key='duplicate-baseline-v1'").fetchone():
        c.execute('INSERT OR IGNORE INTO duplicate_baseline SELECT edition FROM family_members')
        c.execute("INSERT INTO metadata VALUES('duplicate-baseline-v1','true')")


def characters(d):
    return {' '.join(sorted(norm(v).split())) for v in d.get('character','').split(' / ') if norm(v)}


def same_character(a,b):
    return bool(characters(a)&characters(b))


def version_hint(d):
    if families.option(d):return families.option(d)
    name=d.get('name','')
    match=re.search(r'(?i)(?:\b(?:версия|вариант|комплектация|version|edition|ver\.)\s+|\b(?:набор|bundle|deluxe|standard|limited|bonus|exclusive)\b)(.*)$',name)
    return norm(match[0]) if match else ''


def appearance_hint(d):
    tokens=set(norm(d.get('name','')+' '+(d.get('variant') or '')).split())
    meanings={'red':{'red','красная','красный','красное'},'blue':{'blue','синий','синяя'},'black':{'black','черная','черный'},'white':{'white','белая','белый'},'pink':{'pink','розовый','розовая'},'bust':{'bust','бюст'},'bundle':{'bundle','набор'},'deluxe':{'deluxe','расширенная'},'standard':{'standard','обычная','стандартная'}}
    return {k for k,v in meanings.items() if tokens&v}


def conflicts(a,b):
    result=[]
    sku_a,sku_b=edition_checks.seller_catalog_sku(a),edition_checks.seller_catalog_sku(b)
    if sku_a and sku_b and sku_a!=sku_b:result.append('Разные артикулы каталога магазина')
    if families.producer_identity(a)!=families.producer_identity(b):result.append('Производитель различается')
    if a.get('character') and b.get('character') and not same_character(a,b):result.append('Имя персонажа различается')
    if a.get('franchise') and b.get('franchise') and not compatible_title(a['franchise'],b['franchise']):result.append('Проверить перевод тайтла')
    if a.get('scale') and b.get('scale') and canonical_scale(a['scale'])!=canonical_scale(b['scale']):result.append('Масштаб различается')
    if a.get('height_cm') and b.get('height_cm') and abs(a['height_cm']-b['height_cm'])>0.5:result.append('Высота различается')
    aa,bb=edition_checks.barcode(a),edition_checks.barcode(b)
    if aa and bb and aa!=bb:result.append('JAN различается')
    if version_hint(a)!=version_hint(b) or appearance_hint(a)!=appearance_hint(b):result.append('Комплектация различается или не указана')
    if families._qualifier(a)!=families._qualifier(b):result.append('Отличается уточнение комплектации')
    if bool(a.get('nsfw')) != bool(b.get('nsfw')) and not edition_checks.same_variant(a,b):
        result.append('Недостаточно независимых данных о комплектации')
    return result


def _same_photo(a,b):
    return a[0]==b[0] or albums.same_fingerprint(a[1],b[1])


def unique_frames(frames):
    result=[]
    for item in frames.items():
        if not any(_same_photo(item,other) for other in result):result.append(item)
    return result


def overlap(left,right):
    # Match distinct frames at most once on each side. A repost of the same
    # frame at three resolutions is still one piece of evidence.
    a=unique_frames(left);b=unique_frames(right)
    used=set();pairs=[]
    for original in a:
        for i,other in enumerate(b):
            if i not in used and _same_photo(original,other):
                used.add(i);pairs.append((original[0],other[0]));break
    return pairs


def read_snapshot(path):
    directory=Path(path).resolve().parent
    excluded=albums.promotional_frames(directory)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
        c.row_factory=sqlite3.Row
        rows=[dict(r) for r in c.execute('''SELECT l.edition,l.value,l.checked,m.family,m.variant,m.manual,a.files
            FROM listings l JOIN family_members m ON m.edition=l.edition LEFT JOIN albums a ON a.lot=l.lot''')]
        for row in rows:
            row['offer'] = dict(json.loads(row['value']), checked=row['checked'])
        attributed, ordinary = photo_attribution.evidence(c, [row['offer'] for row in rows])
        assignments={r[0].removeprefix('photo-assignment:'):json.loads(r[1]) for r in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'photo-assignment:%'")}
        owner_orders={r[0].removeprefix('owner-gallery-order:'):json.loads(r[1]) for r in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'owner-gallery-order:%'")}
        baseline={r[0] for r in c.execute('SELECT edition FROM duplicate_baseline')} if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_baseline'").fetchone() else {r['edition'] for r in rows}
    # Read cached sidecars after the read transaction closes.
    groups={};posts=defaultdict(set)
    for row in rows:
        d=row['offer']
        if not sale_policy.supported(d):continue
        posts[d['url']].add((row['family'],row['variant']))
    fingerprints={}
    for row in rows:
        d=row['offer']
        if not sale_policy.supported(d):continue
        key=row['edition'];g=groups.setdefault(key,Edition(key,row['family'],row['variant'],row['manual']))
        g.offers.append(d)
        if d['lot'] in attributed:
            g.attributed[d['lot']] = attributed[d['lot']]
        if d['lot'] in ordinary:
            g.ordinary.append(d['lot'])
        owner_order=owner_orders.get(d['lot'],{})
        g.media_state[d['lot']]=(json.loads(row['files'] or '[]'),assignments.get(d['lot'],[]),owner_order)
        local=['/api/media/'+v for v in json.loads(row['files'] or '[]')]
        visible=dict(d);local=albums.clean_product_gallery(visible,local,excluded)
        cached=visible.get('gallery_cache') or {}; remote=visible.get('gallery_urls') or ([visible['image']] if visible.get('image') else [])
        paired=set(owner_order.get('shared',[])) if owner_order.get('url')==d['url'] else set()
        paired_names={cached[u].removeprefix('/api/media/') for u in paired if u in cached}
        shared=d.get('photo_scope')=='shared' or len(posts[d['url']])>1
        assigned=set(assignments.get(d['lot'],[])) if shared else set()
        for url in [*local,*remote]:
            name=(cached.get(url) or url.removeprefix('/api/media/')).removeprefix('/api/media/')
            # A clarification filters the frozen comparison. Its own, separately
            # versioned answer cannot introduce new evidence into a signed control.
            if d['lot'] in attributed and (name not in attributed[d['lot']]
                    or (d['lot'] not in ordinary and url not in assigned)):
                continue
            if albums.FILE.fullmatch(name):
                if name not in fingerprints:fingerprints[name]=albums.stored_fingerprint(directory,name)
                identity='file:'+name;fp=fingerprints[name]
            else:identity='url:'+albums.photo_url_key(url);fp=None
            g.photos[identity]=fp
            if fp and url not in paired and name not in paired_names and (not shared or url in assigned):g.trusted[identity]=fp
    for group in groups.values():
        group.ordinary.sort()
    return groups,baseline


def pair_evidence(a,b):
    pairs=[(x,y) for x in a.offers for y in b.offers]
    same_maker=any(families.producer_identity(x) and families.producer_identity(x)==families.producer_identity(y) for x,y in pairs)
    if not same_maker:return None
    named=any(same_character(x,y) for x,y in pairs)
    same_url=bool({d['url'] for d in a.offers}&{d['url'] for d in b.offers})
    jan={edition_checks.barcode(d) for d in a.offers}&{edition_checks.barcode(d) for d in b.offers}-{''}
    if not (named or same_url or jan):return None
    common=overlap(a.photos,b.photos)
    exact_name=any(norm(x['name'])==norm(y['name']) and x.get('height_cm') and x.get('height_cm')==y.get('height_cm') and x.get('scale') and x['scale']==y.get('scale') for x,y in pairs)
    if not (common or same_url or jan or exact_name):return None
    trusted=overlap(a.trusted,b.trusted)
    warnings=sorted({r for x,y in pairs for r in conflicts(x,y)})
    from shared_gallery_resolution import conflicting_product_codes
    if any(edition_checks.release_disagreement(x, y) or (
            not (edition_checks.seller_catalog_sku(x) or edition_checks.seller_catalog_sku(y))
            and conflicting_product_codes((x, y))) for x, y in pairs):
        warnings.append('Различаются выпуск, состав или артикул')
    if any(d.get(k) for d in a.offers + b.offers for k in (
            'source_superseded', 'source_replaced', 'source_disabled', 'source_non_sale',
            'source_bulk_unattributed', 'identity_ambiguous')):
        warnings.append('Неподтверждённая редакция предложения')
    if any(d.get('status') and edition_checks.availability(d)['code'] not in sale_policy.LIVE
           for d in a.offers + b.offers):
        warnings.append('Предложение неактуально')
    if any(x.get('source_fingerprint') and x['source_fingerprint'] == y.get('source_fingerprint')
           for x, y in pairs):
        warnings.append('Один исходный текст у обеих карточек')
    mixed = any(edition_checks.category_differs(x,y) for x,y in pairs)
    if mixed and not all(edition_checks.same_variant(x,y) for x,y in pairs):
        warning = 'Недостаточно независимых данных о комплектации'
        if warning not in warnings:
            warnings.append(warning)
    if a.manual or b.manual:warnings.append('Есть ручная группировка')
    if not all(same_character(x,y) and x.get('franchise') and y.get('franchise') for x,y in pairs):warnings.append('Неполные сведения о персонаже или тайтле')
    direct_jan = bool(jan) and all(edition_checks.barcode(d) in jan for d in a.offers + b.offers)
    strong=not warnings and bool(direct_jan or len(trusted)>=2)
    if not strong and mixed:
        # An anchor or a learned similarity alone cannot lift this restriction.
        warnings.append('Нужен общий JAN или два подтверждённых ракурса')
    return dict(left=a.key,right=b.key,photos=len(common),trusted=len(trusted),same_url=same_url,jan=sorted(jan),exact_name=exact_name,warnings=warnings,strong=strong)


def candidates(groups,only_families=None):
    by_maker=defaultdict(set)
    for g in groups.values():
        for d in g.offers:
            if families.producer_identity(d):by_maker[families.producer_identity(d)].add(g.key)
    seen=set();result=[]
    for keys in by_maker.values():
        for left,right in combinations(sorted(keys),2):
            if (left,right) in seen:continue
            seen.add((left,right));a,b=groups[left],groups[right]
            if a.family==b.family and a.variant==b.variant:continue
            if only_families is not None and not ({a.family,b.family}&only_families):continue
            evidence=pair_evidence(a,b)
            if evidence:result.append(evidence)
    return sorted(result,key=lambda v:(not v['strong'],-v['photos'],not v['same_url'],v['left'],v['right']))


def _remap_snapshot(c,snapshot):
    result={}
    for key,offer in snapshot.items():
        row=c.execute('SELECT m.variant FROM listings l JOIN family_members m ON m.edition=l.edition WHERE l.lot=?',(offer.get('lot',''),)).fetchone()
        new=(row[0]+'|'+key.split('|',1)[1]) if row and '|' in key else key
        previous=result.get(new)
        if not previous or (offer.get('date',''),offer.get('checked','')) >= (previous.get('date',''),previous.get('checked','')):result[new]=offer
    return result


def merge(c,keys,target=None,*,catalog_options=False,preserve_variants=False,owner_confirmed=False,confirmed_variants=(),seller_pair=()):
    """Merge verified identities, preserving every edition/lot and delivery."""
    if catalog_options and preserve_variants:raise ValueError('Выберите один способ объединения')
    keys=set(keys)
    members=[dict(r) for r in c.execute('SELECT * FROM family_members') if r['edition'] in keys]
    if len(members)!=len(keys) or len(keys)<2:raise ValueError('Состав карточек изменился')
    source={m['family'] for m in members}
    families.check_model_separation(c,source)
    complete=[dict(r) for r in c.execute('SELECT * FROM family_members') if r['family'] in source]
    if {m['edition'] for m in complete}!=keys or (not owner_confirmed and any(m['manual'] for m in members)):raise ValueError('Требуется отдельное согласование комплектаций')
    if confirmed_variants:
        selected=[key for group in confirmed_variants for key in group]
        if not owner_confirmed or not preserve_variants or len(selected)!=len(set(selected)) or set(selected)!=keys:
            raise ValueError('Нужна подтверждённая разбивка всех комплектаций')
        partition={key:i for i,group in enumerate(confirmed_variants) for key in group}
        for left,right in combinations(sorted(keys),2):
            prior=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',(left,right)).fetchone()
            expected='same' if partition[left]==partition[right] else 'variants'
            if prior and prior[0]!=expected:raise ValueError('Есть противоречащее решение по комплектациям')
    if not catalog_options and not preserve_variants and any(len({m['variant'] for m in complete if m['family']==f})!=1 for f in source):raise ValueError('В семействе несколько комплектаций')
    if preserve_variants:
        variant_families=defaultdict(set)
        for m in complete:variant_families[m['variant']].add(m['family'])
        if any(len(v)>1 for v in variant_families.values()):raise ValueError('Пересекаются идентификаторы комплектаций')
    collection=[r for r in c.execute('SELECT family FROM collection_items') if families.resolve(c,r[0]) in source]
    if len(collection)>1:raise ValueError('Две отдельные записи коллекции требуют сверки')
    catalog={}
    if catalog_options:
        for m in complete:
            items=[json.loads(r[0]) for r in c.execute('SELECT value FROM listings WHERE edition=?',(m['edition'],))]
            evidence=[families.catalog_parts(d) for d in items]
            if not evidence or any(not v or v!=evidence[0] for v in evidence):raise ValueError('Не подтверждена связь комплектов каталога')
            catalog[m['edition']]=(evidence[0],families.option(items[0]))
        if len({v[0][0] for v in catalog.values()})!=1:raise ValueError('Разные товары каталога')
        if len({v[1] for v in catalog.values()})!=len(catalog):raise ValueError('Повторяющаяся комплектация требует сверки')
    posts=[dict(r) for r in c.execute('SELECT * FROM forum_posts') if families.resolve(c,r['family']) in source]
    if any(r['state'] in ('unknown','sending','deleting','delete_pending') for r in posts):raise ValueError('Ожидается завершение отправки Telegram')
    if target not in source:
        favored={r[0] for r in c.execute('SELECT key FROM editions WHERE favorite=1')}
        target=min(source,key=lambda f:(not any(p['root'] and p['family']==f for p in posts),not any(m['edition'] in favored and m['family']==f for m in members),f))
    roots=[m for m in members if m['family']==target]
    variant=roots[0]['variant']
    confirmed_mapping={}
    for group in confirmed_variants:
        chosen=min((m for m in members if m['edition'] in group),key=lambda m:(m['family']!=target,m['edition']))['variant']
        confirmed_mapping.update({key:chosen for key in group})
    if len(set(confirmed_mapping.values()))!=len(confirmed_variants):raise ValueError('Пересекаются идентификаторы комплектаций')
    if seller_pair:
        # A repeated extraction is one price line. Preserve every sibling
        # variant and remap delivered snapshots before rebuilding any routes.
        if (not preserve_variants or confirmed_variants or len(set(seller_pair)) != 2
                or not set(seller_pair) <= keys):
            raise ValueError('Неверная привязка предложения.')
        alias, primary = seller_pair
        confirmed_mapping[alias] = next(m['variant'] for m in members if m['edition'] == primary)
    previous_ids={m['family'] for m in members}
    for m in members:
        if catalog_options:
            part,code=catalog[m['edition']]
            c.execute('UPDATE family_members SET family=?,option=? WHERE edition=?',(target,code,m['edition']))
        elif preserve_variants:
            c.execute('UPDATE family_members SET family=?,variant=? WHERE edition=?',(target,confirmed_mapping.get(m['edition'],m['variant']),m['edition']))
        else:c.execute('UPDATE family_members SET family=?,variant=? WHERE edition=?',(target,variant,m['edition']))
        c.execute('INSERT OR REPLACE INTO duplicate_identity VALUES(?,?)',(m['edition'],now()))
    for old in previous_ids-{target}:
        c.execute('INSERT OR REPLACE INTO family_redirects VALUES(?,?)',(old,target))
        c.execute('UPDATE family_aliases SET family=? WHERE family=?',(target,old))
    if catalog_options:
        part=next(iter(catalog.values()))[0]
        c.execute('INSERT OR REPLACE INTO family_aliases VALUES(?,?)',(part[0],target))
        c.execute('UPDATE figure_families SET name=? WHERE id=?',(part[1],target))
    from storage import meta,remember
    presentation=meta(c,'owner-family-presentation:'+target)
    if not presentation:
        presentation=next((data for old in sorted(previous_ids-{target}) if (data:=meta(c,'owner-family-presentation:'+old))),None)
        if presentation:remember(c,'owner-family-presentation:'+target,presentation)
    if presentation:c.execute('UPDATE figure_families SET name=? WHERE id=?',(presentation['title'],target))
    # Every historical message/keyboard stays bound to its raw root. Rebase
    # delivered snapshots onto the surviving variant to avoid replaying offers.
    by_route=defaultdict(list)
    for p in posts:
        if p['state']=='sent' and p['root']:
            p['mapped']=_remap_snapshot(c,json.loads(p['snapshot']))
            by_route[p['route']].append(p)
    for route,rows in by_route.items():
        primary=min(rows,key=lambda r:(r['family']!=target,r['root']))
        combined={};priority={}
        for p in rows:
            for key,offer in p['mapped'].items():
                rank=(offer.get('date') or '',offer.get('checked') or p['updated'],offer.get('status') in ('stock','preorder','order'),p['root'])
                if key not in priority or rank>priority[key]:
                    combined[key]=offer;priority[key]=rank
        c.execute('UPDATE forum_posts SET snapshot=? WHERE route=? AND family=?',(json.dumps(combined,ensure_ascii=False),route,primary['family']))
    return target


def record_feedback(c,manifest,decisions):
    """Persist reviewed pair labels for future evidence analysis and vetoes."""
    cases={v['id']:v for v in manifest['cases']}
    for case_id,value in decisions.items():
        if case_id not in cases:raise ValueError('Неизвестный случай сверки: '+case_id)
        choice=value.get('decision','')
        if choice not in ('same','variants','distinct','uncertain'):continue
        for left,right in combinations(sorted(set(cases[case_id]['keys'])),2):
            c.execute('INSERT OR REPLACE INTO duplicate_feedback VALUES(?,?,?,?,?)',(left,right,choice,str(value.get('note',''))[:2000],now()))


def snapshot_unchanged(c,groups,affected):
    """Recheck offers and photo assignments that could change evidence or introduce another peer."""
    import storage as s
    urls={d['url'] for g in affected for d in g.offers}
    makers={families.producer_identity(d) for g in affected for d in g.offers}
    def catalog_parent(d):
        sku=edition_checks.seller_catalog_sku(d)
        return (d.get('shop_id'),sku.split('-',1)[0]) if sku else None
    parents={parent for g in affected for d in g.offers if (parent:=catalog_parent(d))}
    def relevant(d):return d['url'] in urls or families.producer_identity(d) in makers or catalog_parent(d) in parents
    expected={d['lot']:(g.key,g.family,g.variant,g.manual,d,g.media_state[d['lot']])
              for g in groups.values() for d in g.offers if relevant(d)}
    fresh={}
    for r in c.execute('''SELECT l.*,m.family,m.variant,m.manual,a.files FROM listings l
            JOIN family_members m ON m.edition=l.edition LEFT JOIN albums a ON a.lot=l.lot'''):
        d=dict(json.loads(r['value']),checked=r['checked'])
        if sale_policy.supported(d) and relevant(d):fresh[r['lot']]=(r['edition'],r['family'],r['variant'],r['manual'],d,(json.loads(r['files'] or '[]'),s.meta(c,'photo-assignment:'+r['lot'],[]),s.meta(c,'owner-gallery-order:'+r['lot'],{})))
    if fresh != expected:
        return False
    attributed = {lot: names for g in groups.values() for lot, names in g.attributed.items() if lot in expected}
    ordinary = {lot for g in groups.values() for lot in g.ordinary if lot in expected}
    return (attributed, ordinary) == photo_attribution.evidence(c, [row[4] for row in fresh.values()])


def protected_category(c, offers, families_ids):
    """Recheck protections inside the write transaction, including legacy answers."""
    import nsfw_policy
    from storage import meta
    if any(meta(c, prefix + family) for family in families_ids
           for prefix in ('family-category-owner:', 'owner-family-presentation:')):
        return True
    for d in offers:
        key = nsfw_policy.identity(d)
        if (nsfw_policy.explicit_age_conflict(d) or meta(c, 'owner-variant-label:' + d['key'])
                or meta(c, 'shared-gallery-owner:' + digest(d['url']))
                or any(meta(c, prefix + key) for prefix in
                       ('nsfw:feedback:', 'nsfw:veto:', 'nsfw:conflict:', 'nsfw:model-feedback:'))):
            return True
    return False


def auto_sweep(path,focus=None,*,report_deferred=False):
    from mlhub_link import gate, Deferred
    try:
        with gate("figures.neighbors",wait=False):
            return _admitted_sweep(path,focus)
    except Deferred:
        return None if report_deferred else False


def _blocked_offers(c, offers, keys, *, bound_heading=None):
    """Recheck decisions and publication status under the same lock as the merge."""
    import collection_sources
    import storage as s

    rule = collection_sources.policy(c)
    revisions = edition_checks.source_revisions(c)
    for d in offers:
        latest = revisions.get(d['url'])
        fingerprint = d.get('source_fingerprint')
        # Only a legacy row whose exact bytes were bound during parsing
        # may borrow the current sibling's revision. Keep all other checks.
        if not fingerprint and bound_heading and d['lot'] == bound_heading:
            fingerprint = offers[0].get('source_fingerprint')
        if (not collection_sources.allows(rule, d) or not sale_policy.active_result(c, d)
                or latest is not None and latest != {fingerprint}
                or s.meta(c, 'edition:ambiguous:' + d['key'])
                or s.meta(c, 'manual-edition:' + d['lot'])
                or s.meta(c, 'post-identity-review:' + digest(d['url'], d.get('source_fingerprint')))):
            return True
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone():
        for row in c.execute('''SELECT keys_json FROM duplicate_review_answers
                                WHERE status!='applied' OR decision IN ('distinct','uncertain','variants')'''):
            if keys.intersection(json.loads(row[0])):
                return True
    return False


def _admitted_sweep(path,focus=None):
    """Auto-merge only unambiguous, complete, newly encountered identities."""
    import forum, review_priority, storage as s
    if focus:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
            if not c.execute('SELECT 1 FROM family_members m LEFT JOIN duplicate_baseline b ON b.edition=m.edition WHERE m.family=? AND b.edition IS NULL',(focus,)).fetchone():return False
    groups,baseline=read_snapshot(path)
    new_families={g.family for g in groups.values() if g.key not in baseline}
    if not new_families:return False
    evidence=candidates(groups,only_families=new_families)
    import duplicate_review_learning as learning
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
        c.row_factory=sqlite3.Row
        model=learning.load(c)
    anchors=model.confirmed_anchors(groups)
    peers=defaultdict(set);strong={}
    for e in evidence:
        a,b=groups[e['left']],groups[e['right']]
        if a.family==b.family:continue
        peers[a.family].add(b.family);peers[b.family].add(a.family)
        if model.automatic(a,b,e,anchors):strong[frozenset((a.key,b.key))]=e
    families_by_id=defaultdict(list)
    for g in groups.values():families_by_id[g.family].append(g)
    pairs=sorted((a,b) for a,others in peers.items() for b in others if a<b and len(others)==1 and len(peers[b])==1)
    if not focus and len(pairs)>1:
        with s.db(path,read_only=True) as c:
            priorities=review_priority.ranks(c)
        pairs.sort(key=lambda pair:review_priority.rank(priorities,
            (g.key for family in pair for g in families_by_id[family])))
    for left,right in pairs:
        if focus and focus not in (left,right):continue
        a,b=families_by_id[left],families_by_id[right]
        keys={g.key for g in a+b}
        if (any(g.key in baseline for g in a) and any(g.key in baseline for g in b)) or any(g.manual for g in a+b) or not all(frozenset((x.key,y.key)) in strong for x in a for y in b):continue
        if len({g.variant for g in a})!=1 or len({g.variant for g in b})!=1:continue
        with forum._guard,s.db(path) as c:
            current={r['edition']:(r['family'],r['variant'],r['manual']) for r in c.execute('SELECT * FROM family_members') if r['edition'] in keys}
            if current!={g.key:(g.family,g.variant,g.manual) for g in a+b}:continue
            live_baseline={r[0] for r in c.execute('SELECT edition FROM duplicate_baseline')}
            if any(g.key in live_baseline for g in a) and any(g.key in live_baseline for g in b):continue
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_features'").fetchone():
                pending={frozenset((r[0],r[1])) for r in c.execute('''SELECT f.left_key,f.right_key FROM duplicate_review_features f
                    LEFT JOIN duplicate_review_answers a ON a.case_id=f.case_id WHERE a.status IS NULL OR a.status!='applied' ''')}
                if any(frozenset((x.key,y.key)) in pending for x in a for y in b):continue
            rejected={frozenset((r[0],r[1])) for r in c.execute("SELECT left_key,right_key FROM duplicate_feedback WHERE decision IN ('distinct','variants','uncertain')")}
            if any(frozenset((x.key,y.key)) in rejected for x in a for y in b):continue
            current_model=learning.load(c)
            current_anchors=current_model.confirmed_anchors(groups)
            if not all(current_model.automatic(x,y,strong[frozenset((x.key,y.key))],current_anchors) for x in a for y in b):continue
            # New products on a shared URL can invalidate trusted photo evidence;
            # new or changed offers from the same producer can create another peer.
            if not snapshot_unchanged(c,groups,a+b):continue
            offers = [d for group in a+b for d in group.offers]
            if _blocked_offers(c, offers, keys):continue
            if protected_category(c, offers, (left, right)):continue
            if any(edition_checks.category_differs(offers[0], d) for d in offers[1:]):
                if not all(edition_checks.same_variant(x, y) for x, y in combinations(offers, 2)):continue
            try:target=merge(c,keys)
            except ValueError:continue
            if any(not strong[frozenset((x.key,y.key))]['strong'] for x in a for y in b):
                learning.setup(c)
                c.execute('INSERT INTO duplicate_learning_merges(keys_json,family,created) VALUES(?,?,?)',(json.dumps(sorted(keys)),target,now()))
        return True
    return False
