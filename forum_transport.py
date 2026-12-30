"""Explicit private Telegram peers for the owner-configured Figures Hub forum."""
import asyncio
import http.client
import json
import re
import hashlib

import telegram_bridge as tg


def _call(method,payload=None):
    bot=tg._bot()
    if not bot:
        raise tg.TelegramError('Бот не подключён.')
    conn=http.client.HTTPSConnection('api.telegram.org',timeout=25)
    try:
        conn.request('POST',f'/bot{bot[0]}/{method}',json.dumps(payload or {}).encode(),{'Content-Type':'application/json'})
        response=conn.getresponse()
        data=json.loads(response.read(1_000_000))
        if not data.get('ok'):
            if method=='editMessageReplyMarkup' and 'message is not modified' in data.get('description','').lower():
                return True
            raise tg.TelegramError(f'Telegram отклонил операцию (HTTP {response.status}).',retry_after=data.get('parameters',{}).get('retry_after'),uncertain=response.status>=500)
        return data['result']
    except tg.TelegramError:
        raise
    except Exception:
        raise tg.TelegramError('Исход операции Telegram неизвестен.',uncertain=True) from None
    finally:
        conn.close()


def session(operation):
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError,RPCError
    config=tg._reader()
    if not config:
        raise tg.TelegramError('Сессия Telegram недоступна.')
    async def run():
        client=TelegramClient(*config,receive_updates=False,flood_sleep_threshold=0,request_retries=0,connection_retries=0,auto_reconnect=False,timeout=10)
        client.session.save_entities=False
        try:
            async with asyncio.timeout(90):
                await client.connect()
                await tg._require_authorized(client)
                return await operation(client)
        except FloodWaitError as exc:
            raise tg.TelegramError('Telegram запросил паузу.',retry_after=max(1,exc.seconds)) from None
        except RPCError as exc:
            raise tg.TelegramError('Telegram отклонил операцию: '+type(exc).__name__) from None
        finally:
            await client.disconnect()
    with tg._lock:
        try:
            return asyncio.run(run())
        except (OSError,TimeoutError,ValueError) as exc:
            raise tg.TelegramError('Операция с сессией Telegram не подтверждена.',uncertain=True) from None


async def peer(client,chat):
    from telethon import utils,types
    if not re.fullmatch(r'-100[0-9]+',str(chat)):
        raise tg.TelegramError('Требуется сохранённый ID супергруппы или канала.')
    try:
        target=await client.get_entity(int(chat))
    except (ValueError,TypeError):
        target=None
        async for dialog in client.iter_dialogs(limit=500):
            if dialog.id==int(chat):
                target=dialog.entity
                break
    if not isinstance(target,types.Channel) or utils.get_peer_id(target)!=int(chat):
        raise tg.TelegramError('Сохранённый чат недоступен.')
    return target


async def _inbox_peer(client,chat,authorization):
    """Bind subscribed reads to the approved private source, account, and exact peer."""
    from telethon import functions,types,utils
    if not authorization:
        target=await peer(client,chat)
        if not target.creator:
            raise tg.TelegramError('Для чтения подписчиком требуется разрешение владельца Figures Hub.')
        return target
    if str(authorization.get('chat'))!=str(chat) or authorization.get('title')!='Аниме Фигурки':
        raise tg.TelegramError('Сохранённый источник не совпадает с разрешённым каналом.')
    account=await client.get_me()
    if not account or account.id!=authorization.get('account_id'):
        raise tg.TelegramError('Сессия Telegram изменилась; требуется повторное подтверждение.')
    if authorization.get('access_hash') is not None:
        target=await client.get_entity(types.InputPeerChannel(int(str(chat)[4:]),authorization['access_hash']))
        if not isinstance(target,types.Channel) or utils.get_peer_id(target)!=int(chat):
            raise tg.TelegramError('Идентификатор закрытого источника изменился.')
    else:
        target=await peer(client,chat)
    if (target.title!=authorization['title'] or target.username or any(v.active for v in getattr(target,'usernames',[]) or [])
            or not target.broadcast or target.left):
        raise tg.TelegramError('Сохранённый закрытый источник не совпадает с разрешённым каналом.')
    participation=await client(functions.channels.GetParticipantRequest(target,types.InputPeerSelf()))
    if not isinstance(participation.participant,(types.ChannelParticipantSelf,types.ChannelParticipant,types.ChannelParticipantAdmin,types.ChannelParticipantCreator)):
        raise tg.TelegramError('Аккаунт больше не является подписчиком источника.')
    return target


