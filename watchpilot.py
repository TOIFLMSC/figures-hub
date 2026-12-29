"""A local-only Telegram matching preview, separate from subscriptions and delivery."""
import re
import time
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel

import storage as s
import collection_sources
import telegram_bridge as tg
from domain import digest, match_score, norm, now


KEY = 'watchpilot'
SENT = 'watchpilot:delivery'
INTERVAL = 300
WINDOW = 100


class Command(BaseModel):
    mode: Literal['start', 'stop', 'poll', 'replay']


def _sources(c):
    return {v['url'].lower(): shop for shop in collection_sources.shops(c)
            for v in shop['sources'] if v['role'] not in ('Отзывы', 'Правила')
            and re.fullmatch(r'https://t\.me/[A-Za-z][A-Za-z0-9_]{2,31}', v['url'])}


def _interests(c):
    return [q for q in s.rows(c, 'interests') if not q.get('paused')]


def report(c):
    data = s.meta(c, KEY, {})
    channels = data.get('channels', {})
    sources = _sources(c)
    import schedule
    if schedule.read(c)['monitor']:
        sources.update({v['url']:shop for shop in collection_sources.shops(c) for v in shop['sources']
                        if v['role'] not in ('Правила','Отзывы') and v['url'].startswith('https://vk.ru/')
                        and not v['url'].split('/')[-1].startswith(('topic','wall','album','market','product'))})
    rows = []
    for url, shop in sources.items():
        state = channels.get(url, {})
        receipt = s.meta(c,'tg:read:'+url,{}) if s.meta(c,'tg:read-sources',{}).get(url)==shop['id'] else {}
        error = state.get('error') or ('Отметка о прочтении · '+receipt['error'] if receipt.get('error') else None)
        rows.append(dict(url=url, shop=shop.get('name','Магазин'), checked=state.get('checked'),
                         error=error, readThrough=receipt.get('through'), captions=state.get('captions', 0),
                         hits=state.get('hits', 0), sample=state.get('sample', False),
                         pending=state.get('run') != data.get('run')))
    return dict(active=data.get('active', False), interests=len(_interests(c)), channels=rows,
                events=data.get('events', []), delivery=s.meta(c, SENT+':album') or s.meta(c, SENT), interval=INTERVAL)


def record_live(c,url,shop,posts,cursor,sample=False):
    """Update the existing journal from the real feed, including the durable cursor."""
    data=s.meta(c,KEY,{})
    matches=_events(url,posts,shop,_interests(c),cursor,sample) if all('id' in p and 'date' in p for p in posts) else []
    events=data.setdefault('events',[])
    for event in matches:
        key=KEY+':seen:'+event['id']
        if not s.meta(c,key):
            s.remember(c,key,True)
            events.append(event)
    data['events']=sorted(events,key=lambda e:e['posted'] or e['found'],reverse=True)[:50]
    data.setdefault('channels',{})[url]=dict(cursor=cursor,checked=now(),run=data.get('run'),hits=len(matches),
                                             captions=len(posts),sample=sample)
    s.remember(c,KEY,data)


def routes(app, path, *, remote=False):
    @app.post('/api/watchpilot')
    def command(data: Command, demo: bool = False):
        if demo:
            raise HTTPException(403, 'Учебная база')
        with s.db(path) as c:
            state = s.meta(c, KEY, {})
            if data.mode != 'stop':
                from private_config import account_presence
                if not tg.reader_enabled() and not (remote and account_presence()['telegram']):
                    raise HTTPException(409, 'Сначала подключите Telegram.')
                if not _sources(c) or not _interests(c):
                    raise HTTPException(409, 'Добавьте канал магазина и активный интерес.')
                if data.mode != 'start' and not state.get('active'):
                    raise HTTPException(409, 'Запустите тестовое наблюдение.')
            state.update(active=data.mode != 'stop', run=uuid4().hex, replay=data.mode == 'replay')
            s.remember(c, KEY, state)
        return {'ok': True}


def _names(q):
    return {norm(x) for x in [q['query'], q.get('canonical', ''), *q.get('aliases', [])] if x}


