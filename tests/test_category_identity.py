"""Commercial identity is independent of the effective release category."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import albums
import batch_review
import edition_checks
import families
import family_category
import identity_merge as identity
import nsfw_policy
import related_review
import storage
import verified_components
from domain import Item
from duplicate_review_live import Review


class CategoryIdentityTests(TestCase):
    def test_reimport_same_offer_with_internal_article_disagreement_is_idempotent(self):
        for i, fields in enumerate((dict(url='https://yumegram.ru/catalog/hero-12001-01/'), dict(tags=['SKU XT-101']))):
            path = self.folder / f'isolated-{i}.sqlite'
            storage.setup(path)
            with self.subTest(fields=fields), storage.db(path) as c:
                a = self.item(1,evidence='Артикул продавца 12001',**fields)
                b = dict(a)
                self.store(c,a,b)
                self.assertEqual((a['key'],a['lot']), (b['key'],b['lot']))
                self.assertEqual(c.execute("SELECT count(*) FROM listings WHERE json_extract(value,'$.url')=?",
                                           (a['url'],)).fetchone()[0], 1)

    def test_seller_article_is_a_code_not_the_word_seller(self):
        import local_extract
        from shared_gallery_resolution import conflicting_product_codes
        a = self.item(1, evidence='Артикул 12001. Цена отдельно.')
        b = self.item(2, evidence='Артикул продавца 12001. Полная сумма.')
        self.assertFalse(conflicting_product_codes([a, b]))
        self.assertEqual(local_extract.article_codes(b), {'12001'})
        self.assertTrue(conflicting_product_codes([a, dict(b, evidence='Артикул продавца 12002')]))
        self.assertTrue(conflicting_product_codes([a, dict(b, evidence='Арт. 12002')]))

    def test_article_from_catalog_must_agree_with_all_seller_sources(self):
        catalog = self.item(1, url='https://yumegram.ru/catalog/hero-12001/')
        for source in (dict(evidence='Артикул продавца 12002'),dict(tags=['Арт. 12002'])):
            with self.subTest(source=source):
                b = self.item(2, **source)
                self.assertFalse(edition_checks.same_variant(catalog,b))
                self.assertTrue(families.has_sku_conflict([(catalog, 'v'), (b, 'v')]))

    def test_same_category_does_not_reuse_an_edition_with_another_article(self):
        with storage.db(self.db) as c:
            a = self.item(1, evidence='Артикул 12001')
            b = self.item(2, evidence='Артикул продавца 12002', nsfw=False, nsfw_status='', nsfw_reason='')
            self.store(c,a,b)
            self.assertNotEqual(a['key'],b['key'])
            self.assertNotEqual(families.membership(c,a['key'])['family'], families.membership(c,b['key'])['family'])

    def test_ordinary_title_does_not_inherit_adult_posts_from_character_or_alias(self):
        import forum
        from domain import Settings, now
        with storage.db(self.db) as c:
            def interest(kind, query, **fields):
                q = dict(Settings(kind=kind, query=query, notify=True).model_dump(), revision='test', **fields)
                q['id'] = storage.save(c, 'interests', q)
                return q
            title = interest('Тайтл', 'Story', sfw_only=True)
            character = interest('Персонаж', 'Hero', franchise='Story')
            alias = interest('Тайтл', 'Story', aliases=['Another Story'])
            d = self.item(2, date=now()[:10])
            self.store(c, d)
            for q in (character, alias):
                storage.remember_interest(c, q, d, 100, live=True, local=True)
            route = 'title:' + str(title['id'])
            self.assertEqual(forum.routes(c)[1][character['id']], route)
            self.assertNotIn(route, [key for key, family in forum.inventory(c)[1]])
            storage.save(c, 'interests', dict(title, sfw_only=False))
            self.assertIn(route, [key for key, family in forum.inventory(c)[1]])

    def test_final_title_owner_filters_nested_alias_and_exclusions(self):
        import forum
        from domain import Settings, now
        with storage.db(self.db) as c:
            def interest(kind, query, **fields):
                q = dict(Settings(kind=kind, query=query, notify=True).model_dump(), revision='test', **fields)
                q['id'] = storage.save(c, 'interests', q)
                return q
            interest('Тайтл', 'Alpha')
            title = interest('Тайтл', 'Story', aliases=['Alpha'], sfw_only=True)
            character = interest('Персонаж', 'Hero', franchise='Story')
            d = self.item(2, date=now()[:10])
            self.store(c, d)
            storage.remember_interest(c, character, d, 100, live=True, local=True)
            route = 'title:' + str(title['id'])
            self.assertEqual(forum.routes(c)[1][character['id']], route)
            self.assertNotIn(route, [key for key, family in forum.inventory(c)[1]])
            storage.store_item(c, dict(d, nsfw=False, nsfw_status='excluded', nsfw_reason='Ordinary'))
            self.assertIn(route, [key for key, family in forum.inventory(c)[1]])
            storage.save(c, 'interests', dict(title, excluded_editions=[d['key']]))
            self.assertNotIn(route, [key for key, family in forum.inventory(c)[1]])

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.folder / 'test.sqlite'
        storage.setup(self.db)

    def item(self, shop, **fields):
        data = dict(name='Hero Standard', maker='Studio', franchise='Story', character='Hero',
                    variant='Standard', model_family='Hero', scale='1/6', height_cm=30,
                    url=f'https://t.me/test{shop}/1', shop_id=shop, vendor=f'Shop {shop}',
                    price=1000 * shop, deposit=400 * shop, status='preorder', currency='RUB',
                    source_fingerprint=f'post-{shop}', source_photo_count=3, date='2026-01-01')
        if shop == 2:
            data.update(nsfw=True, nsfw_status='adult', nsfw_reason='Confirmed seller description')
        return Item(**(data | fields)).normalized()

    def store(self, c, *items):
        for item in items:
            edition_checks.resolve(c, item)
            storage.store_item(c, item)

    def test_distinct_editions_share_only_the_proven_variant(self):
        a, b = self.item(1), self.item(2)
        self.assertTrue(edition_checks.identity(a, b))
        keys = [(d['key'], d['lot']) for d in (a, b)]
        with storage.db(self.db) as c:
            self.store(c, a, b)
            self.assertEqual([(d['key'], d['lot']) for d in (a, b)], keys)
            members = [families.membership(c, d['key']) for d in (a, b)]
            self.assertEqual(members[0]['family'], members[1]['family'])
            self.assertEqual(members[0]['variant'], members[1]['variant'])
            before = related_review.snapshot(c, [a['key'], b['key']])
            self.assertEqual(len(before), 2)
            self.assertEqual(family_category.project(c), {a['lot']: 'adult', b['lot']: 'adult'})
            self.assertEqual(related_review.snapshot(c, [a['key'], b['key']]), before)
            self.assertEqual({d['lot']: (d['price'], d['deposit'], d['nsfw_status'])
                              for group in storage.library(c) for d in group['offers']},
                             {a['lot']: (1000, 400, ''), b['lot']: (2000, 800, 'adult')})
            self.store(c, self.item(2), self.item(1))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)

    def test_same_price_in_one_post_does_not_identify_a_paid_option(self):
        a = self.item(1)
        b = self.item(2, url=a['url'], vendor=a['vendor'], shop_id=a['shop_id'],
                      price=a['price'], deposit=a['deposit'], source_fingerprint=a['source_fingerprint'],
                      variant='DLC', name='Hero DLC')
        with storage.db(self.db) as c:
            self.store(c, a, b)
            self.assertEqual(storage.reconcile_post_duplicates(c, {a['url']}), [])
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)
            self.assertNotEqual(families.membership(c, a['key'])['variant'],
                                families.membership(c, b['key'])['variant'])

    def test_independent_conflicts_cannot_be_erased_by_a_shared_jan(self):
        a = self.item(1, jan='4006381333931', evidence='SKU 12345-01')
        for fields in (dict(variant='DLC'), dict(name='Hero Standard + extra head'),
                       dict(scale='1/7'), dict(height_cm=33), dict(character='Hero, Partner'),
                       dict(maker='Other'), dict(evidence='SKU 12345-02'),
                       dict(nsfw_reason='Underage'), dict(photo_scope='shared'), dict(url=a['url']),
                       dict(nsfw=False, nsfw_status='review')):
            with self.subTest(fields=fields):
                b = self.item(2, jan=a['jan'], **fields)
                self.assertFalse(edition_checks.same_variant(a, b))
                self.assertFalse(edition_checks.identity(a, b))
                groups = [identity.Edition(d['key'], d['key'], d['key'], 0, offers=[d]) for d in (a, b)]
                self.assertFalse((identity.pair_evidence(*groups) or {}).get('strong'))

    def test_status_only_difference_is_rechecked_at_the_pair_boundary(self):
        a = self.item(1, jan='4006381333931')
        b = self.item(2, jan=a['jan'], nsfw=False, nsfw_status='review')
        # Source alignment compares normalized commercial facts, then applies
        # its own protected review and album checks.
        self.assertEqual(identity.conflicts(a, b), [])
        groups = [identity.Edition(d['key'], d['key'], d['key'], 0, offers=[d]) for d in (a, b)]
        self.assertFalse(identity.pair_evidence(*groups)['strong'])

    def test_protected_answers_block_variant_assignment(self):
        a, b = self.item(1), self.item(2)
        for prefix in ('nsfw:feedback:', 'nsfw:conflict:', 'nsfw:veto:', 'nsfw:model-feedback:'):
            with self.subTest(prefix=prefix), storage.db(self.db) as c:
                self.store(c, a)
                storage.remember(c, prefix + nsfw_policy.identity(a), dict(decision='excluded'))
                self.store(c, b)
                self.assertNotEqual(families.membership(c, a['key'])['variant'],
                                    families.membership(c, b['key'])['variant'])
                c.rollback()
        with storage.db(self.db) as c:
            self.store(c, a)
            c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?,?,?)',
                      (*sorted((a['key'], b['key'])), 'distinct', '', '2026-01-01'))
            self.store(c, b)
            self.assertNotEqual(families.membership(c, a['key'])['variant'],
                                families.membership(c, b['key'])['variant'])
            self.assertNotEqual(families.membership(c, a['key'])['family'],
                                families.membership(c, b['key'])['family'])

    def test_conflicting_skus_cannot_transfer_category_through_family_alias(self):
        first = self.item(1, evidence='SKU 12345-01')
        other = self.item(2, evidence='SKU 23456-01')
        with storage.db(self.db) as c:
            self.store(c, first, other)
            self.assertNotEqual(families.membership(c, first['key'])['family'],
                                families.membership(c, other['key'])['family'])
            self.assertEqual(family_category.project(c)[first['lot']], 'review')
            before = [families.membership(c, d['key']) for d in (first, other)]
            self.store(c, self.item(2, evidence='SKU 23456-01'), self.item(1, evidence='SKU 12345-01'))
            self.assertEqual([families.membership(c, d['key']) for d in (first, other)], before)

    def test_different_options_with_conflicting_codes_cannot_share_category(self):
        for first, second in (('SKU XT-101', 'SKU AB-999'), ('SKU 12345', 'SKU 23456')):
            for field in ('evidence', 'tags'):
                with self.subTest(first=first, field=field), storage.db(self.db) as c:
                    a = self.item(1, **{field: first if field == 'evidence' else [first]})
                    b = self.item(2, name='Hero Deluxe', variant='Deluxe',
                                  **{field: second if field == 'evidence' else [second]})
                    ordinary = dict(b, nsfw=False, nsfw_status='', nsfw_reason='')
                    self.store(c, a, ordinary)
                    self.assertNotEqual(families.membership(c, a['key'])['family'],
                                        families.membership(c, b['key'])['family'])
                    storage.store_item(c, b)
                    self.assertEqual(family_category.project(c), {a['lot']: 'review', b['lot']: 'adult'})
                    self.assertNotEqual(families.membership(c, a['key'])['family'],
                                        families.membership(c, b['key'])['family'])
                    c.rollback()

    def test_historical_automatic_group_rechecks_sku_after_category_confirmation(self):
        a = self.item(1, tags=['SKU XT-101'])
        b = self.item(2, name='Hero Deluxe', variant='Deluxe', tags=['SKU AB-999'])
        with storage.db(self.db) as c:
            self.store(c, a, dict(b, nsfw=False, nsfw_status='', nsfw_reason=''))
            family = families.membership(c, a['key'])['family']
            c.execute('UPDATE family_members SET family=? WHERE edition=?', (family, b['key']))
            c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(b), b['lot']))
            before = list(c.iterdump())
            history = {}
            expected = {a['lot']: 'review', b['lot']: 'review'}
            self.assertEqual(family_category.project(c, family_ids={family}, active_only=True, history=history),
                             expected)
            self.assertEqual(history, expected)
            self.assertEqual(list(c.iterdump()), before)

    def test_verified_positions_from_one_post_share_category_despite_distinct_codes(self):
        a = self.item(1, tags=['SKU XT-101'])
        b = self.item(2, name='Hero Deluxe', variant='Deluxe', tags=['SKU AB-999'],
                      url=a['url'], vendor=a['vendor'], shop_id=a['shop_id'],
                      source_fingerprint=a['source_fingerprint'])
        with storage.db(self.db) as c:
            self.store(c, a, b)
            first, second = (families.membership(c, d['key']) for d in (a, b))
            self.assertEqual(first['family'], second['family'])
            self.assertNotEqual(first['variant'], second['variant'])
            self.assertEqual(family_category.project(c), {a['lot']: 'adult', b['lot']: 'adult'})

    def test_sibling_catalog_skus_preserve_variants_and_share_release(self):
        a = self.item(1, name='Hero Standard Version', variant='Standard Version',
                      url='https://yumegram.ru/catalog/hero-12345-01/', tags=['SKU 12345-01'])
        b = self.item(2, name='Hero Deluxe Version', variant='Deluxe Version',
                      url='https://yumegram.ru/catalog/hero-12345-02/', tags=['SKU 12345-02'])
        with storage.db(self.db) as c:
            self.store(c, a, b)
            first, second = (families.membership(c, d['key']) for d in (a, b))
            self.assertEqual(first['family'], second['family'])
            self.assertNotEqual(first['variant'], second['variant'])
            self.assertEqual(family_category.project(c), {a['lot']: 'adult', b['lot']: 'adult'})
            reimport = [dict(b), dict(a)]
            self.store(c, *reimport)
            self.assertEqual([(d['key'], d['lot']) for d in reimport],
                             [(d['key'], d['lot']) for d in (b, a)])
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)
            self.assertEqual(families.membership(c, a['key']), first)
            self.assertEqual(families.membership(c, b['key']), second)

    def groups(self):
        a, b = self.item(1, model_family='', variant=''), self.item(2, model_family='', variant='')
        files = [char * 64 + '.jpg' for char in 'abc']
        with storage.db(self.db) as c:
            self.store(c, a, b)
            for d in (a, b):
                albums.attach(c, d['lot'], files)
        with patch('albums.stored_fingerprint', side_effect=lambda folder, name: (100, name[:64])):
            groups, _ = identity.read_snapshot(self.db)
        return groups

    def test_sweep_requires_independent_photos_and_preserves_both_offers(self):
        groups = self.groups()
        a, b = groups.values()
        self.assertTrue(identity.pair_evidence(a, b)['strong'])
        with patch('albums.stored_fingerprint', return_value=(100, 'ab' * 32)):
            self.assertFalse(identity._admitted_sweep(self.db))
        with storage.db(self.db) as c:
            before = related_review.snapshot(c, list(groups))
        with patch('albums.stored_fingerprint', side_effect=lambda folder, name: (100, name[:64])):
            self.assertTrue(identity._admitted_sweep(self.db))
        with storage.db(self.db) as c:
            self.assertEqual(related_review.snapshot(c, list(groups)), before)
            self.assertEqual(c.execute('SELECT count(DISTINCT variant) FROM family_members').fetchone()[0], 1)

    def test_mixed_forecast_is_bound_to_category_and_photo_assignments(self):
        groups = self.groups()
        keys = sorted(groups)
        previous = batch_review.identity_revision(groups, keys)
        group = groups[keys[0]]
        d = group.offers[0]
        for field, value in (('nsfw_reason', 'Changed'), ('jan', '4006381333931'),
                             ('source_photo_count', 4), ('nsfw_status', 'review')):
            with self.subTest(field=field):
                old = d[field]
                d[field] = value
                self.assertNotEqual(batch_review.identity_revision(groups, keys), previous)
                d[field] = old
        group.media_state[d['lot']][1].append('new')
        self.assertNotEqual(batch_review.identity_revision(groups, keys), previous)

    def test_component_keeps_thresholds_and_rechecks_owner_answer(self):
        groups = self.groups()
        keys = sorted(groups)
        job = dict(keys=keys, families=[g.family for g in groups.values()], cases=['pair'], state='independent')
        with storage.db(self.db) as c:
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (keys[0],))
        review = Review(self.db, dict(cases=[dict(id='pair', keys=keys, kind='identity')]))
        row = dict(keys=keys, stable=True, case_size=2, revision=batch_review.identity_revision(groups, keys),
                   predictions=[dict(model=m, decision='same', confidence=.8) for m in ('logistic', 'forest')])
        advice = dict(state='done', model=verified_components.advice.MODEL,
                      answer=dict(verdict='single', options=[1, 1]))
        with (patch('comparison_advice.read', return_value=advice), patch('albums.usable', return_value=True)):
            def propose():
                return verified_components.propose(self.folder, job, groups, {'pair': row})
            self.assertEqual(propose(), [keys])
            row['predictions'][0]['confidence'] = .799
            self.assertIsNone(propose())
            row['predictions'][0]['confidence'] = .8
            group = groups[keys[0]]
            trusted = group.trusted
            group.trusted = dict(list(trusted.items())[:2])
            row['revision'] = batch_review.identity_revision(groups, keys)
            self.assertIsNone(propose())
            group.trusted = trusted
            row['revision'] = batch_review.identity_revision(groups, keys)
            with storage.db(self.db) as c:
                before = related_review.snapshot(c, keys)
                storage.remember(c, 'nsfw:feedback:' + nsfw_policy.identity(group.offers[0]), dict(decision='excluded'))
                with self.assertRaises(ValueError):
                    verified_components.commit(c, review, groups, job, [keys])
                c.rollback()
            with storage.db(self.db) as c:
                self.assertEqual(verified_components.commit(c, review, groups, job, [keys]), ['pair'])
                self.assertEqual(related_review.snapshot(c, keys), before)
