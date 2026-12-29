"""Connect verified offers of a model before using its combined gallery for category evidence."""
import json
import re
from collections import defaultdict

import albums
import edition_checks
import families
import family_category
import identity_merge
import nsfw_policy as policy
import shared_gallery_resolution as shared
import storage as s
from domain import norm
from verified_source_family_link import _compatible_options, _platform, _seller_option, _source_owner


def character_names(item):
    return set(filter(None, (norm(name) for name in re.split(r'[/()]', item.get('character') or ''))))


def option(item):
    label = _seller_option(item)
    appearance = norm(item.get('variant') or '')
    if appearance in ('в белье','b underwear','b нижнее белье'):
        return 'outfit:underwear'
    if appearance in ('в костюме','a black suit','a черный костюм'):
        return 'outfit:suit'
    if (appearance in ('комплект обеих версий','комплект обеих версий в костюме и в белье')
            or appearance in ('c комплект версий a b','c комплект a b') and '+' in item['variant']):
        return 'outfit:both'
    # Only exact headings. Preserve accessories, scale and the distinction
    # between a single version and the A+B bundle.
    if label in ('сет версий a и b','literal:набор a+b','literal:набор a + b','сет версия ab','сет версий ab'):
        return 'bundle:a+b'
    if label in ('парный набор','набор из двух статуй'):
        return 'pair:statues'
    if label in ('с открытым ртом','открытый рот'):
        return 'open-mouth'
    if label in ('с закрытым ртом','закрытый рот'):
        return 'closed-mouth'
    if label=='simple' and norm(item.get('maker',''))=='mimeyoi' and norm(item.get('character',''))=='kirishima':
        return 'standard'
    if label in ('сидячая поза sitting pose', 'поза сидя sitting pose') and 'sitting pose' in norm(item['name']):
        return 'sitting pose'
    if norm(item.get('variant') or '') in ('стандартная комплектация', 'базовая комплектация'):
        return 'standard'
    if not label:
        return 'single'
    # A paid edition with a wall scroll is distinct from a seller's preorder gift.
    if re.fullmatch(r'бонусная с настенным свитком(?: \d+ \d+)?', label):
        return 'wall-scroll'
    if re.fullmatch(r'deluxe фигурка и настенный свиток(?: \d+ \d+)?', label):
        return 'wall-scroll'
    return label


def compatible_edition(a, b):
    if a.get('scale') and b.get('scale') and a['scale']!=b['scale']:
        return False
    if not _compatible_options(a, b):
        return False
    if a.get('shop_id') == b.get('shop_id'):
        codes = {policy.article_number(d) for d in (a, b)} - {''}
        if len(codes) > 1:
            return False
    for field in ('name', 'variant'):
        texts = [norm(d.get(field) or '') for d in (a, b)]
        sizes = {tuple(m.groups()) for text in texts if (m := re.search(r'(\d+)\s+(\d+)(?:\s+см)?$', text))}
        if len(sizes) > 1:
            return False
        colors = [identity_merge.appearance_hint(dict(name=text)) - {'standard', 'deluxe'} for text in texts]
        if all(colors) and colors[0] != colors[1]:
            return False
    return True


def parallel_option(a, b):
    return compatible_edition(a,b) and option(a)==option(b)