def _matchers(interests, shop_id):
    # A franchise alias alone cannot identify a particular character in a cast.
    titles = set()
    for q in interests:
        if q['kind'] in ('Тайтл', 'Игра'):
            titles.update(_names(q))
    result = []
    for q in interests:
        if q.get('shop_ids') and shop_id not in q['shop_ids']:
            continue
        names = _names(q)
        if q['kind'] == 'Персонаж':
            names.difference_update(titles)
            names.difference_update(norm(v) for v in (q.get('franchise') or '').split('/'))
            names.add(norm(q['query']))
        if q['kind'] == 'NSFW':
            names.discard('18')
            names.update(('18+', 'nsfw'))
        result.append((q['query'], names))
    return result


def _matches(names, text):
    for name in names:
        if name == '18+':
            if re.search(r'(?<!\d)18\s*\+', text):
                return True
        elif name and match_score([name], text) >= (90 if len(name) >= 8 else 100):
            return True
    return False


def _preview(post, shop, matched):
    # Keep a bounded set of descriptive lines and link only to the selected source.
    lines = [re.sub(r'[\x00-\x1f\u202a-\u202e\u2066-\u2069]', '', line).strip()
             for line in post['text'].splitlines()]
    lines = [line for line in lines if line and not re.search(r'@|://|t\.me/|vk\.', line, re.I)]
    facts = [re.sub('^фулл цена','Полная цена',line[:100],flags=re.I) for line in lines[1:] if re.match(
        r'(полная стоимость|фулл цена|цена|стоимость|депозит|тираж|размер|высота|масштаб|релиз|примерная дата релиза)(?=\s*[:—\d])',
        line, re.I)]
    if len([x for x in facts if re.match(r'полная (стоимость|цена)|цена',x,re.I)])>1:
        facts=['В публикации несколько комплектаций. Сравните цены по ссылке.']
    if any(re.match(r'депозит|цена|полная',x,re.I) for x in facts):
        facts.append('Итог до Москвы требует проверки условий магазина.')
    return '\n'.join([f"Figures Hub · {' '.join(shop.split())[:65]}", (lines or ['Публикация магазина'])[0][:130],
                      *facts[:7], 'Совпало · ' + ', '.join(matched)[:90], post['url']])


def _batch(url, cursor, replay):
    if cursor is None or replay:
        _, head = tg.poll(url, None)
        # A replay must not skip an unread backlog or reset an existing cursor.
        if cursor is None or head - cursor <= WINDOW:
            posts, _ = tg.poll(url, max(0, head - WINDOW), WINDOW) if head else ([], 0)
            return [p for p in posts if p['id'] <= head], max(cursor or 0, head), head
    posts, latest = tg.poll(url, cursor, WINDOW)
    return posts, latest, None


def _events(url, posts, shop, interests, previous, sample):
    import sale_policy
    matchers = _matchers(interests, shop['id'])
    events = []
    for post in posts:
        valid=(post['url'] == url+'/'+str(post['id']) or
               (post.get('source')==url and url.startswith('https://vk.ru/') and
                bool(re.fullmatch(r'https://vk.ru/wall-[1-9]\d*_'+str(post['id']),post['url']))))
        if not post['text'].strip() or not valid or sale_policy.bookari_live_photo(post):
            continue
        if re.search(r'\b(?:брелок|брелоки|брелки|значок|постер|футболка|keychain|keyring)\b',post['text'].strip().splitlines()[0],re.I):
            continue
        names = [label for label, terms in matchers if _matches(terms, post['text'])]
        if not names:
            continue
        eid = digest(url, 'album' if post.get('album') else 'post', post.get('album') or post['id'])
        events.append(dict(id=eid, source=url, url=post['url'], posted=post['date'],
                           sample=post.get('historical', sample and (previous is None or post['id'] <= previous)),
                           found=now(), text=_preview(post, shop.get('name','Магазин'), names),
                           version=digest(post['text']), photo=post['id'] in post.get('photo_ids', []) or bool(post.get('images'))))
    return events


