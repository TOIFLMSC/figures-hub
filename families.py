"""Persistent family and variant identities above immutable edition/offer keys."""
import json
import re
import unicodedata
from urllib.parse import urlsplit

from domain import _entity, _words, canonical_scale, digest, now
import edition_checks

SCHEMA = """
CREATE TABLE IF NOT EXISTS duplicate_identity(edition TEXT PRIMARY KEY, confirmed TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS duplicate_baseline(edition TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS figure_families(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family_members(
 edition TEXT PRIMARY KEY, family TEXT NOT NULL, variant TEXT NOT NULL,
 option TEXT NOT NULL DEFAULT '', manual INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS family_variants ON family_members(family,variant);
CREATE TABLE IF NOT EXISTS family_aliases(
 signature TEXT PRIMARY KEY, family TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family_redirects(
 old TEXT PRIMARY KEY, family TEXT NOT NULL);
"""

# Version suffixes are intentional evidence. The plus sign is significant.
_MARKER=r'(?:верси[яи]|вариант|комплектация|version|ver\.?|edition|type)'
_CODE=r'(?:[a-zа-я][+]?(?:\s*\+\s*[a-zа-я])?|1\s*[/：:]\s*\d+)'
_SUFFIX=re.compile(r'(?i)(?:\s+|\s*[-—·:]\s*)'+_MARKER+r'\s+'+_CODE+r'(?:\s*\([^)]*\))?\s*$')
# Explicit commercial editions, not arbitrary sculpt/pose names.
_NAMED_SUFFIX=re.compile(r'(?i)(?:\s+|\s*[-—·:]\s*)(?:(?:обычная|стандартная|расширенная|бонусная|двойная|одиночная)\s+версия|делюкс\s+(?:версия|издание)|версия\s+(?:18\+|EX|DX)|(?:EX|DX)\s+(?:версия|version|edition)|набор\s+из\s+(?:двух|тр[её]х|2|3)\s+версий(?:\s+[cс]\s+DLC\s+18\+)?|(?:standard|deluxe|extended|regular|bonus)\s+(?:version|edition))(?:\s*\([^)]*\))?\s*$')


def version_suffix(name):
    return _SUFFIX.search(name) or _NAMED_SUFFIX.search(name)

_LETTERS=str.maketrans({'а':'a','в':'b','с':'c','е':'e','к':'k','м':'m','н':'h','о':'o','р':'p','т':'t','х':'x'})


def catalog_collaboration(d):
    if urlsplit(d.get('url','')).hostname!='yumegram.ru':return '',d.get('variant') or ''
    label=d.get('variant') or ''
    match=re.match(r'(?i)^\s*[,×&+]\s*([^,×&+]+?\b(?:studio|studios))(?=$|\s|[,×&+])',label)
    if not match:return '',label
    return match[1].strip(),label[match.end():].strip(' ,—·')


def producer_identity(d):
    """Normalize studio collaborations without equating a partial credit."""
    extra,_=catalog_collaboration(d)
    text=d.get('maker','')+(', '+extra if extra else '')
    parts=[]
    for name in re.split(r'\s*(?:[,×&+]|\s+[xX]\s+)\s*',text):
        value=_words(name)
        if value:
            value=re.sub(r'\s+studios?$','',value)
            parts.append(value)
    return tuple(sorted(set(parts)))


def catalog_parts(d):
    """A seller-local parent product ID corroborated by an explicit version."""
    url=urlsplit(d.get('url',''))
    if url.scheme!='https' or url.netloc!='yumegram.ru' or not url.path.startswith('/catalog/'):
        return None
    match=re.search(r'-(\d{4,})-(\d{2})/?$',url.path)
    if not match:
        return None
    name=d.get('name','').strip()
    suffix=version_suffix(name) or re.search(r'(?i)\s+версия\s+[«"][^»"]+[»"]\s*$',name)
    if not suffix:
        return None
    model=name[:suffix.start()].strip(' -—·:')
    label=suffix[0].strip(' -—·:')
    maker=edition_checks.manufacturer(d)
    character=_entity(d.get('character',''));franchise=_entity(d.get('franchise',''))
    if not all((maker,character,franchise,model)):
        return None
    return digest('yumegram-parent-v1',url.path.rsplit('/',2)[0],match[1],producer_identity(d),character,franchise,_words(model)),model,label