def authorize_subscriber_inbox(chat,cutover=None):
    """Create a read-only binding after explicit owner permission for this named source."""
    async def run(client):
        account=await client.get_me()
        authorization=dict(chat=str(chat),title='Аниме Фигурки',account_id=account.id)
        target=await _inbox_peer(client,chat,authorization)
        authorization['access_hash']=target.access_hash
        if cutover:
            from datetime import datetime
            messages=await client.get_messages(target,limit=1,offset_date=datetime.fromisoformat(cutover))
        else:
            messages=await client.get_messages(target,limit=1)
        return authorization,messages[0].id if messages else 0
    return session(run)


def inbox_head(chat):
    async def run(client):
        target=await peer(client,chat)
        if not target.creator:
            raise tg.TelegramError('Сессия должна принадлежать владельцу старого канала.')
        messages=await client.get_messages(target,limit=1)
        return messages[0].id if messages else 0
    return session(run)


def provision_group(marker,known_chat=None):
    """Reconcile by owner-only marker before creating or retrying a private forum."""
    bot=_call('getMe')
    async def run(client):
        from telethon import functions,types,utils
        from telethon.errors import ChannelInvalidError,ChannelPrivateError,ChannelPublicGroupNaError
        about='Figures Hub · личная коллекция · '+marker
        group=await peer(client,known_chat) if known_chat else None
        if not group:
            unverified=False
            async for dialog in client.iter_dialogs(limit=500):
                candidate=dialog.entity
                if isinstance(candidate,types.ChannelForbidden) and not candidate.broadcast and candidate.title=='Figures Hub':
                    unverified=True
                    continue
                if isinstance(candidate,types.Channel) and candidate.creator and candidate.megagroup and candidate.forum and candidate.title=='Figures Hub':
                    try:
                        full=await client(functions.channels.GetFullChannelRequest(candidate))
                    except (ChannelInvalidError,ChannelPrivateError,ChannelPublicGroupNaError):
                        unverified=True
                        continue
                    if full.full_chat.about==about:
                        group=candidate
                        break
            if not group and unverified:
                raise tg.TelegramError('Не удалось проверить существующую группу Figures Hub.')
        if not group:
            updates=await client(functions.channels.CreateChannelRequest(title='Figures Hub',about=about,megagroup=True,forum=True))
            group=next((c for c in updates.chats if isinstance(c,types.Channel) and c.megagroup and c.forum),None)
        if not group or not group.creator or not group.forum or group.username:
            raise tg.TelegramError('Не удалось подтвердить новую закрытую супергруппу.')
        entity=await client.get_entity('@'+bot['username'])
        if entity.id!=bot['id'] or not entity.bot:
            raise tg.TelegramError('ID бота не совпадает.')
        try:
            await client(functions.channels.GetParticipantRequest(group,entity))
        except Exception as exc:
            if type(exc).__name__!='UserNotParticipantError':
                raise
            await client(functions.channels.InviteToChannelRequest(group,[entity]))
        await client(functions.channels.EditAdminRequest(group,entity,types.ChatAdminRights(manage_topics=True,delete_messages=True),rank='Figures Hub'))
        invite=await client(functions.messages.ExportChatInviteRequest(group,title='Figures Hub'))
        return dict(chat=str(utils.get_peer_id(group)),bot_id=bot['id'],invite=invite.link)
    return session(run)


def bootstrap(marker,old_chat,known_chat=None):
    """The inbox authorization is checked separately from the new group's ownership."""
    cursor=inbox_head(old_chat)
    return dict(provision_group(marker,known_chat),inbox=str(old_chat),cursor=cursor)


