"""Reconcile repeated extractions of one seller quote, without recording a human vote."""
import json
from pathlib import Path

import choice_review
from domain import digest
import edition_checks
import family_category
import forum
import identity_merge
import notifications
import photo_clarification as photos
import publication_family
import publication_gallery
import publication_review
import same_post_identity
import same_post_quotes
import storage
import variant_recovery


def _members(c, keys):
    return {k: f for k, f in c.execute("""SELECT edition, family FROM family_members
        WHERE family IN (SELECT family FROM family_members
                         WHERE edition IN (SELECT value FROM json_each(?)))""", (json.dumps(keys),))}


def _inventory(c, url, plan):
    keys = plan['keys']
    families = _members(c, keys)
    ids = set(families.values())
    if set(families) != set(keys) or len(ids) < 2:
        raise ValueError('Состав семейств изменился.')
    offers = [json.loads(v) for v, in c.execute("""SELECT value FROM listings
              WHERE edition IN (SELECT value FROM json_each(?)) ORDER BY lot""", (json.dumps(keys),))]
    current = [d for d in offers if d['url'] == url]
    current.sort(key=lambda d: not d.get('source_fingerprint'))
    if (publication_family._protected(c, current, keys, ids, carry_photos=True,
                                      bound_heading=plan.get('bound_heading'))
            or publication_family._category_evidence(c, current, ids) is None):
        raise ValueError('У объявления есть отдельное решение или ограничение.')
    # A second shop or channel is not evidence for the match. Keep it only if it
    # is already the same edition, with no competing option or protected decision.
    by_key = {d['key']: d for d in current}
    others = [d for d in offers if d['url'] != url]
    projected = family_category.project(c, family_ids=ids)
    anchors = {families[d['key']] for d in others}
    if len(anchors) > 1 or others and identity_merge._blocked_offers(c, others, set(keys)):
        raise ValueError('Дополнительное предложение требует проверки.')
    for d in others:
        original = by_key[d['key']]
        # Compare the already established category of this edition. A blank
        # source label is not a negative vote. Never override an explicit one.
        status = projected[d['lot']]
        effective = dict(d, nsfw=status == 'adult') if not d.get('nsfw_status') else d
        if (photos._blocked(c, d, None)
                or storage.meta(c, 'shared-gallery-owner:'+digest(d['url']))
                or d.get('nsfw_status') and d['nsfw_status'] != status
                or identity_merge.protected_category(c, [d], ids) and
                   publication_family._category_evidence(c, [d], ids) is None
                or identity_merge.conflicts(effective, original) or edition_checks.incompatible(d, original)
                or edition_checks.release_disagreement(d, original)
                or any(storage.meta(c, prefix+d['lot']) for prefix in
                       ('photo-assignment:', 'owner-gallery-order:', 'owner-photo-scope:', 'owner-shared-quote:'))):
            raise ValueError('Дополнительное предложение отличается.')
    return families, offers, projected, next(iter(anchors), None)


