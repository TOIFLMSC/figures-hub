"""Read-only counts for the Figures Hub review heartbeat."""
from argparse import ArgumentParser
from datetime import datetime, timedelta
from pathlib import Path
import json
import sqlite3

import calibrated_review
import manual_review
import duplicate_review_queue as queue
import nightly_review as nightly
import nightly_family_forecasts
import rebuild_collection
import storage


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
        open_ids = set()
        for plan in nightly.active_plans(c):
            for group in plan['groups']:
                result = storage.meta(c,'review-batch-result:'+group['id'],{})
                if result.get('state') in nightly.TERMINAL:
                    if result.get('completed','')>=cutoff:
                        batches.append([result.get('answered',0),len(group['sample'])])
                    continue
                if result.get('state') in ('failed','stale'):
                    errors.append(result['state'])
                open_ids.update(group['sample'])
        for row in c.execute("SELECT value FROM metadata WHERE key LIKE 'pending-family-application:%'"):
            applied = json.loads(row[0])
            if applied.get('at','') < cutoff:
                continue
            if applied.get('source') == 'pending-family-review' and applied['id'] in family_answers:
                manual += 1
            elif applied.get('source') in ('pending-family-batch','verified-model-link'):
                automatic += 1
        reserved_cases,reserved_reviews,_=nightly.reserved(c)
        reserved_reviews.update(nightly_family_forecasts.reserved_family_reviews(folder)[1])
        specs={row['id']:row for row in manifest['cases']}
        manual_cases=manual_review.current(c,specs,reserved_cases,reserved_reviews,answered=answers)
        open_ids.update(manual_cases.keys()-queue.archived_cases(c,manual_cases.values()))
        records=nightly.registry(c).get('manual_queue',{})
        open_ids.update(manual_review.ordinary(c,specs,reserved_cases | records.keys() | answers.keys(),
                                              reserved_reviews,queue.ReviewPriorities(c)))
        open_ids.update(key for key,row in frozen.items() if row.get('previous')=='pending')
        open_ids.difference_update(answers)
        open_ids.difference_update(family_answers)
        waiting = sum(not storage.meta(c,'pending-family-application:'+key) for key in family_answers
                      if key in frozen and frozen[key].get('previous')=='pending')
        heartbeat = nightly.read_json(folder / nightly.STATUS)
        if now - datetime.fromisoformat(heartbeat['updated']) > timedelta(minutes=15):
            errors.append('устарел статус обработчика')
        return dict(at=now.isoformat(timespec='seconds'),manual_30m=manual,automatic_30m=automatic,
                    completed_samples_30m=batches,open=len(open_ids),waiting=waiting+gate['waiting']+gate['review'],
                    comparisons=gate['unanswered'],category_positions=gate['nsfw_pending'],
                    deferred_photos=gate['media_deferred'],uncovered=gate['uncovered'],ready=gate['ready'],
                    owner_decisions=len(nightly.owner_anchors(c)),errors=errors)


if __name__ == '__main__':
    parser = ArgumentParser()
    parser.add_argument('--data',type=Path,default=Path('data'))
    args = parser.parse_args()
    try:
        print(json.dumps(status(args.data.resolve(),datetime.now().astimezone()),ensure_ascii=False))
    except (OSError,ValueError,sqlite3.Error,KeyError) as exc:
        raise SystemExit('Статус сверки недоступен: '+str(exc)) from exc
