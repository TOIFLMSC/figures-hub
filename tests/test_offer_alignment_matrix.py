"""Synthetic offline exercises for the seller matrix and snapshot comparison."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import albums
from domain import Item, Settings, digest
import duplicate_review_live
import offer_alignment_matrix as matrix
import storage


class OfferMatrixTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / 'original.sqlite'
        storage.setup(self.path)
        self.c = self.enterContext(storage.db(self.path))
        self.c.executescript(duplicate_review_live.SCHEMA)
        self.shops = {}
        for name, channel in [('First', 'first_shop'), ('Second', 'second_shop'),
                              ('Third', 'third_shop'), ('Sugoi Toys', 'sugoitoys')]:
            url = 'https://t.me/' + channel
            shop = storage.save(self.c, 'shops', dict(name=name, sources=[dict(url=url, role='Все данные')]))
            self.shops[name] = dict(vendor=name, shop_id=shop, source_url=url, url=url + '/1')
        self.files = [f'{c * 64}.jpg' for c in 'abc']

    def offer(self, shop, label, **fields):
        base = dict(self.shops[shop], maker='Studio', character='Hero', franchise='Story',
                    name='Hero 1/6 — ' + label, model_family='Hero', variant=label, height_cm=25,
                    currency='RUB', price=100, deposit=25, scale='1/6', date='2026-12-01',
                    status='preorder', source_photo_count=3, source_fingerprint=shop,
                    nsfw=True, nsfw_status='adult')
        item = Item(**dict(base, **fields)).normalized()
        return dict(item, key=shop + label, lot=shop + label, files=list(self.files))

    def report(self, *offers):
        before = self.c.total_changes
        report = matrix.build_matrix(self.c, offers)
        self.assertEqual(before, self.c.total_changes)
        self.assertEqual(set(report['offers']), {d['lot'] for d in offers})
        self.assertCountEqual([lot for row in report['rows'] for lot in row['lots']], report['offers'])
        self.assertEqual(len(report['links']), len(offers) * (len(offers) - 1) // 2)
        return report

    def test_partial_seller_lists_preserve_all_prices_and_photos(self):
        items = [self.offer(shop, label, price=price, photo_scope='shared')
                 for shop, labels, price in [('First', 'ABC', 100), ('Second', 'BC', 155)]
                 for label in labels]
        report = self.report(*items)
        self.assertEqual(len(report['columns']), 2)
        self.assertCountEqual([row['lots'] for row in report['rows']],
                              [['FirstA'], ['FirstB', 'SecondB'], ['FirstC', 'SecondC']])
        self.assertEqual(report['unmatched'], ['FirstA'])
        for d in items:
            saved = report['offers'][d['lot']]
            self.assertEqual((saved['price'], saved['deposit'], saved['files']),
                             (d['price'], d['deposit'], self.files))
        self.assertEqual(report, self.report(*reversed(items)))

    def test_g119_reviewed_version_keeps_three_sources_and_two_seller_columns(self):
        first = self.offer('First', 'Reverse Bunny Ver.', name='Story Hero 1/4 Reverse Bunny Ver.',
                           model_family='', character='Герой / Hero', scale='1/4', height_cm=20,
                           price=19185, deposit=5437, evidence='Поставка из Китая', source_photo_count=8)
        source = 'https://vk.ru/first'
        shop = storage.get(self.c, 'shops', first['shop_id'])
        shop['sources'].append(dict(url=source, role='Все данные'))
        storage.save(self.c, 'shops', shop)
        vk = dict(first, lot='vk', key='vk', name='Hero 1/4 Reverse Bunny Ver.',
                  url='https://vk.ru/wall-123_1', source_url=source, source_fingerprint='other',
                  source_photo_count=1)
        second = self.offer('Second', '', name='Hero', model_family='', scale='1/4', height_cm=20,
                            currency='JPY', price=25850, deposit=None, source_photo_count=10)
        items = [first, vk, second]
        for item in items:
            item['files'] = [f'{n * 64}.jpg' for n in '0123456789'[:item['source_photo_count']]]
            storage.store_item(self.c, item)
            albums.attach(self.c, item['lot'], item['files'])
            self.c.execute("UPDATE family_members SET family='family',variant='v',manual=1 WHERE edition=?",
                           (item['key'],))
            storage.remember(self.c, 'owner-variant-label:' + item['key'], 'Reverse Bunny Ver.')
        for item in (vk, second):
            self.c.execute("INSERT INTO duplicate_feedback VALUES(?,?,'same','','')",
                           sorted((first['key'], item['key'])))
        report = self.report(*items)
        self.assertEqual(len(report['rows']), 1)
        self.assertEqual(len(report['columns']), 2)
        self.assertFalse(report['repeats'])
        self.assertEqual({p['basis'] for p in report['links']}, {'recorded_label'})
        self.assertEqual({d['url'] for d in report['offers'].values()}, {d['url'] for d in items})
        self.assertEqual(report['offers'][second['lot']]['variant'], '')
        self.assertEqual(report['offers'][vk['lot']]['deposit'], 5437)

    def test_one_release_can_have_different_scales_and_partial_seller_lists(self):
        items = [self.offer(shop, label, scale=scale, height_cm=height, name=f'Hero {scale} — {label}',
                            model_family='Hero ' + scale, photo_scope='shared',
                            preorder_bonus='Badge' if shop == 'First' else '', shipping=10)
                 for shop in ('First', 'Second', 'Third')
                 for label, scale, height in [('A', '1/6', 25), ('B', '1/8', 18)]
                 if shop != 'Third' or label == 'B']
        report = self.report(*items)
        self.assertEqual(len(report['models']), 1)
        self.assertCountEqual([row['lots'] for row in report['rows']],
                              [['FirstA', 'SecondA'], ['FirstB', 'SecondB', 'ThirdB']])
        self.assertEqual(report['offers']['FirstA']['bonus'], 'Badge')
        self.assertEqual(report['offers']['SecondA']['bonus'], '')
        self.assertEqual(report['offers']['ThirdB']['shipping'], 10)
        self.assertEqual(len(report['links']), 10)
        self.assertTrue(all(p['result'] in ('same', 'variants') for p in report['links']))
        self.assertEqual(report, self.report(*reversed(items)))

    def test_scale_alone_and_mixed_releases_do_not_establish_a_family(self):
        first = self.offer('First', 'A')
        second = self.offer('Second', 'B', name='Hero 1/8 — B', scale='1/8', height_cm=18)
        self.assertEqual(len(self.report(first, second)['models']), 2)
        for change in (dict(name='Hero 1/6 — A, другое издание'), dict(model_family='Hero 2'),
                       dict(character='Other'), dict(franchise='Other'), dict(maker='Other'),
                       dict(variant='B', name='Hero 1/6 — B', height_cm=12),
                       dict(variant='B', name='Hero 1/6 — B', production='replica')):
            with self.subTest(change=change):
                sibling = dict(first, lot='sibling', key='sibling', **change)
                item = dict(first, production='official') if 'production' in change else first
                self.assertEqual(len(self.report(item, sibling)['models']), 2)

    def test_unlabelled_scales_need_a_confirmed_sibling_and_distinct_dimensions(self):
        first, sibling, second = [dict(self.offer(shop, '', name='Hero ' + scale, scale=scale,
                                                 height_cm=height, photo_scope='shared'), lot=lot, key=lot)
                                  for shop, scale, height, lot in [('First', '1/4', 38, 'large'),
                                                                   ('First', '1/8', 19, 'small'),
                                                                   ('Second', '1/8', 19, 'right')]]
        report = self.report(first, sibling, second)
        self.assertEqual(len(report['models']), 1)
        self.assertCountEqual([row['lots'] for row in report['rows']], [['large'], ['right', 'small']])
        self.assertEqual(next(p for p in report['links'] if p['reason'] == 'verified_scale_options')['witnesses'],
                         ['small'])
        for change in (dict(source_superseded=True), dict(price=None), dict(source_photo_count=5),
                       dict(height_cm=28), dict(name='Hero 1/8 Alternate')):
            with self.subTest(change=change):
                report = self.report(first, dict(sibling, **change), second)
                self.assertTrue(all(p['result'] == 'review' for p in report['links']
                                    if (p['left'], p['right']) == ('large', 'right')))
        storage.remember(self.c, 'owner-separated-families:test', dict(families=['small', 'right']))
        report = self.report(first, sibling, second)
        self.assertEqual(next(p for p in report['links'] if p['right'] == 'right' and p['left'] == 'large')['result'],
                         'review')

    def test_same_post_only_one_quote_per_verified_repeat_and_distinct_platform_sources(self):
        a = self.offer('First', 'A')
        b = dict(a, lot='second', key='second', name=a['name'].upper())
        c = dict(a, lot='third', key='third', name=a['name'].lower())
        report = self.report(a, b, c)
        self.assertEqual(report['rows'][0]['current_lots'], [a['lot']])
        self.assertEqual(report['offers']['second']['repeated_offer_of'], a['lot'])
        self.assertEqual(report['offers']['third']['repeated_offer_of'], a['lot'])
        self.assertEqual(len(report['offers']), 3)
        report = self.report(a, b, dict(c, evidence='Поставка из Китая'))
        self.assertEqual(sum(len(row['current_lots']) for row in report['rows']), 2)
        self.assertFalse(report['offers']['third']['repeated_offer_of'])

    def test_previous_label_cannot_override_a_different_release(self):
        first = self.offer('First', 'A')
        self.c.execute("INSERT INTO figure_families VALUES('family', 'Hero', '')")
        for changes in (dict(character='Other'), dict(maker='Other'), dict(scale='1/8'),
                        dict(model_family='Another release'), dict(height_cm=30), dict(evidence='SKU 12345-02'),
                        dict(name='Hero 1/6 — A + extra head'), dict(variant='', name='Hero 1/6 — Deluxe')):
            with self.subTest(changes=changes):
                a = dict(first, evidence='SKU 12345-01')
                b = self.offer('Second', 'A', **changes)
                for item in (a, b):
                    storage.remember(self.c, 'owner-variant-label:' + item['key'], 'A')
                    self.c.execute("INSERT OR REPLACE INTO family_members VALUES(?, 'family', 'v', '', 1)",
                                   (item['key'],))
                report = self.report(a, b)
                self.assertEqual(report['links'][0]['result'], 'review')
                self.assertEqual(report['links'][0]['previous'], 'same')
                self.assertEqual(len(report['conflicts']), 1)

    def test_a_newer_source_revision_does_not_reuse_an_old_quote(self):
        a, b = self.offer('First', 'A'), self.offer('Second', 'A')
        import feed_queue
        old = dict(url=b['url'], source=b['source_url'], fingerprint='A',
                   source_fingerprint=b['source_fingerprint'], complete=True)
        latest = feed_queue.latest_key(old)
        storage.remember(self.c, latest, 'A')
        storage.remember(self.c, 'feed-composition:old', old)
        self.assertEqual(self.report(a, b)['links'][0]['result'], 'same')
        storage.remember(self.c, latest, 'B')
        for stage in ('pending', 'complete'):
            with self.subTest(stage=stage):
                if stage == 'complete':
                    storage.remember(self.c, 'feed-composition:new',
                                     dict(old, fingerprint='B', source_fingerprint='new-quote'))
                report = self.report(a, b)
                self.assertIn('stale_revision', report['offers'][b['lot']]['issues'])
                self.assertFalse(report['offers'][b['lot']]['current'])
                self.assertEqual(report['links'][0]['result'], 'review')
                self.assertNotIn(b['lot'], [lot for row in report['rows'] for lot in row['current_lots']])
        self.assertEqual(self.report(a, dict(b, source_fingerprint='new-quote'))['links'][0]['result'], 'same')

    def test_archived_revisions_and_blocked_sources_are_retained_outside_active_matches(self):
        a, b = self.offer('First', 'A'), self.offer('Second', 'A')
        for change in (dict(status='archive'), dict(source_superseded=True), dict(source_replaced=True),
                       dict(source_disabled=True), dict(deadline='2020-01-01'), dict(identity_ambiguous=True)):
            with self.subTest(change=change):
                report = self.report(a, dict(b, **change))
                self.assertEqual(report['links'][0]['result'], 'review')
                self.assertFalse(report['offers'][b['lot']]['current'])
                self.assertTrue(report['offers'][a['lot']]['current'])
                self.assertEqual(report['offers'][b['lot']]['price'], b['price'])

    def test_repeat_with_missing_price_does_not_erase_a_saved_quote(self):
        item = Item.model_validate(self.offer('First', 'A')).model_dump()
        query = dict(Settings(query='Hero', kind='Персонаж').model_dump(), revision='test')
        query['id'] = storage.save(self.c, 'interests', query)
        saved = storage.transfer(self.c, 'interests', query, [item])[0][0]
        for change in (dict(price=None), dict(price=None, name=item['name'].upper()), dict(price=127),
                       dict(currency='JPY'), dict(deposit=5)):
            hits, rejected = storage.transfer(self.c, 'interests', query, [dict(item, **change)])
            self.assertEqual((hits, rejected), ([], 1))
            self.assertEqual(self.c.execute('SELECT count(*) FROM listings').fetchone()[0], 1)
            self.assertEqual(self.c.execute('SELECT count(*) FROM price_events').fetchone()[0], 1)
            current = next(matrix._catalogue(self.c))['item']
            self.assertEqual((current['lot'], current['price'], current['deposit']),
                             (saved['lot'], saved['price'], saved['deposit']))
        hits, rejected = storage.transfer(self.c, 'interests', query, [dict(item, name=item['name'].upper())])
        self.assertEqual((hits[0]['lot'], rejected), (saved['lot'], 0))
        self.assertEqual(self.c.execute('SELECT count(*) FROM price_events').fetchone()[0], 1)

    def test_different_paid_contents_and_independent_goods_remain_separate(self):
        base = self.offer('First', 'B')
        for changes in (dict(variant='B + DLC'), dict(name='Hero 1/6 — B, дополнительная голова'),
                        dict(character='Another'), dict(maker='Other'), dict(height_cm=10),
                        dict(scale='1/8'), dict(source_photo_count=4),
                        dict(variant='A', name='Hero 1/6 — A'), dict(nsfw_status='review'),
                        dict(photo_scope='shared', variant=''), dict(production='replica', condition='used')):
            with self.subTest(changes=changes):
                other = self.offer('Second', 'B', **changes)
                if 'production' in changes:
                    base = dict(base, production='official')
                self.assertEqual(len(self.report(base, other)['rows']), 2)
        other = dict(base, lot='different', key='unrelated', character='Other', name='Other',
                     variant='A', model_family='Other')
        report = self.report(base, other)
        self.assertEqual(len(report['models']), 2)
        self.assertEqual(report['links'][0]['result'], 'review')

    def test_exact_reimport_case_missing_price_and_changed_source(self):
        first = self.offer('First', 'A')
        again = dict(first, lot='copy', key='other', name=first['name'].upper())
        report = self.report(first, again)
        self.assertEqual(report['repeats'], [('FirstA', 'copy')])
        self.assertEqual(len(report['rows']), 1)
        self.assertEqual(len(report['rows'][0]['cells'][0]), 2)
        missing = self.report(first, dict(again, price=None))
        self.assertEqual(missing['incomplete_repeats'], [('FirstA', 'copy')])
        self.assertFalse(missing['repeats'])
        self.assertIsNone(missing['offers']['copy']['price'])
        for change in (dict(price=0), dict(price=120), dict(deposit=0), dict(currency='JPY'),
                       dict(url=first['source_url'] + '/2'), dict(source_fingerprint='other'),
                       dict(source_text='changed'), dict(files=list(reversed(self.files))),
                       dict(evidence='Дополнительный комплект'), dict(shipping=1),
                       dict(variant='A+B'), dict(status='stock')):
            with self.subTest(change=change):
                result = self.report(first, dict(again, **change))
                self.assertFalse(result['repeats'])
                self.assertFalse(result['incomplete_repeats'])

    def test_no_transitive_matches_even_with_three_explicit_options(self):
        first = self.offer('First', 'B', character='Hero / Alias')
        middle = self.offer('Second', 'B', character='Hero / Alias / Other')
        last = self.offer('Third', 'B', character='Other')
        report = self.report(first, middle, last)
        self.assertEqual([p['result'] for p in report['links']], ['same', 'review', 'same'])
        self.assertEqual(report['ambiguous'], [['FirstB', 'SecondB', 'ThirdB']])
        self.assertEqual(len(report['rows']), 3)
        self.assertEqual(len(report['models']), 3)

    def test_owner_answer_and_previous_partition_are_protected(self):
        a, b = self.offer('First', 'A'), self.offer('Second', 'A')
        self.c.execute("INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)",
                       ('case', json.dumps([a['key'], b['key']]), 'variants', '', 'waiting', '', ''))
        result = self.report(a, b)
        link = result['conflicts'][0]
        self.assertEqual((link['left'], link['right']), (a['lot'], b['lot']))
        self.assertEqual(link['evidence'], 'same')
        self.assertEqual(link['result'], 'review')
        self.assertIn('conflicting_or_pending_answer', link['issues'])
        self.assertEqual(len(result['rows']), 2)
        self.c.execute('DELETE FROM duplicate_review_answers')
        storage.remember(self.c, 'owner-separated-families:test', dict(families=[a['key'], b['key']]))
        link = self.report(a, b)['conflicts'][0]
        self.assertEqual(link['separation'], 'owner-separated-families')
        self.assertEqual(link['result'], 'review')
        self.assertTrue(link['protected'])

    def test_verified_routes_share_a_row_but_keep_their_quotes(self):
        first = self.offer('Sugoi Toys', '', name='Hero 1/6', evidence='Поставка из Китая')
        second = dict(first, lot='taiwan', key='taiwan', price=150, deposit=None,
                      evidence='Поставка из Тайваня')
        for d in (first, second):
            storage.remember(self.c, 'dispatch-album:' + d['lot'], dict(
                revision=matrix.nsfw_policy.model_signature(self.c, d), files=self.files))
        report = self.report(first, second)
        self.assertEqual(report['links'][0]['reason'], 'verified_dispatch')
        self.assertEqual(len(report['rows']), 1)
        self.assertEqual({col['route'] for col in report['columns']}, {'Китай', 'Тайвань'})
        self.assertEqual([offer['price'] for offer in report['offers'].values()], [100, 150])
        self.assertEqual(len(self.report(first, dict(second, variant='DLC'))['rows']), 2)
        self.assertEqual(len(self.report(first, dict(second, files=self.files[:2]))['rows']), 2)

    def test_undisclosed_dispatch_origin_is_only_a_review_candidate(self):
        first = self.offer('Sugoi Toys', 'В белье', evidence='Поставка из Китая')
        source = 'https://vk.ru/sugoitoys'
        shop = storage.get(self.c, 'shops', first['shop_id'])
        shop['sources'].append(dict(url=source, role='Все данные'))
        storage.save(self.c, 'shops', shop)
        second = dict(first, lot='vk', key='vk', url='https://vk.ru/wall-213494634_1',
                      source_url=source, source_fingerprint='other', evidence='Предзаказ открыт')
        report = self.report(first, second)
        self.assertEqual(len(report['review_candidates']), 1)
        self.assertEqual(report['links'][0]['result'], 'review')
        self.assertEqual(len(report['rows']), 2)
        for change in (dict(deposit=15), dict(currency='JPY'), dict(price=150),
                       dict(variant='В костюме'), dict(character='Other'), dict(source_photo_count=5),
                       dict(nsfw_status='excluded', nsfw=False), dict(evidence='Поставка из Тайваня')):
            with self.subTest(change=change):
                self.assertFalse(self.report(first, dict(second, **change))['review_candidates'])
        storage.remember(self.c, 'owner-separated-families:test', dict(families=[first['key'], second['key']]))
        self.assertFalse(self.report(first, second)['review_candidates'])

    def test_an_existing_variant_split_conflicts_with_equal_explicit_singles(self):
        items = []
        for shop in ('First', 'Second'):
            a = self.offer(shop, 'Отдельная статуя', character='One', name='One', model_family='')
            b = self.offer(shop, 'Отдельная статуя', character='Two', name='Two', model_family='')
            b.update(lot=shop+'-two', key=shop+'-two')
            bundle = self.offer(shop, 'Набор из двух статуй', character='One, Two',
                                name='One & Two', model_family='', price=180)
            items.extend((a, b, bundle))
        self.c.execute("INSERT INTO figure_families VALUES('family','Name','')")
        for item in items:
            self.c.execute("""INSERT INTO family_members(edition,family,variant,option,manual)
                              VALUES(?,'family',?,'',0)""", (item['key'], item['key']))
        report = self.report(*items)
        disputed = [p for p in report['conflicts'] if p['reason'] == 'separately_sold_statue']
        self.assertEqual(len(disputed), 0)
        items[0]['variant'] = 'A, отдельная статуя One'
        report = self.report(*items)
        disputed = [p for p in report['conflicts'] if p['reason'] == 'separately_sold_statue']
        self.assertEqual(len(disputed), 1)
        self.assertEqual((disputed[0]['previous'], disputed[0]['evidence'], disputed[0]['result']),
                         ('variants', 'same', 'review'))
        self.assertEqual(len(report['existing_rows']), 6)

    def test_outfit_aliases_do_not_confuse_singles_and_bundle(self):
        items = [self.offer(shop, label, name='Hero 1/5 — ' + label, scale='1/5', photo_scope='shared')
                 for shop, labels in [('First', ['В костюме', 'В белье', 'Комплект обеих версий']),
                                      ('Second', ['A — Black Suit', 'B — Underwear', 'C — комплект версий A+B'])]
                 for label in labels]
        report = self.report(*items)
        self.assertEqual(len(report['rows']), 3)
        for row in report['rows']:
            self.assertEqual(len(row['lots']), 2)
            self.assertEqual(len({report['offers'][lot]['option'] for lot in row['lots']}), 1)
        self.assertEqual(len(report['models']), 1)

    def test_snapshot_comparison_detects_source_price_and_album_loss(self):
        item = self.offer('First', 'Standard')
        stored = dict(item)
        files = stored.pop('files')
        storage.store_item(self.c, stored)
        albums.attach(self.c, item['lot'], files)
        after = self.folder / 'personal.sqlite'
        before = self.folder / 'before.sqlite'
        with matrix.closing(matrix.sqlite3.connect(before)) as target:
            self.c.commit()
            self.c.backup(target)
        with matrix.closing(matrix.sqlite3.connect(after)) as target:
            self.c.backup(target)
            target.execute('UPDATE listings SET value=? WHERE lot=?',
                           (json.dumps(dict(stored, price=80, url=stored['source_url'] + '/2')), item['lot']))
            target.execute('UPDATE albums SET files=? WHERE lot=?', (json.dumps(files[:1]), item['lot']))
            target.commit()
        report = matrix.compare_snapshots(before, after, {'group': {'lots': [item['lot']]}})
        self.assertFalse(report['applied'])
        loss = report['groups']['group']['conservation']['errors']
        self.assertEqual(loss[0]['fields'], ['url', 'price', 'files'])
        self.assertEqual(report['summary']['errors'], 1)
        with self.assertRaises(ValueError):
            matrix.build_matrix(self.c, [dict(item, price=1000)])
        with self.assertRaises(ValueError):
            matrix.build_matrix(self.c, [item, item])

    def test_individual_protection_changes_are_detected_while_manual_edition_remains(self):
        item = self.offer('First', 'Standard')
        storage.store_item(self.c, item)
        albums.attach(self.c, item['lot'], self.files)
        lot = item['lot']
        family = matrix.families.membership(self.c, item['key'])['family']
        keys = {
            'manual-edition': lot,
            'photo-assignment': lot,
            'owner-gallery-order': lot,
            'owner-photo-scope': lot,
            'family-category-owner': family,
            'nsfw:feedback': matrix.nsfw_policy.identity(item),
        }
        for kind, suffix in keys.items():
            value = [self.files[0]] if kind == 'photo-assignment' else {'a': 1, 'b': {'x': 2, 'y': 3}}
            storage.remember(self.c, kind + ':' + suffix, value)
        storage.remember(self.c, 'owner-variant-label:' + item['key'], 'private-decision')
        before = self.folder / 'before.sqlite'
        self.c.commit()
        with matrix.closing(matrix.sqlite3.connect(before)) as target:
            self.c.backup(target)
        for index, (kind, value) in enumerate([
                ('photo-assignment', None), ('photo-assignment', [self.files[1]]),
                ('owner-gallery-order', {'a': 2}), ('owner-photo-scope', {'a': 2}),
                ('manual-edition', {'a': 2}), ('family-category-owner', {'a': 2}),
                ('nsfw:feedback', {'a': 2}), ('manual-edition', {'b': {'y': 3, 'x': 2}, 'a': 1})]):
            with self.subTest(kind=kind, value=value):
                after = self.folder / f'after-{index}.sqlite'
                with matrix.closing(matrix.sqlite3.connect(after)) as target:
                    self.c.backup(target)
                    key = kind + ':' + keys[kind]
                    if value is None:
                        target.execute('DELETE FROM metadata WHERE key=?', (key,))
                    else:
                        storage.remember(target, key, value)
                    target.commit()
                report = matrix.compare_snapshots(before, after, {'group': {'lots': [lot]}})
                group = report['groups']['group']
                self.assertTrue(group['before']['offers'][lot]['protected'])
                self.assertTrue(group['after']['offers'][lot]['protected'])
                errors = group['conservation']['errors']
                if index == 7:
                    self.assertFalse(errors)
                else:
                    self.assertEqual(errors, [dict(lot=lot, reason='changed_protection', fields=[kind])])
                self.assertNotIn('"x": 2', json.dumps(report))
                self.assertNotIn('private-decision', json.dumps(report))
                decisions = group['before']['offers'][lot]['protection_digests']
                self.assertTrue(keys.keys() <= decisions.keys())
                self.assertEqual(decisions['photo-assignment'], matrix._decision_digest([self.files[0]]))

    def test_original_text_is_checked_against_the_frozen_revision(self):
        item = self.offer('First', 'A', source_fingerprint=digest('initial caption'))
        storage.store_item(self.c, item)
        for texts, state in (([], 'unavailable'), (['initial caption'], 'matched'),
                             (['changed caption'], 'mismatch'),
                             (['initial caption', {'text': 'other revision'}], 'multiple')):
            with self.subTest(state=state):
                entry = next(matrix._catalogue(self.c, {item['url']: texts}))
                self.assertEqual(entry['source_text_state'], state)
                issues = matrix._issues(self.c, entry, storage.rows(self.c, 'shops'), None)
                self.assertEqual('source_text_conflict' in issues, state in ('multiple', 'mismatch'))
