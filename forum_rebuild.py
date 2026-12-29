"""Audited cleanup and owner-paced reconstruction of the existing private forum."""
from collections import Counter,defaultdict
from functools import wraps
from threading import Lock
import json

from domain import digest,now
import families
import forum
import forum_actions
import forum_transport as transport
import rebuild_collection
import storage as s


KEY=forum.REBUILD
_operation=Lock()


def serialized(fn):
    @wraps(fn)
    def run(*args,**kwargs):
        with _operation:return fn(*args,**kwargs)
    return run


def topic_targets(c):
    topics,_=forum.inventory(c)
    grouped=defaultdict(list)
    for row in c.execute('SELECT * FROM forum_topics ORDER BY route'):
        if row['thread'] and row['thread']>1:grouped[row['thread']].append(dict(row))
        elif row['thread'] is not None and row['route'] in topics:raise ValueError('Активная тема имеет неподтверждённый идентификатор.')
        elif any(c.execute(f'SELECT 1 FROM {table} WHERE route=? LIMIT 1',(row['route'],)).fetchone() for table in ('forum_posts','forum_controls','forum_orphans')):
            raise ValueError('В журнале есть публикации без подтверждённой темы.')
    if any(c.execute(f'SELECT 1 FROM {table} p LEFT JOIN forum_topics t ON p.route=t.route WHERE t.route IS NULL LIMIT 1').fetchone() for table in ('forum_posts','forum_controls','forum_orphans')):
        raise ValueError('В журнале есть публикации без подтверждённой темы.')
    result=[]
    for thread,rows in grouped.items():
        active=[r['route'] for r in rows if r['route'] in topics]
        if len(active)>1:raise ValueError('Несколько актуальных маршрутов используют одну тему Telegram.')
        result.append(dict(thread=thread,routes=[r['route'] for r in rows],active=active,
                           title=rows[0]['title'],delete=not active and all(r['state']=='closed' for r in rows)))
    return topics,result


def quiet_gate(c):
    if not s.meta(c,'notifications:hold',False):raise ValueError('Сначала приостановите публикации.')
    if c.execute("SELECT 1 FROM forum_posts WHERE state IN ('sending','deleting') LIMIT 1").fetchone() or c.execute("SELECT 1 FROM forum_controls WHERE state='sending' LIMIT 1").fetchone():
        raise ValueError('Ожидается завершение уже начатой публикации или удаления.')


def snapshot_topic(cfg,thread):
    """Complete, contiguous read of message identifiers; no message contents are copied."""
    cursor=0;bot=set();other=set();first=None
    while True:
        page=transport.inspect_topic(cfg['chat'],thread,cfg['bot_id'],cursor)
        metadata={k:page.get(k) for k in ('exists','topic','title','closed')}
        if first is None:first=metadata
        elif metadata!=first:raise ValueError('Тема Telegram изменилась во время контрольного чтения.')
        bot.update(page['bot_ids']);other.update(page['other_ids'])
        if page['done']:break
        next_cursor=page['cursor']
        if not next_cursor or cursor and next_cursor>=cursor:raise ValueError('Чтение темы не продвигается.')
        cursor=next_cursor
    return dict(first,bot_ids=sorted(bot),other_ids=sorted(other))


def summary(plan):
    if not plan:return dict(phase='not_started')
    return dict(phase=plan['phase'],confirmation=plan.get('confirmation'),selected=plan.get('route'),
                completed=plan.get('completed',[]),routes=plan['routes'],general=plan.get('general'),
                topics=[dict(thread=v['thread'],title=v['title'],remote_title=v.get('remote',{}).get('title'),routes=v['routes'],active=v['active'],delete_topic=v['delete'],done=v.get('done',False),
                             bot_messages=len(v.get('remote',{}).get('bot_ids',[])),other_messages=len(v.get('remote',{}).get('other_ids',[]))) for v in plan['topics']])


