"""Revalidate a saved ordinary answer under the caller's SQLite write lock."""
import json
from pathlib import Path

import albums
import duplicate_review_queue as queue
import edition_checks
import family_category
import families
import feed_composition
import nsfw_policy as policy
import photo_clarification
import sale_policy
import storage
from domain import digest, now


BLOCKED = 'Состав или привязка фотографий требует проверки.'
APPLIED = 'Сохранённый ответ применён после повторной проверки состава и фотографий.'


def _check_question(c, spec, row):
    if row['state'] != 'pending' or row['key'] != spec.get('review_key'):
        raise ValueError('Изменились товар или статус сверки.')
    if spec.get('cycle') != queue.nsfw_revision(c, row):
        raise ValueError('Изменился цикл сверки или появился другой ответ.')
    item = row['item']
    if row.get('items', [item]) != [item] or policy.identity(item) != row['key']:
        raise ValueError('Изменился состав предложений в вопросе.')
    if not item.get('source_fingerprint'):
        raise ValueError('Отсутствует редакция публикации для сравнения.')
    reason = item.get('nsfw_reason') or 'Нужно подтвердить соответствие категории.'
    if spec.get('reason') != reason:
        raise ValueError('Изменилась причина вопроса о категории.')
    if spec.get('evidence_revision') != queue.nsfw_evidence(row):
        raise ValueError('Изменились сведения о публикации, категории или фотографиях.')
    if photo_clarification.blocked_category(c, row):
        raise ValueError('Источник или фотографии ограничены для сверки.')
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    files, _, revision = queue.category_media(c, row, folder)
    if not files or revision != spec.get('media_revision'):
        raise ValueError('Изменился набор фотографий или их принадлежность.')
    if not all(albums.usable(folder, name.removeprefix('media/')) for name in files):
        raise ValueError('Исходные фотографии недоступны или повреждены.')
    return item


def _check_release(c, row, item, note):
    key = row['key']
    if (any(storage.meta(c, 'nsfw:' + prefix + key)
            for prefix in ('feedback:', 'model-feedback:', 'veto:', 'conflict:'))
            or storage.meta(c, 'nsfw:review:' + key) != row['id']):
        raise ValueError('Есть другое решение, запрет или новая сверка товара.')
    policy._check_age(c, row, note)
    if feed_composition.deferred(c, row):
        raise ValueError('Предложение ожидает отдельного восстановления из публикации.')
    if not _supported(c, item):
        raise ValueError('Продажа или источник больше не подтверждены.')
    related = [d for value, in c.execute('SELECT value FROM listings')
               if policy.identity(d := json.loads(value)) == key]
    matches = [d for d in related if sale_policy.supported(d) and not d.get('source_superseded')]
    if len(matches) != 1 or matches[0]['url'] != item['url']:
        raise ValueError('Изменился состав предложений товара.')
    offer = matches[0]
    fields = ('source_fingerprint', 'source_photo_count', 'maker', 'character', 'franchise',
              'name', 'variant', 'scale', 'height_cm', 'jan', 'model_family', 'photo_scope',
              'source_url', 'price', 'deposit', 'currency', 'production')
    if (any(offer.get(k) != item.get(k) for k in fields)
            or edition_checks.release_disagreement(offer, item)
            or edition_checks.barcode(offer) != edition_checks.barcode(item)
            or policy.article_number(offer) != policy.article_number(item)):
        raise ValueError('Изменились редакция источника, выпуск, комплектация или привязка.')
    if not _same_shop(c, item, offer):
        raise ValueError('Изменился продавец или источник связан с несколькими магазинами.')
    if policy.explicit_age_conflict(offer) or offer.get('nsfw_reason')!=item.get('nsfw_reason'):
        raise ValueError('Изменилось основание категории в предложении.')
    if (offer.get('nsfw_status') != 'review' or offer.get('nsfw')
            or not _supported(c, offer) or photo_clarification.blocked_category(c, {'item': offer})):
        raise ValueError('Изменились категория, доступность или ограничения предложения.')
    family = families.membership(c, offer['key'])['family']
    if (storage.meta(c, 'family-category-owner:' + family)
            or storage.meta(c, 'shared-gallery-owner:' + digest(item['url']))):
        raise ValueError('Есть отдельное решение владельца по выпуску или галерее.')
    snapshot = family_category.snapshot(c, family)
    if len(snapshot) != 1 or snapshot[0]['lot'] != offer['lot']:
        raise ValueError('В выпуске изменился состав комплектаций или продавцов.')
    if snapshot[0]['protected'] or not snapshot[0]['files']:
        raise ValueError('Состав или принадлежность фотографий остаётся спорной.')
    for value, variant in c.execute('''SELECT l.value,m.variant FROM listings l
            JOIN family_members m ON m.edition=l.edition WHERE m.family=? AND l.lot!=?''',
            (family, offer['lot'])):
        archived = json.loads(value)
        archived_key = policy.identity(archived)
        if (variant!=snapshot[0]['variant'] or archived.get('status')!='archive'
                or archived.get('nsfw') or archived.get('nsfw_status')
                or archived.get('identity_ambiguous') or archived.get('source_superseded')
                or archived.get('url')==item['url'] or policy.explicit_age_conflict(archived)
                or storage.meta(c,'shared-gallery-owner:'+digest(archived['url']))
                or any(storage.meta(c, 'nsfw:' + prefix + archived_key)
                       for prefix in ('feedback:', 'model-feedback:', 'veto:', 'conflict:'))):
            raise ValueError('У другого предложения выпуска есть отдельное решение или ограничение.')
    folder = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
    if not all(albums.usable(folder, name) for name in snapshot[0]['files']):
        raise ValueError('Назначенные фотографии недоступны или повреждены.')
    return family, snapshot


