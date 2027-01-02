"""Read-only projection of the existing review journals, within one SQLite snapshot."""
from collections import defaultdict
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
import json

import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import choice_offers
import choice_review
import families
import historical_photos
import manual_review
import nightly_review as nightly
import nsfw_shadow
import photo_clarification
import related_review
import review_prices
import storage
from domain import dispatch_origin, preorder_bonus


@dataclass
class Questions:
    questions: dict = field(default_factory=dict)
    cards: dict = field(default_factory=dict)
    manual_revisions: dict = field(default_factory=dict)
    open_ids: set = field(default_factory=set)
    comparisons: set = field(default_factory=set)
    groups: dict = field(default_factory=dict)
    archived: set = field(default_factory=set)
    photos: dict = field(default_factory=dict)
    affected_ids: set = field(default_factory=set)


def answers(c):
    # A provisional transitive result can still be superseded by the owner.
    return {row['case_id']: dict(row) for row in c.execute('''
        SELECT a.case_id, a.status, a.decision, a.detail
        FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d USING(case_id)
        WHERE d.kind IS NULL OR d.kind!='transitive' OR a.status='applied'
    ''')}


def _offer(item):
    """Only commercial and source evidence. Rendering and gallery order are immaterial."""
    fields = ('lot', 'url', 'shop_id', 'name', 'character', 'franchise', 'maker', 'variant',
              'scale', 'height_cm', 'jan', 'production', 'model_family', 'price', 'deposit', 'currency', 'condition',
              'status', 'expected_by', 'source_fingerprint', 'source_photo_count', 'photo_scope',
              'nsfw_status', 'nsfw', 'identity_ambiguous', 'source_superseded', 'source_disabled')
    return dict({k: item.get(k) for k in fields}, vendor=(item.get('vendor') or '').casefold(),
                origin=dispatch_origin(item), bonus=preorder_bonus(item),
                photos=sorted(set(item.get('gallery_urls') or ())),
                cache=sorted((item.get('gallery_cache') or {}).items()))


def _evidence(c, keys):
    """Fetch once for the whole component, including siblings without a direct comparison."""
    offers = defaultdict(list)
    for key, value, files in c.execute('''
        SELECT l.edition, l.value, a.files FROM listings l LEFT JOIN albums a USING(lot)
        WHERE l.edition IN (SELECT value FROM json_each(?)) ORDER BY l.lot
    ''', (json.dumps(sorted(keys)),)):
        item = json.loads(value)
        lot = item['lot']
        assigned = storage.meta(c, 'photo-assignment:'+lot, [])
        order = storage.meta(c, 'owner-gallery-order:'+lot, {})
        offers[key].append(dict(_offer(item), files=sorted(set(json.loads(files or '[]'))),
                                assigned=sorted(assigned), shared=sorted(order.get('shared', []))))
    return offers


def _components(c, specs, index, related, only=None):
    members = {r[0]: tuple(r[1:]) for r in c.execute(
        'SELECT edition, family, variant, manual FROM family_members')}
    membership = {k: m[0] for k, m in members.items()}
    components = list(related_review.components(
        (specs[cid] for cid in index.comparisons), membership))
    if only is not None:
        components = [group for group in components if only in group[0]]
    offers = _evidence(c, {key for _, _, keys in components for key in keys})
    jobs = {tuple(sorted(set(job['cases']) & index.comparisons)): job for job in related}
    proofs = {}
    for ids, families, keys in components:
        job = jobs.get(tuple(ids), {})
        if job.get('keys') and sorted(job['keys']) != keys:
            job = {}
        group = job.get('display_id') or 'G-'+pilot.pilot_signature(ids)[:12]
        if group in index.groups:
            raise ValueError('Совпали идентификаторы групп сверки.')
        index.groups[group] = ids
        missing = any(key not in offers for key in keys) or any(
            not set(specs[cid]['keys']) <= members.keys() for cid in ids)
        relation = 'incomplete' if missing else job.get('state')
        if not relation or relation == 'saved-answer':
            relation = 'independent' if len(ids) == 1 and len(keys) == 2 else 'investigate'
        proof = pilot.pilot_signature([
            [(cid, sorted(specs[cid]['keys']), specs[cid].get('identity_revision')) for cid in ids],
            [(key, members[key], offers[key]) for key in keys],
            [(f, storage.meta(c, 'family-category-owner:'+f),
              storage.meta(c, 'owner-family-presentation:'+f)) for f in families],
        ])
        for cid in ids:
            index.questions[cid].update(group=group, relation=relation)
            proofs[cid] = proof
    return proofs


