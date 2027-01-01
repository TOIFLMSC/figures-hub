"""Small, blind owner checks drawn from independent, already scored category cases."""
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re
import secrets

import albums
import duplicate_review_queue as queue
import manual_review
import mlhub_release as rel
import nsfw_policy as policy
import nsfw_shadow as shadow
import nsfw_visual_learning as visual
import sale_policy
import storage
from domain import digest, now
from duplicate_review_pilot import pilot_signature as signature


OPEN = 'category-sample:open'
ANSWER = 'category-sample:answer:'
MAX_OPEN = 5
CHANGED = 'Контрольная карточка изменилась. Обновите страницу и проверьте её ещё раз.'


def _signed(value):
    return dict(value=value, signature=signature(value))


def _verified(record):
    if record.get('signature') != signature(record.get('value')):
        raise ValueError(CHANGED)
    return record['value']


def _folder(c):
    return Path(c.execute('PRAGMA database_list').fetchone()[2]).parent


def _running(c):
    """A manual model switch retires the questions even before the next worker pass."""
    import category_race
    record = storage.meta(c, OPEN)
    if not record:
        return {}
    state = _verified(record)
    root = _folder(c) / 'nsfw-vision'
    if rel.active(root) != state['previous'] or category_race.stamp(root) != state['revision']:
        return {}
    return state['items']


def clear(c):
    c.execute('DELETE FROM metadata WHERE key=?', (OPEN,))


def _save(c, items):
    if not items:
        clear(c)
        return
    first = next(iter(items.values()))
    storage.remember(c, OPEN, _signed(dict(previous=first['previous'],
                                           revision=first['revision'], items=items)))


def prune(c, available):
    """Drop a question only when it is no longer eligible for any active challenger."""
    old = _running(c)
    remaining = {cid: item for cid, item in old.items() if item['token'] in available}
    if old != remaining:
        _save(c, remaining)


def reserved(c):
    """The same reservations protect the nightly single and family queues."""
    items = _running(c)
    return set(items), {item['review_id'] for item in items.values()}


def _proof(c, data, row, files):
    """Bind both displayed evidence and the exact model gallery, including local bytes."""
    paths, shared, media = queue.category_media(c, row, data)
    if (shared or not files or set(paths) != {'media/'+name for name in files}
            or not all(albums.cached(data, name) and albums.usable(data, name) for name in files)):
        return None
    items = row.get('items', [row['item']])
    return dict(media=media, evidence=queue.nsfw_evidence(row), text=shadow.text_revision(row),
                input=shadow.model_input_revision(c, row),
                sources=sorted({policy.model_signature(c, item) for item in items}))


def _eligible(c, data, spec, entry):
    """Reject manual vetoes, existing categories, and changes beyond the card's revision."""
    r = entry['row']
    if (not spec or spec.get('kind') != 'nsfw' or not spec.get('media_ready')
            or not spec.get('html') or spec.get('warnings') or spec.get('superseded')
            or spec.get('review_id') != r['id'] or spec.get('review_key') != r['key']
            or spec.get('cycle') != r['cycle'] or spec.get('evidence_revision') != r['evidence']
            or spec.get('media_revision') != r['media']
            or 'pilot-proposal' in spec['html'] or 'Сигнал модели' in spec['html']):
        return None
    row = storage.get(c, policy.REVIEW_KIND, r['id'])
    if (not row or not policy.model_review_eligible(c, row) or not queue.matches_category(c, row, spec)
            or manual_review._protected_source(c, row) or row.get('family_category')
            or storage.meta(c, 'nsfw:review:'+r['key']) != r['id']
            or storage.meta(c, 'nsfw:model-feedback:'+r['key'])):
        return None
    for item in row.get('items', [row['item']]):
        if (item.get('nsfw_status') in visual.LABELS or item.get('source_disabled')
                or not sale_policy.active_result(c, item) or sale_policy.replaced_heading(c, item)
                or storage.meta(c, 'shared-gallery-owner:'+digest(item['url']))):
            return None
        for value, family in c.execute('''SELECT l.value,m.family FROM listings l
                JOIN family_members m ON m.edition=l.edition
                WHERE json_extract(l.value,'$.url')=?''', (item['url'],)):
            listing = json.loads(value)
            if (policy.identity(listing) != row['key'] or listing.get('nsfw_status') in visual.LABELS
                    or listing.get('nsfw') or policy.explicit_age_conflict(listing)
                    or storage.meta(c, 'family-category-owner:'+family)):
                return None
    files = r['files']
    shown = set(re.findall(r'(?:src|data-img)="media/([^"<>]+)"', spec['html']))
    if shown != set(files):
        return None
    proof = _proof(c, data, row, files)
    if (not proof or any(proof[k] != r[k] for k in ('media', 'input', 'evidence'))
            or proof['text'] != r['text_input']):
        return None
    return proof['sources']