def option(d):
    catalog=catalog_parts(d)
    label=unicodedata.normalize('NFKC',catalog[2] if catalog else catalog_collaboration(d)[1]).strip(' -—·:').casefold()
    if not label:
        match=version_suffix(d.get('name',''))
        label=match[0].strip().casefold() if match else ''
    if not label:
        return 'scale:'+canonical_scale(d['scale']) if d.get('model_family') and d.get('scale') else ''
    # The same seller code can be translated, while independent editions with
    # an extended/standard prefix remain distinct.
    found=re.search(r'(?i)'+_MARKER+r'\s+('+_CODE+r')(?=\s*(?:\(|$))',label)
    if not found:
        found=re.fullmatch(r'('+_CODE+r')',label)
    if found:
        value=found[1].replace(' ','').translate(_LETTERS)
        prefix=label[:found.start()]
        prefix=re.sub(r'\b(?:standard|стандартная|обычная)\b','standard',prefix)
        prefix=re.sub(r'\b(?:deluxe|extended|расширенная)\b','extended',prefix)
        prefix=_words(prefix)
        if prefix=='standard':
            prefix=''
        return ('code:'+prefix+':'+canonical_scale(value))
    plain=re.sub(r'\s*\([^)]*\)\s*$','',label).strip()
    named={
        'обычная версия':'standard','стандартная версия':'standard','standard version':'standard',
        'regular version':'standard','standard edition':'standard','regular edition':'standard',
        'расширенная версия':'deluxe','делюкс версия':'deluxe','делюкс издание':'deluxe',
        'deluxe version':'deluxe','deluxe edition':'deluxe','extended version':'deluxe','extended edition':'deluxe',
        'бонусная версия':'bonus','bonus version':'bonus','bonus edition':'bonus',
        'версия 18+':'adult','версия ex':'ex','версия dx':'dx','ex версия':'ex','dx версия':'dx',
        'ex version':'ex','dx version':'dx','ex edition':'ex','dx edition':'dx',
        'набор из двух версий':'bundle:2','набор из 2 версий':'bundle:2',
        'набор из трёх версий':'bundle:3','набор из трех версий':'bundle:3','набор из 3 версий':'bundle:3',
    }
    if plain in named:
        return 'named:'+named[plain]
    label=re.sub(r'\b(?:версия|вариант|комплектация|version|ver|edition)\b',' ',label).strip()
    return _words(label)


def descriptor(d):
    """Return strict model evidence and a display title; bare titles are fallback only."""
    catalog=catalog_parts(d)
    if catalog:return catalog[0],catalog[1],True
    maker=edition_checks.manufacturer(d)
    character=_entity(d.get('character') or '')
    franchise=_entity(d.get('franchise') or '')
    name=d.get('name','').strip()
    model=(d.get('model_family') or '').strip()
    suffix=version_suffix(name)
    explicit=bool(model or suffix or option(d).startswith("code:"))
    title=model or (name[:suffix.start()].strip(' -—·:') if suffix else name)
    base=' '+_words(title)+' '
    maker_words=_words(d.get('maker',''))
    if maker_words:
        for phrase in (' от '+maker_words+' ', ' by '+maker_words+' ', ' '+maker_words+' '):
            base=base.replace(phrase,' ')
    base=' '.join(base.split())
    # Japanese family/given names can appear in opposite orders in store headings.
    words=character.split()
    if len(words)==2:
        for label in (character,' '.join(reversed(words))):
            base=(' '+base+' ').replace(' '+label+' ',' персонаж ').strip()
        character=' '.join(sorted(words))
    if not maker or not character or not franchise or not base:
        return None,title,explicit
    signature=digest('family-evidence-v1',maker,character,franchise,base)
    return signature,title,explicit


