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
    def __init__(self, message: str, *, retry_after: int | None = None, uncertain=False):
        super().__init__(message)
        self.retry_after = retry_after
        self.uncertain = uncertain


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


async def _connected(config, name, operation):
    from telethon import TelegramClient, types
    from telethon.errors import FloodWaitError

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
            if not await client.is_user_authorized():
                raise TelegramError("Сессия Telegram не авторизована.")
            channel = await client.get_entity("@" + name)
            if not isinstance(channel, types.Channel):
                raise TelegramError("Адрес не принадлежит каналу или публичной группе.")
            names = {str(channel.username or "").lower()}
            names.update(a.username.lower() for a in channel.usernames or () if a.active)
            if name not in names:
                raise TelegramError("Публичный адрес Telegram изменился.")
            return await operation(client, channel)
    except FloodWaitError as exc:
        seconds = max(1, exc.seconds)
        raise TelegramError(f"Telegram просит паузу {seconds} с.", retry_after=seconds) from None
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


def album(source: str, post_id: int) -> list[bytes]:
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


def _payload(chat, text, image):
    if not text.strip() or len(text) > (1024 if image else 4096):
        raise TelegramError("Проверьте длину сообщения для Telegram.")
    if isinstance(image, bytes):
        if len(image) > 10_000_000:
            raise TelegramError("Фотография превышает лимит Telegram.")
        boundary = secrets.token_hex(24)
        ext, mime = _photo_format(image)
        head = (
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
    return json.dumps(fields).encode(), "application/json"


def _caption(text):
    if len(text.encode('utf-16-le')) <= 2048:
        return text
    # Keep the source link even if the description exceeds Telegram's caption size.
    prefix, sep, tail = text.rpartition('\n')
    if not sep or len(tail.encode('utf-16-le')) > 1900:
        prefix, tail = text, ''
    limit = 2048 - len(('…\n'+tail).encode('utf-16-le'))
    return prefix.encode('utf-16-le')[:limit].decode('utf-16-le','ignore')+'…\n'+tail


def _group_payload(chat, caption, photos):
    boundary = secrets.token_hex(24)
    media = []
    parts = []
    def field(name, data, extra=''):
        header = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n\r\n'
        parts.extend((header.encode(),data,b'\r\n'))
    field('chat_id',chat.encode())
    if not caption:
        field('disable_notification',b'true')
    for i, photo in enumerate(photos):
        name = f'frame{i}'
        ext, mime = _photo_format(photo)
        field(name,photo,f'; filename="{name}.{ext}"\r\nContent-Type: image/{mime}')
        media.append(dict(type='photo',media='attach://'+name))
    if caption:
        media[0]['caption']=caption
    field('media',json.dumps(media,ensure_ascii=False).encode())
    parts.append(f'--{boundary}--\r\n'.encode())
    return b''.join(parts),f'multipart/form-data; boundary={boundary}'


def send(text: str, photo_url: str | bytes | list[bytes] | None = None) -> int:
    """Pin the recipient once. Never repeat a partially delivered album."""
    bot = _bot()
    if not bot:
        raise TelegramError("Не настроен бот Telegram или получатель.")
    token, chat = bot
    if isinstance(photo_url,list):
        if not text.strip() or any(not isinstance(p,bytes) or not p or len(p)>10_000_000 for p in photo_url):
            raise TelegramError('Проверьте подпись и размер фотографий.')
        photos=list(dict.fromkeys(photo_url))
        if len(photos)>1:
            first=None
            while photos:
                # With 11 left use 9+2, so all parts are valid media groups.
                n=9 if len(photos)==11 else 10
                batch,photos=photos[:n],photos[n:]
                body,kind=_group_payload(chat,_caption(text) if first is None else '',batch)
                try:
                    mid=_request(token,'sendMediaGroup',body,kind,len(batch))
                except TelegramError:
                    if first is not None:
                        raise TelegramError('Альбом передан частично.',uncertain=True) from None
                    raise
                if first is None:
                    first=mid
            return first
        photo_url=photos[0] if photos else None
    if photo_url:
        text=_caption(text)
    body, content_type = _payload(chat, text, photo_url)
    method = "sendPhoto" if photo_url else "sendMessage"
    return _request(token,method,body,content_type)


def _request(token,method,body,content_type,count=1):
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
                return int(rows[0]['message_id'])
            return int(result["result"]["message_id"])
        retry = result.get("parameters", {}).get("retry_after")
        raise TelegramError("Telegram отклонил уведомление.",
                            retry_after=retry if isinstance(retry, int) and retry > 0 else None,
                            uncertain=reply.status >= 500)
    except TelegramError:
        raise
    except Exception:
        raise TelegramError("Исход отправки в Telegram неизвестен.", uncertain=True) from None
    finally:
        conn.close()
