"""Owner-authorized Telegram callbacks and durable per-album controls."""
import json
import os
import time
import sqlite3

import families
import forum
import forum_transport as transport
import my_collection
import storage as s
import telegram_bridge as tg
from domain import now


TEXT='Действия с фигуркой'


def setup(c):
    c.execute("""CREATE TABLE IF NOT EXISTS forum_controls(
        route TEXT,family TEXT,root INTEGER,thread INTEGER,message_id INTEGER,
        state TEXT,signature TEXT DEFAULT '',started TEXT,retry REAL DEFAULT 0,error TEXT DEFAULT '',
        PRIMARY KEY(route,family,root))""")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS forum_control_message ON forum_controls(message_id) WHERE message_id IS NOT NULL")
    c.execute("UPDATE forum_controls SET state='unknown' WHERE state='sending'")


def authorize(path,*,include_second=False):
    """The owner has explicitly confirmed both human accounts in this private forum."""
    with s.db(path) as c:
        cfg=forum.config(c)
    async def check(client):
        group=await transport.peer(client,cfg['chat'])
        me=await client.get_me()
        if not group.creator or not group.forum or group.username or any(v.active for v in group.usernames or []):
            raise tg.TelegramError('Закрытая супергруппа не подтверждена.')
        humans=[u.id for u in await client.get_participants(group,limit=10) if not u.bot]
        if me.id not in humans or include_second and len(humans)!=2:
            raise tg.TelegramError('Не совпал согласованный состав участников.')
        return sorted(humans if include_second else [me.id])
    ids=transport.session(check)
    with s.db(path) as c:
        if forum.config(c)!=cfg:
            raise tg.TelegramError('Настройки группы изменились.')
        s.remember(c,'forum:button-owners',dict(chat=cfg['chat'],ids=ids))
        s.remember(c,'forum:buttons-error','')
    return len(ids)


def _personal(c):
    fav={families.resolve(c,r[0]) for r in c.execute('SELECT DISTINCT m.family FROM family_members m JOIN editions e ON e.key=m.edition WHERE e.favorite=1')}
    return fav,my_collection.report(c)


def markup(family,favorites,collection):
    selected=family in favorites
    status=collection.get(family,{}).get('status')
    label=my_collection.STATUSES.get(status,'К покупке')+(' ✓' if status else '')
    keyboard={'inline_keyboard':[[{'text':'✓ В избранном' if selected else 'В избранное','callback_data':'unfav' if selected else 'fav'},
                                  {'text':label,'callback_data':'buy'}]]}
    return keyboard,s.digest(selected,status)


def _control(c,row):
    return c.execute('SELECT * FROM forum_controls WHERE route=? AND family=? AND root=?',(row['route'],row['family'],row['root'])).fetchone()


def _complete_control(c,row,mid,signature):
    c.execute("UPDATE forum_controls SET message_id=?,state='ready',signature=?,error='',retry=0 WHERE route=? AND family=? AND root=?",
              (mid,signature,row['route'],row['family'],row['root']))
    p=c.execute('SELECT ids FROM forum_posts WHERE route=? AND family=? AND root=?',(row['route'],row['family'],row['root'])).fetchone()
    if p:
        ids=json.loads(p['ids'])
        if mid not in ids:
            c.execute('UPDATE forum_posts SET ids=? WHERE route=? AND family=? AND root=?',(s.dump([*ids,mid]),row['route'],row['family'],row['root']))


def _recover_control(cfg,row):
    async def read(client):
        from datetime import datetime,timezone
        target=await transport.peer(client,cfg['chat'])
        since=datetime.fromisoformat(row['started']).astimezone(timezone.utc)
        found=[]
        async for message in client.iter_messages(target,reply_to=row['thread'],limit=250):
            header=message.reply_to
            if message.date<since:break
            if transport.belongs(message,row['thread'],cfg['bot_id']) and header.reply_to_msg_id==row['root'] and message.raw_text==TEXT:
                found.append(message.id)
        return found[0] if len(found)==1 else None
    return transport.session(read)