def _controls(c, specs, index, family_reserved):
    """Only an authorized, current sample may take precedence over ordinary review."""
    held, reviews, pairs = set(), set(family_reserved), set()
    controls = {}
    number = 0
    for plan in nightly.active_plans(c):
        for group in plan['groups']:
            result = storage.meta(c, 'review-batch-result:'+group['id'], {})
            number += 1
            if result.get('state') in nightly.TERMINAL:
                continue
            for item in group['proposals']:
                held.add(item['case_id'])
                if item['kind'] == 'identity':
                    pairs.add(tuple(sorted(item['keys'])))
                elif item['kind'] == 'nsfw':
                    reviews.add(item['review_id'])
                else:
                    reviews.update(item['row']['review_ids'])
            if result.get('state') == 'stale':
                continue
            proposals = {item['case_id']: item for item in group['proposals']}
            for card in nightly.sample_cards(group, specs, number):
                cid = card['id']
                if cid in result.get('stale', ()):
                    continue
                if cid in controls:
                    raise ValueError('Одно сравнение попало в два контрольных пакета.')
                if card.get('review_id') not in family_reserved and cid not in index.archived:
                    controls[cid] = (card, pilot.pilot_signature(group))
                    index.questions[cid]['control_revision'] = proposals[cid].get('revision')
    held.update(cid for cid, spec in specs.items() if tuple(sorted(spec.get('keys', ()))) in pairs)
    return controls, held, reviews


def _status(question, state, route, reason, actor, next_step):
    question.update(state=state, route=route, reason=reason, actor=actor, next_step=next_step)


def _saved(question, answer):
    question['decision'] = answer['decision']
    if answer['status'] == 'applied':
        _status(question, 'applied', 'worker', 'Решение применено.', 'Система', 'Готово.')
    else:
        _status(question, 'waiting' if answer['status'] == 'waiting' else 'answered', 'worker',
                'Ответ сохранён. '+(answer['detail'] or 'Применение ожидает проверки.'), 'Обработчик',
                'Проверить условия применения сохранённого ответа.')


def _family(c, index, rows, answered):
    for row in rows:
        cid = row['id']
        if cid in index.questions:
            raise ValueError('Совпали идентификаторы разных журналов.')
        question = index.questions[cid] = dict(id=cid, kind='family', keys=sorted(row.get('member_keys', [])),
            review_id=None, group=None, relation=None, revision=pilot.pilot_signature(row))
        if storage.meta(c, 'pending-family-application:'+cid):
            _status(question, 'applied', 'family', 'Решение применено.', 'Система', 'Готово.')
        elif row.get('previous') != 'pending':
            _status(question, 'archived', 'family', 'Семейство уже проверено.', 'Система', 'Готово.')
        elif cid in answered:
            _status(question, 'waiting', 'family', 'Ответ по семейству сохранён.', 'Обработчик',
                    'Проверить статус публикации и условия применения.')
        else:
            _status(question, 'open', 'family', 'Категория семейства требует проверки.', 'Владелец',
                    'Уточнить категорию всех комплектаций.')
            index.open_ids.add(cid)