@serialized
def prepare(path,document=None):
    """Inspect the exact configured forum after the collection/review gates pass."""
    read_document=lambda:rebuild_collection.manifest(path) if document is None else document
    with forum._guard,s.db(path) as c:
        quiet_gate(c)
        if not rebuild_collection.status(c,read_document())['ready_to_reset']:
            raise ValueError('Повторный сбор, сверка или проверка полноты библиотеки ещё не завершены.')
        cfg=forum.config(c)
        if not cfg.get('chat') or not cfg.get('bot_id'):raise ValueError('Супергруппа не подключена.')
        plan=s.meta(c,KEY,{})
        if plan and plan['phase']!='inspecting':return summary(plan)
    if not plan:
        remote_topics=transport.inspect_forum(cfg['chat'])
        with forum._guard,s.db(path) as c:
            quiet_gate(c)
            if forum.config(c)!=cfg or not rebuild_collection.status(c,read_document())['ready_to_reset']:
                raise ValueError('Состояние библиотеки или супергруппа изменились.')
            routes,targets=topic_targets(c)
            known={item['thread'] for item in targets}
            for remote in remote_topics:
                if remote['topic']>1 and remote['topic'] not in known:
                    targets.append(dict(thread=remote['topic'],routes=[],active=[],title=remote['title'],delete=False))
            plan=dict(phase='inspecting',generation=s.meta(c,rebuild_collection.KEY)['generation'],chat=cfg['chat'],bot_id=cfg['bot_id'],
                      routes=routes,topics=targets,completed=[],created=now(),general=next((v for v in remote_topics if v['topic']==1),None))
            s.remember(c,KEY,plan)
    else:
        with s.db(path) as c:check_scope(c,plan)
    for item in plan['topics']:
        if 'remote' in item:continue
        remote=snapshot_topic(cfg,item['thread'])
        if item['active'] and not remote['exists']:raise ValueError('Сохранённая активная тема исчезла. Требуется проверка её ID.')
        if item['delete'] and remote['exists'] and not remote['closed']:
            raise ValueError('Архивная тема не закрыта в Telegram. Нужна отдельная сверка.')
        with s.db(path) as c:
            quiet_gate(c)
            current=s.meta(c,KEY,{})
            if current.get('generation')!=plan['generation'] or current.get('phase')!='inspecting' or forum.config(c)!=cfg:
                raise ValueError('План очистки изменился.')
            check_scope(c,current);check_target(c,item)
            next(v for v in current['topics'] if v['thread']==item['thread'])['remote']=remote
            s.remember(c,KEY,current)
    with s.db(path) as c:
        quiet_gate(c)
        plan=s.meta(c,KEY,{})
        if plan['phase']!='inspecting' or any('remote' not in item for item in plan['topics']):raise ValueError('Контрольное чтение тем не завершено.')
        check_scope(c,plan);check_collection(c,read_document(),plan)
        plan['confirmation']=digest(json.dumps(plan,ensure_ascii=False,sort_keys=True))
        plan['phase']='prepared';s.remember(c,KEY,plan)
        return summary(plan)


def check_scope(c,plan):
    quiet_gate(c)
    cfg=forum.config(c)
    if (cfg.get('chat')!=plan['chat'] or cfg.get('bot_id')!=plan['bot_id'] or forum.routes(c)[2]!=plan['routes']
            or s.meta(c,rebuild_collection.KEY,{}).get('generation')!=plan['generation']):
        raise ValueError('Состав актуальных тем или супергруппа изменились. Очистка остановлена.')
    return cfg


def check_collection(c,document,plan):
    status=rebuild_collection.status(c,document)
    if status.get('generation')!=plan['generation'] or not status['ready_to_reset']:
        raise ValueError('Повторный сбор или ручная сверка снова требуют завершения.')


def check_target(c,item):
    rows=[dict(r) for r in c.execute('SELECT * FROM forum_topics WHERE thread=? ORDER BY route',(item['thread'],))]
    if [r['route'] for r in rows]!=item['routes'] or item['delete'] and any(r['state']!='closed' for r in rows):
        raise ValueError('Привязка или состояние архивной темы изменились.')


def check_forum_inventory(cfg,plan):
    topics={v['topic'] for v in transport.inspect_forum(cfg['chat']) if v['topic']>1}
    approved={item['thread'] for item in plan['topics'] if item['remote']['exists'] and not (item['delete'] and item.get('done'))}
    required={item['thread'] for item in plan['topics'] if item['remote']['exists'] and not item['delete']}
    if not required<=topics<=approved:raise ValueError('Список тем Telegram изменился после подтверждения.')


def check_remote(item,remote):
    approved=item['remote']
    if not remote['exists']:
        if item['active'] or not item['delete'] and approved['exists']:raise ValueError('Актуальная тема исчезла. Требуется проверка.')
        return
    if not approved['exists']:raise ValueError('Появилась новая тема после подтверждения.')
    if remote['title']!=approved['title'] or not set(remote['bot_ids'])<=set(approved['bot_ids']):
        raise ValueError('Содержимое темы изменилось. Подтвердите новый перечень сообщений.')
    if item['delete'] and (not remote['closed'] or not set(remote['other_ids'])<=set(approved['other_ids'])):
        raise ValueError('Архивная тема изменилась после подтверждения.')


