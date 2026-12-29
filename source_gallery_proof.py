"""Verify a whole product gallery. Never assign its photos to a particular variant."""
from pathlib import Path
import re
import storage as s
from domain import digest,norm
import review_media


def prices(text):
    return [int(v.replace(' ','')) for v in re.findall(
        r'(?im)^\s*Полная стоимость\s*:\s*(\d[\d ]*)\s*(?:руб\.?|₽)\s*$',text.replace('\xa0',' '))]


def one_model(item,text):
    """A single named sculpture may include several paid editions or accessories."""
    if not re.fullmatch(r'https://t.me/yumegram/\d+',item['url']):return False
    if not re.match(r'(?i)^(статуя|фигурка|экшн-фигурка) ',text):return False
    if re.search(r'(?im)^\s*\d+[.)]\s|лот №|спеццен|набор фигурок|^\s*персонажи:',text):return False
    def field(label):
        values=re.findall(r'(?im)^'+label+r':[ \t]*(.+)$',text)
        return values[0].strip() if len(values)==1 else ''
    person=field('Персонаж')
    if not person or re.search(r'[,;&+]| и ',person):return False
    aliases={norm(a) for a in person.split('/') if norm(a)}
    names={norm(a) for a in (item.get('character') or '').split('/') if norm(a)}
    title=re.split(r'\s+[-—–]\s+|\s+от\s+',text.splitlines()[0],maxsplit=1)[0].split(' ',1)[1]
    if not names or not names<=aliases or norm(title) not in aliases:return False
    if len(aliases)>2 or len(aliases)==2 and not (re.search('[a-z]',person,re.I) and re.search('[а-яё]',person,re.I)):return False
    if len(re.findall(r'(?im)^(?:статуя|фигурка|экшн-фигурка|статуи|фигурки) ',text))!=1:return False
    if re.search(r'(?i)\b(?:и|and|with|x)\b|[,;&+]',title):return False
    if len(prices(text))>1 and not re.search(r'(?im)^(?:[^:\n]{0,50}\bверси[яи]|DLC\b|в купальнике|без купальника|стандартная|делюкс|обычная|EX\b)',text):return False
    if not field('Производитель') or norm(field('Производитель'))!=norm(item.get('maker') or ''):return False
    if item.get('scale') and field('Масштаб')!=item['scale']:return False
    if re.search(r'(?i)отдельн|^DLC\b|^сменн|^дополнит',item.get('variant') or ''):return False
    amounts=prices(text)
    return (item.get('currency')=='RUB' and item.get('status')=='preorder'
            and len(amounts) in (1,2) and amounts.count(item.get('price'))==1
            and (item.get('price')==max(amounts) or bool(item.get('variant'))))


def remember(c,item,post):
    import discovery
    if (not post or post.get('url')!=item['url'] or item.get('photo_scope')!='shared'
            or not post.get('photo_ids') or len(set(post['photo_ids']))!=item.get('source_photo_count')
            or digest(post['text'])!=item.get('source_fingerprint') or not one_model(item,post['text'])):return False
    proof=dict(rule=2,version=discovery.fingerprint(post),item=digest(s.dump(item)),photos=len(post['photo_ids']))
    s.remember(c,'source-product-proof:'+digest(item['url']),proof)
    return True


def gallery(c,row,item,identities):
    if (row.get('state')!='pending' or item.get('photo_scope')!='shared'
            or row.get('items',[item])!=[item] or identities.get(item['url'])!={row['key']}):return []
    url=item['url']
    proof=s.meta(c,'source-product-proof:'+digest(url))
    if not proof or proof.get('rule')!=2 or proof['version']!=review_media.feed_version(c,item) or proof['item']!=digest(s.dump(item)):return []
    if (s.meta(c,'shared-gallery-owner:'+digest(url)) or
            c.execute("SELECT 1 FROM listings WHERE json_extract(value,'$.url')=? LIMIT 1",(url,)).fetchone()):return []
    import albums,nsfw_policy
    if nsfw_policy.explicit_age_conflict(item) or not nsfw_policy.model_review_eligible(c,row):return []
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    files=sorted(set(review_media.cached_files(c,item)))
    excluded=albums.promotional_frames(folder)
    return files if len(files)==proof['photos'] and all(albums.usable(folder,f) and not albums.is_promotional(f,excluded) for f in files) else []

def verify_album(c,post):
    # A current original can explain a repeated extraction for display only.
    import discovery,json,albums
    url=post['url']
    if not albums.POST.fullmatch(url):return False
    rows=c.execute('''SELECT l.value,a.files FROM listings l LEFT JOIN albums a USING(lot)
                       WHERE json_extract(l.value,'$.url')=?''',(url,)).fetchall()
    if len(rows)!=2:return False
    version=discovery.fingerprint(post);fp=digest(post['text'])
    files=sorted(set(json.loads(rows[0][1] or '[]')))
    if len(files)<2 or len(files)!=len(set(post.get('photo_ids') or [])):return False
    for raw,local in rows:
        d=json.loads(raw)
        if (review_media.feed_version(c,d)!=version or d.get('source_fingerprint')!=fp
                or sorted(set(json.loads(local or '[]')))!=files):return False
    amounts=prices(re.sub(r'(?im)(\d)[ \t]+рублей[ \t]*$',r'\1 руб.',post['text']))
    s.remember(c,'review-original-album:'+digest(url),dict(version=version,fingerprint=fp,files=files,
               only_price=amounts[0] if len(amounts)==1 else None))
    return True


def register(c,posts):
    import discovery,nsfw_shadow
    ids=nsfw_shadow.source_identities(c,True)
    seen=set();paired=0
    for row in s.rows(c,'nsfw_reviews'):
        if row.get('state')!='pending':continue
        d=row['item'];url=d['url'];post=posts.get(url)
        if not post or len(row.get('items',[d]))!=1 or len(ids[url])!=1:continue
        if discovery.fingerprint(post)!=review_media.feed_version(c,d):continue
        if remember(c,d,post) and gallery(c,row,d,ids):seen.add(row['id'])
    for post in posts.values():
        if verify_album(c,post):paired+=1
    return sorted(seen),paired