def _supported(c, item):
    return sale_policy.active_result(c, item) and not sale_policy.replaced_heading(c, item)


def _same_shop(c, item, offer):
    if (item.get('vendor') or '').casefold() != (offer.get('vendor') or '').casefold():
        return False
    source = item.get('source_url')
    if not source or item.get('shop_id') not in (None, offer.get('shop_id')):
        return False
    owners = {shop['id'] for shop in storage.rows(c, 'shops')
              if any(s['url'] == source and s['role'] not in ('Правила', 'Отзывы') for s in shop['sources'])}
    return len(owners) == 1 and offer.get('shop_id') in (None, next(iter(owners)))


def _apply(c, spec, answer):
    if spec.get('superseded'):
        raise ValueError('Исходное задание заменено новой редакцией.')
    try:
        row = storage.get(c, policy.REVIEW_KIND, spec['review_id'])
    except LookupError:
        raise ValueError('Исходная сверка больше недоступна.') from None
    item = _check_question(c, spec, row)
    family, snapshot = _check_release(c, row, item, answer['note'])
    reason = answer['note'].strip()[:500] or policy.OWNER_EXCLUSION_REASON
    storage.remember(c, 'nsfw:feedback:' + row['key'], dict(
        decision='excluded', reason=reason, at=answer['updated'], scope='variant',
        catalog_snapshot=snapshot, saved_case=answer['case_id']))
    storage.save(c, policy.REVIEW_KIND, dict(row, state='excluded', reason=reason,
                 decision_origin='owner', updated=now()))
    projected = family_category.project(c, family_ids={family}, active_only=True)
    if (projected.get(snapshot[0]['lot'])!='excluded'
            or any(status!='review' for lot,status in projected.items() if lot!=snapshot[0]['lot'])):
        raise ValueError('Категория конфликтует с текущим составом или защитой выпуска.')


def retry(c, specs, *, reserved_reviews=(), reserved_cases=()):
    """Preserve the original answer and timestamp. No transfers, notices or model scoring."""
    results = {}
    candidates = c.execute('''SELECT a.* FROM duplicate_review_answers a
        LEFT JOIN duplicate_review_derived d USING(case_id)
        WHERE a.status='review' AND a.decision='excluded' AND a.keys_json='[]'
          AND d.case_id IS NULL AND (a.detail=? OR a.detail LIKE ?)
        ORDER BY a.case_id''', (BLOCKED, BLOCKED + ' %')).fetchall()
    for answer in candidates:
        cid = answer['case_id']
        spec = specs.get(cid, {})
        if spec.get('kind') != 'nsfw' or spec.get('id') != cid or not spec.get('review_id'):
            continue
        rid = spec['review_id']
        siblings = {s['id'] for s in specs.values() if s.get('kind') == 'nsfw' and s.get('review_id') == rid}
        if rid in reserved_reviews or siblings.intersection(reserved_cases):
            continue
        c.execute('SAVEPOINT saved_category')
        try:
            if any(c.execute("""SELECT 1 FROM duplicate_review_answers WHERE case_id=?
                                AND (decision!='uncertain' OR status!='review')""", (other,)).fetchone()
                   for other in siblings - {cid}):
                raise ValueError('Для этой сверки уже сохранён другой ответ.')
            _apply(c, spec, answer)
            status, detail = 'applied', APPLIED
        except ValueError as exc:
            c.execute('ROLLBACK TO saved_category')
            status, detail = 'review', BLOCKED + ' ' + str(exc)
        except Exception:
            c.execute('ROLLBACK TO saved_category')
            raise
        finally:
            c.execute('RELEASE saved_category')
        if (status, detail) != (answer['status'], answer['detail']):
            c.execute('UPDATE duplicate_review_answers SET status=?,detail=? WHERE case_id=?',
                      (status, detail, cid))
        results[cid] = status, detail
    return results
