"""Build one local review page from the current control groups and signed pilots."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import sqlite3

import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import family_live_review
import nightly_review
import nightly_family_forecasts
import review_questions
import storage


def open_families(audit):
    audit.row_factory = sqlite3.Row
    audit.execute('BEGIN')
    plan = family_live_review.frozen_family_plan(audit)
    answered = {row[0] for row in audit.execute('SELECT case_id FROM family_review_answers')}
    rows = [row for row in plan['rows'] if row['id'] not in answered and row['previous'] == 'pending']
    return rows, len(plan['rows'])


def live_controls(c, audit, specs, known, *, versioned=False, warnings=None):
    """Present the same owner questions as the heartbeat, with a legacy display filter."""
    index = snapshot(c, audit, specs, warnings)
    return select_controls(c, specs, index, known, versioned=versioned)


def snapshot(c, audit, specs, warnings):
    audit.row_factory = sqlite3.Row
    if not audit.in_transaction:
        audit.execute('BEGIN')
    reserved = nightly_family_forecasts.reserved_family_rows(audit)[1]
    return review_questions.build(c, dict(cases=list(specs.values())), family_reserved=reserved, warnings=warnings)


def select_controls(c, specs, index, known, *, versioned=False):
    records = {} if versioned else nightly_review.registry(c).get('manual_queue', {})
    available = sorted((cid for cid in index.cards if cid in index.open_ids),
                       key=lambda cid: index.questions[cid]['priority'])
    if not versioned:
        available = [cid for cid in available if index.questions[cid]['route'] != 'ordinary'
                     and not records.get(cid, {}).get('shared')]
    controls = [cid for cid in available if index.questions[cid]['route'] == 'control']
    manual = [cid for cid in available if cid in index.manual_revisions]
    revisions = {cid: index.manual_revisions[cid] for cid in manual}
    question_revisions = {cid: index.questions[cid]['revision'] for cid in available}
    refresh = {cid for cid, rev in revisions.items() if versioned and cid+'@'+rev not in known}
    if versioned:
        refresh.update(cid for cid, rev in question_revisions.items()
                       if cid+'#'+rev not in known and
                       (cid in index.photos or index.questions[cid].get('choice_revision')
                        or any(key.startswith(cid+'#') for key in known)))
    banners = {cid: index.cards[cid]['html'].split('<div class="pilot-proposal">',1)[1].split('</div>',1)[0]
               for cid in controls if '<div class="pilot-proposal">' in index.cards[cid]['html']}
    visible = known | set(available)
    # Existing tabs understand archived IDs. The separate list lets newer tabs
    # distinguish temporary holds from the archive when counting progress.
    deferred = queue.unavailable_questions(index) & known
    archived = index.archived | deferred
    return dict(controls=controls, control_banners=banners, manual=manual,
                priorities={cid:index.questions[cid]['priority'] for cid in visible if cid in specs},
                manual_revisions=revisions, question_revisions=question_revisions,
                archived=sorted(archived & visible), deferred=sorted(deferred),
                cases=queue.live_offer_rows(c,[index.cards[cid] for cid in available
                                              if cid not in known or cid in refresh]))


def current_cases(data, controls, c, audit, pilots):
    manifest = nightly_review.read_json(data / 'duplicate-review-current.json')
    specs = {row['id']: row for row in manifest['cases']}
    families, family_offset = open_families(audit)
    reserved = nightly_family_forecasts.reserved_family_rows(audit)[1]
    index = review_questions.build(c, manifest, family_reserved=reserved)
    cases = {}
    for item in controls:
        cid = item['id']
        if cid in index.open_ids and index.questions[cid]['route'] == 'control':
            cases[cid] = dict(index.cards[cid],nightly_control=True)
    for report in pilots:
        pilot.require_frozen_pilot(c, report['id'], report['proposals'])
        for row in report['proposals']:
            cid = row['case_id']
            if cid not in specs or index.questions[cid]['state'] != 'open':
                continue
            spec = dict(specs[cid])
            if sorted(spec['keys']) != sorted(row['keys']):
                raise ValueError('Состав сравнения изменился')
            if index.questions[cid]['route'] == 'control':
                cases[cid] = dict(index.cards[cid],nightly_control=True)
                continue
            proposal = row['algorithm']
            label = queue.IDENTITY_OPTIONS[proposal['decision']]
            banner = f'<div class="pilot-proposal"><strong>{queue.esc(label)}</strong><br>{queue.esc(proposal["reason"])}</div>'
            spec['html'] = spec['html'].replace('<div class="cards">', banner + '<div class="cards">', 1)
            cases[cid] = dict(spec,signed_pilot=True)
    for cid, item in cases.items():
        if cid in index.photos:
            item['html'] = index.cards[cid]['html']
    priorities=queue.ReviewPriorities(c)
    import calibrated_review
    family_cards = family_live_review.FamilyReview.render_specs(
        families, family_offset, data, blind_ids=calibrated_review.family_controls(c))
    for row, spec in zip(families, family_cards, strict=True):
        if row['id'] in cases:
            raise ValueError('Совпали идентификаторы разных журналов')
        if storage.meta(c, 'pending-family-application:' + row['id']):
            continue
        cases[row['id']] = dict(spec, family_review=True,display_priority=priorities.family(row))
    for case in cases.values():
        if not case.get('family_review'):case['html']=queue.distinct_galleries(case['html'],data)
    return list(queue.display_cases(c,cases.values())), family_offset


def render(data, controls, pilots):
    data = Path(data).resolve()
    audit_path = data / 'nsfw-retrained-audit.sqlite'
    with nightly_review.reader(data) as c, closing(sqlite3.connect(audit_path.as_uri()+'?mode=ro', uri=True)) as audit:
        cases, offset = current_cases(data, controls, c, audit, pilots)
    # current_cases verified the signed reports, including proposals held for recovery.
    signed_ids = [row['case_id'] for report in pilots for row in report['proposals']]
    service = dict(endpoint='http://127.0.0.1:8794', token=(data/'nsfw-retrained-audit.key').read_text('ascii').strip(),
                   offset=offset, live_controls=True, signed_ids=signed_ids)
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