def tick(path):
    """One channel per turn. Never persist unrelated captions or advance regular feed cursors."""
    with s.db(path) as c:
        data = s.meta(c, KEY, {})
        if not data.get('active') or not tg.reader_enabled():
            return
        channels = data.get('channels', {})
        interests = _interests(c)
        for url, shop in _sources(c).items():
            prior = channels.get(url, {})
            fresh = prior.get('run') != data['run']
            if prior.get('retry', 0) <= time.time() and (fresh or prior.get('due', 0) <= time.time()):
                break
        else:
            return
        if not interests:
            return
    cursor = prior.get('cursor')
    try:
        posts, latest, sample = _batch(url, cursor, data['replay'] and fresh)
        matches = _events(url, posts, shop, interests, cursor, sample is not None)
        result = dict(cursor=latest, captions=sum(bool(p['text'].strip()) for p in posts),
                      sample=sample is not None, hits=0)
    except tg.TelegramError as exc:
        matches = []
        delay = max(60, exc.retry_after or 0)
        result = dict(cursor=cursor, retry=time.time() + delay, error=str(exc))
    except (KeyError, ValueError, TypeError):
        # A malformed caption must not stop unrelated worker jobs or advance the cursor.
        matches = []
        result = dict(cursor=cursor, error='Не удалось разобрать публикации канала.')
    with s.db(path) as c:
        current = s.meta(c, KEY)
        if (current['run'] != data['run'] or _sources(c).get(url) != shop
                or _interests(c) != interests):
            return
        events = current.setdefault('events', [])
        for event in matches:
            key = KEY + ':seen:' + event['id']
            if s.meta(c, key):
                continue
            s.remember(c, key, True)
            result['hits'] += 1
            events.append(event)
        current['events'] = sorted(events, key=lambda e: e['posted'], reverse=True)[:50]
        result.update(run=data['run'], checked=now(), due=time.time() + INTERVAL)
        current.setdefault('channels', {})[url] = result
        s.remember(c, KEY, current)


def send_once(path, event_id, expected_chat, *, approved=False, album_test=False):
    """Explicit operator action only. No route, scheduler or automated retries."""
    import private_config
    from connections import lock
    if approved is not True:
        raise ValueError('Нужно разрешение владельца на конкретное уведомление.')
    receipt_key=SENT+':album' if album_test else SENT
    with lock:
        saved = private_config.read('bot.json')
        if (not tg.bot_enabled() or saved.get('chat') != expected_chat
                or tg._bot() != (saved.get('token'), expected_chat)):
            raise ValueError('Проверьте сохранённого получателя.')
        with s.db(path) as c:
            import forum
            if forum.active(c):
                raise ValueError('Рассылка настроена по темам Figures Hub.')
            if (s.meta(c, 'bot_test', {}).get('state') != 'Доставлено в Telegram'
                    or s.meta(c, receipt_key)):
                raise ValueError('Получатель не проверен или попытка уже выполнялась.')
            event = next((v for v in s.meta(c, KEY, {}).get('events', []) if v['id'] == event_id), None)
            if not event or event['source'] not in _sources(c):
                raise LookupError('Совпадение уже недоступно.')
        url = event['source']
        mid = int(event['url'].rsplit('/', 1)[-1])
        rows, missing = tg.recheck(url, [mid])
        if missing or len(rows) != 1 or digest(rows[0]['text']) != event['version']:
            raise ValueError('Публикация изменилась или недоступна.')
        photos = tg.album(url, mid)
        if (album_test and len(photos)<2) or (event.get('photo') and not photos):
            raise ValueError('Фотографии публикации больше недоступны.')
        with s.db(path) as c:
            if s.meta(c, receipt_key) or private_config.read('bot.json') != saved or url not in _sources(c):
                raise ValueError('Проверьте настройки и историю отправки.')
            attempt = dict(event=event_id, at=now(), status='Отправка начата')
            s.remember(c, receipt_key, attempt)
        try:
            message_id = tg.send(event['text'], photos)
            attempt.update(status='Доставлено в Telegram', message=message_id, photos=len(set(photos)))
        except tg.TelegramError as exc:
            attempt.update(status='Исход неизвестен' if exc.uncertain else 'Отклонено Telegram')
        with s.db(path) as c:
            s.remember(c, receipt_key, attempt)
        return attempt