def ensure_topic(chat,key,title,known=None,reserved=()):
    async def run(client):
        from telethon import functions,types
        group=await peer(client,chat)
        if known:
            result=await client(functions.messages.GetForumTopicsByIDRequest(group,[known]))
            topic=next((t for t in result.topics if isinstance(t,types.ForumTopic) and t.id==known),None)
            if topic:
                if topic.title!=title or topic.closed:
                    await client(functions.messages.EditForumTopicRequest(group,known,title=title,closed=False))
                return known
            raise tg.TelegramError('Сохранённая тема удалена; требуется проверка.')
        result=await client(functions.messages.GetForumTopicsRequest(group,None,0,0,100,q=title))
        existing=[t for t in result.topics if isinstance(t,types.ForumTopic) and t.title==title and t.id!=1 and t.id not in reserved]
        if len(existing)==1:
            if existing[0].closed:
                await client(functions.messages.EditForumTopicRequest(group,existing[0].id,closed=False))
            return existing[0].id
        if existing:
            raise tg.TelegramError('Найдено несколько одинаковых тем.')
        random_id=int.from_bytes(hashlib.sha256((str(chat)+'|'+key).encode()).digest()[:8],'big',signed=True)
        updates=await client(functions.messages.CreateForumTopicRequest(group,title,random_id=random_id))
        for update in updates.updates:
            message=getattr(update,'message',None)
            if isinstance(getattr(message,'action',None),types.MessageActionTopicCreate):
                return message.id
        raise tg.TelegramError('Создание темы не подтверждено.',uncertain=True)
    return session(run)


def close_topic(chat,topic):
    async def run(client):
        from telethon import functions
        await client(functions.messages.EditForumTopicRequest(await peer(client,chat),topic,closed=True))
    session(run)


def send(chat,topic,text,photos,*,reply_to=None,quiet=False):
    bot=tg._bot()
    if not bot or type(topic) is not int or topic<=1:
        raise tg.TelegramError('Тема Telegram не подтверждена.')
    photos=list(photos)[:10]
    if len(photos)>1:
        body,kind=tg._group_payload(str(chat),tg._caption(text),photos,reply_to,topic=topic,quiet=quiet)
        return tg._request(bot[0],'sendMediaGroup',body,kind,len(photos),return_ids=True)
    photo=photos[0] if photos else None
    body,kind=tg._payload(str(chat),tg._caption(text) if photo else text,photo,reply_to,topic=topic,quiet=quiet)
    return tg._request(bot[0],'sendPhoto' if photo else 'sendMessage',body,kind,return_ids=True)


def belongs(message,topic,bot_id):
    header=message.reply_to
    return bool(message.sender_id==bot_id and header and header.forum_topic and (header.reply_to_top_id or header.reply_to_msg_id)==topic)


def recover(chat,topic,bot_id,text,started,*,before=None,exclude=()):
    """Only reconcile an exact caption in the saved topic and time window."""
    from datetime import datetime,timezone
    async def run(client):
        target=await peer(client,chat)
        since=datetime.fromisoformat(started).astimezone(timezone.utc)
        end=datetime.fromisoformat(before).astimezone(timezone.utc) if before else None
        messages=[m async for m in client.iter_messages(target,reply_to=topic,limit=200) if m.date>=since and (not end or m.date<=end) and m.id not in exclude]
        candidates=[m for m in messages if belongs(m,topic,bot_id) and (m.raw_text or '')==text]
        if len(candidates)!=1:
            return None
        chosen=candidates[0]
        return sorted(m.id for m in messages if belongs(m,topic,bot_id) and (m.id==chosen.id or chosen.grouped_id and m.grouped_id==chosen.grouped_id))
    return session(run)


def recover_held(chat,bot_id,requests,exclude):
    """Read only the saved send windows, stopping on a Telegram rate limit."""
    from datetime import datetime,timedelta
    from telethon.errors import FloodWaitError
    async def run(client):
        target=await peer(client,chat)
        if not target.creator or not target.forum or target.username or any(v.active for v in target.usernames or ()):
            raise tg.TelegramError('Закрытая супергруппа владельца не подтверждена.')
        recovered={}
        for key,topic,text,started in requests:
            since=datetime.fromisoformat(started)
            end=since+timedelta(minutes=10)
            try:
                messages=[m async for m in client.iter_messages(target,reply_to=topic,offset_date=end,limit=200)
                          if since<=m.date<end and belongs(m,topic,bot_id)]
            except FloodWaitError as exc:
                return recovered,max(1,exc.seconds)
            matches=[m for m in messages if m.raw_text==text]
            if len(matches)!=1:continue
            hit=matches[0]
            ids=sorted(m.id for m in messages if m.id==hit.id or hit.grouped_id and m.grouped_id==hit.grouped_id)
            if not set(ids).intersection(exclude):recovered[key]=ids
        return recovered,0
    return session(run)