def _albums(c, plan):
    projection = photos.Projection(c, plan['keys'])
    relevant = [a for a in projection.by_lot.values() if a.key in plan['keys']]
    group = [a for a in relevant if a.lot in plan['lots']]
    names = set(plan['files'])
    # Other posts on the surviving edition never move. Their version disputes
    # remain isolated; none of their frames can establish identity here.
    if (len(group) != len(plan['lots']) or not choice_review.compatible(group)
            or any(a.lot not in plan['lots'] and (a.conflict or a.protected and not a.version_conflict)
                   for a in relevant)
            or any(a.owner or a.common or a.files != plan['files']
                   or not a.legacy and set(a.shown) != names
                   or a.answer and a.assigned != names for a in group)
            or photos.allowed_frames(c, names) != names):
        raise ValueError('Не подтверждена общая галерея.')
    answered = {row[0] for row in c.execute("""SELECT json_extract(value,'$.lot')
            FROM metadata WHERE key GLOB 'photo-clarification:*'
            AND json_extract(value,'$.source') IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted({a.item['url'] for a in relevant})),))}
    if answered - {a.lot for a in relevant if a.answer}:
        raise ValueError(photos.CHANGED)
    primary = max((a for a in group if not a.legacy), key=lambda a: (
        bool(a.assigned), a.item.get('source_photo_count') or 0, bool(a.item.get('scale')), a.lot))
    return relevant, primary.lot


def proposals(c, manifest):
    held = publication_review.reserved(c, manifest)
    for url in publication_review.sources(c):
        plan = same_post_identity.plan(c, url) or variant_recovery.plan(c, url)
        if plan and held.isdisjoint(plan['keys']):
            yield url, plan


def apply(c, manifest, url, plan, *, observation=None):
    if not c.in_transaction:
        raise ValueError('Нужна транзакция для сверки.')
    c.execute('SAVEPOINT seller_quotes')
    try:
        return _apply(c, manifest, url, plan, observation)
    except Exception:
        c.execute('ROLLBACK TO seller_quotes')
        raise
    finally:
        c.execute('RELEASE seller_quotes')


def _apply(c, manifest, url, plan, observation):
    keys = plan['keys']
    pair = plan.get('pair')
    expected = variant_recovery.plan(c, url, observation) if pair else same_post_identity.plan(c, url)
    if not publication_review.reserved(c, manifest).isdisjoint(keys) or expected != plan:
        raise ValueError('Изменились данные объявления или контрольная выборка.')
    families, offers, before, anchor = _inventory(c, url, plan)
    relevant, primary = _albums(c, plan)
    starred = {families[k] for k, in c.execute('SELECT key FROM editions WHERE favorite=1') if k in families}
    if pair:
        if len(offers) != len(plan['lots']):
            raise ValueError('Нужна сверка других публикаций этой комплектации.')
        primary = plan['primary']
        if extra := plan.get('extra'):
            import albums
            candidate = dict(extra)
            storage.annotate_source_photos([candidate])
            storage.store_item(c, candidate)
            if (candidate['lot'] != extra['lot'] or candidate['key'] != extra['key']
                    or not publication_review.reserved(c, manifest).isdisjoint([candidate['key']])):
                raise ValueError('Изменилась привязка новой комплектации.')
            stored = json.loads(c.execute('SELECT value FROM listings WHERE lot=?', (candidate['lot'],)).fetchone()[0])
            if any(stored.get(k) != extra.get(k) for k in ('price','deposit','variant','nsfw_status','source_fingerprint')):
                raise ValueError('Новые условия расходятся с публикацией.')
            albums.attach(c, candidate['lot'], plan['files'])
            keys = sorted([*keys, candidate['key']])
            before[candidate['lot']] = stored['nsfw_status']
            offers.append(stored)
        family = identity_merge.merge(c, keys, target=anchor, preserve_variants=True, seller_pair=pair)
        if len({r[0] for r in c.execute('SELECT variant FROM family_members WHERE family=?',(family,))}) != 2:
            raise ValueError('Изменился состав комплектаций.')
        c.execute('UPDATE figure_families SET name=? WHERE id=?', (plan['title'], family))
    else:
        family = identity_merge.merge(c, keys, target=anchor)
    choice_review.carry(c, keys, relevant)
    if before != family_category.project(c, family_ids={family}):
        raise ValueError('Изменилась категория предложения.')
    if starred:
        post = forum._post_index(c).get((forum.FAVORITES, family))
        if post and post['state'] == 'sent' and post['root']:
            existing = {d['lot']: notifications.offer_signature(edition_checks.annotate(d)) for d in offers
                        if families.get(d['key']) not in starred}
            previous = {k: notifications.offer_signature(v) for k,v in json.loads(post['snapshot']).items()}
            variant = c.execute('SELECT variant FROM family_members WHERE edition=?', (keys[0],)).fetchone()[0]
            variants = dict(c.execute('SELECT l.lot,m.variant FROM listings l JOIN family_members m '
                                      'ON l.edition=m.edition WHERE m.family=?', (family,)))
            storage.remember(c, 'same-post-favorite:'+family, dict(variants=variants,
                root=post['root'], variant=variant, previous=previous, offers=existing))
    proof = dict(url=url, keys=keys, lots=plan.get('repeated',plan['lots']), files=plan['files'],
                 fingerprint=plan['fingerprint'], primary=primary, family=family,
                 revision=plan['revision'], stamp=same_post_quotes.stamp(c, url, price_lines=bool(pair)))
    if pair:
        proof['price_heading'] = plan['repeated'][0]
    proof['source'] = next((d['source_url'] for d in offers if d['url'] == url and d.get('source_url')), '')
    proof['latest'] = same_post_quotes.latest(c, proof)
    proof['composition'] = publication_gallery.compositions(c, {url: proof})[url]
    storage.remember(c, 'same-post-quote:'+digest(url), proof)
    if proof not in same_post_quotes.current(c):
        raise ValueError('После объединения не подтверждена исходная публикация.')
    return family


def sweep(database, manifest):
    path = Path(database).resolve().with_name('duplicate-review-current.json')
    with storage.db(database, read_only=True) as c:
        pending = list(proposals(c, manifest))
    if not pending:
        return 0
    # The manifest can be tens of MB. Parse it once outside the write lock.
    from duplicate_review_live import Review
    stamp = Review._file_stamp(path)
    if not stamp or json.loads(path.read_bytes()) != manifest:
        return 0
    done = 0
    for url, plan in pending:
        try:
            with forum._guard, storage.db(database) as c:
                if stamp != Review._file_stamp(path):
                    break
                apply(c, manifest, url, plan)
                if stamp != Review._file_stamp(path):
                    raise ValueError('Обновилась очередь.')
            done += 1
        except ValueError:
            continue
    return done
