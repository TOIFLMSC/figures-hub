"""Local, content-addressed files. Only saved listings can queue Telegram reads."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
from urllib.parse import urlsplit, urlunsplit
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time

import telegram_bridge as tg

FILE = re.compile(r'[a-f0-9]{64}\.(?:jpg|png|webp)')
POST = re.compile(r'(https://t\.me/[A-Za-z][A-Za-z0-9_]{2,31})/([1-9]\d{0,9})')


def promotional_frames(folder):
    """Original media remains available as source evidence even when hidden from product galleries."""
    directory=Path(folder)/'media'/'.promotional'
    return {p.name for p in directory.iterdir() if FILE.fullmatch(p.name)} if directory.is_dir() else set()


def mark_promotional(folder,name,reason):
    if not FILE.fullmatch(name):raise ValueError('Неверная ссылка на рекламный кадр')
    directory=Path(folder)/'media'/'.promotional';directory.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(dir=directory,delete=False,mode='w',encoding='utf-8') as f:
        json.dump({'reason':reason},f,ensure_ascii=False)
    os.replace(f.name,directory/name)


def promotion_header(data):
    """The fixed upper part of the seller's square price-banner template."""
    from PIL import Image,ImageOps
    try:
        with Image.open(BytesIO(data)) as image:
            if not .97<image.width/image.height<1.03 or image.width*image.height>50_000_000:return None
            image.draft('RGB',(256,256));image=ImageOps.exif_transpose(image).convert('RGB')
            w,h=image.size
            return image.crop((0,0,w,round(h*.36))).resize((32,12),Image.Resampling.LANCZOS).tobytes()
    except (OSError,ValueError,Image.DecompressionBombError):return None


def promotion_templates(folder):
    path=Path(folder)/'media'/'.promotional-templates.json'
    if not path.is_file():return {}
    return {name:bytes.fromhex(value) for name,value in json.loads(path.read_text('utf-8')).items()}


def register_promotion_template(folder,name):
    data=cached(folder,name);header=promotion_header(data) if data else None
    if not header:raise ValueError('Неподходящий шаблон рекламы')
    templates=promotion_templates(folder);templates[name]=header
    path=Path(folder)/'media'/'.promotional-templates.json'
    with NamedTemporaryFile(dir=path.parent,delete=False,mode='w',encoding='utf-8') as f:
        json.dump({key:value.hex() for key,value in templates.items()},f)
    os.replace(f.name,path)
    mark_promotional(folder,name,'Подтверждённый шаблон магазина')


def classify_promotional(folder,name,data,templates=None):
    templates=promotion_templates(folder) if templates is None else templates
    if not templates:return False
    header=promotion_header(data)
    if header is None:return False
    for example,reference in templates.items():
        if len(reference)==len(header) and sum(abs(a-b) for a,b in zip(header,reference))<=len(header)*5:
            mark_promotional(folder,name,'Совпадает заголовок рекламного шаблона '+example)
            return True
    return False


def is_promotional(value,excluded):
    return str(value or '').removeprefix('/api/media/').removeprefix('media/').removeprefix('file:') in excluded


def clean_product_gallery(item,local,excluded):
    """Remove confirmed advertising from product media, including mapped remote URLs."""
    cache=item.get('gallery_cache') or {}
    def blocked(value):return is_promotional(value,excluded) or is_promotional(cache.get(value),excluded)
    item['gallery_cache']={url:name for url,name in cache.items() if not blocked(url)}
    item['gallery_urls']=[url for url in item.get('gallery_urls',[]) if not blocked(url)]
    if blocked(item.get('image')):item['image']=''
    if blocked(item.get('family_cover')):item.pop('family_cover',None)
    if 'shared_photos' in item:item['shared_photos']=[url for url in item['shared_photos'] if not blocked(url)]
    return [name for name in local if not blocked(name)]


def cache(folder, data):
    if not data or len(data)>30_000_000:
        raise ValueError("Недопустимый размер снимка")
    if data.startswith(b'\xff\xd8\xff'):
        ext='jpg'
    elif data.startswith(b'\x89PNG\r\n\x1a\n'):
        ext='png'
    elif data.startswith(b'RIFF') and data[8:12]==b'WEBP':
        ext='webp'
    else:
        raise ValueError("Неподдерживаемый формат снимка")
    base=Path(folder)/'media'
    base.mkdir(mode=0o700,exist_ok=True)
    if base.resolve().parent!=Path(folder).resolve() or base.resolve().name!='media':
        raise ValueError("Папка снимков должна находиться в каталоге данных")
    name=hashlib.sha256(data).hexdigest()+'.'+ext
    dest=base/name
    if not dest.is_file() or cached(folder,name) is None:
        with NamedTemporaryFile(dir=base,delete=False) as f:
            f.write(data)
        os.replace(f.name,dest)
    file_fingerprint(Path(folder).resolve(),name)
    if not (base/'.promotional'/name).exists():classify_promotional(folder,name,data)
    return name


