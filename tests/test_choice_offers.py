"""Two independent seller quotes, one of which covers a choice of characters."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import choice_offers
import families
import storage


class ChoiceOffersTests(TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / 'db.sqlite'
        storage.setup(path)
        self.c = self.enterContext(storage.db(path))
        common = dict(maker='Kotobukiya', height_cm=10, status='preorder', condition='new',
                      franchise='Евангелион / Evangelion / 新世紀エヴァンゲリオン', currency='RUB',
                      variant='', model_family='', jan='', scale='', nsfw=False)
        choices = [
            dict(name='Предзаказ открыт OSHI WORKS Mini Rebuild of Evangelion Shinji Ikari / Kaworu Nagisa',
                 character='Синдзи Икари / Shinji Ikari и Каору Нагиса / Kaworu Nagisa',
                 production='unknown', nsfw_status=None, price=2400, deposit=500,
                 evidence='Данные публикации. май 2027; наличие и окончательная цена требуют сверки.'),
            dict(name='Nagisa Kaworu — Oshi Works Mini', character='Nagisa Kaworu',
                 production='official', nsfw_status='', price=1980, photo_scope='shared',
                 evidence='Открыт предзаказ на две фигурки Oshi Works Mini. Высота 10 см, цена каждой фигурки 1980 JPY. Плановый выпуск в мае 2027 года.')
        ]
        self.items = []
        for i, choice in enumerate(choices):
            url = f'https://shop{i}.example/figure'
            item = dict(common, **choice, url=url, shop_id=i+1, vendor=f'Shop {i}',
                        gallery_urls=[url+'.jpg'], key=f'edition{i}', lot=f'lot{i}')
            storage.store_item(self.c, item)
            self.items.append(item)
        self.a, self.b = self.keys = [item['key'] for item in self.items]

    def update(self, index, **changes):
        lot = self.items[index]['lot']
        item = json.loads(self.c.execute('SELECT value FROM listings WHERE lot=?', (lot,)).fetchone()[0])
        self.c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(dict(item, **changes)), lot))

    def proposals(self):
        return choice_offers.candidate(self.c, self.keys)

    def members(self):
        return [families.membership(self.c, key) for key in self.keys]

    def test_choice_does_not_split_or_rewrite_quotes(self):
        self.c.execute('UPDATE editions SET favorite=1, note=? WHERE key=?', ('Мой выбор', self.b))
        original = self.c.execute('SELECT * FROM listings ORDER BY lot').fetchall()
        members = self.members()
        proposal = self.proposals()
        self.assertEqual(proposal, json.loads(json.dumps(proposal)))
        self.assertEqual(proposal, choice_offers.candidate(self.c, self.keys[::-1]))
        self.assertEqual((proposal['multiple'], proposal['single']), (self.a, self.b))
        self.assertEqual(proposal['labels'], {self.a: 'На выбор · Синдзи / Каору', self.b: 'Каору'})
        self.assertEqual(self.members(), members)
        choice_offers.apply(self.c, self.keys[::-1], proposal['revision'])
        self.assertEqual(original, self.c.execute('SELECT * FROM listings ORDER BY lot').fetchall())
        groups = {g['key']: g for g in storage.library(self.c)}
        self.assertEqual(set(groups), set(self.keys))
        self.assertEqual(len({g['family_id'] for g in groups.values()}), 1)
        self.assertIn('Oshi Works Mini', groups[self.a]['family_name'])
        self.assertEqual([groups[k]['variant_id'] for k in self.keys], [m['variant'] for m in members])
        self.assertTrue(groups[self.b]['favorite'])
        self.assertEqual(groups[self.b]['note'], 'Мой выбор')
        for item in self.items:
            group = groups[item['key']]
            self.assertEqual(group['variant_label'], proposal['labels'][item['key']])
            offer, = group['offers']
            for field in ('url', 'price', 'gallery_urls', 'lot', 'deposit', 'photo_scope'):
                self.assertEqual(offer.get(field), item.get(field))
        self.assertIsNone(self.c.execute('SELECT * FROM duplicate_feedback').fetchone())
        self.assertIsNone(self.proposals())

    def test_stale_review_cannot_apply_even_if_pair_still_matches(self):
        for changes in (dict(price=3100), dict(source_fingerprint='changed'),
                        dict(evidence='Новые условия'), dict(deposit=999)):
            with self.subTest(changes=changes):
                before = self.members()
                proposal = self.proposals()
                self.update(0, **changes)
                self.assertNotEqual(self.proposals()['revision'], proposal['revision'])
                with self.assertRaises(ValueError):
                    choice_offers.apply(self.c, self.keys, proposal['revision'])
                self.assertEqual(self.members(), before)

    def test_incompatible_or_ambiguous_pairs(self):
        for index, changes in (
                (0, dict(production='studio')), (0, dict(nsfw=True)), (0, dict(nsfw_status='review')),
                (0, dict(maker='Other')), (1, dict(height_cm=15)),
                (1, dict(franchise='Another series')), (1, dict(model_family='Other model')),
                (1, dict(variant='Deluxe')), (1, dict(name='Nagisa Kaworu — Oshi Works Mini 2')),
                (0, dict(name='OSHI WORKS Mini Shinji Ikari + Kaworu Nagisa')),
                (0, dict(evidence='Продаются только комплектом')), (0, dict(evidence='Цена за обе фигурки')),
                (0, dict(character='Shinji Ikari / Kaworu Nagisa и Kaworu Nagisa')),
                (1, dict(character='Nagisa Kaworu / Shinji Ikari')),
                (1, dict(character='Nagisa Kaworu / Рей Аянами')),
                (1, dict(identity_ambiguous=True)), (1, dict(source_superseded=True)),
                (1, dict(url=self.items[0]['url'])), (1, dict(price=None))):
            with self.subTest(changes=changes):
                self.c.execute('SAVEPOINT check_pair')
                self.update(index, **changes)
                self.assertIsNone(self.proposals())
                self.c.execute('ROLLBACK TO check_pair')
                self.c.execute('RELEASE check_pair')

    def test_bundle_price_or_joint_sale_blocks_both_sellers_and_old_revision(self):
        proposal = self.proposals()
        before = self.members()
        for index in (0, 1):
            for evidence in (
                    'Цена за 2 фигурки, по отдельности не продаются',
                    'Общая стоимость двух фигурок 2400 руб.',
                    'Цена комплекта из двух фигурок — 2400 ₽',
                    'Стоимость набора из двух фигурок 2400 руб.',
                    'Цена полного комплекта — 2400 ₽', 'Стоимость набора — 2400 руб.',
                    'Предзаказ комплектов из двух фигурок', 'Цена за комплект из 2 фигурок',
                    'В наборе из двух фигурок есть подставки',
                    'Цена за 2 шт. — 2400 ₽', 'Стоимость обеих фигурок 2400 руб.',
                    'Цена за 2: 2400 ₽', 'Стоимость 2-х фигурок — 2400 ₽',
                    'Отдельно не продаются', 'Не продаются по отдельности',
                    'По отдельности купить нельзя', 'Комплект из двух фигурок',
                    'В комплекте две фигурки и подставка', 'В комплекте обе статуи',
                    'Цена за штуку, но продаются только комплектом', 'Price for 2 figures'):
                with self.subTest(index=index, evidence=evidence):
                    self.update(index, evidence=evidence)
                    self.assertIsNone(self.proposals())
                    with self.assertRaises(ValueError):
                        choice_offers.apply(self.c, self.keys[::-1], proposal['revision'])
                    self.assertEqual(before, self.members())
            self.update(index, evidence=self.items[index]['evidence'])

    def test_accessory_included_does_not_turn_one_figure_into_a_set(self):
        for index in (0, 1):
            for evidence in (
                    'Цена за штуку на выбор, в комплекте подставка',
                    'В наборе подставка и сменные руки. Цена одной фигурки 2400 ₽.',
                    'В комплекте с фигуркой подставка и два аксессуара.',
                    'Комплектация: фигурка, подставка, сменные руки',
                    'В комплекте 2 сменные головы. Доставка за 2 дня.',
                    'Цена за 2 400 ₽, подставка в комплекте.',
                    'Открыт предзаказ на две фигурки, цена каждой фигурки 1980 JPY'):
                with self.subTest(index=index, evidence=evidence):
                    proposal = self.proposals()
                    self.update(index, evidence=evidence)
                    revised = self.proposals()
                    self.assertIsNotNone(revised)
                    self.assertEqual(proposal['labels'], revised['labels'])
                    self.assertNotEqual(proposal['revision'], revised['revision'])
                    with self.assertRaises(ValueError):
                        choice_offers.apply(self.c, self.keys, proposal['revision'])
            self.update(index, evidence=self.items[index]['evidence'])

    def test_short_heading_requires_full_series_in_evidence(self):
        self.update(0, name='Oshi Works Mini Rebuild of Evangelion Shinji Ikari Kaworu Nagisa')
        self.update(1, name='Nagisa Kaworu Oshi Works')
        self.assertEqual(self.proposals()['title'], 'Oshi Works Mini · Синдзи / Каору')
        self.update(1, evidence='Oshi Works')
        self.assertIsNone(self.proposals())

    def test_manual_photo_assignment_invalidates_review(self):
        proposal = self.proposals()
        storage.remember(self.c, 'photo-assignment:lot1', [self.items[1]['gallery_urls'][0]])
        with self.assertRaises(ValueError):
            choice_offers.apply(self.c, self.keys, proposal['revision'])
        self.assertNotEqual(self.proposals()['revision'], proposal['revision'])

    def test_explicit_release_conflicts(self):
        self.update(0, scale='1/8', expected_by='2027-05-01', jan='12345678')
        self.update(1, scale='1/7', expected_by='2027-06-01', jan='87654321')
        self.assertIsNone(self.proposals())
        self.update(1, scale='1:8')
        self.assertIsNone(self.proposals())
        self.update(1, expected_by='2027-05-01')
        self.assertIsNone(self.proposals())
        self.update(1, jan='12345678')
        self.assertIsNotNone(self.proposals())

    def test_prior_separation_and_extra_members_block_confirmation(self):
        proposal = self.proposals()
        families_ids = [m['family'] for m in self.members()]
        storage.remember(self.c, 'owner-separated-families:test', dict(families=families_ids))
        self.assertIsNone(self.proposals())
        self.c.execute("DELETE FROM metadata WHERE key='owner-separated-families:test'")
        self.c.execute("INSERT INTO duplicate_feedback VALUES(?,?, 'distinct', '', '')", self.keys)
        self.assertIsNone(self.proposals())
        self.c.execute('DELETE FROM duplicate_feedback')
        self.c.execute("INSERT INTO family_members VALUES('third', ?, 'third', '', 0)", (families_ids[0],))
        with self.assertRaises(ValueError):
            choice_offers.apply(self.c, self.keys, proposal['revision'])

    def test_owner_answers_and_second_lot_refuse_confirmation(self):
        from duplicate_review_live import SCHEMA
        self.c.execute(SCHEMA)
        proposal = self.proposals()
        for decision in ('distinct', 'same', 'uncertain', 'variants'):
            with self.subTest(decision=decision):
                self.c.execute("""INSERT INTO duplicate_review_answers
                    (case_id, keys_json, decision, note, status, detail, updated)
                    VALUES('test', ?, ?, '', 'applied', '', '')""", (json.dumps(self.keys[::-1]), decision))
                self.assertIsNone(self.proposals())
                self.c.execute('DELETE FROM duplicate_review_answers')
        storage.store_item(self.c, dict(self.items[0], lot='extra', url='https://shop0.example/second'))
        with self.assertRaises(ValueError):
            choice_offers.apply(self.c, self.keys, proposal['revision'])

    def test_owner_presentation_and_label_survive(self):
        family = self.members()[0]['family']
        storage.remember(self.c, 'owner-family-presentation:'+family, dict(title='Мой заголовок'))
        families.set_variant_labels(self.c, family, {self.a: 'Моя подпись'})
        proposal = self.proposals()
        self.assertEqual(proposal['labels'][self.a], 'Моя подпись')
        choice_offers.apply(self.c, self.keys, proposal['revision'])
        groups = storage.library(self.c)
        self.assertEqual({g['family_name'] for g in groups}, {'Мой заголовок'})
        self.assertEqual({g['key']: g['variant_label'] for g in groups}, proposal['labels'])

    def test_failed_label_write_rolls_back_family_merge(self):
        before = self.members()
        proposal = self.proposals()
        with patch.object(families, 'set_variant_labels', side_effect=ValueError('error')):
            with self.assertRaises(ValueError):
                choice_offers.apply(self.c, self.keys, proposal['revision'])
        self.assertEqual(before, self.members())
        self.assertEqual(self.proposals(), proposal)