def archive_records(c,plan,item):
    for route in item['routes']:
        tables=('forum_posts','forum_controls','forum_orphans','forum_topics')
        saved={t:[dict(r) for r in c.execute(f'SELECT * FROM {t} WHERE route=?',(route,))] for t in tables}
        s.remember(c,f'forum:rebuild:archive:{plan["generation"]}:{route}',saved)
        for table in tables[:3]:c.execute(f'DELETE FROM {table} WHERE route=?',(route,))
        if route not in item['active'] and (item['delete'] or item['active'] or not item['remote']['exists']):
            c.execute('DELETE FROM forum_topics WHERE route=?',(route,))
        elif route in item['active'] and (item['remote']['closed'] or item['remote']['title']!=plan['routes'][route]):
            c.execute("UPDATE forum_topics SET state='retry',retry=0 WHERE route=?",(route,))


@serialized
def cleanup(path,confirmation,*,include_other_in_archives=False,document=None):
    """Irreversible actions only for the approved, revalidated message inventory."""
    read_document=lambda:rebuild_collection.manifest(path) if document is None else document
    with forum._guard,s.db(path) as c:
        plan=s.meta(c,KEY,{})
        if plan.get('phase') not in ('prepared','cleaning') or confirmation!=plan.get('confirmation'):
            raise ValueError('Требуется подтверждение точного плана очистки.')
        if any(item['delete'] and item['remote']['other_ids'] for item in plan['topics']) and not include_other_in_archives:
            raise ValueError('В архивных темах есть сообщения других авторов. Подтвердите их удаление отдельно.')
        cfg=check_scope(c,plan);check_collection(c,read_document(),plan)
    check_forum_inventory(cfg,plan)
    with forum._guard,s.db(path) as c:
        latest=s.meta(c,KEY,{});check_scope(c,latest);check_collection(c,read_document(),latest)
        if latest!=plan:raise ValueError('План очистки изменился.')
        plan['phase']='cleaning';s.remember(c,KEY,plan)
    for item in plan['topics']:
        if item.get('done'):continue
        with s.db(path) as c:
            current=s.meta(c,KEY,{})
            if current['phase']!='cleaning' or current['confirmation']!=confirmation:raise ValueError('План очистки изменился.')
            cfg=check_scope(c,current);check_collection(c,read_document(),current);check_target(c,item)
        remote=snapshot_topic(cfg,item['thread']);check_remote(item,remote)
        with s.db(path) as c:
            current=s.meta(c,KEY,{});check_scope(c,current);check_collection(c,read_document(),current);check_target(c,item)
        if remote['exists']:
            if item['delete']:
                transport.delete_archived_topic(cfg['chat'],item['thread'],cfg['bot_id'],item['remote'])
            elif remote['bot_ids']:
                transport.delete_posts(cfg['chat'],item['thread'],cfg['bot_id'],remote['bot_ids'])
        after=snapshot_topic(cfg,item['thread'])
        if (item['delete'] and after['exists']) or (not item['delete'] and (after['exists']!=item['remote']['exists'] or after['bot_ids'])):
            raise ValueError('Telegram не подтвердил полный результат очистки темы.')
        with s.db(path) as c:
            current=s.meta(c,KEY,{});check_scope(c,current)
            if current.get('confirmation')!=confirmation:raise ValueError('Подтверждённый план изменился.')
            saved=next(v for v in current['topics'] if v['thread']==item['thread'])
            if not saved.get('done'):
                archive_records(c,current,saved);saved['done']=True;s.remember(c,KEY,current)
    with s.db(path) as c:
        plan=s.meta(c,KEY,{});check_scope(c,plan)
        if not all(item.get('done') for item in plan['topics']):raise ValueError('Очистка не завершена.')
    check_forum_inventory(cfg,plan)
    with s.db(path) as c:
        latest=s.meta(c,KEY,{});check_scope(c,latest);check_collection(c,read_document(),latest)
        if latest!=plan:raise ValueError('План очистки изменился.')
        plan.update(phase='ready',route=None);s.remember(c,KEY,plan)
        return summary(plan)