def cached(folder,name):
    """Only return intact locally cached product media."""
    if not FILE.fullmatch(name or ''):
        return None
    base=Path(folder).resolve()/'media'
    path=base/name
    try:
        if not path.is_file() or path.is_symlink() or path.resolve().parent!=base or path.stat().st_size>30_000_000:
            return None
        data=path.read_bytes()
        return data if hashlib.sha256(data).hexdigest()==path.stem else None
    except OSError:
        return None


def photo_url_key(url):
    parsed=urlsplit(url)
    if parsed.hostname=='yumegram.ru' and parsed.path.startswith('/upload/'):
        return urlunsplit((parsed.scheme,parsed.netloc,parsed.path,'',''))
    return url


def fingerprint(data):
    """Small colour signature for conservative duplicate detection across encodings."""
    from PIL import Image,ImageOps
    try:
        with Image.open(BytesIO(data)) as source:
            if source.width*source.height>50_000_000:
                return None
            source.draft('RGB',(128,128))
            image=ImageOps.exif_transpose(source).convert('RGB')
            ratio=round(image.width/image.height*1000)
            pixels=image.resize((8,8),Image.Resampling.LANCZOS).tobytes()
            return [ratio,pixels.hex()]
    except (OSError,ValueError,Image.DecompressionBombError):
        return None


def same_fingerprint(a,b):
    if not a or not b or abs(a[0]-b[0])>max(5,min(a[0],b[0])*0.015):
        return False
    differences=[abs(x-y) for x,y in zip(bytes.fromhex(a[1]),bytes.fromhex(b[1]))]
    return max(differences,default=255)<=18 and sum(differences)<=len(differences)*2.5


@lru_cache(maxsize=32768)
def file_fingerprint(folder,name,*,build=True):
    return _read_fingerprint(folder,name,build=build,write=True)


def _read_fingerprint(folder,name,*,build,write):
    if not FILE.fullmatch(name):
        return None
    base=Path(folder)/'media'/'.fingerprints'
    sidecar=base/(name+'.json')
    try:
        if sidecar.is_file():
            return json.loads(sidecar.read_text(encoding='utf-8'))
        if not build:return None
        data=cached(folder,name)
        if data is None:
            return None
        value=fingerprint(data)
        if not write:return value
        base.mkdir(exist_ok=True)
        with NamedTemporaryFile(dir=base,delete=False,mode='w',encoding='utf-8') as f:
            json.dump(value,f)
        os.replace(f.name,sidecar)
        return value
    except (OSError,ValueError):
        return None


def stored_fingerprint(folder,name):
    # API state is read under a SQLite transaction: never decode an image here.
    folder=Path(folder)
    if not FILE.fullmatch(name) or not (folder/'media'/'.fingerprints'/(name+'.json')).is_file():
        return None
    return file_fingerprint(folder if folder.is_absolute() else folder.resolve(),name,build=False)


@lru_cache(maxsize=32768)
def _stored_thumbnail(path,revision):
    with open(path,encoding='utf-8') as stream:
        return json.load(stream)


@lru_cache(maxsize=4096)
def _stored_detail(path,revision):
    with open(path,'rb') as stream:
        data=stream.read(64*64*3+1)
    return data if len(data)==64*64*3 else None


def _detail_source(path,revision):
    # Keep the same availability check as a full read, without opening every file.
    return (path,revision) if revision[0]==64*64*3 else None


def _sidecars(folder,names,suffix,read):
    """Read only referenced files. Cache keys include the current file revision."""
    result={}
    def load(entries):
        for name,entry in entries:
            try:
                info=entry.stat()
                revision=(info.st_size,info.st_mtime_ns,info.st_ctime_ns)
                result[name]=read(os.fspath(entry),revision)
            except (OSError,ValueError):
                continue
    if len(names)<64:
        entries=[(name,folder/(name+suffix)) for name in names]
    else:
        try:
            with os.scandir(folder) as directory:
                entries=[(entry.name.removesuffix(suffix),entry) for entry in directory
                         if entry.name.endswith(suffix) and entry.name.removesuffix(suffix) in names
                         and entry.is_file()]
        except FileNotFoundError:
            return result
    if len(entries)<64:
        load(entries)
    else:
        # Limit pending work to four batches, even for libraries with many thousands of files.
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(load,(entries[i::4] for i in range(4))))
    return result


