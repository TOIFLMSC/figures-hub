"""Staged replay of every active interest; does not alter the Telegram forum."""
from collections import Counter
from pathlib import Path
import json

from domain import digest,now
import albums
import duplicate_review_queue as review_queue
import feed_queue
import forum
import identity_merge
import nsfw_shadow
import storage as s
import tg_history
import vk_dataset


KEY='rebuild:collection'


def manifest(path):
    file=Path(path).parent/'duplicate-review-current.json'
    if not file.is_file():raise ValueError('Сначала сформируйте очередь ручной сверки.')
    return json.loads(file.read_text('utf-8'))


def review_gate(c,document):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone():
        return dict(unanswered=len(document['cases']),waiting=0,review=0,nsfw_pending=0,media_deferred=0,ready=False)
    archive=review_queue.archived_cases(c,document['cases'])
    answers={r['case_id']:r['status'] for r in c.execute('SELECT case_id,status FROM duplicate_review_answers')}
    unresolved=Counter(answers.get(v['id'],'unanswered') for v in document['cases'] if v['id'] not in archive and v.get('kind')!='nsfw')
    active,nsfw_active=review_queue.active_interest_keys(c)
    category=0;media_deferred=0
    if nsfw_active:
        pending={r['id']:dict(json.loads(r['value']),id=r['id']) for r in c.execute(
            "SELECT id,value FROM records WHERE kind='nsfw_reviews' AND json_extract(value,'$.state')='pending'")}
        category=len(pending)
        # Archived for missing photos is a reversible deferral, not a category
        # decision. Recheck present media against the current source before using it.
        deferred={spec['review_id']:spec for spec in document['cases'] if spec.get('kind')=='nsfw'
                  and spec.get('media_ready') is False and not spec.get('superseded') and spec['id'] not in answers}
        if deferred:
            folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).resolve().parent
            identities=nsfw_shadow.source_identities(c)
            for rid,spec in deferred.items():
                row=pending.get(rid)
                if row and review_queue.matches_category(c,row,spec) and not review_queue.category_media(c,row,folder,identities)[0]:
                    media_deferred+=1
    result=dict(unanswered=unresolved['unanswered'],waiting=unresolved['waiting'],review=unresolved['review'],nsfw_pending=category-media_deferred,media_deferred=media_deferred)
    result['uncovered']=0
    blocking=any(result[key] for key in ('unanswered','waiting','review','nsfw_pending'))
    if not blocking and active:
        path=c.execute('PRAGMA database_list').fetchone()[2]
        groups,_=identity_merge.read_snapshot(path)
        result['uncovered']=sum(1 for _ in review_queue.outstanding_pairs(document,groups,active))
    result['ready']=not blocking and not result['uncovered']
    return result


def start_collection(c,document,sources,generation):
    """Fresh extraction revisions, leaving prices, feedback, and library history intact."""
    current=s.meta(c,KEY,{})
    if current.get('phase')=='collecting':return current
    ready=review_gate(c,document)
    if not ready['ready']:
        raise ValueError(f"Сверка ещё не завершена. Без решения: {ready['unanswered']}, на проверке: {ready['waiting']+ready['review']}, NSFW: {ready['nsfw_pending']}, новых совпадений: {ready.get('uncovered',0)}.")
    interests=[q for q in s.rows(c,'interests') if not q.get('paused')]
    if not interests:raise ValueError('Нет действующих интересов.')
    if not any(q['months']!=0 for q in interests):raise ValueError('Нет интересов с запросом исторических публикаций.')
    # Freeze outbound publication while the library is rebuilt, including new
    # prices and merges, so the old forum is not backfilled twice.
    previous_hold=bool(s.meta(c,'notifications:hold',False))
    s.remember(c,'notifications:hold',True)
    revisions={}
    for q in interests:
        revision=digest('full-replay',generation,q['id'],q['revision'])
        s.save(c,'interests',dict(q,revision=revision));revisions[str(q['id'])]=revision
    feed_queue.migrate_and_prune(c)
    telegram=tg_history.start_all(c,generation)
    vk_entries=vk_dataset.history_plan(c,sources)
    vk=vk_dataset.history_full(c,list(vk_entries),generation,3) if vk_entries else {}
    if not telegram['sources'] and not vk_entries:raise ValueError('Нет подходящих источников для повторного сбора.')
    plan=dict(phase='collecting',generation=generation,started=now(),previous_hold=previous_hold,revisions=revisions,
              tg_sources=sorted(telegram['sources']),vk_sources=sorted(vk.get('sources',{})))
    if current.get('generation'):s.remember(c,KEY+':previous:'+current['generation'],current)
    s.remember(c,KEY,plan)
    return plan