def resolve(c,key):
    """Follow redirects left by merging an older family."""
    visited=set()
    while key not in visited:
        visited.add(key)
        row=c.execute('SELECT family FROM family_redirects WHERE old=?',(key,)).fetchone()
        if not row:
            return key
        key=row[0]
    return key


def _create(c,key,title):
    c.execute('INSERT OR IGNORE INTO figure_families VALUES(?,?,?)',(key,title,now()))


def _qualifier(d):
    label=(d.get('variant') or '').casefold()
    if not label:
        suffix=version_suffix(d.get('name') or '')
        label=suffix[0].casefold() if suffix else ''
    found=re.search(r'\(([^)]+)\)',label)
    if not found:
        return ''
    value=_words(found[1])
    aliases={'красная':'red','красный':'red','синяя':'blue','синий':'blue',
             'белая':'white','белый':'white','черная':'black','чёрная':'black',
             'стандартная':'standard','обычная':'standard','расширенная':'deluxe'}
    return aliases.get(value,value)


def _compatible(a,b):
    # Exact option labels alone do not justify merging different scale/SKU/size.
    for k in ('scale','jan'):
        if a.get(k) and b.get(k) and a[k]!=b[k]:
            return False
    if a.get('height_cm') and b.get('height_cm') and abs(a['height_cm']-b['height_cm'])>.5:
        return False
    first,second=_qualifier(a),_qualifier(b)
    if first and second and first!=second:
        return False
    return a.get('nsfw',False)==b.get('nsfw',False)


def _variant(c,family,edition,d,code):
    if not code:
        return edition
    candidates={}
    for row in c.execute("""SELECT m.variant,l.value FROM family_members m
        JOIN listings l ON l.edition=m.edition WHERE m.family=? AND m.option=? AND m.edition!=?""",
        (family,code,edition)):
        other=json.loads(row[1])
        if not other.get('source_disabled'):candidates.setdefault(row[0],[]).append(other)
    def compatible(offers):
        if not any(edition_checks.category_differs(d, other) for other in offers):
            return all(_compatible(d,dict(v,jan=edition_checks.barcode(v))) for v in offers)
        # An explicit option and a proven family descriptor are both required.
        # Keep each edition and its commercial records under their original keys.
        if not d.get('variant') or not all(edition_checks.same_variant(d, other) for other in offers):
            return False
        import identity_merge
        if identity_merge.protected_category(c, [d, *offers], (family,)):
            return False
        for other in offers:
            if c.execute('SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=? AND decision!=?',
                         (*sorted((edition, other['key'])), 'same')).fetchone():
                return False
            if c.execute('SELECT manual FROM family_members WHERE edition=?', (other['key'],)).fetchone()[0]:
                return False
        return True

    valid=[k for k,offers in candidates.items() if compatible(offers)]
    if len(valid)==1:
        return valid[0]
    return digest('variant',family,edition)


def _active_alias(c,signature):
    from storage import meta
    if not signature:return None
    alias=c.execute('SELECT family FROM family_aliases WHERE signature=?',(signature,)).fetchone()
    if alias and meta(c,'sources:yumegram-website-disabled'):
        active=c.execute("""SELECT 1 FROM family_members m JOIN listings l ON l.edition=m.edition
                            WHERE m.family=? AND NOT coalesce(json_extract(l.value,'$.source_disabled'),0) LIMIT 1""",
                         (resolve(c,alias[0]),)).fetchone()
        if not active:return None
    return alias


def _sku_conflict(a, b, first_code, second_code):
    """Different product codes require independently evidenced paid positions."""
    import nsfw_policy
    from shared_gallery_resolution import conflicting_product_codes
    first_article = nsfw_policy.article_number(a)
    second_article = nsfw_policy.article_number(b)
    different_articles = first_article and second_article and first_article != second_article
    if not different_articles and not conflicting_product_codes((a, b)):
        return False
    if not first_code or not second_code or first_code == second_code:
        return True
    first, second = catalog_parts(a), catalog_parts(b)
    if first and second and first[0] == second[0]:
        return False
    return not (a.get('shop_id') and a['shop_id'] == b.get('shop_id')
                and a.get('source_fingerprint') and a['source_fingerprint'] == b.get('source_fingerprint')
                and a['url'] == b['url'] and a.get('variant') and b.get('variant')
                and a.get('model_family') and a['model_family'] == b.get('model_family'))


