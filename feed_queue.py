"""Durable feed batches, shared across all interests that matched a publication."""
import discovery
import storage as s
import collection_sources
import watchpilot
from domain import since, now


def latest_key(post):
    return 'feed:latest:'+s.digest(post.get('source') or post['url'].rsplit('/',1)[0],post['url'])


def is_latest(c,post):
    if s.meta(c,latest_key(post)) not in (None,discovery.fingerprint(post)):return False
    if post.get('rebuild_generation'):
        state=rebuild_observation(c,post)
        return state.get('epoch')==post.get('rebuild_epoch') and state.get('fingerprint')==discovery.fingerprint(post)
    return True


def observation_key(post):
    return 'rebuild:observation:'+post['rebuild_generation']+':'+s.digest(post['source'],post['url'])


def rebuild_observation(c,post):
    return s.meta(c,observation_key(post),{})


def reserve_key(post,identity,revision):
    return 'rebuild:queued:'+s.digest(observation_key(post),post['rebuild_epoch'],identity,revision)


def version_key(post):
    return (discovery.fingerprint(post),post.get('rebuild_generation'),post.get('rebuild_epoch'))


def observe_rebuild(c,post,generation):
    post['rebuild_generation']=generation
    state=rebuild_observation(c,post);fingerprint=discovery.fingerprint(post)
    if state.get('fingerprint')!=fingerprint:
        state=dict(fingerprint=fingerprint,epoch=state.get('epoch',0)+1,verified={})
        s.remember(c,observation_key(post),state)
    post['rebuild_epoch']=state['epoch']
    return state


def mark_verified(c,post,targets):
    if not post.get('rebuild_generation') or not is_latest(c,post):return
    state=rebuild_observation(c,post)
    state['verified'].update({str(q['id']):q['revision'] for q in targets})
    s.remember(c,observation_key(post),state)


def current_targets(c,post,shops=None,interests=None):
    if not is_latest(c,post):
        return []
    if not collection_sources.allows(collection_sources.policy(c),post):return []
    shops=collection_sources.shops(c,shops)
    source=post.get('source') or post['url'].rsplit('/',1)[0]
    shop=next((v for v in shops if source in {r['url'] for r in v['sources']
                     if r['role'] not in ('Правила','Отзывы')}),None)
    if not shop:
        return []
    interests=interests if interests is not None else s.rows(c,'interests')
    return [q for q in interests if not q.get('paused')
            and post.get('targets',{}).get(str(q['id']))==q.get('revision')
            and (not q.get('shop_ids') or shop['id'] in q['shop_ids'])]


def summary(job):
    posts=job['posts']
    return dict(job,post_count=len(posts),interest_count=len({i for p in posts for i in p['targets']}))


def record_discarded(c,job,post,targets):
    removed={identity:revision for identity,revision in post['targets'].items() if identity not in targets}
    if removed and job.get('rebuild_generation'):
        evidence=dict(url=post['url'],source=post['source'],fingerprint=discovery.fingerprint(post),targets=removed,
                      rebuild_generation=post.get('rebuild_generation'),rebuild_epoch=post.get('rebuild_epoch'))
        discarded=job.setdefault('rebuild_discarded',[])
        if evidence not in discarded:discarded.append(evidence)
        if post.get('rebuild_generation'):
            for identity,revision in removed.items():c.execute('DELETE FROM metadata WHERE key=?',(reserve_key(post,identity,revision),))


def live_urls(jobs):
    return {p['url'] for j in jobs if j.get('mode')=='feed' and not j.get('historical')
            and j['state'] in ('В очереди','В работе') for p in j.get('posts',[])}