def short_gallery_match(folder,left,right):
    """A short album is evidence only when both shops show the complete single edition."""
    from verified_source_family_link import _complete_gallery, gallery_equivalent
    if len(left)!=1 or len(right)!=1:return False
    (a,first),(b,second)=left[0],right[0]
    if not a.get('shop_id') or not b.get('shop_id') or a['shop_id']==b['shop_id']:return False
    if not a.get('scale') or a['scale']!=b.get('scale') or not a.get('franchise'):return False
    if any(not d.get('source_fingerprint') or d.get('photo_scope') or d.get('variant')
           or d.get('identity_ambiguous') or d.get('source_superseded') for d in (a,b)):return False
    if (not shared.same_model_entities([a,b]) or not parallel_option(a,b)
            or norm(a['name'])!=norm(b['name']) or norm(a['franchise'])!=norm(b.get('franchise',''))):
        return False
    if shared.base_title(a)!=shared.base_title(b):return False
    if a.get('height_cm') and b.get('height_cm') and a['height_cm']!=b['height_cm']:return False
    if not families.producer_identity(a) or not character_names(a)&character_names(b):return False
    for item,proof in (left[0],right[0]):
        files=proof['files']
        if len(files)!=4 or not _complete_gallery(folder,item,files):return False
        frames={name:albums.stored_fingerprint(folder,name) for name in files}
        if len(identity_merge.unique_frames(frames))!=4:return False
    return gallery_equivalent(folder,first['files'],second['files'])


def product_match(folder, left, right):
    """Compare posts independently of how many editions each retailer carries."""
    a, b = left[0][0], right[0][0]
    if not families.producer_identity(a) or families.producer_identity(a) != families.producer_identity(b):
        return False
    if not character_names(a) & character_names(b):
        return False
    franchises = {norm(d.get('franchise') or '') for d in (a,b)} - {'', 'art unknown'}
    if len(franchises) > 1:
        return False
    if a.get('height_cm') and b.get('height_cm') and a['height_cm'] != b['height_cm']:
        return False
    if a.get('scale') and b.get('scale') and a['scale'] != b['scale']:
        return False
    if not a.get('shop_id') or not b.get('shop_id'):
        return False
    title_a, title_b = shared.base_title(a), shared.base_title(b)
    if not title_a or not title_b:
        return False
    if any(not compatible_edition(item, other) for item, _ in left for other, _ in right
           if option(item) == option(other)):
        return False
    if (a['shop_id'] == b['shop_id'] and title_a == title_b and a.get('date') and a['date'] == b.get('date')
            and a.get('franchise') and norm(a['franchise']) == norm(b.get('franchise'))
            and a.get('height_cm') and a['height_cm'] == b.get('height_cm')
            and {_platform(a['url']), _platform(b['url'])} == {'VK', 'Telegram'}):
        # A seller's parallel VK/TG announcement may have a cropped or censored gallery.
        if len(left) == len(right) == 1 and parallel_option(a, b):
            fields = ('price', 'deposit', 'currency')
            return all(a.get(field) and a[field] == b.get(field) for field in fields)
        quotes = lambda rows: {option(d): (d.get('price'), d.get('deposit'), d.get('currency')) for d, _ in rows}
        qa, qb = quotes(left), quotes(right)
        common = qa.keys() & qb.keys()
        if common and all(qa[key] == qb[key] and all(qa[key]) for key in common):
            return True
    # Across stores a short title can omit the edition name. Require independent
    # visual evidence, not a shared character, studio or price alone.
    if title_a != title_b and not (title_a in character_names(a) or title_b in character_names(b)):
        return False
    photos_a = {name for _, proof in left for name in proof['files']}
    photos_b = {name for _, proof in right for name in proof['files']}
    if min(len(photos_a), len(photos_b)) < 5:
        return False
    frames_a = {name: albums.stored_fingerprint(folder, name) for name in sorted(photos_a)}
    frames_b = {name: albums.stored_fingerprint(folder, name) for name in sorted(photos_b)}
    matched = identity_merge.overlap(frames_a, frames_b)
    total = max(len(identity_merge.unique_frames(frames)) for frames in (frames_a, frames_b))
    if not a.get('franchise') or not b.get('franchise'):
        return title_a == title_b and bool(a.get('height_cm')) and a['height_cm'] == b.get('height_cm') and len(matched) >= 6 and 5 * len(matched) >= 3 * total
    return len(matched) >= 5 and 5 * len(matched) >= 3 * total