def has_sku_conflict(offers):
    """Recheck historical groups without modifying saved membership or evidence."""
    from itertools import combinations
    import nsfw_policy
    from shared_gallery_resolution import conflicting_product_codes
    if len(offers) < 2:
        return False
    items = [item for item, _ in offers]
    articles = {article for item in items if (article := nsfw_policy.article_number(item))}
    if len(articles) < 2 and not conflicting_product_codes(items):
        return False
    for (a, first_variant), (b, second_variant) in combinations(offers, 2):
        # A shared stored variant cannot qualify for the sibling exception.
        codes = (option(a), option(b)) if first_variant != second_variant else ('', '')
        if _sku_conflict(a, b, *codes):
            return True
    return False


def _family_conflict(c, family, d):
    """A descriptor alias must not transfer a category across a protected boundary."""
    edition = d['key']
    code = option(d)
    if separation_reason(c, (family, edition)):
        return True
    for row in c.execute("""SELECT m.option,l.value,m.edition FROM family_members m
            JOIN listings l ON l.edition=m.edition WHERE m.family=? AND m.edition!=?""",
                         (family, edition)):
        other = json.loads(row['value'])
        if other.get('source_disabled'):
            continue
        if c.execute("SELECT 1 FROM duplicate_feedback WHERE left_key=? AND right_key=? AND decision IN ('distinct','uncertain')",
                     sorted((edition, row['edition']))).fetchone():
            return True
        if _sku_conflict(d, other, code, row['option']):
            return True
        if (edition_checks.category_differs(d, other) and code == row['option']
                and not edition_checks.same_variant(d, other)):
            return True
    return False


def assign(c,d):
    edition=d['key']
    current=c.execute('SELECT * FROM family_members WHERE edition=?',(edition,)).fetchone()
    if current:
        from storage import meta
        publication=meta(c,'publication-family:'+current['family'],{})
        if (edition in publication.get('keys',()) and d['url']==publication.get('source')
                and d.get('source_fingerprint')==publication.get('fingerprint')):
            return dict(current)
    if current and (current['manual'] or c.execute('SELECT 1 FROM duplicate_identity WHERE edition=?',(edition,)).fetchone() or c.execute('SELECT 1 FROM duplicate_baseline WHERE edition=?',(edition,)).fetchone()):
        return dict(current)
    signature,title,explicit=descriptor(d)
    sku=edition_checks.seller_catalog_sku(d)
    from storage import meta
    separate_parent=sku and '-' in sku and meta(c,'owner-separated-catalog-parent:'+sku.split('-',1)[0])
    if d.get('identity_ambiguous') or separate_parent:
        _create(c,edition,title)
        code=option(d)
        c.execute('INSERT OR REPLACE INTO family_members VALUES(?,?,?,?,0)',(edition,edition,edition,code))
        return dict(edition=edition,family=edition,variant=edition,option=code,manual=0)
    alias=_active_alias(c,signature)
    if not alias and not explicit and not d.get('variant') and d.get('scale') and signature:
        for row in c.execute("SELECT value FROM listings WHERE json_extract(value,'$.url')=? AND edition!=?",(d['url'],edition)):
            other=json.loads(row[0])
            if (not other.get('source_disabled') and not other.get('variant') and other.get('scale') and other['scale']!=d['scale']
                    and descriptor(other)[0]==signature):
                previous=membership(c,other['key'])
                if previous['family']!=edition:
                    alias=(previous['family'],)
                    explicit=True
                    break
    if not alias and explicit and signature and not current:
        candidates=set()
        for row in c.execute('''SELECT m.family,l.value FROM family_members m
             JOIN listings l ON l.edition=m.edition WHERE m.manual=0 AND m.edition!=?''',(edition,)):
            other=json.loads(row['value'])
            if other.get('source_disabled'):continue
            other_sig,_,_=descriptor(other)
            if other_sig==signature:
                candidates.add(resolve(c,row['family']))
        if len(candidates)==1:
            alias=(next(iter(candidates)),)
    family=resolve(c,alias[0]) if alias else (current['family'] if current else edition)
    if family != edition and (not current or current['family'] != family) and _family_conflict(c, family, d):
        if current:
            return dict(current)
        family = edition
    # A bare title can join a proven family, but two bare titles never establish one.
    if current and family!=current['family']:
        old=current['family']
        if c.execute('SELECT count(*) FROM family_members WHERE family=?',(old,)).fetchone()[0]>1:
            return dict(current)
        if separation_reason(c,{old,family}):
            return dict(current)
        c.execute('INSERT OR REPLACE INTO family_redirects VALUES(?,?)',(old,family))
    _create(c,family,title)
    if explicit and signature:
        if not _active_alias(c,signature):
            c.execute('INSERT OR REPLACE INTO family_aliases VALUES(?,?)',(signature,family))
        if not meta(c,'owner-family-presentation:'+family):
            c.execute('UPDATE figure_families SET name=? WHERE id=?',(title,family))
    code=option(d)
    if explicit and not code and d.get('scale'):
        code='scale:'+canonical_scale(d['scale'])
    variant=(current['variant'] if current and current['family']==family and current['option']==code
             else _variant(c,family,edition,dict(d,jan=edition_checks.barcode(d)),code))
    c.execute('INSERT OR REPLACE INTO family_members VALUES(?,?,?,?,0)',(edition,family,variant,code))
    return dict(edition=edition,family=family,variant=variant,option=code,manual=0)


