"""Release categories are read-time decisions over the current commercial offers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import albums
import families
import family_category
import forum
import notifications
import nsfw_policy
import storage as s
from domain import Item, Settings, now


class ReleaseCategoryTests(TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / 'library.sqlite'
        s.setup(path)
        self.c = self.enterContext(s.db(path))
        self.adult = self.interest('NSFW', nsfw_confirmed_only=True)
        self.ordinary = self.interest('Персонаж', sfw_only=True)
        self.standard = self.offer('Standard', 21600, 8100, 'https://vk.ru/wall-100_1')
        self.dlc = self.offer('DLC', 32900, 13200, 'https://t.me/example/1',
                              nsfw=True, nsfw_status='adult', nsfw_reason='Взрослая комплектация')
        self.family = families.membership(self.c, self.dlc['key'])['family']
        self.assertEqual(families.membership(self.c, self.standard['key'])['family'], self.family)
        self.assertNotEqual(families.membership(self.c, self.standard['key'])['variant'],
                            families.membership(self.c, self.dlc['key'])['variant'])
        s.remember_interest(self.c, self.ordinary, self.standard, 100, live=True, local=True)

    def interest(self, kind, **options):
        q = dict(Settings(query='Hero' if kind == 'Персонаж' else kind, kind=kind,
                          notify=True).model_dump(), revision='test', **options)
        q['id'] = s.save(self.c, 'interests', q)
        return q

    def offer(self, variant, price, deposit, url, **options):
        item = Item(name='Hero ' + variant, character='Hero', maker='Studio', franchise='Story',
                    model_family=options.pop('model_family', 'Hero'), variant=variant, scale='1/6',
                    price=price, deposit=deposit, fee=0, shipping=0, date=now()[:10],
                    status='stock', url=url, **options).normalized()
        s.store_item(self.c, item)
        return item

    def update(self, item, **fields):
        self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                       (s.dump(dict(item, **fields)), item['lot']))

    def library(self):
        return {d['lot']: d for group in s.library(self.c) for d in group['offers']}

    def route(self):
        return forum.inventory(self.c)[1].get(('general:' + str(self.adult['id']), self.family), [])

    def test_derived_matches_preserve_quotes_and_do_not_create_events(self):
        before = list(self.c.iterdump())
        view = self.library()
        self.assertEqual(set(view), {self.standard['lot'], self.dlc['lot']})
        self.assertEqual({d['family_nsfw_status'] for d in view.values()}, {'adult'})
        self.assertEqual({(d['price'], d['deposit']) for d in view.values()}, {(21600, 8100), (32900, 13200)})
        self.assertEqual({d['nsfw_status'] for d in view.values()}, {'', 'adult'})
        self.assertTrue(all(d['matches'] == [self.adult['id']] for d in view.values()))
        self.assertEqual({e['d']['lot'] for e in self.route()}, set(view))
        self.assertNotIn(('character:' + str(self.ordinary['id']), self.family), forum.inventory(self.c)[1])
        notice = self.c.execute('SELECT * FROM notices').fetchone()
        self.assertEqual(notifications._current(self.c, notice)[2], 'Устарело')
        self.assertEqual(list(self.c.iterdump()), before)

    def test_limits_apply_to_each_offer_not_the_anchor(self):
        s.save(self.c, 'interests', dict(self.adult, budget=25000))
        self.assertEqual([e['d']['lot'] for e in self.route()], [self.standard['lot']])
        self.assertEqual(self.library()[self.dlc['lot']]['matches'], [])
        s.save(self.c, 'interests', dict(self.adult, available=True))
        self.update(self.dlc, status='archive')
        self.assertEqual([e['d']['lot'] for e in self.route()], [self.standard['lot']])
        s.save(self.c, 'interests', dict(self.adult, shop_ids=[42]))
        self.assertFalse(self.route())
        s.save(self.c, 'interests', dict(self.adult, paused=True))
        self.assertFalse(self.route())

    def test_loss_of_anchor_and_raw_predictions_cannot_restore_a_route(self):
        s.remember_interest(self.c, self.adult, self.dlc, 100, local=True)
        for change in (dict(nsfw=True, nsfw_status=''), dict(nsfw=True, nsfw_status='review'),
                       dict(nsfw=True, nsfw_status='adult', nsfw_reason=''),
                       dict(nsfw_reason=nsfw_policy.MODEL_RULE_REASON),
                       dict(source_superseded=True)):
            with self.subTest(change=change):
                self.update(self.dlc, **change)
                self.assertFalse(self.route())
                self.assertFalse(any(d['matches'] for d in self.library().values()))
        self.c.execute('DELETE FROM listings WHERE lot=?', (self.dlc['lot'],))
        self.assertFalse(self.route())
        self.assertEqual(self.library()[self.standard['lot']]['matches'], [])

    def test_veto_conflict_and_age_protect_the_whole_release(self):
        key = nsfw_policy.identity(self.standard)
        for prefix in ('nsfw:veto:', 'nsfw:conflict:'):
            s.remember(self.c, prefix + key, True)
            self.assertFalse(self.route())
            self.assertFalse(any(d['matches'] for d in self.library().values()))
            self.c.execute('DELETE FROM metadata WHERE key=?', (prefix + key,))
        self.update(self.standard, nsfw_reason='underage')
        self.assertFalse(self.route())
        self.assertTrue(all(d['family_nsfw_status'] == 'review' for d in self.library().values()))

    def test_age_in_seller_evidence_blocks_adult_release_and_delivery(self):
        self.update(self.standard, evidence='Персонажу 16 лет')
        self.assertFalse(self.route())
        self.assertEqual(set(family_category.project(self.c).values()), {'review'})
        self.assertFalse(any(d['matches'] for d in self.library().values()))

    def test_age_evidence_distinguishes_release_year_and_negative_statements(self):
        note = 'Сведений о несовершеннолетнем персонаже или изображении нет.'
        for evidence in ('Релиз в 2027 году.', note, 'В публикации нет указаний на несовершеннолетнее изображение.'):
            with self.subTest(evidence=evidence):
                self.assertFalse(nsfw_policy.explicit_age_conflict(dict(evidence=evidence)))
        self.assertTrue(nsfw_policy.explicit_age_conflict(dict(nsfw_reason=note, evidence='Персонажу 16 лет')))
        self.assertTrue(nsfw_policy.explicit_age_conflict(dict(evidence=note + ' Персонажу 16 лет.')))

    def test_pending_version_covers_matching_sellers_and_their_release(self):
        candidate = dict(self.standard, url='https://t.me/other_shop/9', vendor='Other',
                         source_fingerprint='new', nsfw_status='review', nsfw_reason='Сверка')
        nsfw_policy.remember_review(self.c, candidate)
        number = nsfw_policy.pending(self.c)['items'][0]['id']
        self.assertEqual(nsfw_policy.identity(candidate), nsfw_policy.identity(self.standard))
        def version():
            return nsfw_policy.decision_versions(self.c, reviews={number})[number]
        before = version()
        self.update(self.standard, source_fingerprint='changed')
        self.assertNotEqual(version(), before)
        before = version()
        self.update(self.dlc, source_fingerprint='sibling changed')
        self.assertNotEqual(version(), before)
        before = version()
        self.offer('Other', 12345, 4500, 'https://t.me/shop/9', model_family='Unrelated')
        self.assertEqual(version(), before)

    def test_old_exclusion_needs_scope_and_current_variant_snapshot(self):
        key = 'nsfw:feedback:' + nsfw_policy.identity(self.standard)
        self.update(self.standard, nsfw_status='excluded')
        s.remember(self.c, key, dict(decision='excluded'))
        self.assertFalse(self.route())
        snapshot = family_category.snapshot(self.c, self.family)
        s.remember(self.c, key, dict(decision='excluded', scope='family', catalog_snapshot=snapshot))
        self.assertFalse(self.route())
        variant = [proof for proof in snapshot if proof['lot'] == self.standard['lot']]
        s.remember(self.c, key, dict(decision='excluded', scope='variant', catalog_snapshot=variant))
        self.assertEqual(len(self.route()), 2)
        self.update(self.standard, nsfw_status='excluded', source_fingerprint='changed')
        self.assertFalse(self.route())

    def test_ordinary_requires_complete_coverage_or_current_family_answer(self):
        self.update(self.standard, nsfw_status='excluded')
        self.update(self.dlc, nsfw=False, nsfw_status='review')
        self.assertFalse(self.library()[self.standard['lot']]['matches'])
        key = 'nsfw:feedback:' + nsfw_policy.identity(self.standard)
        s.remember(self.c, key, dict(decision='excluded', scope='family',
                                     catalog_snapshot=family_category.snapshot(self.c, self.family)))
        self.assertEqual(self.library()[self.standard['lot']]['matches'], [self.ordinary['id']])
        self.update(self.dlc, nsfw=False, nsfw_status='review', source_fingerprint='changed')
        self.assertFalse(self.library()[self.standard['lot']]['matches'])
        self.c.execute('DELETE FROM metadata WHERE key=?', (key,))
        self.update(self.dlc, nsfw=False, nsfw_status='excluded', nsfw_reason='')
        self.assertEqual(self.library()[self.standard['lot']]['matches'], [self.ordinary['id']])

    def test_only_current_approved_model_decision_qualifies(self):
        self.update(self.dlc, nsfw_reason=nsfw_policy.MODEL_RULE_REASON)
        key = 'nsfw:model-feedback:' + nsfw_policy.identity(self.dlc)
        signature = nsfw_policy.model_signature(self.c, self.dlc)
        s.remember(self.c, key, dict(decision='adult', batch='approved',
                                     signatures=[signature], media={signature: ''}))
        self.assertEqual(len(self.route()), 2)
        self.update(self.dlc, nsfw_reason=nsfw_policy.MODEL_RULE_REASON, source_fingerprint='new')
        self.assertFalse(self.route())

    def test_source_prohibition_and_noncommercial_offer_cannot_supply_evidence(self):
        key = 'shared-gallery-owner:' + s.digest(self.dlc['url'])
        s.remember(self.c, key, dict(category='excluded'))
        self.assertFalse(self.route())
        s.remember(self.c, key, dict(outside_interest=True))
        self.assertFalse(self.route())
        s.remember(self.c, key, {})
        self.update(self.dlc, source_non_sale=True)
        self.assertFalse(self.route())
        self.assertEqual(self.library()[self.standard['lot']]['matches'], [])

    def test_current_price_and_identity_protect_saved_category_search(self):
        query = dict(self.adult, budget=25000)
        self.assertEqual(family_category.filter_results(self.c, query, [self.standard], statuses={}),
                         [self.standard])
        self.update(self.standard, price=27000, total=27000)
        self.assertFalse(family_category.filter_results(self.c, query, [self.standard]))
        for changes in (dict(key='other'), dict(url='https://example.org/new'),
                        dict(source_fingerprint='different'), dict(character='Other')):
            item = dict(self.standard, **changes)
            self.assertFalse(family_category.filter_results(self.c, self.adult, [item]))

    def test_standalone_search_requires_current_confirmation_and_unique_source(self):
        item = Item(name='Different', character='Other', maker='Studio', franchise='Story',
                    variant='DLC', url='https://t.me/example/42', status='stock', price=1000,
                    nsfw=True, nsfw_status='adult', nsfw_reason='Raw result').normalized()
        self.assertFalse(family_category.filter_results(self.c, self.adult, [item]))
        key = nsfw_policy.identity(item)
        s.remember(self.c, 'nsfw:feedback:' + key, dict(decision='adult'))
        self.assertEqual(family_category.filter_results(self.c, self.adult, [item]), [item])
        self.assertFalse(family_category.filter_results(self.c, self.adult, [dict(item, photo_scope='shared')]))
        self.assertFalse(family_category.filter_results(self.c, self.adult, [item, dict(item, lot='sibling')]))
        s.remember(self.c, 'nsfw:veto:' + key, True)
        self.assertFalse(family_category.filter_results(self.c, self.adult, [item]))

    def test_separation_and_partial_reads_do_not_transfer_category(self):
        other = self.offer('Alt', 15000, 3000, 'https://t.me/example/2', model_family='Hero Other')
        other_family = families.membership(self.c, other['key'])['family']
        self.assertNotEqual(other_family, self.family)
        self.assertEqual(self.library()[other['lot']]['matches'], [])
        self.assertEqual(family_category.project(self.c, family_ids={other_family}), {other['lot']: 'review'})
        self.c.execute('UPDATE family_members SET family=? WHERE edition=?', (other_family, self.dlc['key']))
        self.assertFalse(self.route())
        self.assertEqual(self.library()[self.standard['lot']]['matches'], [])
        self.assertEqual(self.library()[other['lot']]['matches'], [self.adult['id']])
        stored = json.loads(self.c.execute('SELECT value FROM listings WHERE lot=?', (other['lot'],)).fetchone()[0])
        self.assertNotIn('family_nsfw_status', stored)

    def test_explicit_separation_blocks_stale_membership(self):
        left, right = sorted([self.standard['key'], self.dlc['key']])
        self.c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?,?,?)', (left, right, 'distinct', '', now()))
        self.assertFalse(self.route())
        self.assertFalse(any(d['matches'] for d in self.library().values()))

    def test_legacy_owner_does_not_mask_current_independent_decisions(self):
        owner_key = 'family-category-owner:' + self.family
        for category in ('adult', 'excluded'):
            with self.subTest(category=category):
                owner = dict(source='family-review', category=category)
                s.remember(self.c, owner_key, owner)
                for item in (self.standard, self.dlc):
                    self.update(item, nsfw=category == 'adult', nsfw_status=category)
                    s.remember(self.c, 'nsfw:feedback:' + nsfw_policy.identity(item), dict(decision=category))
                self.assertEqual(set(family_category.project(self.c).values()), {category})
                self.assertEqual(len(self.route()), 2 if category == 'adult' else 0)
                self.assertEqual(s.meta(self.c, owner_key), owner)
                for stale in (dict(review_invalidated=True), dict(catalog_snapshot=[]),
                              dict(catalog_snapshot=[{'lot': 'missing'}]), dict(source='pending-family-review')):
                    s.remember(self.c, owner_key, dict(owner, **stale))
                    self.assertEqual(set(family_category.project(self.c).values()), {'review'})

    def test_legacy_owner_cannot_extend_a_partial_or_conflicting_answer(self):
        owner_key = 'family-category-owner:' + self.family
        s.remember(self.c, owner_key, dict(source='family-review', category='adult'))
        s.remember(self.c, 'nsfw:feedback:' + nsfw_policy.identity(self.dlc), dict(decision='adult'))
        self.assertEqual(set(family_category.project(self.c).values()), {'review'})
        self.assertEqual(self.library()[self.dlc['lot']]['nsfw_status'], 'adult')
        self.assertFalse(self.route())
        self.update(self.standard, nsfw_status='excluded')
        s.remember(self.c, 'nsfw:feedback:' + nsfw_policy.identity(self.standard), dict(decision='excluded'))
        self.assertFalse(any(d['matches'] for d in self.library().values()))
        self.update(self.standard, nsfw_status='adult', nsfw=True, nsfw_reason='Результат модели')
        self.c.execute('DELETE FROM metadata WHERE key=?', ('nsfw:feedback:' + nsfw_policy.identity(self.standard),))
        self.assertFalse(self.route())

    def test_age_restriction_allows_only_an_independent_ordinary_answer(self):
        key = nsfw_policy.identity(self.standard)
        self.update(self.standard, nsfw_status='excluded', nsfw_reason='underage')
        s.remember(self.c, 'nsfw:feedback:' + key, dict(decision='excluded'))
        self.assertFalse(self.route())
        self.assertFalse(self.library()[self.standard['lot']]['matches'])
        self.c.execute('DELETE FROM listings WHERE lot=?', (self.dlc['lot'],))
        self.assertEqual(self.library()[self.standard['lot']]['matches'], [self.ordinary['id']])
        for prefix in ('nsfw:veto:', 'nsfw:conflict:'):
            s.remember(self.c, prefix + key, True)
            self.assertFalse(self.library()[self.standard['lot']]['matches'])
            self.c.execute('DELETE FROM metadata WHERE key=?', (prefix + key,))
        self.update(self.standard, nsfw_status='adult', nsfw=True, nsfw_reason='underage')
        s.remember(self.c, 'nsfw:feedback:' + key, dict(decision='adult'))
        self.assertFalse(self.route())

    def test_historical_vk_offer_retains_original_link_only(self):
        self.update(self.standard, nsfw=True, nsfw_status='adult', nsfw_reason='Подтверждено')
        saved = dict(self.standard, nsfw=True, nsfw_status='adult', nsfw_reason='Подтверждено')
        s.remember_interest(self.c, self.adult, saved, 100, live=True, local=True)
        new = self.interest('NSFW', nsfw_confirmed_only=True)
        s.remember(self.c, 'sources:collection', dict(sources={'https://t.me/example': 1}, walls={}))
        self.assertEqual(self.library()[saved['lot']]['matches'], [self.adult['id']])
        self.assertCountEqual(self.library()[self.dlc['lot']]['matches'], [self.adult['id'], new['id']])
        self.assertEqual([e['d']['lot'] for e in self.route()], [self.dlc['lot']])
        notice = self.c.execute('SELECT * FROM notices WHERE interest=?', (self.adult['id'],)).fetchone()
        self.assertEqual(notifications._current(self.c, notice)[2], 'Устарело')
        self.assertEqual(family_category.filter_results(self.c, self.adult, [saved]), [saved])
        self.assertNotEqual(family_category.project(self.c, active_only=True)[saved['lot']], 'adult')
        self.assertFalse(family_category.filter_results(self.c, self.adult, [dict(saved, lot='unbound')]))
        s.refresh_links(self.c, self.adult)
        s.refresh_links(self.c, new)
        self.assertEqual(self.library()[saved['lot']]['matches'], [self.adult['id']])
        self.assertFalse(self.c.execute('SELECT 1 FROM notices WHERE interest=? AND lot=?',
                                       (new['id'], saved['lot'])).fetchone())
        self.update(self.standard, source_superseded=True)
        self.assertFalse(family_category.filter_results(self.c, self.adult, [saved]))
        self.assertFalse(self.library()[saved['lot']]['matches'])

    def test_historical_gallery_keeps_standard_but_cannot_expand_or_send(self):
        from io import BytesIO
        from PIL import Image
        stream = BytesIO()
        Image.new('RGB', (40, 60), 'blue').save(stream, format='PNG')
        folder = Path(self.c.execute('PRAGMA database_list').fetchone()[2]).parent
        name = albums.cache(folder, stream.getvalue())
        for item in (self.standard, self.dlc):
            albums.attach(self.c, item['lot'], [name])
        s.remember(self.c, 'family-category-owner:' + self.family,
                   dict(source='family-review', category='adult', at='2026-01-01T09:00:00+03:00',
                        catalog_snapshot=family_category.snapshot(self.c, self.family),
                        **family_category.catalog_evidence(self.c, self.family)))
        s.remember(self.c, 'sources:collection', dict(sources={'https://t.me/example': 1}, walls={}))
        self.interest('NSFW', nsfw_confirmed_only=True, created='2026-01-02T09:00:00+03:00')
        before = list(self.c.iterdump())
        self.assertEqual(self.library()[self.standard['lot']]['matches'], [self.adult['id']])
        self.assertEqual(self.library()[self.standard['lot']]['family_nsfw_status'], 'adult')
        self.assertFalse(self.route())
        self.assertNotIn('adult', family_category.project(self.c, active_only=True).values())
        self.assertEqual(list(self.c.iterdump()), before)
        (folder / 'media' / name).unlink()
        self.assertFalse(any(d['matches'] for d in self.library().values()))

    def test_archived_anchor_does_not_enroll_an_active_companion(self):
        self.update(self.standard, nsfw=True, nsfw_status='adult', nsfw_reason='Подтверждено')
        self.update(self.dlc, nsfw=False, nsfw_status='', nsfw_reason='')
        s.remember(self.c, 'sources:collection', dict(sources={'https://t.me/example': 1}, walls={}))
        self.assertFalse(self.route())
        self.assertFalse(any(d['matches'] for d in self.library().values()))
        self.assertNotIn('adult', family_category.project(self.c, active_only=True).values())

    def test_search_projection_reuses_known_statuses_and_scopes_missing_families(self):
        other = self.offer('Alt', 15000, 3000, 'https://t.me/example/2', model_family='Hero Other')
        with patch.object(family_category, '_projection', wraps=family_category._projection) as read:
            family_category.filter_results(self.c, self.adult, [self.standard], statuses={self.standard['lot']: 'adult'})
            read.assert_not_called()
            family_category.search_statuses(self.c, [self.standard, other])
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[1], {self.family, families.membership(self.c, other['key'])['family']})

    def test_topic_nsfw_uses_release_category_in_library_and_routes(self):
        q = self.interest('Тема')
        q['query'] = ' NSFW '
        s.save(self.c, 'interests', q)
        s.remember_interest(self.c, q, self.dlc, 100, live=True, local=True)
        self.assertTrue(all(q['id'] in d['matches'] for d in self.library().values()))
        route = ('general:' + str(q['id']), self.family)
        self.assertEqual(len(forum.inventory(self.c)[1][route]), 2)
        s.remember(self.c, 'nsfw:veto:' + nsfw_policy.identity(self.standard), True)
        self.assertFalse(any(q['id'] in d['matches'] for d in self.library().values()))
        self.assertNotIn(route, forum.inventory(self.c)[1])
        notice = self.c.execute('SELECT * FROM notices WHERE interest=?', (q['id'],)).fetchone()
        self.assertEqual(notifications._current(self.c, notice)[2], 'Устарело')

    def test_rescheduled_preorder_does_not_reuse_stale_notice(self):
        s.remember(self.c, 'forum:bootstrap-done', True)
        for index, (route, title) in enumerate(forum.routes(self.c)[2].items(), 2):
            self.c.execute("INSERT INTO forum_topics(route,title,thread,state) VALUES(?,?,?,'ready')",
                           (route, title, index))
        s.remember_interest(self.c, self.adult, self.dlc, 100, live=True, local=True)
        self.assertEqual(forum._plan(self.c)[0], 'send')
        s.store_item(self.c, dict(self.dlc, expected_by='2027-12-31'))
        notice = self.c.execute('SELECT * FROM notices WHERE interest=?', (self.adult['id'],)).fetchone()
        self.assertEqual(notifications._current(self.c, notice)[2], 'Устарело')
        self.assertIsNone(forum._plan(self.c))

    def test_bootstrapped_forum_requires_an_actual_event_for_a_derived_link(self):
        s.save(self.c, 'interests', dict(self.adult, budget=25000, alerts=[]))
        s.remember(self.c, 'forum:bootstrap-done', True)
        for index, (route, title) in enumerate(forum.routes(self.c)[2].items(), 2):
            self.c.execute("INSERT INTO forum_topics(route,title,thread,state) VALUES(?,?,?,'ready')",
                           (route, title, index))
        self.assertEqual([entry['d']['lot'] for entry in self.route()], [self.standard['lot']])
        self.assertIsNone(forum._plan(self.c))
        old_route = 'character:' + str(self.ordinary['id'])
        self.assertIn(old_route, forum.routes(self.c)[2])
        self.assertNotIn((old_route, self.family), forum.inventory(self.c)[1])
        self.c.execute("""INSERT INTO forum_posts(route,family,state,root,ids,snapshot,updated)
                          VALUES(?,?,'sent',123,'[123]',?,?)""",
                       (old_route, self.family, s.dump({'standard': self.standard}), now()))
        for enabled in (True, False):
            with self.subTest(new=enabled):
                s.remember(self.c, 'notifications:settings', dict(new=enabled))
                self.assertIsNone(forum._plan(self.c))
        s.remember(self.c, 'notifications:settings', dict(new=True))
        s.remember_interest(self.c, self.adult, self.standard, 100, live=True, local=True)
        self.assertEqual(forum._plan(self.c)[0], 'send')
        self.c.execute("UPDATE notices SET status='Отменено' WHERE interest=?", (self.adult['id'],))
        self.assertIsNone(forum._plan(self.c))
        # Retiring the old character topic must not authorize a category post either.
        s.save(self.c, 'interests', dict(self.ordinary, paused=True))
        self.assertEqual(forum._plan(self.c)[:2], ('close', old_route))

    def test_approved_batch_loses_its_basis_when_media_changes(self):
        from io import BytesIO
        from PIL import Image
        stream = BytesIO()
        Image.new('RGB', (40, 60), 'red').save(stream, format='PNG')
        folder = Path(self.c.execute('PRAGMA database_list').fetchone()[2]).parent
        name = albums.cache(folder, stream.getvalue())
        albums.attach(self.c, self.dlc['lot'], [name])
        candidate = dict(self.dlc, nsfw=False, nsfw_status='review', nsfw_reason='')
        self.update(self.dlc, nsfw=False, nsfw_status='review', nsfw_reason='')
        nsfw_policy.remember_review(self.c, candidate)
        rid = nsfw_policy.pending(self.c)['items'][0]['id']
        s.remember(self.c, 'nsfw:model-batch-approved:batch', dict(decisions={str(rid): 'adult'}))
        nsfw_policy.decide(self.c, rid, 'adult', '', model_batch='batch')
        self.assertEqual(len(self.route()), 2)
        s.remember(self.c, 'photo-assignment:' + self.dlc['lot'], ['/api/media/' + name])
        self.assertFalse(self.route())
        self.assertEqual(nsfw_policy.apply_feedback(self.c, candidate)['nsfw_status'], 'review')
        s.remember(self.c, 'photo-assignment:' + self.dlc['lot'], [])
        self.assertEqual(len(self.route()), 2)
        (folder / 'media' / name).unlink()
        self.assertFalse(self.route())
        self.assertEqual(albums.cache(folder, stream.getvalue()), name)
        self.assertEqual(len(self.route()), 2)
        albums.mark_promotional(folder, name, 'Цена')
        self.assertFalse(self.route())

    def test_scoped_feedback_does_not_require_relabeling_an_offer(self):
        self.update(self.dlc, nsfw=False, nsfw_status='review')
        key = 'nsfw:feedback:' + nsfw_policy.identity(self.dlc)
        snapshot = family_category.snapshot(self.c, self.family)
        s.remember(self.c, key, dict(decision='excluded', scope='family', catalog_snapshot=snapshot))
        self.assertEqual(set(family_category.project(self.c).values()), {'excluded'})
        self.assertEqual(self.library()[self.dlc['lot']]['nsfw_status'], 'review')
        s.remember(self.c, key, dict(decision='adult', scope='variant',
                    catalog_snapshot=[row for row in snapshot if row['lot'] == self.dlc['lot']]))
        self.assertEqual(len(self.route()), 2)
        self.assertEqual(self.library()[self.dlc['lot']]['nsfw_status'], 'review')

    def test_historic_gallery_requires_exact_complete_evidence_and_no_new_assignment(self):
        from io import BytesIO
        from PIL import Image
        stream = BytesIO()
        Image.new('RGB', (40, 60), 'green').save(stream, format='PNG')
        folder = Path(self.c.execute('PRAGMA database_list').fetchone()[2]).parent
        name = albums.cache(folder, stream.getvalue())
        for item in (self.standard, self.dlc):
            albums.attach(self.c, item['lot'], [name])
        key = 'family-category-owner:' + self.family
        owner = dict(source='family-review', category='adult', at=now(),
                     **family_category.catalog_evidence(self.c, self.family))
        s.remember(self.c, key, owner)
        self.assertEqual(len(self.route()), 2)
        s.remember(self.c, key, dict(owner, input='stale'))
        self.assertFalse(self.route())
        s.remember(self.c, key, owner)
        s.remember(self.c, 'photo-assignment:' + self.standard['lot'], ['/api/media/' + name])
        self.assertFalse(self.route())
        s.remember(self.c, 'photo-assignment:' + self.standard['lot'], [])
        (folder / 'media' / name).unlink()
        self.assertFalse(self.route())

    def test_model_media_is_indexed_once_for_all_approved_offers(self):
        for item in (self.standard, self.dlc):
            self.update(item, nsfw=True, nsfw_status='adult', nsfw_reason=nsfw_policy.MODEL_RULE_REASON)
            signature = nsfw_policy.model_signature(self.c, item)
            s.remember(self.c, 'nsfw:model-feedback:' + nsfw_policy.identity(item),
                       dict(decision='adult', batch='approved', signatures=[signature], media={signature: ''}))
        with patch.object(nsfw_policy, 'model_media_index', wraps=nsfw_policy.model_media_index) as read:
            self.assertEqual(len(self.route()), 2)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(len(read.call_args.args[1]), 2)