def paired_statues(folder,posts):
    """Match two separately sold statues and their bundle by role and complete galleries."""
    from verified_source_family_link import _complete_gallery, gallery_equivalent
    roles={}
    references=[]
    for rows in posts.values():
        items=[d for d,_ in rows]
        if len(items)!=3 or not shared.verified_source_options(items) or not shared.complete_character_set(items):return []
        if len({families.producer_identity(d) for d in items})!=1:return []
        current={}
        for d,proof in rows:
            files=proof['files']
            if len(set(files))<5 or not _complete_gallery(folder,d,files):return []
            if not d.get('franchise') or not d.get('price') or not d.get('currency'):return []
            role=option(d) if d.get('variant') else 'single:'+norm(d['character'])
            if role!='pair:statues' and d.get('variant'):return []
            if not d.get('variant') and identity_merge.version_hint(d):return []
            if role in current:return []
            current[role]=d
        if 'pair:statues' not in current:return []
        for prior,original in references:
            if current.keys()!=prior.keys() or not gallery_equivalent(folder,original,files):return []
            for role,d in current.items():
                other=prior[role]
                if (not shared.same_model_entities([d,other]) or shared.base_title(d)!=shared.base_title(other)
                        or not compatible_edition(d,other)):return []
        references.append((current,files))
        for role,d in current.items():roles.setdefault(role,set()).add(d['key'])
    if len(set().union(*roles.values()))!=sum(map(len,roles.values())):return []
    return [sorted(keys) for keys in roles.values()]


def _six_roles(rows):
    """Two separately sold characters and their set, each with and without DLC."""
    aliases={'yamada':'ямада','tayama':'таяма'}
    roles={}
    for d,_ in rows:
        title,_,suffix=d['name'].partition(' — ')
        match=re.fullmatch(r'(.+?)\s+1\s*/\s*(\d+)',title.strip())
        if not match or d.get('scale')!='1/'+match[2]:return {}
        parts=re.split(r'\s+(?:&|и|and)\s+',match[1],flags=re.I)
        names=tuple(sorted(aliases.get(norm(name),norm(name)) for name in parts))
        if len(names) not in (1,2) or len(set(names))!=len(names):return {}
        suffix=suffix.strip().casefold()
        if len(names)==1:
            plain=('', 'обычная версия','standard version')
            extra=('dlc 18+','версия с dlc 18+')
        else:
            plain=('набор из двух обычных версий','набор из двух версий')
            extra=('набор из двух версий с dlc 18+',)
        if suffix not in plain+extra:return {}
        variant=(d.get('variant') or '').casefold().strip()
        if variant!=suffix:
            if suffix in extra:
                if variant not in extra+('с dlc 18+',):return {}
            elif len(names)==1:
                if variant not in plain+('обычная версия ямады','обычная версия таямы'):return {}
                if variant.endswith(('ямады','таямы')) and not variant.endswith(names[0][:-1]+'ы'):return {}
            elif variant not in plain:return {}
        character=tuple(sorted(aliases.get(norm(part),norm(part)) for part in
                        re.split(r'\s*(?:,|\(|\)|&|\sи\s|\sand\s)\s*',d.get('character') or '',flags=re.I) if norm(part)))
        if character!=names and not (len(names)==1 and character==('таяма','ямада') and names[0] in character):return {}
        role=(names,suffix in extra)
        if role in roles:return {}
        roles[role]=d
    singles={names[0] for names,_ in roles if len(names)==1}
    if len(singles)!=2:return {}
    sets=[(name,) for name in singles]+[tuple(sorted(singles))]
    expected={(names,dlc) for names in sets for dlc in (True,False)}
    return roles if roles.keys()==expected else {}


def six_source(items):
    """This source needs a matching publication before it can enter a family review."""
    if len(items)!=6 or not _six_roles([(d,{}) for d in items]):return False
    return len({d.get('source_fingerprint') for d in items})==1 and bool(items[0].get('source_fingerprint'))