def setup(c):
    # storage.setup is after the base schema. Do not use executescript here: it
    # would commit the migration separately from the rest of the transaction.
    for statement in SCHEMA.strip().split(';'):
        if statement.strip():
            c.execute(statement)
    if c.execute("SELECT 1 FROM metadata WHERE key='family-schema-v3'").fetchone():
        return
    rows=[json.loads(r[0]) for r in c.execute('SELECT value FROM listings ORDER BY rowid')]
    upgrading=c.execute("SELECT 1 FROM metadata WHERE key='family-schema-v1'").fetchone()
    if upgrading:
        rows=[d for d in rows if _NAMED_SUFFIX.search(d['name'])]
    rows.sort(key=lambda d:not descriptor(d)[2])
    seen=set()
    for d in rows:
        if d['key'] not in seen:
            assign(c,d)
            seen.add(d['key'])
    c.execute("INSERT OR IGNORE INTO metadata VALUES('family-schema-v1','true')")
    c.execute("INSERT INTO metadata VALUES('family-schema-v3','true')")


def membership(c,edition):
    row=c.execute("""SELECT m.*,f.name FROM family_members m JOIN figure_families f
          ON f.id=m.family WHERE m.edition=?""",(edition,)).fetchone()
    return dict(row) if row else dict(edition=edition,family=edition,variant=edition,name='',option='',manual=0)


def set_presentation(c,family,title,cover,labels):
    """Keep the owner's shared cover and readable labels for separately sold options."""
    import albums
    from storage import remember
    family=resolve(c,family)
    members={r['edition'] for r in c.execute('SELECT edition FROM family_members WHERE family=?',(family,))}
    if not members or not set(labels)<=members or not title.strip() or not albums.FILE.fullmatch(cover):
        raise ValueError('Некорректные параметры оформления модели.')
    found=False
    for r in c.execute('''SELECT l.value,a.files FROM family_members m JOIN listings l ON l.edition=m.edition
            LEFT JOIN albums a ON a.lot=l.lot WHERE m.family=?''',(family,)):
        d=json.loads(r[0]);names=[*json.loads(r[1] or '[]'),*d.get('gallery_cache',{}).values()]
        found|=cover in [name.removeprefix('/api/media/') for name in names]
    if not found:raise ValueError('Обложка должна быть фотографией этой модели.')
    remember(c,'owner-family-presentation:'+family,dict(title=title,cover=cover))
    set_variant_labels(c,family,labels)
    c.execute('UPDATE figure_families SET name=? WHERE id=?',(title,family))