def _item(c, data, spec, token, entry, trial):
    sources = _eligible(c, data, spec, entry)
    if not sources:
        return None
    r = entry['row']
    return dict(case_id=spec['id'], kind='nsfw', review_id=r['id'], key=r['key'],
                cycle=r['cycle'], evidence=r['evidence'], media=r['media'], input=r['input'],
                source_signatures=sources, independent_sample=True, token=token,
                candidate=trial['candidate'], previous=trial['previous'], revision=trial['revision'],
                created=now(), entry=entry, card=signature(spec['html']))


def _blocked(c, data):
    import nightly_review as nightly
    import calibrated_review
    cases, reviews, _ = nightly.reserved(c, include_sample=False)
    manual = nightly.registry(c).get('manual_queue', {})
    cases.update(manual)
    reviews.update(item['review_id'] for item in manual.values() if item['kind'] == 'nsfw')
    if (data/'nsfw-retrained-audit.sqlite').is_file():
        import nightly_family_forecasts
        family_cases, family_ids = nightly_family_forecasts.reserved_family_reviews(data)
        cases.update(family_cases)
        reviews.update(family_ids)
    reviews.update(calibrated_review.rejected_ids(c, rel.read(data/'nsfw-vision'/rel.ROSTER)['models']))
    return cases, reviews


def _deficit(trial, groups, labels, minimum):
    # Count the same first answer per connected group as category_race.tally.
    entries = trial['entries']
    first = {}
    for token in sorted(labels, key=lambda k: (entries[k]['at'], k)):
        if token in groups:
            first.setdefault(groups[token], labels[token])
    counts = Counter(first.values())
    return {label: max(0, minimum-counts[label]) for label in (0, 1)}, set(first)


