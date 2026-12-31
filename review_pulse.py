"""Read-only counts for the Figures Hub review heartbeat."""
from argparse import ArgumentParser
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
import json
import sqlite3

import calibrated_review
import review_questions
import nightly_review as nightly
import nightly_family_forecasts
import rebuild_collection
import storage


def question_counts(index):
    """Counts overlap across screens. Summarise the same IDs used by review actions."""
    routes = Counter(index.questions[cid]['route'] for cid in index.open_ids)
    states = Counter(index.questions[cid]['state'] for cid in index.comparisons)
    relations = Counter(index.questions[cid]['relation'] or 'unclassified' for cid in index.comparisons)
    if any(not q.get('actor') or not q.get('next_step') for q in
           (index.questions[cid] for cid in index.open_ids | index.comparisons)):
        raise ValueError('Есть сравнения без следующего действия.')
    return dict(open=len(index.open_ids), comparisons=len(index.comparisons),
                open_by_route=dict(routes), comparison_states=dict(states), comparison_groups=dict(relations),
                open_comparisons=len(index.open_ids & index.comparisons))


def status(folder, now):
    cutoff = (now - timedelta(minutes=30)).isoformat(timespec='seconds')
    manifest = nightly.read_json(folder / 'duplicate-review-current.json')
    frozen, family_answers = calibrated_review.journal(folder)
    with nightly.reader(folder) as c:
        c.execute('BEGIN')
        gate = rebuild_collection.review_gate(c, manifest)
        answers = {r['case_id']: r for r in c.execute('''SELECT a.case_id,a.updated,a.status,d.kind
            FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id''')}
        recent = [r for r in answers.values() if r['status']=='applied' and r['updated']>=cutoff]
        manual = sum(r['kind'] is None for r in recent)
        automatic = len(recent) - manual
        batches = []
        errors = []
        for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'pending-family-batch-result:%'"):
            result = json.loads(row[0])
            if result.get('state') == 'manual-review':
                errors.extend(sorted(set(result.get('errors', {}).values())))
        related = folder / 'nsfw-vision' / 'related-review-plan.json'
        jobs = nightly.read_json(related)['groups'] if related.is_file() else ()
        index = review_questions.build(c, manifest,
            family_reserved=nightly_family_forecasts.reserved_family_reviews(folder)[1],
            family_rows=frozen.values(), family_answers=family_answers, related=jobs)
        counts = question_counts(index)
        if counts['comparisons'] != gate['unanswered']:
            errors.append('Проверить расхождение между очередью и ограничениями обработки.')
        for plan in nightly.active_plans(c):
            for group in plan['groups']:
                result = storage.meta(c,'review-batch-result:'+group['id'],{})
                if result.get('state') in nightly.TERMINAL:
                    if result.get('completed','')>=cutoff:
                        batches.append([result.get('answered',0),len(group['sample'])])
                    continue
                if result.get('state') in ('failed','stale'):
                    errors.append(result['state'])
        for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'pending-family-application:%'"):
            applied = json.loads(row[0])
            if applied.get('at','') < cutoff:
                continue
            if applied.get('source') == 'pending-family-review' and applied['id'] in family_answers:
                manual += 1
            elif applied.get('source') in ('pending-family-batch','verified-model-link'):
                automatic += 1
        waiting = sum(not storage.meta(c,'pending-family-application:'+key) for key in family_answers
                      if key in frozen and frozen[key].get('previous')=='pending')
        heartbeat = nightly.read_json(folder / nightly.STATUS)
        if now - datetime.fromisoformat(heartbeat['updated']) > timedelta(minutes=15):
            errors.append('устарел статус обработчика')
        return dict(at=now.isoformat(timespec='seconds'),manual_30m=manual,automatic_30m=automatic,
                    completed_samples_30m=batches,**counts,waiting=waiting+gate['waiting']+gate['review'],
                    category_positions=gate['nsfw_pending'],
                    deferred_photos=gate['media_deferred'],uncovered=gate['uncovered'],ready=gate['ready'],
                    post_identity_conflicts=len(storage.post_identity_reviews(c)),
                    owner_decisions=len(nightly.owner_anchors(c)),errors=errors)


if __name__ == '__main__':
    parser = ArgumentParser()
    parser.add_argument('--data',type=Path,default=Path('data'))
    args = parser.parse_args()
    try:
        print(json.dumps(status(args.data.resolve(),datetime.now().astimezone()),ensure_ascii=False))
    except (OSError,ValueError,sqlite3.Error,KeyError) as exc:
        raise SystemExit('Статус сверки недоступен: '+str(exc)) from exc