def set_variant_labels(c,family,labels):
    from storage import remember
    family=resolve(c,family)
    members={r['edition'] for r in c.execute('SELECT edition FROM family_members WHERE family=?',(family,))}
    if not set(labels)<=members or any(not label.strip() for label in labels.values()):
        raise ValueError('Названия комплектаций должны принадлежать этому семейству.')
    for edition,label in labels.items():remember(c,'owner-variant-label:'+edition,label)


def _composite_sources(c,family,sources):
    """Resolve two individually attributed photos from different current variants."""
    import albums
    import sale_policy
    import storage
    from pathlib import Path
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    excluded=albums.promotional_frames(folder)
    if len(sources)!=2:return None
    resolved=[]
    for source in sources:
        lot,name=source['lot'],source['file']
        row=c.execute('''SELECT l.value,m.variant,a.files FROM listings l JOIN family_members m
            ON m.edition=l.edition LEFT JOIN albums a ON a.lot=l.lot
            WHERE l.lot=? AND m.family=?''',(lot,family)).fetchone()
        if not row:return None
        item=json.loads(row['value']);cache=item.get('gallery_cache',{})
        if item.get('source_superseded') or not sale_policy.supported(item):return None
        selected=storage.meta(c,'photo-assignment:'+lot,[])
        local=['/api/media/'+name for name in json.loads(row['files'] or '[]')]
        frames=storage.assignment_frames(item,local,selected)
        files={cache.get(url,url.removeprefix('/api/media/')) for url in frames if url in selected}
        if name not in files or albums.is_promotional(name,excluded) or not albums.usable(folder,name):return None
        resolved.append(row['variant'])
    if len(set(resolved))!=2 or sources[0]['file']==sources[1]['file']:return None
    return folder