def library_sidecars(folder,names):
    """Read thumbnails and index detail revisions without decoding originals or writing."""
    folder=Path(folder)
    if not folder.is_absolute():folder=folder.resolve()
    names={name for name in names if FILE.fullmatch(name)}
    try:
        thumbnails=_sidecars(folder/'media'/'.fingerprints',names,'.json',_stored_thumbnail)
        detail_sources=_sidecars(folder/'media'/'.detail-v1',names,'',_detail_source)
        return thumbnails,detail_sources
    except OSError:
        return {name:stored_fingerprint(folder,name) for name in names},None


def _detail_pixels(data):
    from PIL import Image,ImageOps
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width*image.height>50_000_000:return None
            image.draft('RGB',(256,256))
            image=ImageOps.exif_transpose(image).convert('RGB')
            return image.resize((64,64),Image.Resampling.LANCZOS).tobytes()
    except (OSError,ValueError,Image.DecompressionBombError):return None


@lru_cache(maxsize=2048)
def _detail_signature(folder,name,*,build=True):
    """A second, local comparison prevents a small change from disappearing in the thumbnail."""
    return _read_detail(folder,name,build=build,write=True)


def _read_detail(folder,name,*,build,write):
    directory=Path(folder)/'media'/'.detail-v1'
    path=directory/name
    try:
        if path.is_file():
            signature=path.read_bytes()
            if len(signature)==64*64*3:return signature
        if not build:return None
        data=cached(folder,name)
        if not data:return None
        signature=_detail_pixels(data)
        if not signature:return None
        if not write:return signature
        directory.mkdir(exist_ok=True)
        with NamedTemporaryFile(dir=directory,delete=False) as tmp:tmp.write(signature)
        os.replace(tmp.name,path)
        return signature
    except (OSError,ValueError):return None


def _same_details(left,right):
    if not left or not right or len(left)!=len(right):return False
    if left==right:return True
    if len(left)==64*64*3:
        from PIL import Image,ImageChops
        # Exact pixel difference, with the same per-channel maximum and total tolerance.
        diff=ImageChops.difference(Image.frombytes('RGB',(64,64),left),
                                   Image.frombytes('RGB',(64,64),right))
        if any(high>22 for low,high in diff.getextrema()):return False
        return sum((i%256)*count for i,count in enumerate(diff.histogram()))<=len(left)*3
    total=0
    for a,b in zip(left,right):
        difference=abs(a-b)
        if difference>22:return False
        total+=difference
    return total<=len(left)*3


@lru_cache(maxsize=32768)
def _same_stored_details(left,right):
    # Keep small comparison results for the full library, not 12 KiB per image.
    return _same_details(_stored_detail(*left),_stored_detail(*right))


def frame_index(folder,names,*,build=False,fingerprints=None,detail_files=None,readonly=False,detail_sources=None):
    """Map duplicates to the first file in this gallery, retaining all source records."""
    folder=Path(folder)
    if not folder.is_absolute():folder=folder.resolve()
    representatives={}
    result={}
    if detail_files is None:detail_files={}
    def detail(key):
        if readonly:return _read_detail(folder,key,build=build,write=False)
        return _detail_signature(folder,key,build=build)
    def has_detail(key):
        if key not in detail_files:
            detail_files[key]=(folder/'media'/'.detail-v1'/key).is_file()
        return detail_files[key]
    for name in dict.fromkeys(names):
        if not FILE.fullmatch(name):continue
        if readonly and fingerprints is None:
            fingerprint=_read_fingerprint(folder,name,build=build,write=False)
        else:
            fingerprint=fingerprints.get(name) if fingerprints is not None else stored_fingerprint(folder,name)
            if not fingerprint and build:
                fingerprint=(_read_fingerprint(folder,name,build=True,write=False) if readonly
                             else file_fingerprint(folder,name))
        selected=name
        for other,signature in representatives.items():
            if detail_sources is not None and not (detail_sources.get(name) and detail_sources.get(other)):continue
            if not same_fingerprint(fingerprint,signature):continue
            if detail_sources is not None:
                try:matched=_same_stored_details(detail_sources[name],detail_sources[other])
                except OSError:continue
            else:
                if not build and not (has_detail(name) and has_detail(other)):continue
                matched=_same_details(detail(name),detail(other))
            if matched:
                selected=other
                break
        if selected==name:representatives[name]=fingerprint
        result[name]=selected
    return result