def enqueue(c,source,shop,posts,created=None):
    rule=collection_sources.policy(c)
    if rule is not None:
        if not collection_sources.shops(c,[shop]) or rule['sources'].get(source)!=shop['id']:return []
        posts=[p for p in posts if collection_sources.allows(rule,dict(p,source=source))]
        if not posts:return []
    interests=[(q,watchpilot._names(q)) for q in s.rows(c,'interests') if not q.get('paused')
               and (not q.get('shop_ids') or shop['id'] in q['shop_ids'])]
    groups={True:[],False:[]}
    rebuild=s.meta(c,'rebuild:collection',{})
    jobs_snapshot=s.rows(c,'jobs')
    live_pending=live_urls(jobs_snapshot)
    prior_targets={}
    if rebuild.get('phase')=='collecting':
        for job in jobs_snapshot:
            if job.get('rebuild_generation')!=rebuild['generation']:continue
            previous=job.get('rebuild_discarded',[])
            if job['state'] in ('В очереди','В работе'):previous=[*previous,*job.get('posts',[])]
            for post in previous:prior_targets.setdefault(post['url'],set()).update(int(q) for q in post.get('targets',{}))
    for original in posts:
        post=dict(original,source=source)
        s.remember(c,latest_key(post),discovery.fingerprint(post))
        observation=observe_rebuild(c,post,rebuild['generation']) if rebuild.get('phase')=='collecting' else None
        historical=bool(post.get('historical')) and post['url'] not in live_pending
        post['historical']=historical
        targets={}
        tracked={row[0] for row in c.execute('''SELECT DISTINCT m.interest FROM matches m JOIN listings l ON l.lot=m.lot
            WHERE json_extract(l.value,'$.url')=?''',(post['url'],))} if rebuild.get('phase')=='collecting' else set()
        tracked.update(prior_targets.get(post['url'],()))
        for q,terms in interests:
            if not post.get('text') or not (q['kind'] in ('NSFW','Стиль','Категория','Тема')
                    or q['id'] in tracked or watchpilot._matches(terms,post['text'])):
                continue
            months=None if q.get('nsfw_vk_until_release') and source.startswith('https://vk.ru/') else q['months']
            if historical and (months==0 or months is not None
                    and post.get('date') and post['date'][:10]<since(months)):
                continue
            if observation is not None:
                identity=str(q['id']);queued=reserve_key(post,identity,q['revision'])
                if observation['verified'].get(identity)==q['revision'] or s.meta(c,queued):continue
            else:
                seen=discovery.seen_key(q,post);queued='queued:'+str(q['id'])+':'+seen
                if s.meta(c,seen) or s.meta(c,queued):continue
            s.remember(c,queued,True)
            targets[str(q['id'])]=q['revision']
        if targets:
            groups[historical].append(dict(post,targets=targets))
    jobs=[]
    def track(job):
        if rebuild.get('phase')=='collecting' and any(post.get('targets',{}).get(i)==rev for post in job['posts'] for i,rev in rebuild.get('revisions',{}).items()):
            job['rebuild_generation']=rebuild['generation']
        return job
    pending=[j for j in reversed(s.rows(c,'jobs')) if j['kind']=='feed' and j['state']=='В очереди' and j['target']==source]
    for historical,matched in groups.items():
        remaining=list(matched)
        for job in pending:
            if not remaining or bool(job.get('historical'))!=historical:
                continue
            combined={version_key(p):p for p in job['posts']}
            used_urls={p['url'] for p in combined.values()}
            appended=False
            for p in remaining[:]:
                fp=version_key(p)
                if fp in combined:
                    combined[fp]['targets'].update(p['targets'])
                elif (p['url'] not in used_urls and len(combined)<16 and
                      sum(len(v['text']) for v in combined.values())+len(p['text'])<=60000):
                    combined[fp]=p
                    used_urls.add(p['url'])
                else:
                    continue
                remaining.remove(p)
                appended=True
            if appended:
                job=track(summary(dict(job,posts=list(combined.values()),needs_model=False,retry=0)))
                s.save(c,'jobs',job)
                jobs.append(job)
        for batch in discovery.batches(remaining):
            job=track(summary(dict(kind='feed',target=source,label=shop['name']+' · '+('VK' if 'vk.ru/' in source else 'Telegram'),
                mode='feed',historical=historical,state='В очереди',created=created or now(),gaps=[],posts=batch)))
            job['id']=s.save(c,'jobs',job)
            jobs.append(job)
    return jobs


def migrate_and_prune(c):
    """Keep original queue reservations, coalescing old per-interest copies."""
    jobs=[j for j in reversed(s.rows(c,'jobs')) if j.get('mode')=='feed' and j['state']=='В очереди']
    if not jobs:
        return
    shops=collection_sources.shops(c)
    interests=s.rows(c,'interests')
    eligible=[]
    # Pre-migration jobs have no version pointer. Preserve the most recent queued
    # version for a URL, while respecting any pointer already set by live intake.
    latest={}
    for job in jobs:
        for post in job.get('posts',[]):
            latest[latest_key(post)]=discovery.fingerprint(post)
    for key,fp in latest.items():
        if s.meta(c,key) is None:
            s.remember(c,key,fp)
    for job in jobs:
        posts=[]
        for original in job.get('posts',[]):
            post=dict(original)
            if job['kind']!='feed':
                post['targets']={str(job['target']):job.get('revision')}
            post['source']=post.get('source') or post['url'].rsplit('/',1)[0]
            targets={str(q['id']):q['revision'] for q in current_targets(c,post,shops,interests)}
            record_discarded(c,job,post,targets)
            for id,revision in post['targets'].items():
                if id not in targets:
                    seen=discovery.seen_key({'revision':revision},post)
                    if not s.meta(c,seen):
                        c.execute('DELETE FROM metadata WHERE key=?',('queued:'+id+':'+seen,))
            if targets:
                posts.append(dict(post,targets=targets))
        if not posts:
            s.save(c,'jobs',dict(job,state='Отменено',posts=[],gaps=['Интерес или источник изменён.']))
            continue
        if job['kind']=='feed':
            if posts!=job['posts']:
                s.save(c,'jobs',summary(dict(job,posts=posts)))
            continue
        eligible.append((job,posts))
    if not eligible:
        return
    groups={}
    for job,posts in eligible:
        for post in posts:
            key=(post['source'],bool(job.get('historical')))
            group=groups.setdefault(key,{})
            url=post['url']
            if url in group and discovery.fingerprint(group[url])==discovery.fingerprint(post):
                group[url]['targets'].update(post['targets'])
            else:
                group[url]=post
    # Reuse an existing job id for the first group, preserving the journal history.
    old=[job for job,_ in eligible]
    batches=[]
    for (source,historical),posts in groups.items():
        shop=next(v for v in shops if source in {r['url'] for r in v['sources']})
        for posts_batch in discovery.batches(posts.values()):
            batches.append(summary(dict(kind='feed',target=source,
                label=shop['name']+' · '+('VK' if 'vk.ru/' in source else 'Telegram'),
                mode='feed',historical=historical,state='В очереди',created=old[0]['created'],gaps=[],posts=posts_batch)))
    for i,job in enumerate(batches):
        if i<len(old):
            job['id']=old[i]['id']
        s.save(c,'jobs',job)
    for job in old[len(batches):]:
        s.save(c,'jobs',dict(job,state='Объединено',posts=[],gaps=['Общий пакет публикаций.']))