def set_composite_presentation(c,family,title,sources,labels):
    """Create a cover from two original photos without adding it to source albums."""
    import albums
    from storage import remember
    from PIL import Image, ImageOps
    from io import BytesIO
    family=resolve(c,family)
    folder=_composite_sources(c,family,sources)
    if folder is None or not title.strip():raise ValueError('Нужны привязанные фотографии двух разных комплектаций.')
    set_variant_labels(c,family,labels)
    canvas=Image.new('RGB',(1200,900),'#181818')
    for i,source in enumerate(sources):
        with Image.open(BytesIO(albums.cached(folder,source['file']))) as picture:
            tile=ImageOps.contain(ImageOps.exif_transpose(picture).convert('RGB'),(590,880),Image.Resampling.LANCZOS)
            canvas.paste(tile,(i*606+(594-tile.width)//2,(900-tile.height)//2))
    output=BytesIO();canvas.save(output,format='JPEG',quality=92)
    cover=albums.cache(folder,output.getvalue())
    remember(c,'owner-family-presentation:'+family,dict(title=title,cover=cover,cover_kind='composite',sources=sources))
    c.execute('UPDATE figure_families SET name=? WHERE id=?',(title,family))
    return cover


def presentation_cover(c,family,display):
    if not display or not display.get('cover'):return None
    if display.get('cover_kind')=='composite':
        import albums
        folder=_composite_sources(c,family,display.get('sources',[]))
        if folder is None or not albums.usable(folder,display['cover']):return None
    else:
        for row in c.execute('''SELECT l.value,a.files FROM family_members m JOIN listings l ON l.edition=m.edition
                LEFT JOIN albums a ON a.lot=l.lot WHERE m.family=?''',(family,)):
            item=json.loads(row[0])
            if item.get('source_disabled'):continue
            names=[*json.loads(row[1] or '[]'),*item.get('gallery_cache',{}).values()]
            if display['cover'] in [name.removeprefix('/api/media/') for name in names]:break
        else:return None
    return display['cover']


def _apply_display(c,group,family,display,label,covers):
    if display:
        group['family_name']=display['title']
        if family not in covers:covers[family]=presentation_cover(c,family,display)
        cover=covers[family]
        if cover:
            group['family_cover']='/api/media/'+cover
            group['family_cover_kind']=display.get('cover_kind','photo')
    if label:group['variant_label']=label


def apply_presentation(c,group,member):
    from storage import meta
    display=meta(c,'owner-family-presentation:'+member['family'],{})
    label=meta(c,'owner-variant-label:'+member['edition'])
    _apply_display(c,group,member['family'],display,label,{})


def library_presentations(c,editions):
    """Resolve membership and owner overrides once for both library annotation passes."""
    members={r['edition']:r for r in c.execute("""SELECT m.edition,m.family,m.variant,f.name,
            p.value AS presentation,l.value AS label
        FROM family_members m JOIN figure_families f ON f.id=m.family
        LEFT JOIN metadata p ON p.key='owner-family-presentation:'||m.family
        LEFT JOIN metadata l ON l.key='owner-variant-label:'||m.edition
        WHERE m.edition IN (SELECT value FROM json_each(?))""",(json.dumps(list(editions)),))}
    result={}
    covers={}
    for key in editions:
        member=members.get(key)
        if member is None:
            result[key]=dict(family_id=key,variant_id=key,family_name='')
            apply_presentation(c,result[key],dict(family=key,edition=key))
            continue
        family=member['family']
        values=dict(family_id=family,variant_id=member['variant'],family_name=member['name'])
        display=json.loads(member['presentation']) if member['presentation'] is not None else None
        label=json.loads(member['label']) if member['label'] is not None else None
        _apply_display(c,values,family,display,label,covers)
        result[key]=values
    return result


def annotate(c,groups,presentations=None):
    from domain import dispatch_label
    if presentations is None:presentations=library_presentations(c,[g['key'] for g in groups])
    for g in groups:
        g.update(presentations[g['key']])
        for d in g['offers']:
            if route:=dispatch_label(d):d['dispatch_label']=route
            d.update(family_id=g['family_id'],variant_id=g['variant_id'],family_name=g['family_name'])
            for field in ('family_cover','family_cover_kind','variant_label'):
                if field in g:d[field]=g[field]
            catalog=catalog_parts(d)
            extra,rest=catalog_collaboration(d)
            if extra:d['maker']+=', '+extra;d['variant']=rest
            if catalog:d['variant']=catalog[2]
    return groups


def redirect_map(c):
    return {row[0]:resolve(c,row[1]) for row in c.execute('SELECT old,family FROM family_redirects')}


def separations(c):
    """Read the current owner and verified prohibitions in their original priority order."""
    result=[]
    resolved={}
    for prefix,reason in (
        ('owner-separated-families:', 'Владелец подтвердил, что это разные модели.'),
        ('verified-separated-families:', 'В публикации подтверждены разные модели.'),
    ):
        for row in c.execute("SELECT value FROM metadata WHERE key LIKE ?",(prefix+'%',)):
            keys=json.loads(row[0])['families']
            for key in keys:
                if key not in resolved:
                    resolved[key]=resolve(c,key)
            result.append((reason,{resolved[key] for key in keys}))
    return result


def separation_reason(c,source,*,snapshot=None):
    source={resolve(c,key) for key in source}
    if len(source)<2:return
    for reason,separate in (snapshot() if snapshot is not None else separations(c)):
        if len(source & separate)>1:return reason


def check_model_separation(c,source):
    reason=separation_reason(c,source)
    if reason:raise ValueError(reason)


def move(c,edition,target=None,*,whole_family=False,single_edition=False):
    source=membership(c,edition)
    if not c.execute('SELECT 1 FROM family_members WHERE edition=?',(edition,)).fetchone():
        raise LookupError('Комплектация не найдена')
    if target:
        target=resolve(c,target)
        if not c.execute('SELECT 1 FROM family_members WHERE family=?',(target,)).fetchone():
            raise LookupError('Семейство не найдено')
    else:
        target=digest('manual-family',edition,now())
        _create(c,target,source['name'])
    if target==source['family']:
        return target
    check_model_separation(c,{source['family'],target})
    args=(source['family'],) if whole_family else (source['family'],source['variant'])
    condition='family=?' if whole_family else 'family=? AND variant=?'
    if single_edition:
        condition='edition=?';args=(edition,)
    members=c.execute('SELECT * FROM family_members WHERE '+condition,args).fetchall()
    for m in members:
        row=c.execute('SELECT value FROM listings WHERE edition=? LIMIT 1',(m['edition'],)).fetchone()
        d=json.loads(row[0]) if row else {}
        variant=_variant(c,target,m['edition'],d,m['option'])
        c.execute('UPDATE family_members SET family=?,variant=?,manual=1 WHERE edition=?',(target,variant,m['edition']))
    import my_collection
    my_collection.move_selected(c,source['family'],target,{m['edition'] for m in members})
    if not c.execute('SELECT 1 FROM family_members WHERE family=?',(source['family'],)).fetchone():
        c.execute('INSERT OR REPLACE INTO family_redirects VALUES(?,?)',(source['family'],target))
        c.execute('UPDATE family_aliases SET family=? WHERE family=?',(target,source['family']))
    return target


def annotate_search(c,items,*,categories=None):
    """Search history uses the same identities, without inserting library members."""
    if categories is None:
        import family_category
        categories=family_category.search_statuses(c,items)
    for d in items:
        d['family_nsfw_status']=categories.get(d['lot'],'review')
        existing=c.execute('SELECT 1 FROM family_members WHERE edition=?',(d['key'],)).fetchone()
        if existing:
            m=membership(c,d['key'])
            d.update(family_id=m['family'],variant_id=m['variant'],family_name=m['name'])
            apply_presentation(c,d,m)
            continue
        from storage import meta
        sku=edition_checks.seller_catalog_sku(d)
        if sku and '-' in sku and meta(c,'owner-separated-catalog-parent:'+sku.split('-',1)[0]):continue
        signature,title,explicit=descriptor(d)
        alias=_active_alias(c,signature)
        if not alias and not (signature and explicit):
            continue
        family=resolve(c,alias[0]) if alias else digest('search-family',signature)
        code=option(d)
        variant=(_variant(c,family,d['key'],d,code) if alias else
                 digest('search-variant',family,code,_qualifier(d),d.get('scale'),d.get('height_cm'),d.get('jan'),d.get('nsfw')) if code else d['key'])
        d.update(family_id=family,variant_id=variant,family_name=title)


def manual_edition(c,d,old_key,separate):
    edition=d['key']
    if separate:
        family=edition
        _,title,_=descriptor(d)
        _create(c,family,title)
        c.execute('INSERT OR REPLACE INTO family_members VALUES(?,?,?,?,1)',(edition,family,edition,option(d)))
    elif not c.execute('SELECT 1 FROM family_members WHERE edition=?',(edition,)).fetchone():
        assign(c,d)
    old=membership(c,old_key)
    new=membership(c,edition)
    check_model_separation(c,{old['family'],new['family']})
    if not c.execute('SELECT 1 FROM listings WHERE edition=?',(old_key,)).fetchone():
        c.execute('DELETE FROM family_members WHERE edition=?',(old_key,))
        import my_collection
        c.execute('UPDATE collection_items SET edition=? WHERE edition=?',(edition,old_key))
        my_collection.move_selected(c,old['family'],new['family'],{edition})
        if old['family']!=new['family'] and not c.execute('SELECT 1 FROM family_members WHERE family=?',(old['family'],)).fetchone():
            c.execute('INSERT OR REPLACE INTO family_redirects VALUES(?,?)',(old['family'],new['family']))
            c.execute('UPDATE family_aliases SET family=? WHERE family=?',(new['family'],old['family']))