def distinct_files(folder,names,*,build=False,readonly=False):
    index=frame_index(folder,names,build=build,readonly=readonly)
    return [name for name in dict.fromkeys(names) if index.get(name,name)==name]


def unique_photos(photos):
    """Preserve source order while removing identical and near-identical images."""
    result=[]
    seen=set()
    signatures=[]
    for photo in photos:
        key=photo_url_key(photo) if isinstance(photo,str) else hashlib.sha256(photo).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        value=fingerprint(photo) if isinstance(photo,bytes) else None
        if value and any(same_fingerprint(value,other) and _same_details(_detail_pixels(photo),_detail_pixels(previous))
                         for other,previous in signatures):
            continue
        if value:
            signatures.append((value,photo))
        result.append(photo)
    return result


def telegram_photo(data):
    """A transport copy conforming to Bot API limits. The gallery retains original media."""
    from io import BytesIO
    from PIL import Image,ImageOps
    with Image.open(BytesIO(data)) as source:
        w,h=source.size
        if min(w,h)<1 or w*h>50_000_000:
            raise ValueError('Размер изображения вне допустимого диапазона.')
        if source.format in ('JPEG','PNG') and len(data)<=9_500_000 and w+h<=10000 and max(w,h)<=20*min(w,h):
            source.verify()
            return data
        image=ImageOps.exif_transpose(source)
        image.thumbnail((4500,4500))
        if image.mode in ('RGBA','LA') or image.mode=='P' and 'transparency' in image.info:
            alpha=image.convert('RGBA')
            canvas=Image.new('RGB',alpha.size,'white')
            canvas.paste(alpha,mask=alpha.getchannel('A'))
            image=canvas
        else:
            image=image.convert('RGB')
        w,h=image.size
        if max(w,h)>20*min(w,h):
            target=(w,max(h,(w+19)//20)) if w>=h else (max(w,(h+19)//20),h)
            canvas=Image.new('RGB',target,'white')
            canvas.paste(image,((target[0]-w)//2,(target[1]-h)//2))
            image=canvas
        for size,quality in ((4500,90),(3600,85),(2800,80),(2000,75)):
            image.thumbnail((size,size))
            out=BytesIO()
            image.save(out,'JPEG',quality=quality,optimize=True)
            value=out.getvalue()
            if len(value)<=9_500_000:
                return value
        raise ValueError('Фотография превышает допустимый размер Telegram.')


@lru_cache(maxsize=16384)
def _usable(folder,name,size,modified):
    from PIL import Image
    data=cached(folder,name)
    if not data:return False
    try:return bool(telegram_photo(data))
    except (OSError,ValueError,Image.DecompressionBombError):return False


def usable(folder,name):
    if not FILE.fullmatch(name or ''):return False
    folder=Path(folder)
    if not folder.is_absolute():folder=folder.resolve()
    path=folder/'media'/name
    try:
        import stat
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode):return False
        return _usable(folder,name,info.st_size,info.st_mtime_ns)
    except OSError:return False


def usable_files(folder,names):
    """Validate each referenced original once, preserving hash and transport checks."""
    names=list(names)
    if len(names)<64:return {name for name in names if usable(folder,name)}
    def check(batch):
        return {name for name in batch if usable(folder,name)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        return set().union(*pool.map(check,(names[i::4] for i in range(4))))


def attach(c,lot,files,caption=''):
    unique=list(dict.fromkeys(files))
    if any(not FILE.fullmatch(v) for v in unique):
        raise ValueError("Неверная ссылка на снимок")
    c.execute("""INSERT OR REPLACE INTO albums(lot,files,caption,retry)
                 VALUES(?,?,?,NULL)""",(lot,json.dumps(unique),caption))
    row=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
    if row:
        item=json.loads(row[0])
        import dispatch_routes
        if dispatch_routes.trusted_post(item.get('url','')):
            import nsfw_policy
            import storage as s
            dispatch_routes.revalidate(c,item,item,files=sorted(unique))
            s.remember(c,'dispatch-album:'+lot,dict(revision=nsfw_policy.model_signature(c,item),files=sorted(unique)))


def for_delivery(path,lot,*,include_promotional=False):
    """Only this offer's imported media, never another seller's gallery."""
    import photo_attribution
    import storage as s
    with s.db(path) as c:
        row=c.execute('SELECT a.files,l.value FROM albums a JOIN listings l USING(lot) WHERE a.lot=?',(lot,)).fetchone()
        if not row:
            return []
        item=json.loads(row['value'])
        files=photo_attribution.scoped(c,[item],delivery=True).get(lot,json.loads(row['files']))
    base=Path(path).parent.resolve()/'media'
    excluded=set() if include_promotional else promotional_frames(base.parent)
    pictures=[]
    for name in files:
        if not FILE.fullmatch(name) or name in excluded:
            continue
        f=base/name
        try:
            if f.is_file() and not f.is_symlink() and f.resolve().parent==base and f.stat().st_size<=10_000_000:
                blob=f.read_bytes()
                if hashlib.sha256(blob).hexdigest()==f.stem:
                    pictures.append(blob)
        except OSError:
            continue
    return pictures


def process(path):
    """Handle one pending album outside the SQLite transaction."""
    import feed_composition
    import review_priority
    import storage as s
    with s.db(path) as c:
        review_priority.sql_order(c)
        pending=c.execute("""SELECT a.lot,json_extract(l.value,'$.url'),l.value FROM albums a
            JOIN listings l ON l.lot=a.lot WHERE a.retry<=?
            ORDER BY fh_priority(l.edition),a.retry,a.rowid LIMIT 1""",
            (time.time(),)).fetchone()
        if not pending:
            return False
        lot,url,value=pending
        match=POST.fullmatch(url)
        allowed={v['url'].lower() for shop in s.rows(c,'shops') for v in shop['sources']
                 if v['role'] not in ('Отзывы','Правила')}
        if not match or not {url.lower(),match[1].lower()} & allowed:
            c.execute('UPDATE albums SET retry=? WHERE lot=?',(time.time()+86400,lot))
            return False
        source=match[1] if match[1].lower() in allowed else url
        item=json.loads(value)
        mixed=feed_composition.mixed_media(c,item)
        if mixed:
            revision=feed_composition.source_album_revision(c,item)
            if not revision:
                c.execute('UPDATE albums SET retry=NULL WHERE lot=?',(lot,))
                return False
            originals=feed_composition.source_album(c,url,source_fingerprint=item.get('source_fingerprint'))
            if originals and all(usable(Path(path).parent,name) for name in originals):
                c.execute('UPDATE albums SET retry=NULL WHERE lot=?',(lot,))
                return True
        if url.startswith('https://t.me/sugoitoys'):
            import review_media
            version=review_media.feed_version(c,item)
    import review_media
    if not mixed and review_media.reuse_listing_cache(path,lot)['complete']:
        with s.db(path) as c:s.reconcile_post_duplicates(c,{url})
        return True
    try:
        if (mixed or url.startswith('https://t.me/sugoitoys')) and item.get('source_fingerprint'):
            photos=tg.album(source,int(match[2]),expected_fingerprint=item['source_fingerprint'])
        else:
            photos=tg.album(source,int(match[2]))
        names=[cache(Path(path).parent,b) for b in photos]
        with s.db(path) as c:
            if mixed or feed_composition.mixed_media(c,item):
                current=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
                if not current or current[0]!=value:return True
                if not mixed or revision!=feed_composition.source_album_revision(c,item):
                    # Leave the new observation pending for its own download.
                    return True
                saved=feed_composition.remember_source_album(c,item,names,revision=revision)
                c.execute('UPDATE albums SET retry=? WHERE lot=?',(None if saved else time.time()+86400,lot))
                return True
            if url.startswith('https://t.me/sugoitoys'):
                latest=c.execute('SELECT value FROM listings WHERE lot=?',(lot,)).fetchone()
                if not latest or latest[0]!=value or review_media.feed_version(c,item)!=version:return True
            if names:
                attach(c,lot,names)
                s.reconcile_post_duplicates(c,{url})
            else:
                c.execute('UPDATE albums SET retry=? WHERE lot=?',(time.time()+86400,lot))
    except (tg.TelegramError,OSError,ValueError) as error:
        delay=max(300,getattr(error,'retry_after',None) or 0)
        with s.db(path) as c:
            c.execute('UPDATE albums SET retry=? WHERE lot=?',(time.time()+delay,lot))
    return True