def parallel_six_options(folder,posts,shops):
    """Require a complete price and gallery match for a shop's parallel VK and TG posts."""
    from verified_source_family_link import _complete_gallery
    if len(posts)!=2 or {_platform(url) for url in posts}!={'Telegram','VK'}:return []
    first,second=posts.values()
    if len(first)!=6 or len(second)!=6:return []
    items=[d for d,_ in first+second]
    for field in ('shop_id','scale','date','franchise','currency'):
        if not items[0].get(field) or any(d.get(field)!=items[0][field] for d in items):return []
    maker=families.producer_identity(items[0])
    if not maker or any(families.producer_identity(d)!=maker for d in items):return []
    if not shops or any(_source_owner(d,shops)!=d['shop_id'] for d in items):return []
    if len({d['lot'] for d in items})!=12:return []
    for rows in (first,second):
        files=rows[0][1]['files']
        if len(files)<5 or len({d.get('source_fingerprint') for d,_ in rows})!=1:return []
        if any(not d.get('source_fingerprint') or not _complete_gallery(folder,d,files) for d,_ in rows):return []
    left,right=_six_roles(first),_six_roles(second)
    if not left or left.keys()!=right.keys():return []
    for role,a in left.items():
        b=right[role]
        if not compatible_edition(a,b) or not a.get('price') or a['price']!=b.get('price'):return []
        if any(a.get(k)!=b.get(k) for k in ('deposit','height_cm','condition','status','expected_by',
                                           'deadline','production','preorder_bonus','defects')):return []
    if len({d['key'] for d in items})!=sum(len({a['key'],right[role]['key']}) for role,a in left.items()):return []
    # VK can crop the same frames. Keep the existing cross-source gallery threshold.
    frames=[{name:albums.stored_fingerprint(folder,name) for name in rows[0][1]['files']}
            for rows in (first,second)]
    total=max(len(identity_merge.unique_frames(group)) for group in frames)
    matched=len(identity_merge.overlap(*frames))
    if matched<5 or 5*matched<3*total:return []
    return [sorted({a['key'],right[role]['key']}) for role,a in left.items()]


def pending_partition(folder, offers, files_by_url, *, shops=None):
    """Verify the same model across publications, then partition only the sold options."""
    from itertools import combinations
    posts = defaultdict(list)
    groups = defaultdict(set)
    for d in offers:
        if not d.get('price') or not d.get('shop_id') or not d.get('scale'):
            return []
        posts[d['url']].append((d, dict(files=files_by_url[d['url']])))
        groups[option(d)].add(d['key'])
    if len(posts) < 2 or len({d['scale'] for d in offers}) > 1:
        return []
    if any(len(rows)==6 and any('dlc' in d['name'].casefold() for d,_ in rows) for rows in posts.values()):
        return parallel_six_options(folder,posts,shops)
    if any(option(d)=='pair:statues' for d in offers):
        return paired_statues(folder,posts)
    titles = {shared.base_title(d) for d in offers if shared.base_title(d) not in character_names(d)}
    franchises = {norm(d.get('franchise') or '') for d in offers} - {'', 'art unknown'}
    if len(franchises) > 1:
        return []
    if len(titles) > 1 or len({d['height_cm'] for d in offers if d.get('height_cm')}) > 1:
        return []
    if any(not compatible_edition(a, b) for a, b in combinations(offers, 2) if option(a) == option(b)):
        return []
    connected = {next(iter(posts))}
    for _ in range(len(posts) - 1):
        linked = {url for url in posts.keys() - connected
                  if any(product_match(folder, posts[url], posts[other]) for other in connected)}
        if not linked:
            break
        connected.update(linked)
    if len(connected) != len(posts):
        return []
    if any(len({option(d) for d, _ in rows}) != len(rows) for rows in posts.values()):
        return []
    if 'single' in groups and len(groups) > 1:
        return []
    if len({d['key'] for d in offers}) != sum(map(len, groups.values())):
        return []
    return [sorted(group) for group in groups.values()]