def source_progress(plan,key,generation,expected):
    entries=plan.get('sources',{})
    scope_ok=not expected or plan.get(key)==generation and set(entries)==set(expected)
    failures=[source for source in expected if source not in entries or entries[source].get('state')!='boundary' or entries[source].get('coverage_blocked') or not entries[source].get('source_reconciled')]
    return dict(total=len(expected),complete=len(expected)-len(failures),pending=failures,scope_ok=scope_ok,
                active=bool(expected and plan.get('active')),ready=scope_ok and not failures and (not expected or not plan.get('active')))


def library_progress(c):
    """Require a usable local photo for each publishable configuration."""
    folder=Path(c.execute('PRAGMA database_list').fetchone()[2]).resolve().parent
    excluded=albums.promotional_frames(folder)
    active={q['id'] for q in s.rows(c,'interests') if not q.get('paused')}
    broken=sum(row['interest'] in active for row in c.execute('''SELECT m.interest FROM matches m
        LEFT JOIN listings l ON l.lot=m.lot LEFT JOIN family_members f ON f.edition=l.edition WHERE f.edition IS NULL'''))
    _,desired=forum.inventory(c)
    variants={};checked={}
    for (route,family),offers in desired.items():
        for entry in forum._snapshot(offers).values():
            if route!=forum.FAVORITES and not forum._available(entry):continue
            d=entry['d'];key=(family,entry['m']['variant'])
            candidates=forum.cached_media_names(c,d,folder,excluded)
            local=False
            for name in candidates:
                if name not in checked:
                    checked[name]=albums.usable(folder,name)
                if checked[name]:local=True;break
            variants[key]=variants.get(key,False) or local
    missing=[dict(family=family,variant=variant) for (family,variant),present in variants.items() if not present]
    return dict(variants=len(variants),with_photos=len(variants)-len(missing),missing_photos=missing,broken_links=broken,ready=not broken and not missing)


def job_covered(c,job):
    """A superseded candidate is covered when the current post version was seen."""
    discarded=job.get('rebuild_discarded',[])
    for post in discarded:
        if not post.get('rebuild_generation'):return False
        latest=feed_queue.rebuild_observation(c,post)
        if not latest or latest['epoch']==post['rebuild_epoch'] or any(latest['verified'].get(identity)!=revision for identity,revision in post['targets'].items()):
            return False
    if job.get('posts'):return False
    if job['state']=='Отменено':return bool(discarded)
    return job['state']=='Объединено' or job['state'] in ('Готово','Частично') and bool(job.get('rebuild_coverage_complete'))


def status(c,document):
    plan=s.meta(c,KEY,{})
    review=review_gate(c,document)
    if not plan:return dict(phase='review',review=review,ready_to_reset=False)
    revisions={str(q['id']):q['revision'] for q in s.rows(c,'interests') if not q.get('paused')}
    unchanged=revisions==plan['revisions']
    tg=source_progress(s.meta(c,tg_history.KEY,{}),'generation',plan['generation'],plan['tg_sources'])
    vk=source_progress(s.meta(c,vk_dataset.HISTORY,{}),'generation',plan['generation'],plan['vk_sources'])
    jobs=[j for j in s.rows(c,'jobs') if j.get('rebuild_generation')==plan['generation']]
    states=Counter(j['state'] for j in jobs)
    unfinished=sum(not job_covered(c,j) for j in jobs)
    held=bool(s.meta(c,'notifications:hold',False))
    library=library_progress(c) if unchanged and tg['ready'] and vk['ready'] and not unfinished and review['ready'] else None
    ready=unchanged and tg['ready'] and vk['ready'] and not unfinished and review['ready'] and held and bool(library and library['ready'])
    return dict(plan,revision_ok=unchanged,telegram=tg,vk=vk,jobs=dict(states),unfinished_jobs=unfinished,
                notifications_held=held,review=review,library=library,ready_to_reset=ready)
