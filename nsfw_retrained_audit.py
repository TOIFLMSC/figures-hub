"""Independent review-only control of retrained category predictions."""
from argparse import ArgumentParser
from pathlib import Path
import json
import secrets

from fastapi.responses import FileResponse
import uvicorn

import nsfw_classified_audit as audit
import nsfw_visual_learning as visual
import family_live_review as family_review
from domain import now


PREFIX = 'nsfw-retrained-audit'
CONTROL = PREFIX + '.html'
REPAIR = PREFIX + '-full.html'
DIFFERENCES = PREFIX + '-disagreements.html'
LINKS = {
    'nsfw-classified-audit.html': CONTROL,
    'nsfw-classified-audit-full.html': REPAIR,
    'nsfw-classified-audit-disagreements.html': DIFFERENCES,
}


def configure():
    # A separate process owns this round and leaves the first audit intact.
    audit.PLAN = PREFIX + '.json'
    audit.CONTROL = CONTROL
    audit.REPAIR = REPAIR
    audit.DIFFERENCES = DIFFERENCES
    audit.STATUS = PREFIX + '-status.json'
    audit.DATABASE = PREFIX + '.sqlite'
    audit.TOKEN = PREFIX + '.key'
    audit.PORT = 8794


def require_configuration():
    expected = (PREFIX + '.json', CONTROL, REPAIR, DIFFERENCES, PREFIX + '-status.json',
                PREFIX + '.sqlite', PREFIX + '.key', 8794)
    current = (audit.PLAN, audit.CONTROL, audit.REPAIR, audit.DIFFERENCES, audit.STATUS,
               audit.DATABASE, audit.TOKEN, audit.PORT)
    if current != expected:
        raise RuntimeError('Configure the separate retrained audit before opening any files')


class RetrainedAudit(audit.Audit):
    def __init__(self, folder):
        require_configuration()
        super().__init__(folder)

    def group_status(self, group, answers):
        status = super().group_status(group, answers)
        failed = bool(status['all_wrong_model'] or status['uncertain'])
        if failed:
            status['state'] = ('manual-complete' if status['manual_answers'] == status['total']
                               and not status['uncertain'] else 'failed')
        elif status['answered'] == status['sample']:
            status['state'] = 'validated'
        else:
            status['state'] = 'checking'
        return status

    def render(self, initial=False):
        with self.lock:
            super().render(initial)
            for name in (CONTROL, REPAIR, DIFFERENCES):
                path = self.folder / name
                content = path.read_text('utf-8')
                updated = content
                for old, new in LINKS.items():
                    updated = updated.replace(f'href="{old}"', f'href="{new}"')
                updated=updated.replace(f'<p class="hint"><a href="{CONTROL}">',f'<p class="review-links"><a href="{CONTROL}">',1)
                if (self.folder/family_review.PAGE).is_file() and family_review.PAGE not in updated:
                    updated = updated.replace('</p></header>',f' · <a href="{family_review.PAGE}">Сверка семейств ↗</a></p></header>',1)
                if updated != content:
                    path.write_text(updated, 'utf-8')


def prepare(folder):
    require_configuration()
    path = folder / audit.PLAN
    if path.exists() or (folder / audit.DATABASE).exists():
        return RetrainedAudit(folder)
    workspace = folder / 'nsfw-vision'
    original = json.loads((folder / 'nsfw-classified-audit.json').read_text('utf-8'))
    result = json.loads((workspace / 'all-classified-audit-post-disagreement-analysis.json').read_text('utf-8'))
    eligible = json.loads((workspace / 'post-disagreement-control-eligibility.json').read_text('utf-8'))
    snapshot = json.loads((workspace / 'all-classified-audit-current.json').read_text('utf-8'))
    original_rows = {r['id']: r for r in snapshot['rows']}
    analysis_rows = {row['case_id']: row for row in result['rows']}
    selected = {row['case_id']: row for row in eligible['eligible'] if not row['familiar']}
    if len(selected) != eligible['summary']['unfamiliar']:
        raise ValueError('Independent control eligibility is incomplete or duplicated')
    proposals = []
    for group in original['groups']:
        for old in group['proposals']:
            if old['id'] not in selected:
                continue
            row = selected[old['id']]
            analysis = analysis_rows[old['id']]
            before = original_rows[old['source_id']]
            if analysis['already_reviewed'] or analysis['guarded'] or analysis['gated'] != row['decision']:
                raise ValueError('Control candidate is no longer independently eligible: ' + old['id'])
            forecasts = row['forecasts']
            scores = {result['models'][f['model']]: f['score'] for f in forecasts}
            if set(scores) != set(result['models'].values()) or any(
                    (f['id'], f['cycle'], f['evidence'], f['media']) !=
                    (old['source_id'], old['cycle'], old['evidence'], old['media']) or
                    f['familiar'] or f['input'] != (before['text_input'] if result['models'][f['model']]=='text' else old['input'])
                    for f in forecasts):
                raise ValueError('Stale or incomplete control prediction: ' + old['id'])
            visual_scores = [score for mode, score in scores.items() if mode != 'text']
            decision = row['decision']
            confidence = min(visual_scores) if decision == 'adult' else 1 - max(visual_scores)
            if (decision == 'adult' and (confidence < .8 or scores['text'] < .5) or
                    decision == 'excluded' and (confidence < .7 or scores['text'] >= .5)):
                raise ValueError('Prediction does not satisfy the control gate: ' + old['id'])
            proposals.append(dict(old, forecasts=forecasts, decision=decision, confidence=confidence,
                                  method='strict', trained_owner=False, trained_weak=False, familiar=False))
    if not proposals or len(proposals) != len(selected):
        raise ValueError('The frozen original audit is missing independent control candidates')
    seed = secrets.randbits(64)
    plan = dict(id=PREFIX, created=now(), review_only=True, seed=seed, models=result['models'],
                source_audit=original['id'], groups=audit.packages(proposals, seed, size=100, sample_size=8))
    visual.atomic_json(path, plan)
    return RetrainedAudit(folder)


def main():
    parser = ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'serve'))
    parser.add_argument('--data', type=Path, default=Path('data'))
    args = parser.parse_args()
    configure()
    store = prepare(args.data.resolve())
    family = None
    if family_review.FamilyReview.available(store):
        family=family_review.FamilyReview(store)
        family.render(audit.PORT)
    store.render(initial=True)
    if args.action == 'prepare':
        print('Control', len(store.proposals), 'cases',
              sum(len(group['sample']) for group in store.plan['groups']), 'sampled', flush=True)
        return
    app = audit.create_app(store)
    def page_for(name):
        def page():
            return FileResponse(store.folder / name, media_type='text/html')
        return page

    for name in (CONTROL, REPAIR, DIFFERENCES):
        app.add_api_route('/' + name, page_for(name), methods=['GET'])
    if family:
        family_review.add_routes(app,family)
        # Saved answers remain responsive while catalogue changes are handled by
        # a separate worker using their frozen control groups.
        import sqlite3
        import threading
        import pending_family_batch
        stop=threading.Event()
        def apply_families():
            while not stop.is_set():
                try:pending_family_batch.tick(family)
                except (OSError,ValueError,sqlite3.Error) as exc:print('Family review worker retry:',exc,flush=True)
                stop.wait(10)
        worker=threading.Thread(target=apply_families,name='family-review-application',daemon=True)
        worker.start()
    try:uvicorn.run(app, host='127.0.0.1', port=audit.PORT, access_log=False)
    finally:
        if family:
            stop.set()
            worker.join(timeout=5)


if __name__ == '__main__':
    main()