def delete_posts(chat,topic,bot_id,ids):
    """Delete only explicitly confirmed bot messages in one topic, including aged albums."""
    if type(topic)!=int or topic<=1 or any(type(i)!=int or i<=1 or i==topic for i in ids):
        raise tg.TelegramError('Некорректный список сообщений темы.')
    async def run(client):
        from telethon import functions,types
        target=await peer(client,chat)
        if not target.creator or not target.forum or target.username or any(v.active for v in target.usernames or ()):
            raise tg.TelegramError('Закрытая супергруппа владельца не подтверждена.')
        for start in range(0,len(ids),100):
            wanted=[i for i in ids[start:start+100] if type(i)==int and i>1 and i!=topic]
            messages=await client.get_messages(target,ids=wanted)
            present=[m for m in messages if m and not isinstance(m,types.MessageEmpty)]
            if any(m.id not in wanted or not belongs(m,topic,bot_id) for m in present):
                raise tg.TelegramError('Не совпали автор или тема сообщения избранного.')
            if present:
                await client(functions.channels.DeleteMessagesRequest(target,[m.id for m in present]))
        return True
    return session(run)


def inspect_forum(chat):
    """Enumerate topic identifiers and titles only, including unmapped topics."""
    async def run(client):
        from telethon import functions,types
        target=await peer(client,chat)
        if not target.creator or not target.forum or target.username or any(v.active for v in target.usernames or ()):
            raise tg.TelegramError('Закрытая супергруппа владельца не подтверждена.')
        cursor=(None,0,0);result={};total=None
        while True:
            response=await client(functions.messages.GetForumTopicsRequest(target,*cursor,100))
            if total is None:total=response.count
            if response.count!=total:raise tg.TelegramError('Состав тем меняется во время чтения.')
            topics=[t for t in response.topics if isinstance(t,types.ForumTopic)]
            for topic in topics:
                result[topic.id]=dict(topic=topic.id,title=topic.title,closed=bool(topic.closed))
            if len(result)==total:return list(result.values())
            if not topics or len(result)>total:raise tg.TelegramError('Полный список тем не подтверждён.')
            last=topics[-1]
            dates={m.id:m.date for m in response.messages if getattr(m,'date',None)}
            date=last.date if response.order_by_create_date else dates.get(last.top_message)
            next_cursor=(date,last.top_message,last.id)
            if not date or next_cursor==cursor:raise tg.TelegramError('Чтение списка тем не продвигается.')
            cursor=next_cursor
    return session(run)


def inspect_topic(chat,topic,bot_id,offset=0,limit=100):
    """Read only identifiers and ownership in one previously configured private topic."""
    if type(topic)!=int or topic<=1 or type(offset)!=int or offset<0 or not 1<=limit<=200:
        raise tg.TelegramError('Некорректная тема или позиция контрольного чтения.')
    async def run(client):
        from telethon import functions,types
        target=await peer(client,chat)
        if not target.creator or not target.forum or target.username or any(v.active for v in target.usernames or ()):
            raise tg.TelegramError('Закрытая супергруппа владельца не подтверждена.')
        result=await client(functions.messages.GetForumTopicsByIDRequest(target,[topic]))
        entry=next((t for t in result.topics if isinstance(t,types.ForumTopic) and t.id==topic),None)
        if not entry:
            if any(getattr(t,'id',None)==topic and isinstance(t,types.ForumTopicDeleted) for t in result.topics):
                return dict(exists=False,topic=topic,bot_ids=[],other_ids=[],done=True,cursor=None)
            raise tg.TelegramError('Отсутствие темы Telegram не подтверждено.')
        messages=[m async for m in client.iter_messages(target,reply_to=topic,offset_id=offset,limit=limit+1)]
        page=messages[:limit];bot_ids=[];other_ids=[]
        for message in page:
            if message.id==topic:continue
            header=message.reply_to
            if not header or not header.forum_topic or (header.reply_to_top_id or header.reply_to_msg_id)!=topic:
                raise tg.TelegramError('Контрольное чтение вернуло сообщение с неизвестной принадлежностью к теме.')
            (bot_ids if belongs(message,topic,bot_id) else other_ids).append(message.id)
        more=len(messages)>limit
        return dict(exists=True,topic=topic,title=entry.title,closed=bool(entry.closed),bot_ids=bot_ids,other_ids=other_ids,
                    done=not more,cursor=page[-1].id if more else None)
    return session(run)