def select_route(c,route,document):
    """No automatic advancement: one owner-selected route per publication pass."""
    plan=s.meta(c,KEY,{})
    if plan.get('phase')!='ready' or route not in plan.get('routes',{}) or route in plan['completed']:
        raise ValueError('Тема должна быть актуальной и предыдущий проход подтверждён.')
    check_scope(c,plan);check_collection(c,document,plan)
    cfg=forum.config(c);owners=s.meta(c,'forum:button-owners',{})
    if owners.get('chat')!=cfg['chat'] or not owners.get('ids'):raise ValueError('Действия с фигурками ещё не подключены.')
    _,desired=forum.inventory(c)
    initial=[[r,f] for (r,f),offers in desired.items() if r==route and (r==forum.FAVORITES or forum._eligible(offers))]
    s.remember(c,'forum:initial',initial)
    c.execute("UPDATE forum_topics SET state='retry',retry=0 WHERE route=? AND thread IS NOT NULL",(route,))
    plan.update(route=route,phase='filling');s.remember(c,KEY,plan)
    s.remember(c,'notifications:hold',False)
    return summary(plan)


def route_snapshot(c,route):
    _,desired=forum.inventory(c)
    expected={family for (r,family),offers in desired.items() if r==route and (r==forum.FAVORITES or forum._eligible(offers))}
    topic=c.execute('SELECT thread,state,title FROM forum_topics WHERE route=?',(route,)).fetchone()
    rows=[dict(r) for r in c.execute("SELECT * FROM forum_posts WHERE route=? AND state!='deleted'",(route,))]
    mapped=Counter(families.resolve(c,r['family']) for r in rows)
    if not topic or topic['state']!='ready' or not topic['thread']:raise ValueError('Тема ещё не готова.')
    if set(mapped)!=expected or any(v!=1 for v in mapped.values()) or any(r['state']!='sent' or not r['root'] for r in rows):
        raise ValueError('Публикации текущей темы ещё не совпадают с актуальной библиотекой.')
    ids=set();controls=[];personal=forum_actions._personal(c)
    for row in rows:
        control=c.execute("SELECT * FROM forum_controls WHERE route=? AND family=? AND root=?",(route,row['family'],row['root'])).fetchone()
        family=families.resolve(c,row['family']);keyboard,signature=forum_actions.markup(family,*personal)
        current=forum._snapshot(desired[(route,family)])
        recorded=json.loads(row['snapshot'])
        required={key:entry['d'] for key,entry in current.items() if route==forum.FAVORITES or forum._available(entry) or key in recorded}
        if set(required)!=set(recorded) or any(forum.legacy.offer_signature(d)!=forum.legacy.offer_signature(recorded[key]) for key,d in required.items()):
            raise ValueError('Предложения продавцов в публикации требуют обновления.')
        if (not control or control['state']!='ready' or not control['message_id'] or control['thread']!=topic['thread']
                or control['signature']!=signature or control['error'] or control['retry']):raise ValueError('Не все кнопки темы готовы.')
        controls.append(dict(message=control['message_id'],root=row['root'],keyboard=keyboard))
        post_ids=set(json.loads(row['ids']))|{row['root'],control['message_id']}
        if ids&post_ids:raise ValueError('Идентификаторы сообщений повторяются между карточками.')
        ids.update(post_ids)
    return dict(thread=topic['thread'],title=topic['title'],families=sorted(expected),ids=sorted(ids),controls=sorted(controls,key=lambda v:v['message']))


@serialized
def verify_route(path):
    with forum._guard,s.db(path) as c:
        plan=s.meta(c,KEY,{})
        if plan.get('phase')!='filling':raise ValueError('Нет выбранной темы.')
        route=plan['route'];before=route_snapshot(c,route);cfg=forum.config(c)
    remote=snapshot_topic(cfg,before['thread'])
    if not remote['exists'] or remote['closed'] or remote['title']!=before['title'] or remote['bot_ids']!=before['ids']:
        raise ValueError('Публикации или состояние темы Telegram не совпадают с журналом.')
    if not transport.verify_controls(cfg['chat'],before['thread'],cfg['bot_id'],before['controls']):
        raise ValueError('Кнопки темы не прошли контрольную проверку.')
    with forum._guard,s.db(path) as c:
        current=s.meta(c,KEY,{})
        if current!=plan or forum.config(c)!=cfg or forum.routes(c)[2]!=plan['routes'] or route_snapshot(c,route)!=before:
            raise ValueError('Библиотека или тема изменилась во время проверки. Повторите проверку.')
        current['completed'].append(route)
        current.update(route=None,phase='complete' if set(current['completed'])==set(current['routes']) else 'ready')
        collection=s.meta(c,rebuild_collection.KEY,{})
        if current['phase']=='complete':
            collection.update(phase='complete',completed=now());s.remember(c,rebuild_collection.KEY,collection)
        s.remember(c,'notifications:hold',True if current['phase']=='ready' else bool(collection.get('previous_hold',False)))
        s.remember(c,KEY,current)
        return summary(current)
