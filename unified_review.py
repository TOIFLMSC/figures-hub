"""Build one local review page from the current control groups and signed pilots."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import sqlite3

import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import family_live_review
import manual_review
import nightly_review
import nightly_family_forecasts
import storage


def open_families(audit):
    audit.row_factory = sqlite3.Row
    audit.execute('BEGIN')
    plan = family_live_review.frozen_family_plan(audit)
    answered = {row[0] for row in audit.execute('SELECT case_id FROM family_review_answers')}
    rows = [row for row in plan['rows'] if row['id'] not in answered and row['previous'] == 'pending']
    return rows, len(plan['rows'])


def live_controls(c, audit, specs, known, *, versioned=False):
    """Keep signed controls separate from ordinary owner decisions."""
    families, _ = open_families(audit)
    reserved = {rid for row in families for rid in row.get('review_ids', [])}
    reserved_cases,reserved_reviews,_=nightly_review.reserved(c)
    reserved_reviews.update(nightly_family_forecasts.reserved_family_rows(audit)[1])
    active = {}
    number = 0
    for plan in nightly_review.active_plans(c):
        for group in plan['groups']:
            number += 1
            state = storage.meta(c, 'review-batch-result:'+group['id'], {}).get('state')
            if state in nightly_review.TERMINAL:
                continue
            for card in nightly_review.sample_cards(group, specs, number):
                if card.get('review_id') not in reserved:
                    active[card['id']] = card
    answered = {row[0] for row in c.execute('''SELECT a.case_id FROM duplicate_review_answers a
        LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id
        WHERE d.kind IS NULL OR d.kind!='transitive' OR a.status='applied' ''')}
    priorities=queue.ReviewPriorities(c)
    manual=manual_review.current(c,specs,reserved_cases,reserved_reviews,answered=answered,priorities=priorities)
    records=nightly_review.registry(c).get('manual_queue',{})
    if not versioned:
        manual={cid:spec for cid,spec in manual.items() if not records[cid].get('shared')}
    ordinary=manual_review.ordinary(c,specs,reserved_cases | answered | records.keys(),
                                    reserved_reviews,priorities) if versioned else {}
    visible = known | active.keys() | manual.keys() | ordinary.keys()
    archived = queue.archived_cases(c, [specs[cid] for cid in visible if cid in specs],priorities)
    available=sorted([*active.values(),*manual.values(),*ordinary.values()],key=priorities.case)
    revisions={cid:manual_review.revision(records[cid]) for cid in manual if cid not in archived}
    revisions.update({cid:manual_review.ordinary_revision(spec) for cid,spec in ordinary.items()})
    refresh={cid for cid,rev in revisions.items() if versioned and cid+'@'+rev not in known}
    banners={cid:spec['html'].split('<div class="pilot-proposal">',1)[1].split('</div>',1)[0]
             for cid,spec in active.items() if cid in known and '<div class="pilot-proposal">' in spec['html']}
    return dict(controls=[cid for cid in sorted(active,key=lambda cid:priorities.case(active[cid])) if cid not in archived],control_banners=banners,
                manual=[spec['id'] for spec in available if spec['id'] not in archived and spec['id'] in revisions],
                priorities={cid:priorities.case(specs[cid]) for cid in visible if cid in specs},
                manual_revisions=revisions,
                archived=sorted(archived),
                cases=queue.live_offer_rows(c,[spec for spec in available if spec['id'] not in archived | answered
                                              and (spec['id'] not in known or spec['id'] in refresh)]))


def current_cases(data, controls, c, audit, pilots):
    manifest = nightly_review.read_json(data / 'duplicate-review-current.json')
    specs = {row['id']: row for row in manifest['cases']}
    archived = queue.archived_cases(c, manifest['cases'])
    answered = {row[0] for row in c.execute('''SELECT a.case_id FROM duplicate_review_answers a
        LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id
        WHERE d.kind IS NULL OR d.kind!='transitive' OR a.status='applied' ''')}
    families, family_offset = open_families(audit)
    reserved = {number for row in families for number in row.get('review_ids', [])}
    cases = {}
    for item in controls:
        if item['id'] not in archived | answered and item.get('review_id') not in reserved:
            cases[item['id']] = dict(item,nightly_control=True)
    for report in pilots:
        pilot.require_frozen_pilot(c, report['id'], report['proposals'])
        for row in report['proposals']:
            cid = row['case_id']
            if cid in archived | answered or cid not in specs:
                continue
            spec = dict(specs[cid])
            if sorted(spec['keys']) != sorted(row['keys']):
                raise ValueError('Состав сравнения изменился')
            if cid in cases:
                cases[cid]['signed_pilot'] = True
                continue
            proposal = row['algorithm']
            label = queue.IDENTITY_OPTIONS[proposal['decision']]
            banner = f'<div class="pilot-proposal"><strong>{queue.esc(label)}</strong><br>{queue.esc(proposal["reason"])}</div>'
            spec['html'] = spec['html'].replace('<div class="cards">', banner + '<div class="cards">', 1)
            cases[cid] = dict(spec,signed_pilot=True)
    priorities=queue.ReviewPriorities(c)
    for row, spec in zip(families, family_live_review.FamilyReview.render_specs(families, family_offset,data), strict=True):
        if row['id'] in cases:
            raise ValueError('Совпали идентификаторы разных журналов')
        if storage.meta(c, 'pending-family-application:' + row['id']):
            continue
        cases[row['id']] = dict(spec, family_review=True,display_priority=priorities.family(row))
    for case in cases.values():
        if not case.get('family_review'):case['html']=queue.distinct_galleries(case['html'],data)
    return list(cases.values()), family_offset


def render(data, controls, pilots):
    data = Path(data).resolve()
    audit_path = data / 'nsfw-retrained-audit.sqlite'
    with nightly_review.reader(data) as c, closing(sqlite3.connect(audit_path.as_uri()+'?mode=ro', uri=True)) as audit:
        cases, offset = current_cases(data, controls, c, audit, pilots)
    service = dict(endpoint='http://127.0.0.1:8794', token=(data/'nsfw-retrained-audit.key').read_text('ascii').strip(),
                   offset=offset, live_controls=True)
    queue.assemble(data / 'unified-review.html', dict(cases=cases),
                   (data/'duplicate-review-live.key').read_text('ascii').strip(), 8792, set(),
                   pilot=True, family_service=service)
    return len(cases)


if __name__ == '__main__':
    parser = ArgumentParser()
    parser.add_argument('--data', type=Path, default=Path('data'))
    parser.add_argument('--pilot', action='append', default=[])
    args = parser.parse_args()
    data = args.data.resolve()
    pilots = [nightly_review.read_json(data / name) for name in args.pilot]
    controls = nightly_review.control_sections(data)[0]
    print('Открыто карточек', render(data, controls, pilots))