def parallel_scale_quotes(offers,current):
    """A retailer can label the same paid scales by height on one of its channels."""
    from verified_source_family_link import scale_option
    if len(offers)<2 or len(offers)!=len(current):return {}
    incoming={scale_option(d):d for d in offers}
    existing={scale_option(d):(d,proof) for d,proof in current}
    if '' in incoming or len(incoming)!=len(offers) or set(existing)!=set(incoming):return {}
    old=current[0][0]
    if {_platform(offers[0]['url']),_platform(old['url'])}!={'VK','Telegram'}:return {}
    if not shared.same_model_entities([*offers,*(item for item,_ in current)]):return {}
    if not all(shared.verified_source_options(group) for group in (offers,[d for d,_ in current])):return {}
    fields=('shop_id','date','franchise','height_cm','price','deposit','currency','status','expected_by')
    for code,item in incoming.items():
        peer=existing[code][0]
        if any(not item.get(k) or item[k]!=peer.get(k) for k in fields):return {}
        if not compatible_edition(item,peer) or shared.base_title(item)!=shared.base_title(peer):return {}
        if norm(item['name'])!=norm(peer['name']) or not shared.base_title(item):return {}
    return {option(item):existing[code] for code,item in incoming.items()}


def add_confirmed_offers(c, folder, review_ids, *, reserved=(), deferred=False):
    """Carry an existing adult decision to a proven duplicate model without inventing owner labels."""
    import duplicate_review_queue as queue
    import pending_family_resolution as pending
    import sale_policy
    import stores
    from domain import Item, accepts, score, now, digest

    ids = set(review_ids)
    if not ids or ids.intersection(reserved):
        return None
    reviews, listings, sources, identities = pending.inventory(c)
    selected = [reviews[rid] for rid in sorted(ids)]
    if deferred:
        # The owner deferred an assessment based on a partially obscured post.
        # Preserve the original response and require independent seller evidence.
        if len(selected) != 1 or selected[0]['state'] != 'excluded' or selected[0].get('decision_origin') != 'owner':
            return None
        if s.meta(c, 'nsfw:feedback:'+selected[0]['key'], {}).get('decision') != 'excluded':
            return None
    elif any(r['state'] != 'pending' for r in selected):
        return None
    raw = [d for r in selected for d in r.get('items', [r['item']]) if sale_policy.supported(d)]
    urls = {d['url'] for d in raw}
    if len(urls) != 1 or len(raw) != len(selected):
        return None
    url = next(iter(urls))
    case_id='PF-'+digest(url,*sorted(r['key'] for r in selected))
    if s.meta(c,'owner-separated-source-family:'+case_id):return None
    if s.meta(c,'shared-gallery-owner:'+s.digest(url)):
        return None
    if listings[url] or not _platform(url) or any(s.meta(c, prefix + r['key']) for r in selected
            for prefix in ('nsfw:veto:', 'nsfw:conflict:')):
        return None
    if not deferred and any(s.meta(c, 'nsfw:feedback:'+r['key']) for r in selected):
        return None
    if {policy.identity(d) for d in sources[url]} != {r['key'] for r in selected}:
        return None
    if len({d.get('source_fingerprint') for d in raw}) != 1 or not raw[0].get('source_fingerprint'):
        return None
    shops = s.rows(c, 'shops')
    offers = [s.source_quote(c,Item.model_validate(stores.prepare(d, shops)).normalized()) for d in raw]
    if any(not d.get('price') or not (d.get('scale') or len(offers)==1 and d.get('height_cm')) or not d.get('shop_id') or _source_owner(d, shops) != d['shop_id']
           or policy.explicit_age_conflict(d) or d.get('nsfw_status') != 'review' for d in offers):
        return None
    if len({option(d) for d in offers}) != len(offers) or len({d['key'] for d in offers}) != len(offers):
        return None
    paths, _, _ = queue.category_media(c, dict(key='PF-'+s.digest(url,*sorted(r['key'] for r in selected)),
                                              item=raw[0], items=raw), folder, identities)
    files = sorted({path.removeprefix('media/') for path in paths if albums.usable(folder, path.removeprefix('media/'))})
    if not files:
        return None
    incoming = [(d, dict(files=files)) for d in offers]
    matches = []
    inventory = family_category._source_inventory(c)
    for source, entries in listings.items():
        if not entries or not _platform(source):
            continue
        old = entries[0]['item']
        if (len(offers)==1 and (old.get('scale') or '') != (offers[0].get('scale') or '') or families.producer_identity(old) != families.producer_identity(offers[0])
                or not character_names(old) & character_names(offers[0])):
            continue
        family = entries[0]['family']
        if (s.meta(c,'family-category-owner:'+family) or s.meta(c,'shared-gallery-owner:'+s.digest(source))
                or any(e['family'] != family for e in entries)):
            continue
        current = family_category._current(c, family, inventory)
        if len(current) != len(offers) or any(d['url'] != source or proof['protected'] for d, proof in current):
            continue
        if not all(family_category.approved_adult(c,d) for d, _ in current):
            continue
        mapping = {option(d): (d, proof) for d, proof in current}
        parallel = (len(offers) == len(current) == 1 and {_platform(url), _platform(source)} == {'VK','Telegram'}
                    and offers[0]['shop_id'] == old.get('shop_id') and parallel_option(offers[0], old)
                    and offers[0].get('height_cm') and offers[0]['height_cm'] == old.get('height_cm')
                    and offers[0].get('date') and offers[0]['date'] == old.get('date')
                    and norm(offers[0]['name']) == norm(old['name'])
                    and all(offers[0].get(k) and offers[0][k] == old.get(k) for k in ('price','deposit','currency')))
        if deferred and (_platform(url) != 'VK' or _platform(source) != 'Telegram'):
            continue
        scale_mapping=parallel_scale_quotes(offers,current) if not deferred else {}
        if (len(offers)>1 and offers[0]['shop_id']==old.get('shop_id')
                and {_platform(url),_platform(source)}=={'VK','Telegram'}
                and len({item.get('scale') for item in offers})>1 and not scale_mapping):
            continue
        if parallel:
            mapping = {option(offers[0]): current[0]}
        elif scale_mapping:
            parallel=True
            mapping=scale_mapping
        elif deferred or not offers[0].get('scale'):
            continue
        if set(mapping) != {option(d) for d in offers}:
            continue
        if not scale_mapping and not product_match(folder,incoming,current) and not short_gallery_match(folder,incoming,current):
            continue
        from verified_source_family_link import gallery_equivalent, _complete_gallery
        if not parallel and (not all(_complete_gallery(folder,d,files) for d in offers)
                or not all(_complete_gallery(folder,d,proof['files']) and gallery_equivalent(folder,files,proof['files'])
                           for d,proof in current)):
            continue
        if parallel and (not all(_complete_gallery(folder,d,files) for d in offers)
                or not all(_complete_gallery(folder,d,proof['files']) for d,proof in current)):continue
        if any(_source_owner(d, shops) != d.get('shop_id') or not d.get('shop_id') for d, _ in current):
            continue
        matches.append((family, mapping))
    if len(matches) != 1:
        return None
    family, mapping = matches[0]
    if c.execute('SELECT 1 FROM family_members WHERE family=? AND manual=1',(family,)).fetchone():
        return None
    if deferred:
        offers = [policy.apply_feedback(c, d) for d in offers]
    for d in offers:
        old, proof = mapping[option(d)]
        original_key,original_lot=d['key'],d['lot']
        if s.meta(c,'manual-edition:'+original_lot) or s.meta(c,'edition:ambiguous:'+original_key):
            return None
        edition_checks.resolve(c,d)
        if d.get('identity_ambiguous') or s.meta(c,'edition:ambiguous:'+d['key']):
            return None
        if d['key'] != proof['edition'] and c.execute('SELECT 1 FROM editions WHERE key=?',(d['key'],)).fetchone():
            return None
        for key in {original_key,d['key']}:
            prior = c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',
                              sorted((key,proof['edition']))).fetchone()
            if prior and prior[0] != 'same':
                return None
        if s.meta(c,'manual-edition:'+d['lot']) or c.execute('SELECT 1 FROM listings WHERE lot=?',(d['lot'],)).fetchone():
            return None
    for d in offers:
        old, proof = mapping[option(d)]
        if d['key'] != proof['edition']:
            original_key, original_lot = d['key'], d['lot']
            d['key'] = proof['edition']
            d['lot'] = digest(d['key'],d['url'],norm(d['vendor']))
            if c.execute('SELECT 1 FROM listings WHERE lot=?',(d['lot'],)).fetchone():
                raise ValueError('Предложение уже добавлено.')
            s.remember(c,'verified-source-edition:'+original_lot,
                       dict(original_key=original_key,key=d['key'],lot=d['lot'],identity=policy.identity(d)))
    s.annotate_source_photos(offers)
    for d in offers:
        old, proof = mapping[option(d)]
        d['matched_by'] = 'Подтверждённое издание и комплектация в другом источнике'
        s.store_item(c,d)
        albums.attach(c,d['lot'],files)
    if len({d['key'] for d in offers})!=len(offers):
        raise ValueError('Пересекаются ключи комплектаций.')
    for d in offers:
        member=families.membership(c,d['key'])
        if member['family']!=family or member['variant']!=mapping[option(d)][1]['variant']:
            raise ValueError('Изменилась комплектация при добавлении предложения.')
        for interest in s.rows(c,'interests'):
            if interest.get('paused') or interest['kind']=='NSFW':continue
            rank=score(interest,d)
            if rank and accepts(interest,d) and s.within(interest,d):s.remember_interest(c,interest,d,rank,local=True)
    for review in selected:
        if deferred:
            s.remember(c, 'deferred-source-assessment:'+review['key'], dict(
                original=review, family=family, at=now(), reason='Оценка по обрезанной галерее отложена владельцем.'))
        s.save(c,policy.REVIEW_KIND,dict(review,state='family-resolved',family_category=family,updated=now()))
    source_lots=[item['lot'] for item,_ in mapping.values()]
    owner=dict(source='verified-model-link',category='adult',at=now(),anchor_lots=source_lots,
               note='Категория унаследована от подтверждённого издания.',**family_category.catalog_evidence(c,family))
    s.remember(c,'family-category-owner:'+family,owner)
    family_category.attach_confirmed_snapshot(c,family,family_category.snapshot(c,family))
    return family