def control_tick(path):
    if os.getenv('FIGURES_HUB_ALERTS')!='1':return False
    with s.db(path) as c:
        cfg=forum.config(c);owners=s.meta(c,'forum:button-owners',{})
        if not cfg.get('chat') or owners.get('chat')!=cfg['chat'] or not owners.get('ids') or s.meta(c,'notifications:hold',False):return False
        wait=s.meta(c,'forum:controls-next',0)
        if time.time()<wait:return False
        personal=_personal(c)
        rows=[dict(r) for r in c.execute("""SELECT p.route,p.family,p.root,p.updated,t.thread,b.state,b.message_id,b.signature,b.started,b.retry
                  FROM forum_posts p JOIN forum_topics t ON t.route=p.route LEFT JOIN forum_controls b ON b.route=p.route AND b.family=p.family AND b.root=p.root
                  WHERE p.state='sent' AND p.root IS NOT NULL AND t.state='ready' ORDER BY p.updated DESC""")]
        edit=None;create=None
        for row in rows:
            if not forum.route_allowed(c,row['route']):continue
            family=families.resolve(c,row['family']);keyboard,sig=markup(family,*personal)
            if row['state']=='ready' and row['signature']!=sig and (row['retry'] or 0)<=time.time():
                edit=(row,keyboard,sig);break
            if create is None and (row['state'] is None or row['state'] in ('retry','unknown') and (row['retry'] or 0)<=time.time()):
                create=(row,keyboard,sig)
        choice=edit or create
    if not choice:return False
    row,keyboard,sig=choice
    with forum._guard:
        with s.db(path) as c:
            if os.getenv('FIGURES_HUB_ALERTS')!='1' or s.meta(c,'notifications:hold',False) or forum.config(c)!=cfg or not forum.route_allowed(c,row['route']):return False
            current=c.execute("SELECT state,root FROM forum_posts WHERE route=? AND family=?",(row['route'],row['family'])).fetchone()
            if not current or current['state']!='sent' or current['root']!=row['root']:return False
            saved=_control(c,row)
            if (saved['state'] if saved else None)!=row['state']:return False
            if saved and (saved['message_id']!=row['message_id'] or saved['signature']!=row['signature'] or saved['retry']>time.time()):return False
            if not edit and row['state']!='unknown':
                c.execute("""INSERT INTO forum_controls(route,family,root,thread,state,started) VALUES(?,?,?,?,'sending',?)
                   ON CONFLICT(route,family,root) DO UPDATE SET state='sending',started=excluded.started,error=''""",(row['route'],row['family'],row['root'],row['thread'],now()))
        try:
            if edit:
                transport._call('editMessageReplyMarkup',dict(chat_id=cfg['chat'],message_id=row['message_id'],reply_markup=keyboard))
                mid=row['message_id']
            elif row['state']=='unknown':
                mid=_recover_control(cfg,row)
                if not mid:
                    with s.db(path) as c:
                        c.execute('UPDATE forum_controls SET retry=?,error=? WHERE route=? AND family=? AND root=?',(time.time()+600,'Исход сообщения с кнопками требует сверки',row['route'],row['family'],row['root']))
                    return True
                transport._call('editMessageReplyMarkup',dict(chat_id=cfg['chat'],message_id=mid,reply_markup=keyboard))
            else:
                result=transport._call('sendMessage',dict(chat_id=cfg['chat'],message_thread_id=row['thread'],text=TEXT,reply_parameters=dict(message_id=row['root'],allow_sending_without_reply=False),reply_markup=keyboard,disable_notification=True))
                mid=result.get('message_id')
                if type(mid) is not int or mid<=0:raise tg.TelegramError('Исход кнопок неизвестен.',uncertain=True)
            with s.db(path) as c:
                _complete_control(c,row,mid,sig)
                s.remember(c,'forum:controls-next',time.time()+3)
        except tg.TelegramError as exc:
            with s.db(path) as c:
                state='ready' if edit else 'unknown' if exc.uncertain or row['state']=='unknown' else 'retry'
                c.execute('UPDATE forum_controls SET state=?,retry=?,error=? WHERE route=? AND family=? AND root=?',(state,time.time()+(exc.retry_after or 120),str(exc),row['route'],row['family'],row['root']))
                s.remember(c,'forum:controls-next',time.time()+(exc.retry_after or 3))
    return True


def callback(c,query):
    cfg=forum.config(c);allowed=s.meta(c,'forum:button-owners',{})
    user=query.get('from',{}).get('id');msg=query.get('message') or {};chat=msg.get('chat',{}).get('id')
    if allowed.get('chat')!=cfg.get('chat') or user not in allowed.get('ids',[]) or str(chat)!=str(cfg.get('chat')):
        return 'Доступ только владельцу коллекции.'
    control=c.execute('SELECT * FROM forum_controls WHERE message_id=? AND state=?',(msg.get('message_id'),'ready')).fetchone()
    if not control or msg.get('message_thread_id',control['thread'])!=control['thread']:
        return 'Эта кнопка больше не связана с карточкой.'
    post=c.execute('SELECT root,state FROM forum_posts WHERE route=? AND family=?',(control['route'],control['family'])).fetchone()
    if not post or post['root']!=control['root'] or post['state'] in ('deleted','deleting','delete_pending'):
        return 'Публикация устарела.'
    family=families.resolve(c,control['family']);action=query.get('data')
    if action in ('fav','unfav'):
        my_collection.favorite(c,family,action=='fav')
        return 'Добавлено в избранное' if action=='fav' else 'Убрано из избранного'
    if action=='buy':
        item=my_collection.set_status(c,family,'add')
        return 'Моя коллекция · '+my_collection.STATUSES[item['status']]
    return 'Неизвестное действие.'


def poll(path):
    with s.db(path) as c:
        cfg=forum.config(c);owners=s.meta(c,'forum:button-owners',{})
        if not cfg.get('chat') or owners.get('chat')!=cfg['chat'] or not owners.get('ids') or time.time()<s.meta(c,'forum:callback-next',0):return False
        cursor=s.meta(c,'forum:callback-cursor',0)
        if time.time()-s.meta(c,'forum:callback-seen',time.time())>7*86400:cursor=0
    try:
        updates=transport._call('getUpdates',dict(offset=cursor,timeout=0,allowed_updates=['callback_query'],limit=30))
    except tg.TelegramError as exc:
        with s.db(path) as c:
            s.remember(c,'forum:buttons-error',str(exc));s.remember(c,'forum:callback-next',time.time()+(exc.retry_after or 60))
        return False
    for update in updates:
        query=update.get('callback_query');message=''
        with s.db(path) as c:
            if forum.config(c)!=cfg:return False
            if query:
                try:message=callback(c,query)
                except (LookupError,ValueError):message='Карточка недоступна.'
            s.remember(c,'forum:callback-cursor',update['update_id']+1)
            s.remember(c,'forum:callback-seen',time.time())
        if query:
            try:transport._call('answerCallbackQuery',dict(callback_query_id=query['id'],text=message[:180]))
            except tg.TelegramError:pass
    with s.db(path) as c:
        s.remember(c,'forum:buttons-error','')
        s.remember(c,'forum:callback-next',time.time()+2)
    return bool(updates)