def delete_archived_topic(chat,topic,bot_id,approved):
    """Only after the separate approved inventory has identified a closed archived topic."""
    cursor=0
    while True:
        info=inspect_topic(chat,topic,bot_id,offset=cursor)
        if not info['exists']:return True
        if (not info['closed'] or info['title']!=approved['title'] or not set(info['bot_ids'])<=set(approved['bot_ids'])
                or not set(info['other_ids'])<=set(approved['other_ids'])):
            raise tg.TelegramError('Архивная тема изменилась после подтверждения.')
        if info['done']:break
        if not info['cursor'] or cursor and info['cursor']>=cursor:raise tg.TelegramError('Чтение архивной темы не продвигается.')
        cursor=info['cursor']
    return bool(_call('deleteForumTopic',dict(chat_id=chat,message_thread_id=topic)))


def verify_controls(chat,topic,bot_id,controls):
    """Compare the real inline buttons and parent message against the local ledger."""
    async def run(client):
        from telethon import types
        target=await peer(client,chat)
        for start in range(0,len(controls),100):
            batch=controls[start:start+100];expected={item['message']:item for item in batch}
            messages=await client.get_messages(target,ids=list(expected))
            checked=set()
            for message in messages:
                if not message or isinstance(message,types.MessageEmpty):continue
                item=expected.get(message.id)
                if not item or not belongs(message,topic,bot_id) or message.reply_to.reply_to_msg_id!=item['root']:
                    raise tg.TelegramError('Кнопки не привязаны к подтверждённой карточке.')
                markup=message.reply_markup
                if not isinstance(markup,types.ReplyInlineMarkup):raise tg.TelegramError('У карточки отсутствуют inline-кнопки.')
                actual=[]
                for row in markup.rows:
                    if any(not isinstance(button,types.KeyboardButtonCallback) for button in row.buttons):
                        raise tg.TelegramError('Тип кнопки карточки изменился.')
                    actual.append([dict(text=button.text,callback_data=button.data.decode('utf-8')) for button in row.buttons])
                if actual!=item['keyboard']['inline_keyboard']:raise tg.TelegramError('Кнопки карточки не соответствуют библиотеке.')
                checked.add(message.id)
            if checked!=set(expected):raise tg.TelegramError('Не все сообщения с кнопками найдены.')
        return True
    return session(run) if controls else True


def inbox_page(chat,cursor,authorization=None):
    """Only forward references and local IDs leave the private-reader adapter."""
    async def run(client):
        target=await _inbox_peer(client,chat,authorization)
        from telethon import types
        from telethon.errors import ChannelInvalidError,ChannelPrivateError,ChannelPublicGroupNaError
        messages=[m async for m in client.iter_messages(target,min_id=cursor,reverse=True,limit=100)]
        # If a page ends inside an album, the caption may be on the next page.
        # Keep the entire trailing group behind the checkpoint.
        if len(messages)==100 and getattr(messages[-1],'grouped_id',None):
            group=messages[-1].grouped_id
            boundary=next((i for i in range(len(messages)-1,-1,-1)
                           if getattr(messages[i],'grouped_id',None)!=group),None)
            if boundary is not None:
                messages=messages[:boundary+1]
        rows=[]
        for msg in messages:
            head=getattr(msg,'fwd_from',None)
            if not head:
                continue
            origin=None
            if isinstance(getattr(head,'from_id',None),types.PeerChannel) and getattr(head,'channel_post',None):
                candidate=getattr(getattr(msg,'forward',None),'chat',None)
                if getattr(candidate,'id',None)!=head.from_id.channel_id:
                    try:
                        candidate=await client.get_entity(head.from_id)
                    except (ChannelInvalidError,ChannelPrivateError,ChannelPublicGroupNaError,ValueError,TypeError):
                        candidate=None
                if getattr(candidate,'id',None)==head.from_id.channel_id:
                    origin=candidate
            url=('https://t.me/'+origin.username+'/'+str(head.channel_post)) if origin and getattr(origin,'username',None) else ''
            rows.append(dict(id=msg.id,group=str(getattr(msg,'grouped_id',None) or msg.id),url=url,
                             has_caption=bool(getattr(msg,'raw_text',None))))
        return rows,max((m.id for m in messages),default=cursor)
    return session(run)
