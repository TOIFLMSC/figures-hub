"""Synthetic offline exercises for the seller matrix and snapshot comparison."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import albums
from domain import Item, digest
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