def connect(c, folder, result):
    """Preserve the original decisions and all prices in one verified catalogue family."""
    root = result['family']
    if result['source'] != 'pending-family-review':
        return result
    origin = s.meta(c, 'family-category-owner:' + root, {})
    if not origin.get('original_review') or origin.get('combined_gallery') or origin.get('supplemental_reviews'):
        return result
    first = s.get(c, policy.REVIEW_KIND, result['reviews'][0])['item']
    maker = families.producer_identity(first)
    if not maker or not first.get('height_cm'):
        return result
    candidates = {row['family'] for row in c.execute('''SELECT m.family,l.value FROM listings l
        JOIN family_members m ON m.edition=l.edition WHERE m.family<>? AND json_extract(l.value,'$.height_cm')=?''',
        (root, first['height_cm'])) if families.producer_identity(json.loads(row['value'])) == maker}
    if not candidates:
        return result
    inventory = family_category._source_inventory(c)
    shops = s.rows(c, 'shops')
    selected = {}
    matched_families = set()
    owners = {}
    pending = [root]
    while pending:
        family = pending.pop()
        rows = family_category._current(c, family, inventory)
        if c.execute('SELECT 1 FROM family_members WHERE family=? AND manual=1', (family,)).fetchone():
            continue
        if not rows or any(proof['protected'] or not proof['files'] or _source_owner(d, shops) != d.get('shop_id')
                           or not d.get('shop_id') or not option(d) or d.get('identity_ambiguous')
                           or s.meta(c, 'edition:ambiguous:' + proof['edition'])
                           or (sku := edition_checks.seller_catalog_sku(d)) and '-' in sku
                           and s.meta(c, 'owner-separated-catalog-parent:' + sku.split('-', 1)[0])
                           for d, proof in rows):
            continue
        posts = defaultdict(list)
        for item, proof in rows:
            posts[item['url']].append((item, proof))
        if family != root and not any(product_match(folder, left, right)
                for left in selected.values() for right in posts.values()):
            continue
        owner = family_category.confirmed_owner(c, family, inventory)
        if owner:
            if (owner['source'] != 'pending-family-review' or owner['category'] != result['decision']
                    or not owner.get('original_review') or owner.get('supplemental_reviews') and not owner.get('combined_gallery')):
                return result
            owners[family] = owner
        elif s.meta(c, 'family-category-owner:' + family) or not all(policy.confirmed(d) for d, _ in rows) or result['decision'] != 'adult':
            return result
        matched_families.add(family)
        selected.update(posts)
        candidates.discard(family)
        pending = sorted(candidates)
    if len(matched_families) < 2 or root not in owners:
        return result
    titles = {shared.base_title(d) for rows in selected.values() for d, _ in rows
              if shared.base_title(d) not in character_names(d)}
    if len(titles) > 1:
        return result
    groups = defaultdict(dict)
    protected_variants = defaultdict(set)
    for rows in selected.values():
        labels = {option(d) for d, _ in rows}
        if len(labels) != len(rows) or len({p['variant'] for _, p in rows}) != len(rows):
            return result
        for d, proof in rows:
            protected_variants[proof['variant']].add(option(d))
            group = groups[option(d)]
            if any(not compatible_edition(d, old) for old in group.values()):
                return result
            group[proof['edition']] = d
    keys = {key for group in groups.values() for key in group}
    if any(len(labels) != 1 for labels in protected_variants.values()):
        return result
    for group in groups.values():
        if len({families.membership(c, key)['family'] for key in group}) != len(group):
            return result
    if len(keys) != sum(map(len, groups.values())) or len({d['scale'] for group in groups.values() for d in group.values() if d.get('scale')}) > 1:
        return result
    # Respect separation decisions and keep the existing edition and lot IDs.
    c.execute('SAVEPOINT model_link')
    try:
        identity_merge.merge(c, keys, target=root, preserve_variants=True, owner_confirmed=True,
                             confirmed_variants=[list(group) for group in groups.values()])
    except ValueError:
        c.execute('ROLLBACK TO model_link')
        c.execute('RELEASE model_link')
        return result
    c.execute('RELEASE model_link')
    history = []
    for family, owner in owners.items():
        original = owner['original_review']
        if family != root:
            prior = dict(id=original['id'], original_review=original, note=owner['note'], at=owner['at'])
            sources = [prior, *owner.get('supplemental_reviews', [])]
            history.extend(sources)
            for entry in sources:
                for rid in entry['original_review']['review_ids']:
                    review = s.get(c, policy.REVIEW_KIND, rid)
                    if review['state'] != 'family-resolved' or review['family_category'] != family:
                        raise ValueError('Состав подтверждённых решений изменился.')
                    s.save(c, policy.REVIEW_KIND, dict(review, family_category=root))
                application = s.meta(c, 'pending-family-application:' + entry['id'])
                if application:
                    s.remember(c, 'pending-family-application:' + entry['id'], dict(application, family=root))
            s.remember(c, 'merged-family-category-owner:' + family, owner)
            c.execute('DELETE FROM metadata WHERE key=?', ('family-category-owner:' + family,))
    combined = dict(origin, combined_gallery=True, supplemental_reviews=history, **family_category.catalog_evidence(c, root))
    combined['note'] = '\n'.join(dict.fromkeys(note for note in [origin['note'], *(r['note'] for r in history)] if note))
    s.remember(c, 'family-category-owner:' + root, combined)
    family_category.attach_confirmed_snapshot(c, root, family_category.snapshot(c, root))
    return result
