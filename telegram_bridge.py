"""Read a configured public channel and deliver alerts to one fixed chat.

Synchronous entry points for the worker. Only the owner-selected source from
the store registry should be passed here, never a URL extracted by a model.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit


class TelegramError(RuntimeError):
    def __init__(self, message: str, *, retry_after: int | None = None, uncertain=False, message_id=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.uncertain = uncertain
        self.message_id = message_id


_lock = threading.Lock()
_blocked_until = 0.0
_MOSCOW = timezone(timedelta(hours=3))
_SOURCE = re.compile(
    r"(?:(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?|@)"
    r"([a-z][a-z0-9_]{2,31})(?:/([1-9][0-9]{0,9}))?/?",
    re.IGNORECASE | re.ASCII,
)
_USER = re.compile(r"@[a-zA-Z][a-zA-Z0-9_]{2,31}")


def _reader():
    path = Path(os.getenv("TIRAZH_TG_SESSION", ""))
    app = os.getenv("TIRAZH_TG_API_ID", "")
    key = os.getenv("TIRAZH_TG_API_HASH", "")
    try:
        exists = path.is_absolute() and path.suffix == ".session" and path.is_file()
    except (OSError, ValueError):
        exists = False
    if not (exists and re.fullmatch(r"[1-9][0-9]{0,9}", app)
            and re.fullmatch(r"[0-9a-fA-F]{32}", key)):
        return None
    return str(path), int(app), key


def reader_enabled() -> bool:
    return _reader() is not None


def _bot():
    token = os.getenv("TIRAZH_BOT_TOKEN", "")
    chat = os.getenv("TIRAZH_CHAT_ID", "")
    if not (re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]{20,}", token)
            and (_USER.fullmatch(chat) or re.fullmatch(r"-?[1-9][0-9]{0,18}", chat))):
        return None
    return token, chat


def bot_enabled() -> bool:
    return _bot() is not None


def _source(value: str) -> tuple[str, int | None]:
    match = _SOURCE.fullmatch(value.strip())
    if not match or match[1].lower() in {"joinchat", "share", "login", "proxy", "socks", "addstickers"}:
        raise TelegramError("Нужен публичный адрес канала или поста Telegram.")
    return match[1].lower(), int(match[2]) if match[2] else None


async def _require_authorized(client):
    from telethon import functions
    from telethon.errors import UnauthorizedError

    # is_user_authorized() turns every RPC error, including FloodWait, into False.
    try:
        await client(functions.updates.GetStateRequest())
    except UnauthorizedError:
        raise TelegramError("Сессия Telegram не авторизована.") from None


async def _connected(config, name, operation):
    from telethon import TelegramClient, types
    from telethon.errors import ChannelPrivateError, FloodWaitError, UnauthorizedError

    client = TelegramClient(
        *config, receive_updates=False, flood_sleep_threshold=0,
        request_retries=0, connection_retries=0, auto_reconnect=False, timeout=10,
    )
    client.session.save_entities = False
    try:
        async with asyncio.timeout(60):
            if not client.session.auth_key:
                raise TelegramError("Файл не содержит авторизованной сессии Telegram.")
            await client.connect()
            await _require_authorized(client)
            channel = await client.get_entity("@" + name)
            if isinstance(channel, types.ChannelForbidden):
                raise TelegramError("Канал Telegram недоступен.")
            if not isinstance(channel, types.Channel):
                raise TelegramError("Адрес не принадлежит каналу или публичной группе.")
            names = {str(getattr(channel, "username", None) or "").lower()}
            names.update(a.username.lower() for a in getattr(channel, "usernames", None) or ()
                         if getattr(a, "active", False) and getattr(a, "username", None))
            if name not in names:
                raise TelegramError("Публичный адрес Telegram изменился.")
            return await operation(client, channel)
    except FloodWaitError as exc:
        seconds = max(1, exc.seconds)
        raise TelegramError(f"Telegram просит паузу {seconds} с.", retry_after=seconds) from None
    except UnauthorizedError:
        raise TelegramError("Сессия Telegram не авторизована.") from None
    except ChannelPrivateError:
        raise TelegramError("Канал Telegram недоступен.") from None
    finally:
        async with asyncio.timeout(10):
            await client.disconnect()


def _read(name, operation):
    global _blocked_until
    config = _reader()
    if not config:
        raise TelegramError("Не настроена сессия Telegram.")
    with _lock:
        remaining = _blocked_until - time.monotonic()
        if remaining > 0:
            raise TelegramError("Пауза по требованию Telegram.", retry_after=int(remaining) + 1)
        try:
            return asyncio.run(_connected(config, name, operation))
        except TelegramError as exc:
            if exc.retry_after:
                _blocked_until = time.monotonic() + exc.retry_after
            raise
        except TimeoutError:
            raise TelegramError("Время чтения Telegram истекло.") from None
        except Exception:
            # Never put session paths, login identifiers or MTProto data in jobs.
            raise TelegramError("Не удалось прочитать Telegram. Проверьте доступ к каналу и сессии.") from None


def _post(name, msg) -> dict:
    edited = getattr(msg, "edit_date", None)
    return {
        "id": msg.id, "url": f"https://t.me/{name}/{msg.id}",
        "text": msg.raw_text or "", "date": msg.date.astimezone(UTC).isoformat(),
        "edited": edited.astimezone(UTC).isoformat() if edited else None,
        "album": str(msg.grouped_id) if msg.grouped_id else None,
        "photo": bool(msg.photo),
    }


def _limit(n: int) -> int:
    if type(n) is not int or n < 1:
        raise TelegramError("Лимит должен быть положительным.")
    return min(n, 100)


def search(source: str, aliases: list[str], cutoff: datetime | str | None, limit=30) -> list[dict]:
    """Targeted search only. No empty search fallback to the channel timeline."""
    return _targeted(source, aliases, cutoff, limit, None, paged=False)[0]


def search_page(
    source: str, aliases: list[str], cutoff: datetime | str | None, limit=30, cursor: int | None = None,
) -> tuple[list[dict], int | None, bool]:
    """Newest first. Pass the opaque offset back with the same channel, aliases and cutoff."""
    return _targeted(source, aliases, cutoff, limit, cursor, paged=True)


def _targeted(source, aliases, cutoff, limit, cursor, *, paged):
    name, fixed = _source(source)
    n = _limit(limit)
    if cursor is not None and (type(cursor) is not int or not 0 < cursor <= 2**31 - 1):
        raise TelegramError("Неверная позиция поиска Telegram.")
    terms = list(dict.fromkeys(s.strip().casefold() for s in aliases if s.strip()))[:31]
    if not terms or (fixed and cursor and fixed >= cursor):
        return [], None, False
    if isinstance(cutoff, str):
        cutoff = datetime.fromisoformat(cutoff)
    if cutoff and not cutoff.tzinfo:
        cutoff = cutoff.replace(tzinfo=_MOSCOW)

    async def fetch(client, peer):
        if fixed:
            msg = await client.get_messages(peer, ids=fixed)
            if msg and msg.id == fixed and (not cutoff or msg.date >= cutoff) and any(
                term in (msg.raw_text or "").casefold() for term in terms
            ):
                posts = [_post(name, msg)]
                if paged:
                    _attach_albums(posts, [msg], peer)
                return posts, None, False
            return [], None, False
        found = {}
        # One extra hit per alias distinguishes a full last page from a truncated one.
        params = {"limit": n + int(paged)}
        if cursor:
            params["offset_id"] = cursor
        for index, term in enumerate(terms):
            if index or cursor:
                await asyncio.sleep(1)
            async for msg in client.iter_messages(peer, search=term, **params):
                if cutoff and msg.date < cutoff:
                    break
                if not cursor or msg.id < cursor:
                    found[msg.id] = msg
        # Merge before taking the page. Offsetting aliases separately loses hits
        # when several terms refer to the same recent publication.
        batch = []
        albums = set()
        for i in sorted(found, reverse=True)[:n]:
            msg = found[i]
            if paged and msg.grouped_id:
                albums.add(msg.grouped_id)
                # Bound the follow-up to at most 270 neighbours (three API
                # batches). Remaining albums are picked up on continuation.
                if len(albums) > 15:
                    break
            batch.append(msg)
        posts = [_post(name, msg) for msg in batch]
        if paged and posts:
            siblings = await _album_siblings(client, peer, batch)
            _attach_albums(posts, batch + siblings, peer)
        more = len(found) > len(batch)
        return posts, posts[-1]["id"] if more else None, more

    return _read(name, fetch)


def history_page(source: str, cutoff: str | None, cursor: int | None=None, limit=100):
    """Read a contiguous descending page of an explicitly selected channel."""
    name,fixed=_source(source)
    n=_limit(limit)
    if cursor is not None and (type(cursor) is not int or not 0<cursor<2**31):
        raise TelegramError("Неверная позиция исторического сбора Telegram.")
    cutoff_dt=datetime.fromisoformat(cutoff) if cutoff else None
    if cutoff_dt and not cutoff_dt.tzinfo:cutoff_dt=cutoff_dt.replace(tzinfo=_MOSCOW)

    async def fetch(client,peer):
        if fixed:
            msg=await client.get_messages(peer,ids=fixed)
            page=[msg] if msg and msg.id==fixed and (not cutoff_dt or msg.date>=cutoff_dt) else []
            more=False
        else:
            params={'limit':n+1}
            if cursor:params['offset_id']=cursor
            page=[]
            async for msg in client.iter_messages(peer,**params):
                if cursor and msg.id>=cursor:
                    raise TelegramError("Telegram вернул публикацию вне исторической страницы.")
                if cutoff_dt and msg.date<cutoff_dt:break
                if page and msg.id>=page[-1].id:
                    raise TelegramError("Telegram вернул страницы в неожиданном порядке.")
                page.append(msg)
            more=len(page)>n
            page=page[:n]
        rows=[_post(name,msg) for msg in page if msg.raw_text and msg.raw_text.strip()]
        if page:
            # Only albums at page boundaries can have missing neighbours.
            edges=[] if fixed else [m for m in (page[0],page[-1]) if m.grouped_id]
            siblings=await _album_siblings(client,peer,edges) if edges else []
            _attach_albums(rows,[*page,*siblings],peer)
        return dict(posts=rows,cursor=page[-1].id if more else None,done=not more,
                    messages=len(page),oldest=page[-1].date.astimezone(_MOSCOW).date().isoformat() if page else "",
                    newest_id=page[0].id if page else None)

    return _read(name,fetch)


async def _album_siblings(client, peer, batch):
    """Only probe the bounded neighbourhood of known albums. Never fetch media."""
    positions = {}
    for msg in batch:
        if msg.grouped_id:
            positions.setdefault(msg.grouped_id, msg.id)
    nearby = {i for mid in positions.values()
              for i in range(max(1, mid - 9), min(2**31, mid + 10))}
    nearby.difference_update(m.id for m in batch)
    ids = sorted(nearby)
    siblings = []
    for index in range(0, len(ids), 100):
        await asyncio.sleep(1)
        for msg in await client.get_messages(peer, ids=ids[index:index + 100]):
            if msg and msg.grouped_id in positions and msg.id in nearby:
                siblings.append(msg)
    return siblings


def _attach_albums(posts, messages, peer):
    groups = {}
    for msg in messages:
        group = str(msg.grouped_id) if msg.grouped_id else msg.id
        groups.setdefault(group, {})[msg.id] = bool(msg.photo and not msg.noforwards and not peer.noforwards)
    for post in posts:
        members = groups[post["album"] or post["id"]]
        post["album_ids"] = sorted(members) if post["album"] else []
        post["photo_ids"] = sorted(mid for mid, usable in members.items() if usable)


def recheck(source: str, ids: list[int]) -> tuple[list[dict], list[int]]:
    """Revisit up to 50 known IDs. A missing post may be deleted or unavailable."""
    name, fixed = _source(source)
    if len(ids) > 50 or any(type(i) is not int or not 0 < i <= 2**31 - 1 or
                            (fixed and fixed != i) for i in ids):
        raise TelegramError("Укажите до 50 номеров известных публикаций этого источника.")
    ids = list(dict.fromkeys(ids))
    if not ids:
        return [], []

    async def fetch(client, peer):
        messages = await client.get_messages(peer, ids=ids)
        existing = {msg.id: msg for msg in messages if msg is not None}
        if (len(messages) != len(ids) or not existing.keys() <= set(ids) or
                len(existing) != sum(m is not None for m in messages)):
            raise TelegramError("Telegram вернул неполный ответ. Повторите проверку позже.")
        posts = [_post(name, existing[i]) for i in ids if i in existing]
        _attach_albums(posts, existing.values(), peer)
        return posts, [i for i in ids if i not in existing]

    return _read(name, fetch)


def sample(source: str) -> list[dict]:
    """A single linked post, or one pinned message and at most two recent posts."""
    name, fixed = _source(source)

    async def fetch(client, peer):
        from telethon.tl.types import InputMessagesFilterPinned
        if fixed:
            msg = await client.get_messages(peer, ids=fixed)
            return [_post(name, msg)] if msg else []
        result = {}
        async for msg in client.iter_messages(peer, filter=InputMessagesFilterPinned(), limit=1):
            result[msg.id] = {**_post(name, msg), "pinned": True}
        async for msg in client.iter_messages(peer, limit=2):
            result.setdefault(msg.id, _post(name, msg))
        return list(result.values())

    return _read(name, fetch)


def poll(source: str, cursor: int | None, limit=30) -> tuple[list[dict], int]:
    """Start at the current head, then read new ids in ascending order."""
    name, fixed = _source(source)
    n = _limit(limit)
    if cursor is not None and (type(cursor) is not int or cursor < 0):
        raise TelegramError("Неверная позиция чтения Telegram.")
    if fixed:
        return [], fixed

    async def fetch(client, peer):
        if cursor is None:
            async for msg in client.iter_messages(peer, limit=1):
                return [], msg.id
            return [], 0
        batch = []
        async for msg in client.iter_messages(peer, min_id=cursor, reverse=True, limit=n):
            if msg.id > cursor:
                batch.append(msg)
        rows = [_post(name, msg) for msg in batch]
        _attach_albums(rows, batch, peer)
        return rows, max((r["id"] for r in rows), default=cursor)

    return _read(name, fetch)


def acknowledge(source: str, cursor: int, expected_peer: int | None) -> dict:
    """Confirm only a durable live-feed position, never all messages (max_id=0)."""
    from telethon import functions
    name, fixed = _source(source)
    if fixed or type(cursor) is not int or not 0 < cursor < 2**31:
        raise TelegramError("Нужен канал и сохранённая позиция чтения.")

    async def confirm(client, peer):
        if expected_peer is not None and peer.id != expected_peer:
            raise TelegramError("Изменился идентификатор канала Telegram.")
        if not await client.send_read_acknowledge(peer, max_id=cursor):
            raise TelegramError("Telegram не принял отметку о прочтении.")
        result = await client(functions.messages.GetPeerDialogsRequest([peer]))
        for dialog in result.dialogs:
            if getattr(dialog.peer, "channel_id", None) == peer.id and dialog.read_inbox_max_id >= cursor:
                return dict(through=cursor, unread=dialog.unread_count, peer=peer.id)
        raise TelegramError("Telegram не подтвердил позицию чтения в этом аккаунте.")

    return _read(name, confirm)


def album(source: str, post_id: int, *, expected_fingerprint: str | None = None) -> list[bytes]:
    """Fetch one post and related photos, never expanding a single-post permission."""
    name, fixed = _source(source)
    if type(post_id) is not int or not 0 < post_id < 2**31 or (fixed and fixed != post_id):
        raise TelegramError("Неверный номер публикации Telegram.")

    async def fetch(client, peer):
        if peer.noforwards:
            return []
        post = await client.get_messages(peer, ids=post_id)
        if not post or post.id != post_id or post.noforwards:
            return []
        if expected_fingerprint:
            from domain import digest
            if digest(post.raw_text or '')!=expected_fingerprint:
                raise TelegramError('Публикация изменилась после сбора.')
        messages = [post]
        if post.grouped_id and not fixed:
            messages.extend(await _album_siblings(client, peer, [post]))
        images = []
        for msg in sorted(messages, key=lambda m: m.id):
            if not msg.photo or msg.noforwards:
                continue
            blob = await client.download_media(msg.photo, file=bytes)
            if not blob:
                raise TelegramError("Не удалось загрузить все снимки альбома.")
            if len(blob) <= 10_000_000:
                images.append(blob)
        return images

    return _read(name, fetch)


def photo(source: str, post_id: int) -> bytes | None:
    name, fixed = _source(source)
    if type(post_id) is not int or post_id < 1 or (fixed and fixed != post_id):
        raise TelegramError("Неверный номер публикации Telegram.")

    async def fetch(client, peer):
        if peer.noforwards:
            return None
        msg = await client.get_messages(peer, ids=post_id)
        if not msg or not msg.photo or msg.noforwards:
            return None
        data = await client.download_media(msg.photo, file=bytes)
        return data if data and len(data) <= 10_000_000 else None

    return _read(name, fetch)


def _photo_format(photo):
    if photo.startswith(b'\x89PNG'):
        return 'png', 'png'
    if photo[8:12] == b'WEBP':
        return 'webp', 'webp'
    return 'jpg', 'jpeg'


def _reply(reply_to):
    if reply_to is None:
        return None
    if type(reply_to) is not int or reply_to<=0:
        raise TelegramError("Некорректный ID сообщения.")
    return {"message_id":reply_to,"allow_sending_without_reply":False}


def _payload(chat, text, image, reply_to=None, *, topic=None, quiet=False):
    reply=_reply(reply_to)
    if not text.strip() or len(text) > (1024 if image else 4096):
        raise TelegramError("Проверьте длину сообщения для Telegram.")
    if isinstance(image, bytes):
        if len(image) > 10_000_000:
            raise TelegramError("Фотография превышает лимит Telegram.")
        boundary = secrets.token_hex(24)
        ext, mime = _photo_format(image)
        reply_field=(f'--{boundary}\r\nContent-Disposition: form-data; name="reply_parameters"\r\n\r\n{json.dumps(reply)}\r\n' if reply else "")
        topic_fields=(f'--{boundary}\r\nContent-Disposition: form-data; name="message_thread_id"\r\n\r\n{topic}\r\n' if topic else '')
        if quiet:
            topic_fields+=f'--{boundary}\r\nContent-Disposition: form-data; name="disable_notification"\r\n\r\ntrue\r\n'
        head = (
            topic_fields + reply_field +
            f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{text}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="photo.{ext}"\r\n'
            f'Content-Type: image/{mime}\r\n\r\n'
        )
        body = head.encode() + image + f"\r\n--{boundary}--\r\n".encode()
        return body, f"multipart/form-data; boundary={boundary}"
    if image:
        try:
            url = urlsplit(image)
        except ValueError:
            raise TelegramError("Некорректный адрес фотографии.") from None
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise TelegramError("Нужен открытый HTTPS-адрес фотографии.")
        fields = {"chat_id": chat, "caption": text, "photo": image}
    else:
        fields = {"chat_id": chat, "text": text, "link_preview_options": {"is_disabled": True}}
    if reply:
        fields["reply_parameters"]=reply
    if topic:
        fields['message_thread_id']=topic
    if quiet:
        fields['disable_notification']=True
    return json.dumps(fields).encode(), "application/json"


def _caption(text):
    if len(text.encode('utf-16-le')) <= 2048:
        return text
    # Keep the source link even if the description exceeds Telegram's caption size.
    lines=text.splitlines()
    tail_lines=[]
    while lines and re.search(r"https://|http://",lines[-1]):
        tail_lines.insert(0,lines.pop())
    prefix,sep,tail=("\n".join(lines),"\n","\n".join(tail_lines)) if tail_lines else text.rpartition("\n")
    if not sep:
        prefix,tail=text,''
    elif len(tail.encode('utf-16-le'))>1900:
        tail='\n'.join(tail.splitlines()[-2:])
        if len(tail.encode('utf-16-le'))>1900:
            tail=tail.splitlines()[-1]
    limit = 2048 - len(('…\n'+tail).encode('utf-16-le'))
    return prefix.encode('utf-16-le')[:limit].decode('utf-16-le','ignore')+'…\n'+tail


def _group_payload(chat, caption, photos,reply_to=None, *, topic=None, quiet=False):
    boundary = secrets.token_hex(24)
    media = []
    parts = []
    def field(name, data, extra=''):
        header = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n\r\n'
        parts.extend((header.encode(),data,b'\r\n'))
    field('chat_id',chat.encode())
    if topic:
        field('message_thread_id',str(topic).encode())
    reply=_reply(reply_to)
    if reply:
        field('reply_parameters',json.dumps(reply).encode())
    if not caption or quiet:
        field('disable_notification',b'true')
    for i, photo in enumerate(photos):
        name = f'frame{i}'
        if isinstance(photo,str):
            media.append(dict(type='photo',media=photo))
        else:
            ext, mime = _photo_format(photo)
            field(name,photo,f'; filename="{name}.{ext}"\r\nContent-Type: image/{mime}')
            media.append(dict(type='photo',media='attach://'+name))
    if caption:
        media[0]['caption']=caption
    field('media',json.dumps(media,ensure_ascii=False).encode())
    parts.append(f'--{boundary}--\r\n'.encode())
    return b''.join(parts),f'multipart/form-data; boundary={boundary}'


def send(text: str, photo_url: str | bytes | list[bytes|str] | None = None, *, reply_to=None) -> int:
    """Pin the recipient once. Never repeat a partially delivered album."""
    bot = _bot()
    if not bot:
        raise TelegramError("Не настроен бот Telegram или получатель.")
    token, chat = bot
    _reply(reply_to)
    if isinstance(photo_url,list):
        allowed=lambda p: isinstance(p,bytes) and bool(p) and len(p)<=10_000_000 or isinstance(p,str) and urlsplit(p).scheme=='https' and bool(urlsplit(p).hostname) and not urlsplit(p).username and not urlsplit(p).password
        if not text.strip() or any(not allowed(p) for p in photo_url):
            raise TelegramError('Проверьте подпись и размер фотографий.')
        photos=list(dict.fromkeys(photo_url))
        if len(photos)>1:
            first=None
            while photos:
                # With 11 left use 9+2, so all parts are valid media groups.
                n=9 if len(photos)==11 else 10
                batch,photos=photos[:n],photos[n:]
                body,kind=_group_payload(chat,_caption(text) if first is None else '',batch,reply_to or first)
                try:
                    mid=_request(token,'sendMediaGroup',body,kind,len(batch))
                except TelegramError:
                    if first is not None:
                        raise TelegramError('Альбом передан частично.',uncertain=True,message_id=first) from None
                    raise
                if first is None:
                    first=mid
            return first
        photo_url=photos[0] if photos else None
    if photo_url:
        text=_caption(text)
    body, content_type = _payload(chat, text, photo_url,reply_to)
    method = "sendPhoto" if photo_url else "sendMessage"
    return _request(token,method,body,content_type)


def _request(token,method,body,content_type,count=1,*,return_ids=False):
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=60 if count>1 else 20)
    try:
        conn.request("POST", f"/bot{token}/{method}", body, {"Content-Type": content_type})
        reply = conn.getresponse()
        result = json.loads(reply.read(1_000_000))
        if result.get("ok") is True and reply.status == 200:
            if count>1:
                rows=result["result"]
                if len(rows)!=count or not all(m.get('message_id') for m in rows):
                    raise TelegramError('Не все фотографии подтверждены Telegram.',uncertain=True)
                ids=[int(record['message_id']) for record in rows]
                return ids if return_ids else ids[0]
            mid=int(result['result']['message_id'])
            return [mid] if return_ids else mid
        retry = result.get("parameters", {}).get("retry_after")
        description=str(result.get('description','')).casefold()
        reason=('Telegram не смог загрузить фото.' if any(v in description for v in ('http url','failed to get','web page content','file identifier')) else
                'Telegram отклонил размер или формат фото.' if any(v in description for v in ('photo_invalid','image_process','photo dimensions','file is too big','file too large')) else
                'Исходное сообщение для ответа не найдено.' if 'message to be replied' in description else
                'Telegram просит паузу.' if reply.status==429 else f'Telegram отклонил уведомление (HTTP {reply.status}).')
        raise TelegramError(reason,
                            retry_after=retry if isinstance(retry, int) and retry > 0 else None,
                            uncertain=reply.status >= 500 or result.get('ok') is not False)
    except TelegramError:
        raise
    except Exception:
        raise TelegramError("Исход отправки в Telegram неизвестен.", uncertain=True) from None
    finally:
        conn.close()

def notification_history(limit=500):
    """Read only previously generated alerts from the configured notification chat."""
    config=_reader()
    bot=_bot()
    if not config or not bot:
        raise TelegramError("Не подключен получатель или сессия Telegram.")
    _,destination=bot

    async def fetch():
        from telethon import TelegramClient,types,utils
        from telethon.errors import FloodWaitError,RPCError,UnauthorizedError
        client=TelegramClient(*config,receive_updates=False,flood_sleep_threshold=0,
                              request_retries=0,connection_retries=0,auto_reconnect=False,timeout=10)
        client.session.save_entities=False
        try:
            async with asyncio.timeout(90):
                await client.connect()
                await _require_authorized(client)
                target=None
                if destination.startswith('@'):
                    target=await client.get_entity(destination)
                    if ('@'+str(getattr(target,'username',None) or '')).lower()!=destination.lower():
                        raise TelegramError("Получатель изменился.")
                else:
                    try:
                        target=await client.get_entity(int(destination))
                    except (ValueError,TypeError):
                        async for dialog in client.iter_dialogs(limit=500):
                            if dialog.id==int(destination):
                                target=dialog.entity
                                break
                    if target is None or utils.get_peer_id(target)!=int(destination):
                        raise TelegramError("Канал уведомлений недоступен через сессию.")
                if isinstance(target,(types.ChannelForbidden,types.ChatForbidden)):
                    raise TelegramError("Канал уведомлений недоступен через сессию.")
                rows=[]
                async for msg in client.iter_messages(target,limit=min(max(limit,1),1000)):
                    text=msg.raw_text or ''
                    if 'Заказать у продавца' not in text and '#figure/' not in text:
                        continue
                    urls=re.findall(r'https?://[^\s<>]+',text)
                    rows.append(dict(id=msg.id,date=msg.date.astimezone(UTC).isoformat(),urls=urls,title=text.splitlines()[0]))
                return rows
        except FloodWaitError as exc:
            raise TelegramError("Telegram запросил паузу.",retry_after=max(1,exc.seconds)) from None
        except UnauthorizedError:
            raise TelegramError("Сессия Telegram не авторизована.") from None
        except RPCError as exc:
            raise TelegramError("Telegram отклонил сверку уведомлений: "+type(exc).__name__) from None
        finally:
            await client.disconnect()

    with _lock:
        try:
            return asyncio.run(fetch())
        except (OSError,TimeoutError,ValueError) as exc:
            raise TelegramError("Не удалось сверить историю канала уведомлений.") from None