def _uses_source(row, sources):
    # A legacy screenshot can borrow portraits from another URL of its edition.
    # Only category_media can determine whether those references actually changed.
    return any(item.get('url') in sources or
               (not item.get('source_fingerprint') and 'скриншот' in str(item.get('evidence') or '').casefold())
               for item in row.get('items') or [row['item']])


def build(c, manifest, *, family_reserved=(), family_rows=(), family_answers=(), related=(), warnings=None, photo_case=None):
    """One ID per journal entry. Groups organize questions but never imply an answer."""
    index = Questions()
    specs = {spec['id']: spec for spec in manifest['cases']}
    if len(specs) != len(manifest['cases']):
        raise ValueError('Повторяется идентификатор сравнения.')
    saved = answers(c)
    if warnings is None:
        warnings = historical_photos.WarningSources(c)
    if photo_case is not None:
        # Photo answers are identity-only. Keep the complete identity graph for
        # signed component evidence, manual neighbours and shared blind controls.
        specs = {cid: spec for cid, spec in specs.items() if spec.get('kind') != 'nsfw'}
    scope_keys = {k for cid, spec in specs.items() if not spec.get('superseded')
                  and spec.get('kind') != 'nsfw'
                  and (photo_case is None or saved.get(cid, {}).get('status') != 'applied')
                  for k in spec.get('keys', ())}
    priorities = queue.ReviewPriorities(c, scope_keys=scope_keys)
    categories = nsfw_shadow.CategorySources(c)
    index.archived = queue.archived_cases(c, specs.values(), priorities, warnings=warnings, categories=categories)
    for cid, spec in specs.items():
        category = spec.get('kind') == 'nsfw'
        question = index.questions[cid] = dict(id=cid, kind='nsfw' if category else 'identity',
            keys=sorted(spec.get('keys', [])), review_id=spec.get('review_id'), group=None, relation=None,
            revision=None, priority=priorities.case(spec))
        if cid in saved:
            _saved(question, saved[cid])
            if cid in index.archived and saved[cid]['status'] != 'applied':
                _status(question, 'archived', 'worker', 'Ответ сохранён. Карточка в архиве.',
                        'Система', 'Проверить актуальную карточку при изменении источника.')
        elif cid not in index.archived and not category:
            index.comparisons.add(cid)
    proofs = _components(c, specs, index, related, photo_case)
    family_rows = list(family_rows)
    family_reserved = set(family_reserved) | {rid for row in family_rows for rid in row.get('review_ids', [])}
    controls, held, reviews = _controls(c, specs, index, family_reserved)
    records = nightly.registry(c).get('manual_queue', {})
    import category_sample
    independent = category_sample.questions(c, specs, held, reviews, records)
    controls.update(independent)
    manual = {}
    if photo_case is None or photo_case in records:
        manual = manual_review.current(c, specs, held, reviews, answered=saved, priorities=priorities,
                                       only=photo_case, archived=index.archived, categories=categories)
    selected = specs if photo_case is None else {cid: s for cid, s in specs.items() if cid == photo_case}
    ordinary = manual_review.ordinary(c, selected, held | saved.keys() | records.keys(), reviews, priorities,
                                      archived=index.archived)
    separations = cache(lambda: families.separations(c))
    needed = index.comparisons
    if photo_case is not None:
        needed = needed.intersection({photo_case, *controls})
    projection = photo_clarification.Projection(c, {key for cid in needed
                                                     for key in specs[cid]['keys']}, warnings=warnings,
                                               categories=categories)
    if photo_case is not None:
        # Projection includes *all* siblings in each source post, even editions
        # with a different key, family or character than the selected one.
        sources = {a.item['url'] for key in specs.get(photo_case, {}).get('keys', ())
                   for a in projection.by_key[key]}
        siblings = {a.key for a in projection.by_lot.values() if a.item['url'] in sources}
        index.affected_ids = {cid for cid in index.comparisons if siblings.intersection(specs[cid]['keys'])}
        categories = defaultdict(set)
        for card in manifest['cases']:
            if card.get('kind') == 'nsfw' and not card.get('superseded') and card['id'] not in saved:
                categories[card['review_id']].add(card['id'])
        if categories:
            for rid, raw in c.execute("""SELECT id,value FROM records WHERE kind='nsfw_reviews'
                    AND json_extract(value,'$.state')='pending'"""):
                if rid in categories and _uses_source(json.loads(raw), sources):
                    index.affected_ids.update(categories[rid])
    # Reserve the album across pairs, including ordinary questions listed first.
    blind_urls, blind_steps = set(), set()
    for cid, spec in specs.items():
        if cid in saved or cid in index.archived:
            continue
        if cid not in controls and not (spec.get('signed_pilot') or spec.get('nightly_control')):
            continue
        if spec.get('review_id') is not None:
            row = storage.get(c, 'nsfw_reviews', spec['review_id']) or {}
            blind_urls.update(i.get('url') for i in row.get('items') or [row.get('item') or {}])
        else:
            blind_urls.update(a.item['url'] for k in spec.get('keys', ()) for a in projection.by_key[k])
            if cid in controls and spec.get('media_ready') is not False:
                blind = photo_clarification.project(projection, controls[cid][0] or spec)
                if blind and blind['step'] == 'photos':
                    blind_steps.update(a.journal_key for side in blind['sides'] for a in side
                                       if a.mixed and a.choices and not a.answer and not a.assigned)
    clarified = {row[0] for row in c.execute(
        "SELECT json_extract(value,'$.source') FROM metadata WHERE key GLOB 'photo-clarification:*'"
    )} if photo_case is None else set()
    for cid, spec in selected.items():
        if cid in saved:
            continue
        question = index.questions[cid]
        rid = question['review_id']
        if spec.get('media_ready') is False and not spec.get('superseded'):
            _status(question, 'recovery', 'worker', 'Альбом пока недоступен.', 'Обработчик',
                    'Восстановить фото исходной публикации и проверить состав альбома.')
            continue
        if cid in index.archived:
            _status(question, 'archived', 'worker', 'Сравнение заменено или больше не требуется.',
                    'Система', 'Проверить актуальную карточку при изменении источника.')
            continue
        if cid in controls:
            card, control = controls[cid]
            route = 'control'
            if cid in independent:
                question['independent_sample'] = True
        elif cid in held or rid in reviews:
            _status(question, 'blocked', 'family' if rid in family_reserved else 'worker',
                    'Сравнение входит в сверку семейства или контрольный пакет.', 'Обработчик',
                    'Проверить актуальность пакета и завершить сверку.')
            continue
        elif cid in manual:
            card, control, route = manual[cid], None, 'manual'
        elif cid in records:
            _status(question, 'stale', 'worker', 'Сведения ручной сверки изменились.', 'Обработчик',
                    'Обновить предложение и повторно проверить состав и фотографии.')
            continue
        elif cid in ordinary:
            card, control, route = ordinary[cid], None, 'ordinary'
        elif cid in index.comparisons:
            card, control, route = None, None, 'group'
        else:
            # The ordinary report also accepts a primary category review outside
            # the nightly queue, provided it has no outstanding reservation.
            card, control, route = None, None, 'ordinary'
        if route == 'group' and question['relation'] in ('incomplete', 'protected', 'control'):
            _status(question, 'blocked', 'worker',
                    'Состав группы неполный.' if question['relation'] == 'incomplete' else
                    'Есть ограничения на автоматическое объединение.', 'Обработчик',
                    'Проверить недостающие предложения, прежние ответы и ограничения.')
            continue
        source = card or spec
        allow_suggestions = (photo_case is None and route != 'control'
                             and not source.get('nightly_control') and not source.get('signed_pilot'))
        photos = (photo_clarification.project(projection, source, allow_suggestions=allow_suggestions,
                                               blind_urls=blind_urls)
                  if rid is None else None)
        if (route != 'control' and photos and photos['step'] == 'photos'
                and photos['album'].journal_key in blind_steps):
            _status(question, 'blocked', 'worker', 'Этот альбом уже в контрольной сверке.',
                    'Обработчик', 'Дождаться разметки фотографий в контрольной сверке.')
            continue
        if not spec.get('html') and (not photos or photos['basis']):
            _status(question, 'recovery', 'worker', 'Карточка ещё не подготовлена.', 'Обработчик',
                    'Получить источник и собрать карточку сравнения.')
            continue
        evidence = proofs.get(cid)
        if rid is not None:
            row = storage.get(c, 'nsfw_reviews', rid)
            evidence = [spec.get('cycle'), spec.get('evidence_revision'), spec.get('media_revision'),
                        [_offer(item) for item in row.get('items', [row['item']])]]
        manual_revision = manual_review.revision(records[cid]) if route == 'manual' else None
        if rid is not None and photo_clarification.blocked_category(c, row, warnings=warnings):
            question['step'] = 'waiting'
            _status(question, 'recovery', 'worker', photo_clarification.PROTECTED,
                    'Обработчик', 'Проверить ограничения показа исходной публикации.')
            continue
        if (rid is not None and spec.get('media_revision') and clarified
                and _uses_source(row, clarified)):
            folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
            if queue.category_media(c, row, folder, categories.media_identities, warnings=warnings)[2] != spec['media_revision']:
                _status(question, 'recovery', 'worker', 'Изменилась привязка фотографий.',
                        'Обработчик', 'Обновить фотографии перед сверкой категории.')
                continue
        if photos:
            index.photos[cid] = photos
            question['step'] = photos['step']
            evidence = [evidence, photos['proof'], photos['step'], photos['basis']]
            if allow_suggestions and photos.get('gallery'):
                labels = review_prices.labels(c, photos['sides'])
                if labels:
                    photos['price_labels'] = labels
                    evidence.append(labels)
        if (photo_case is None and rid is None and allow_suggestions
                and (not photos or photos['step'] == 'comparison')):
            proposal = choice_offers.candidate(c, question['keys'], separations=separations)
            if proposal and choice_review.compatible([album for key in question['keys']
                                                       for album in projection.by_key[key]]):
                question['choice_revision'] = proposal['revision']
                evidence = [evidence, proposal['revision']]
        question['revision'] = pilot.pilot_signature([cid, evidence, control, manual_revision])
        reason = 'Контрольная выборка.' if control else spec.get('reason') or 'Требуется сверка.'
        step = ('Уточнить категорию по фотографиям и описанию.' if rid is not None else
                'Сравнить комплектации и указать связь между позициями.')
        _status(question, 'open', route, reason, 'Владелец', step)
        if photo_case is not None:
            continue  # POST validates the step and revision without rendering any HTML.
        if photos:
            card = queue.photo_card(source, photos, question['revision'])
            if photos['step'] == 'photos':
                question.update(reason='Нужно уточнить принадлежность кадров.',
                                next_step='Отметить фотографии персонажа в исходном альбоме.')
            elif photos['step'] == 'waiting':
                _status(question, 'recovery', route, photos['reason'], 'Обработчик',
                        'Проверить ограничения показа и сведения о составе публикации.')
        if question.get('choice_revision'):
            card = card or spec
            option = '<option value="choice">В одну карточку · на выбор и отдельно</option>'
            card = dict(card, html=card['html'].replace('<option value="uncertain">',
                                                       option+'<option value="uncertain">', 1))
        if card:
            index.cards[cid] = card
            if question['state'] == 'open':
                index.open_ids.add(cid)
            if route not in ('control', 'group'):
                index.manual_revisions[cid] = manual_revision or 'ordinary-'+question['revision']
    _family(c, index, family_rows, family_answers)
    return index
