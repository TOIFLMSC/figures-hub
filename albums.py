"""Local, content-addressed files. Only saved listings can queue Telegram reads."""
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time

import telegram_bridge as tg

FILE = re.compile(r'[a-f0-9]{64}\.(?:jpg|png|webp)')
POST = re.compile(r'(https://t\.me/[A-Za-z][A-Za-z0-9_]{2,31})/([1-9]\d{0,9})')


def cache(folder, data):
    if not data or len(data)>10_000_000:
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
    if not dest.is_file():
        with NamedTemporaryFile(dir=base,delete=False) as f:
            f.write(data)
        os.replace(f.name,dest)
    return name


def attach(c,lot,files,caption=''):
    unique=list(dict.fromkeys(files))
    if any(not FILE.fullmatch(v) for v in unique):
        raise ValueError("Неверная ссылка на снимок")
    c.execute("""INSERT OR REPLACE INTO albums(lot,files,caption,retry)
                 VALUES(?,?,?,NULL)""",(lot,json.dumps(unique),caption))


def for_delivery(path,lot):
    """Only this offer's imported media, never another seller's gallery."""
    import storage as s
    with s.db(path) as c:
        row=c.execute('SELECT files FROM albums WHERE lot=?',(lot,)).fetchone()
    if not row:
        return []
    base=Path(path).parent.resolve()/'media'
    pictures=[]
    for name in json.loads(row[0]):
        if not FILE.fullmatch(name):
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
    import storage as s
    with s.db(path) as c:
        pending=c.execute("""SELECT a.lot,json_extract(l.value,'$.url') FROM albums a
            JOIN listings l ON l.lot=a.lot WHERE a.retry<=? ORDER BY a.retry,a.rowid LIMIT 1""",
            (time.time(),)).fetchone()
        if not pending:
            return False
        lot,url=pending
        match=POST.fullmatch(url)
        allowed={v['url'].lower() for shop in s.rows(c,'shops') for v in shop['sources']
                 if v['role'] not in ('Отзывы','Правила')}
        if not match or not {url.lower(),match[1].lower()} & allowed:
            c.execute('UPDATE albums SET retry=? WHERE lot=?',(time.time()+86400,lot))
            return False
        source=match[1] if match[1].lower() in allowed else url
    try:
        photos=tg.album(source,int(match[2]))
        names=[cache(Path(path).parent,b) for b in photos]
        with s.db(path) as c:
            if names:
                attach(c,lot,names)
            else:
                c.execute('UPDATE albums SET retry=? WHERE lot=?',(time.time()+86400,lot))
    except (tg.TelegramError,OSError,ValueError) as error:
        delay=max(300,getattr(error,'retry_after',None) or 0)
        with s.db(path) as c:
            c.execute('UPDATE albums SET retry=? WHERE lot=?',(time.time()+delay,lot))
    return True