def sync(c, data, trial, groups, labels, minimum, *, preferred, models, reserved, review_ids=None):
    """Freeze one small wave in the caller's write transaction. Never resample an open card."""
    import category_race
    import nightly_review as nightly
    data = Path(data)
    root = data/'nsfw-vision'
    if (rel.active(root) != trial['previous'] or rel.version(models[0]) != trial['previous']
            or category_race.stamp(root) != trial['revision']):
        return 0
    deficit, used = _deficit(trial, groups, labels, minimum)
    if not any(deficit.values()):
        clear(c)
        return 0
    entries = trial['entries']
    available = {k for k in groups.keys() & entries.keys() if groups[k] not in used}
    manifest_path = data/'duplicate-review-current.json'
    if not manifest_path.is_file() or not available:
        return 0
    cases, reviews = _blocked(c, data)
    reviews.update(reserved)
    cases.update(r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers'))
    # A different ID for the same review must not bypass an older answer or a manual hold.
    manifest = nightly.read_json(manifest_path)
    specs = [s for s in manifest['cases'] if s['kind'] == 'nsfw']
    reviews.update(s['review_id'] for s in specs if s['id'] in cases)
    # A related review may be blocked even when this slot never scored that particular row.
    if not review_ids:
        review_ids = {k: e['row'].get('review_ids', [e['row']['id']]) for k, e in entries.items()}
    used.update(group for k, group in groups.items() if reviews.intersection(review_ids.get(k, ())))
    priorities = queue.ReviewPriorities(c)
    archived = queue.archived_cases(c, specs, priorities)
    current = {s['review_id']: s for s in specs if s['id'] not in archived|cases}
    old = _running(c)
    selected = {}
    for cid, item in old.items():
        k = item['token']
        if item['review_id'] in reviews or (k in groups and groups[k] in used):
            continue
        spec = current.get(item['review_id'])
        if (not spec or spec['id'] != cid or item['card'] != signature(spec['html'])
                or _eligible(c, data, spec, item['entry']) != item['source_signatures']):
            continue
        selected[cid] = item
        if k in groups:
            used.add(groups[k])
        if k in available:
            deficit[item['stratum']] = max(0, deficit[item['stratum']]-1)
    # The incumbent alone is used for stratification. The challenger never affects selection.
    # Prefer cases with a current automatic proposal, then use unassigned abstentions.
    from review_inference_cache import shadow_path
    forecast_file = shadow_path(root)
    category = nightly.current_category_forecasts(data) if forecast_file.is_file() else None
    candidates = []
    for k in available:
        entry = entries[k]
        r = entry['row']
        if (r.get('review_ids') or r['id'] not in current or r['id'] in reviews
                or not r.get('files') or category_race.token(r) != k
                or datetime.fromisoformat(entry['at']).timestamp() < trial['created']):
            continue
        spec = current[r['id']]
        label = int(entry['scores'][0] >= .5)
        automatic = False
        if category:
            import batch_review as batch
            scores = category['predictions'].get(r['id'], {})
            pending = category['pending'].get(r['id'])
            if pending and category_race.token(pending) == k:
                verdict = batch.calibrated_proposal(scores, set(category['modes'].values())-{'text'})
                if verdict:
                    if not shadow.frame_guard(data, scores.values(), verdict[0], r['files']):
                        continue
                    label = visual.LABELS[verdict[0]]
                    automatic = True
                else:
                    frames = shadow.frame_evidence(data, scores.values(), r['files'])
                    if frames and len(frames['signals']) == 1:
                        continue
        candidates.append((k not in preferred, not automatic, priorities.case(spec), k, spec, label))
    secrets.SystemRandom().shuffle(candidates)
    candidates.sort(key=lambda candidate: candidate[:3])
    for _, _, _, k, spec, label in candidates:
        # The five-card cap is shared; only reservations eligible for this slot reduce its deficit.
        if len(selected) >= MAX_OPEN or not any(deficit.values()):
            break
        if groups[k] in used or not deficit[label]:
            continue
        item = _item(c, data, spec, k, entries[k], trial)
        if not item:
            continue
        selected[spec['id']] = dict(item, stratum=label)
        used.add(groups[k])
        deficit[label] -= 1
    if selected != old:
        _save(c, selected)
    return sum(item['token'] in available for item in selected.values())


def questions(c, specs, held, reviews, records):
    """Expose only the ordinary source card and an opaque revision to the owner."""
    import nightly_review
    result = {}
    items = _running(c)
    if not items:
        return result
    data = _folder(c)
    for cid, item in items.items():
        spec = specs.get(cid)
        if (cid in held or cid in records or item['review_id'] in reviews or not spec
                or signature(spec.get('html')) != item['card']
                or _eligible(c, data, spec, item['entry']) != item['source_signatures']):
            continue
        result[cid] = (nightly_review.blind_card(spec), signature(item))
    held.update(items)
    reviews.update(item['review_id'] for item in items.values())
    return result


def record(c, cid, decision, updated):
    """Commit the applied owner decision and its post-application proof together."""
    items = _running(c)
    if cid not in items:
        raise ValueError(CHANGED)
    item = items.pop(cid)
    if decision in visual.LABELS:
        row = storage.get(c, policy.REVIEW_KIND, item['review_id'])
        proof = _proof(c, _folder(c), row, item['entry']['row']['files'])
        if not proof or row['state'] != decision or row.get('decision_origin') != 'owner':
            raise ValueError(CHANGED)
        feedback = storage.meta(c, 'nsfw:feedback:'+item['key'])
        storage.remember(c, ANSWER+cid, _signed(dict(item=item, decision=decision,
                         updated=updated, proof=proof, feedback=feedback)))
    _save(c, items)


def controls(c, trial, models):
    """A single signed answer can serve every independently frozen forecast that predates it."""
    if trial['previous'] != rel.version(models[0]):
        return {}
    result = {}
    for key, value in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'category-sample:answer:%'"):
        answer = _verified(json.loads(value))
        item = answer['item']
        entry = trial['entries'].get(item['token'])
        if (key != ANSWER+item['case_id'] or item['previous'] != trial['previous']
                or item['revision'] != trial['revision'] or not entry
                or entry['row'] != item['entry']['row']
                or datetime.fromisoformat(answer['updated']).timestamp() <= trial['created']
                or datetime.fromisoformat(entry['at']) >= datetime.fromisoformat(answer['updated'])):
            continue
        if trial['candidate'] == item['candidate'] and entry != item['entry']:
            continue
        result[item['case_id']] = item
    return result


def confirmed(c, data, item, entry, row, answer):
    """The regular owner checks also run. Recheck the exact journal and the applied snapshot."""
    record = storage.meta(c, ANSWER+item['case_id'])
    if not record:
        return False
    saved = _verified(record)
    return (saved['item'] == item and saved['decision'] == answer['decision']
            and saved['updated'] == answer['updated'] and answer['status'] == 'applied'
            and saved['feedback'] == storage.meta(c, 'nsfw:feedback:'+row['key'])
            and saved['proof'] == _proof(c, data, row, entry['row']['files']))
