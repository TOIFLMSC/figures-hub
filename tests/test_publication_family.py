import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import albums
from domain import Item, digest
import family_category
import families
import feed_composition
import feed_queue
import nsfw_policy
import publication_family as publication
import publication_gallery
import publication_review
import storage


URL = 'https://t.me/fictional_shop/42'
BASE = dict(url=URL, source_url=URL.rsplit('/', 1)[0], source_fingerprint='first',
            shop_id=3, maker='Fictional Studio', scale='1/6', currency='CNY',
            status='preorder', date='2026-12-01', photo_scope='shared', source_photo_count=10)
SINGLE = ('Открытый предзаказ фигурок по иллюстрации Luma. Опубликованная цена одиночной '
          'фигурки — 643 CNY. Указаны высоты 28.5–29.8 см без однозначного распределения')
PAIR = ('Объявлена отдельная цена за пару фигурок — 1200 CNY. Высота фигурок — 28.5–29.8 см. '
        'Конкретный продавец и итоговая стоимость заказа не подтверждены')


def pair():
    return [
        dict(character='Nora', name='Nora 1/6', evidence=SINGLE),
        dict(character='Lina', name='Lina 1/6', evidence=SINGLE),
        dict(character='Lina & Nora', name='Lina & Nora 1/6 — парный набор',
             variant='Набор из двух фигурок', evidence=PAIR),
    ]


def series():
    return [dict(character=character, name=character+' — Tiny Stars Mini', franchise='Night Sky',
                 currency='JPY', price=1980, height_cm=10, scale='',
                 evidence='Открыт предзаказ на две фигурки Tiny Stars Mini. Высота 10 см, цена каждой фигурки 1980 JPY')
            for character in ('Nora', 'Lina')]


def options(*labels):
    return [dict(character='Nora', name='Nora 1/6 — '+label, variant=label, price=price)
            for label, price in zip(labels, (100, 180, 240))]


class PublicationFamilyTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'test.sqlite'
        storage.setup(self.path)
        self.c = self.enterContext(storage.db(self.path))

    def store(self, rows, **fields):
        items = []
        for row in rows:
            item = Item(**(BASE | fields | row)).normalized()
            storage.store_item(self.c, item)
            albums.attach(self.c, item['lot'], [f'{n:064x}.jpg' for n in range(10)])
            items.append(item)
        return items

    def reject(self, rows):
        self.c.execute('SAVEPOINT example')
        try:
            self.store(rows)
            self.assertIsNone(publication.plan(self.c, URL))
        finally:
            self.c.execute('ROLLBACK TO example')
            self.c.execute('RELEASE example')

    def test_combines_publication_only_and_preserves_every_offer(self):
        c = self.c
        items = self.store(pair(), nsfw=True, nsfw_status='adult')
        for item in items:
            storage.remember(c, 'nsfw:feedback:'+nsfw_policy.identity(item), dict(decision='adult'))
        c.execute('UPDATE editions SET favorite=1 WHERE key=?', (items[1]['key'],))
        c.execute('INSERT INTO matches VALUES (7,?,1)', (items[0]['lot'],))
        members = {item['key']: families.membership(c, item['key']) for item in items}
        self.assertEqual(len({member['family'] for member in members.values()}), 3)
        protected = ('editions', 'listings', 'albums', 'price_events', 'matches', 'duplicate_feedback',
                     'duplicate_identity')
        before = {table: list(c.execute('SELECT * FROM '+table)) for table in protected}
        categories = family_category.project(c)
        plan = publication.plan(c, URL)
        self.assertEqual(plan['keys'], sorted(members))
        self.assertEqual(plan['lots'], sorted(item['lot'] for item in items))
        self.assertEqual(plan['items'], {d['lot']: publication_gallery.item_proof(d) for d in items})
        self.assertEqual(plan['title'], 'Lina & Nora 1/6')
        self.assertEqual(plan['evidence_prices'], {d['key']: price for d, price in zip(items, (643, 643, 1200))})
        self.assertEqual([plan['labels'][item['key']] for item in items],
                         ['Nora', 'Lina', 'Набор из двух фигурок'])
        self.assertEqual(plan, publication.plan(c, URL))
        family = publication.apply(c, URL, plan['revision'])
        self.assertTrue(c.in_transaction)
        self.assertEqual(family, members[items[1]['key']]['family'])
        self.assertIsNone(publication.plan(c, URL))
        for key, previous in members.items():
            current = families.membership(c, key)
            self.assertEqual(current['family'], family)
            self.assertEqual(current['variant'], previous['variant'])
            self.assertEqual(families.resolve(c, previous['family']), family)
        self.assertEqual(before, {table: list(c.execute('SELECT * FROM '+table)) for table in protected})
        self.assertEqual(categories, family_category.project(c))
        proof = storage.meta(c, 'publication-family:'+family)
        self.assertEqual(proof['family'], family)
        self.assertEqual(proof['source'], URL)
        self.assertEqual(proof['fingerprint'], 'first')
        self.assertEqual(c.execute('SELECT name FROM figure_families WHERE id=?', (family,)).fetchone()[0],
                         plan['title'])
        for field in ('keys', 'lots', 'items', 'reason', 'labels', 'title', 'evidence_prices'):
            self.assertEqual(proof[field], plan[field])

    def test_series_with_unit_price(self):
        items = self.store(series())
        plan = publication.plan(self.c, URL)
        self.assertEqual(plan['title'], 'Tiny Stars Mini')
        self.assertNotIn('evidence_prices', plan)
        self.assertEqual(plan['labels'], {d['key']: d['character'] for d in items})
        self.assertEqual(family_category.project(self.c), {d['lot']: 'review' for d in items})
        publication.apply(self.c, URL, plan['revision'])
        self.assertEqual(family_category.project(self.c), {d['lot']: 'review' for d in items})

    def test_explicit_variants_and_packages(self):
        for labels in [('Красная', 'Синяя'), ('Standard Ver.', 'Deluxe Ver.'),
                       ('Версия A', 'Версия B'), ('С подсветкой', 'Без подсветки'),
                       ('Красное платье', 'Синее платье'), ('Одна фигурка', 'Парный набор')]:
            with self.subTest(labels=labels):
                self.c.execute('SAVEPOINT options')
                items = self.store(options(*labels))
                plan = publication.plan(self.c, URL)
                self.assertEqual(plan['title'], 'Nora 1/6')
                self.assertEqual(plan['labels'], {item['key']: item['variant'] for item in items})
                self.c.execute('ROLLBACK TO options')
                self.c.execute('RELEASE options')

    def test_color_in_heading_and_short_variant_must_agree(self):
        rows = [dict(row, name=row['name']+' версия') for row in options('Красная', 'Синяя')]
        self.reject([rows[0], dict(rows[1], name='Nora 1/6 — белая версия')])
        self.store(rows)
        self.assertEqual(publication.plan(self.c, URL)['title'], 'Nora 1/6')

    def test_named_positions_in_a_pair_without_fabricating_a_version_name(self):
        rows = [
            dict(name='Mira 1/6 — парный комплект', variant='Комплект из двух фигурок',
                 price=1558, evidence='Прямо указана полная цена пары 1558 CNY.'),
            dict(name='Mira 1/6 — вторая фигурка', variant='Вторая фигурка из пары, точное название версии неизвестно',
                 price=798, evidence='Цена одной фигурки составляет 798 CNY.'),
            dict(name='Mira 1/6 — первая фигурка', variant='Первая фигурка из пары, точное название версии неизвестно',
                 price=798, evidence='Продавец предлагает отдельные фигурки по 798 CNY и парный комплект.'),
        ]
        items = self.store([dict(row, character='Mira') for row in rows])
        plan = publication.plan(self.c, URL)
        self.assertEqual(plan['title'], 'Mira 1/6')
        self.assertEqual([plan['labels'][d['key']] for d in items],
                         ['Комплект из двух фигурок', 'вторая фигурка', 'первая фигурка'])

    def test_shared_series_and_one_price_without_merging_quotes(self):
        for title, evidence, price, deposit in (
                ('Forest Suit', 'Продавец указал общую цену за одного из двух персонажей. Поставка из Китая.',
                 21663, None),
                ('Classic Dress ver.', 'За одну фигурку указано 7 381 ₽, включая депозит 2 631 ₽.', 7381, 2631)):
            with self.subTest(title=title):
                self.c.execute('SAVEPOINT series')
                line = 'Tiny Stars ' if deposit else ''
                items = self.store([dict(character=local+' / '+name, name=line+name+' '+title+' 1/6', variant=title,
                                         franchise='My Story', evidence=evidence, price=price, deposit=deposit,
                                         currency='RUB') for name, local in [('Nora', 'Нора'), ('Lina', 'Лина')]])
                plan = publication.plan(self.c, URL)
                self.assertEqual(plan['title'], line+title)
                self.assertEqual(plan['labels'], {d['key']: d['character'] for d in items})
                publication.apply(self.c, URL, plan['revision'])
                self.assertEqual(self.c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)
                self.c.execute('ROLLBACK TO series')
                self.c.execute('RELEASE series')

    def test_same_series_at_distinct_heights_requires_the_full_common_heading_and_album(self):
        rows = [dict(character=local+' / '+name, name='TINY STARS '+name+' Classical One-piece Dress ver.',
                     variant='Classical One-piece Dress ver.', franchise='My Story', price=7381, deposit=2631,
                     height_cm=height, currency='RUB', scale='',
                     evidence='За одну фигурку указано 7 381 ₽, включая депозит 2 631 ₽. '
                              'Доплата по курсу на момент релиза. Высота 30 см указана второй '
                              'в паре «28 / 30 см» в порядке Лина / Нора.')
                for name, local, height in [('Nora', 'Нора', 30), ('Lina', 'Лина', 28)]]
        self.reject([rows[0], dict(rows[1], name='Other Stars Lina Classical One-piece Dress ver.')])
        self.reject([rows[0], dict(rows[1], name='TINY STARS Zoe Classical One-piece Dress ver.')])
        for evidence in ('Цена за пару фигурок.', 'Цена за пару 7 381 ₽.', 'В паре «28 / 30»'):
            self.reject([rows[0], dict(rows[1], evidence=rows[1]['evidence']+' '+evidence)])
        first, _ = self.store(rows)
        plan = publication.plan(self.c, URL)
        self.assertEqual(plan['title'], 'TINY STARS Classical One-piece Dress ver.')
        self.c.execute("UPDATE albums SET files='[]' WHERE lot=?", (first['lot'],))
        self.assertIsNone(publication.plan(self.c, URL))

    def test_unknown_or_unrelated_products(self):
        self.reject(pair()[:2])
        self.reject(pair()[1:])
        self.reject([*pair(), dict(name='Other 1/6', character='Other')])
        self.reject(options('Стоя', 'Сидя'))
        self.reject(options('Бюст', 'Фигурка'))
        self.reject(options('Доставка из Китая', 'Доставка из Тайваня'))
        self.reject(options('Подарок магазина', 'С открыткой'))
        self.reject(options('Версия A', 'Версия C'))
        self.reject([dict(row, name=row['character']+' — Фигурка') for row in series()])
        self.reject([dict(row, name=row['character']+' — Фигурка '+row['character']+' базовая версия',
                          variant='Базовая версия') for row in series()])
        self.reject([dict(row, name=row['character']+' Dress', variant='Dress',
                          evidence='Цена за одну фигурку 1980 JPY') for row in series()])
        self.reject([dict(row, name=row['character']+' Outfit', variant='Outfit',
                          evidence='Цена за одну фигурку 1980 JPY') for row in series()])
        self.reject([dict(row, evidence='Предзаказ') for row in series()])
        self.reject([dict(row, character='') for row in series()])
        self.reject([dict(row, maker='') for row in pair()])
        self.reject([dict(row, source_fingerprint='') for row in pair()])
        self.reject([dict(row, url='https://t.me/fictional_shop') for row in pair()])

    def test_series_requires_a_name_and_no_contradiction_in_the_original(self):
        for suffix in ('Предзаказ', 'Лимитированное издание', 'Dress', 'Стандартная версия'):
            with self.subTest(suffix=suffix):
                self.reject([dict(row, name=row['character']+' — '+suffix,
                                  evidence=suffix+'. Цена за одну фигурку 1980 JPY.') for row in series()])
        self.reject([dict(row, franchise='Unknown') for row in series()])
        self.reject([dict(row, evidence='Tiny Stars Mini. Цена за одну фигурку 1980 JPY.') for row in series()])
        text = 'Предзаказ. Разные модели. Nora — Forest Sky, Lina — Night Star. Цена за одну фигурку 1980 JPY.'
        self.store([dict(row, source_fingerprint=digest(text)) for row in series()])
        self.assertIsNotNone(publication.plan(self.c, URL))
        self.c.execute("UPDATE listings SET value=json_set(value,'$.source_text',?)", (text,))
        self.assertIsNone(publication.plan(self.c, URL))

    def test_outfit_alone_does_not_establish_a_series(self):
        for title in ('Summer Dress', 'School Uniform', 'Спортивный костюм'):
            with self.subTest(title=title):
                self.reject([dict(row, name=row['character']+' — '+title,
                                  evidence='Две фигурки '+title+'. Цена за одну фигурку 1980 JPY.')
                             for row in series()])
        self.reject([dict(row, name=row['character']+' Dress', variant='Dress',
                          evidence='Цена за одного из двух персонажей 1980 JPY.') for row in series()])

    def test_only_the_photo_answer_can_be_carried(self):
        c = self.c
        first, second = self.store(series())
        storage.remember(c, 'photo-clarification:old', dict(source=URL, lot=first['lot']))
        self.assertIsNone(publication.plan(c, URL))
        candidate = publication.plan(c, URL, carry_photos=True)
        with self.assertRaises(ValueError):
            publication.apply(c, URL, candidate['revision'])
        storage.remember(c, 'owner-variant-label:'+second['key'], 'Подпись')
        self.assertIsNone(publication.plan(c, URL, carry_photos=True))
        c.execute('DELETE FROM metadata WHERE key=?', ('owner-variant-label:'+second['key'],))
        publication.apply(c, URL, candidate['revision'], carry_photos=True)
        self.assertEqual(storage.meta(c, 'photo-clarification:old'), dict(source=URL, lot=first['lot']))

    def product_post(self, *, extra='', bundle=True):
        c = self.c
        source = BASE['source_url']
        post = dict(url=URL, source=source, text="""Предзаказ открыт
Производитель: Fictional Studio
Источник: Night Sky
Масштаб: 1/6
Персонаж: Nora
Артикул: 12345
Высота: 10 см
Персонаж: Lina
Артикул: 12346
Высота: 10 см
Цена за одну фигурку: 1 980 ₽""")
        if bundle:
            post['text'] += '\nЦена за комплект: 3 650 ₽'
        if extra:
            post['text'] += '\n'+extra
        storage.save(c, 'shops', dict(sources=[dict(url=source, role='Каталог')]))
        return post

    def test_complete_product_report_and_exact_source_revision(self):
        c = self.c
        post = self.product_post()
        rows = [
            dict(name=person+' 1/6', character=person, height_cm=10, price=1980, evidence='Артикул '+sku)
            for person, sku in [('Nora', '12345'), ('Lina', '12346')]]
        rows.append(dict(name='Lina & Nora 1/6 — парный набор', character='Lina & Nora', price=3650,
                         variant='Парный набор', evidence='Цена за пару 3650 ₽'))
        items = self.store(rows, source_fingerprint=digest(post['text']), currency='RUB', franchise='Night Sky')
        report = feed_composition.stage(c, post, items, [])
        self.assertTrue(report['complete'])
        self.assertEqual(report['mixed_reason'], 'multiple_products')
        self.assertIs(report['separate_products'], False)
        key = feed_composition._key(post)
        storage.remember(c, feed_queue.latest_key(post), report['fingerprint'])
        plan = publication.plan(c, URL)
        self.assertEqual(plan['lots'], sorted(d['lot'] for d in items))
        for changed in (dict(complete=False), dict(category_restriction=True), dict(last_attempt=dict(complete=False)),
                        dict(offers=report['offers'][:-1]), dict(products=[dict(state='restricted'), *report['products'][1:]]),
                        dict(products=[dict(state='unresolved'), *report['products'][1:]]),
                        dict(blocks=[dict(status='missing'), *report['blocks'][1:]]),
                        dict(source_fingerprint='old'), dict(price_scope='unknown'), dict(separate_products=True)):
            with self.subTest(changed=changed):
                storage.remember(c, key, dict(report, **changed))
                self.assertIsNone(publication.plan(c, URL))
        storage.remember(c, key, report)
        storage.remember(c, feed_queue.latest_key(post), 'edited')
        self.assertIsNone(publication.plan(c, URL))
        storage.remember(c, feed_queue.latest_key(post), report['fingerprint'])
        publication.apply(c, URL, plan['revision'])
        self.assertEqual(feed_composition.review_context(c, URL)['restricted_count'], 0)

    def test_separate_products_in_original_text_survive_the_normal_import_path(self):
        c = self.c
        post = self.product_post(extra='Разные модели. Разные серии. Две фигурки в костюмах Summer Dress.',
                                 bundle=False)
        rows = [dict(name=person+' — Summer Dress', character=person, height_cm=10, price=1980,
                     evidence='Артикул '+sku+'. Две фигурки Summer Dress. Цена за одну фигурку 1980 ₽.')
                for person, sku in [('Nora', '12345'), ('Lina', '12346')]]
        items = self.store(rows, source_fingerprint=digest(post['text']), source_text=post['text'],
                           currency='RUB', franchise='Night Sky')
        self.assertTrue(all('source_text' not in d for d in items))
        report = feed_composition.stage(c, post, items, [])
        self.assertTrue(report['complete'])
        self.assertEqual(report['mixed_reason'], 'multiple_products')
        storage.remember(c, feed_queue.latest_key(post), report['fingerprint'])
        manifest = dict(cases=[])
        proposals = list(publication_review.proposals(c, manifest))
        for url, plan in proposals:
            publication_review.apply(c, manifest, url, plan)
        self.assertEqual(proposals, [])
        self.assertIs(report['separate_products'], True)
        self.assertEqual(len({families.membership(c, d['key'])['family'] for d in items}), 2)

    def test_legacy_report_with_distinct_skus_needs_an_explicit_series(self):
        c = self.c
        post = self.product_post(bundle=False)
        rows = [dict(name=person+' — Tiny Stars Mini', character=person, height_cm=10, price=1980,
                     evidence='Артикул '+sku+'. Две фигурки Tiny Stars Mini. Цена за одну фигурку 1980 ₽.')
                for person, sku in [('Nora', '12345'), ('Lina', '12346')]]
        items = self.store(rows, source_fingerprint=digest(post['text']), currency='RUB', franchise='Night Sky')
        report = feed_composition.stage(c, post, items, [])
        self.assertTrue(report['complete'])
        key = feed_composition._key(post)
        report.pop('separate_products', None)
        storage.remember(c, key, report)
        storage.remember(c, feed_queue.latest_key(post), report['fingerprint'])
        self.assertIsNone(publication.plan(c, URL))
        for d in items:
            d['evidence'] = d['evidence'].replace('Две фигурки', 'Серия')
            storage.store_item(c, d)
        report = feed_composition.stage(c, post, items, [])
        report.pop('separate_products', None)
        storage.remember(c, key, report)
        self.assertEqual(publication.plan(c, URL)['title'], 'Tiny Stars Mini')
        storage.remember(c, key, dict(report, separate_products=True))
        self.assertIsNone(publication.plan(c, URL))

    def test_mismatched_bundle_and_terms(self):
        for change in (dict(name='Lina & Iva 1/6 — парный набор'), dict(character='Lina & Iva'),
                       dict(variant='Набор из трёх фигурок'), dict(evidence='Предзаказ открыт'),
                       dict(evidence='Цена за пару 643 CNY'), dict(evidence='Цена за пару 1200 JPY'),
                       dict(price=900), dict(scale='1/4'), dict(status='archive'),
                       dict(maker='Other Studio'), dict(vendor='New Shop'), dict(shop_id=8),
                       dict(currency='RUB'), dict(franchise='Unrelated'), dict(source_fingerprint='new'),
                       dict(photo_scope=''), dict(source_photo_count=1), dict(nsfw=True, nsfw_status='adult'),
                       dict(evidence=PAIR+' SKU 9876', tags=['SKU 1234']),
                       dict(evidence=PAIR+' Несовершеннолетний персонаж'),
                       dict(evidence=PAIR+' Это разные серии'), dict(evidence=PAIR+' Цена за три фигурки')):
            with self.subTest(change=change):
                rows = pair()
                rows[-1].update(change)
                self.reject(rows)
        for change in (dict(name='Nora 1/6 — летнее платье'), dict(variant='Отдельный товар'),
                       dict(evidence='Цена одиночной фигурки — 100 CNY')):
            rows = pair()
            rows[0].update(change)
            self.reject(rows)

    def test_deposit_or_delivery_quoted_per_figure_is_not_a_purchase_price(self):
        for role in ('Депозит', 'Аванс', 'Задаток', 'Доплата', 'Доставка', 'Скидка', 'Предоплата'):
            with self.subTest(role=role):
                rows = pair()
                for row in rows:
                    row['evidence'] = (role+' за пару 190 CNY, итоговая цена не объявлена' if row.get('variant')
                                       else role+' за одну фигурку 100 CNY, итоговая цена не объявлена')
                self.reject(rows)
        for evidence in ('Цена за пару не объявлена, депозит 1200 CNY',
                         'Цена за пару 1200 CNY (депозит)', 'Цена за пару 1200 CNY — доплата',
                         'Цена за пару — аванс 1200 CNY', 'Не цена за пару, а доставка 1200 CNY',
                         'Цена за пару 1200 CNY не подтверждена', 'Предварительная цена за пару 1200 CNY',
                         'Цена за одну фигурку 1200 CNY. Есть парный набор.',
                         'За пару 1200 CNY', 'Цена за пару 1200 CNY. Итоговая цена не объявлена.'):
            with self.subTest(evidence=evidence):
                rows = pair()
                rows[-1]['evidence'] = evidence
                self.reject(rows)
        rows = pair()
        rows[0]['evidence'] = 'Цена за одну фигурку не объявлена. Предоплата 643 CNY.'
        self.reject(rows)

    def test_explicit_unit_and_pair_prices_in_text(self):
        rows = pair()
        rows[0]['evidence'] = 'Цена за одну фигурку: 643 CNY.'
        rows[1]['evidence'] = 'Стоимость одной фигурки составляет 643 CNY.'
        rows[2]['evidence'] = 'Цена за пару 1 200 CNY.'
        items = self.store(rows)
        plan = publication.plan(self.c, URL)
        self.assertEqual(plan['evidence_prices'], {d['key']: price for d, price in zip(items, (643, 643, 1200))})

    def test_saved_family_decisions_and_source_boundaries(self):
        c = self.c
        a, b, _ = self.store(pair())
        families_before = [families.membership(c, d['key'])['family'] for d in (a, b)]
        c.execute('CREATE TABLE family_review_answers(case_id TEXT PRIMARY KEY, decision TEXT)')
        c.execute('INSERT INTO family_review_answers VALUES (?,?)', ('F-'+families_before[0], 'split'))
        self.assertIsNone(publication.plan(c, URL, carry_photos=True))
        c.execute('DELETE FROM family_review_answers')
        storage.remember(c, 'owner-separated-families:manual', dict(families=families_before))
        self.assertIsNone(publication.plan(c, URL, carry_photos=True))
        c.execute('DELETE FROM metadata WHERE key=?', ('owner-separated-families:manual',))
        for field in ('source_superseded', 'source_non_sale', 'source_restricted', 'private', 'age_restricted',
                      'identity_ambiguous', 'source_bulk_unattributed'):
            with self.subTest(field=field):
                c.execute('SAVEPOINT source')
                c.execute('UPDATE listings SET value=json_set(value,?,1) WHERE lot=?', ('$.'+field, a['lot']))
                self.assertIsNone(publication.plan(c, URL, carry_photos=True))
                c.execute('ROLLBACK TO source')
                c.execute('RELEASE source')
        plan = publication.plan(c, URL)
        storage.remember(c, feed_queue.latest_key(dict(url=URL, source=BASE['source_url'])), 'newer')
        with self.assertRaises(ValueError):
            publication.apply(c, URL, plan['revision'])
        plan = publication.plan(c, URL)
        self.assertEqual(plan['latest'], 'newer')
        family = publication.apply(c, URL, plan['revision'])
        self.assertEqual(storage.meta(c, 'publication-family:'+family)['latest'], 'newer')

    def test_hidden_sibling_or_pending_category_review(self):
        c = self.c
        a, b, _ = self.store(pair())
        row = dict(key=nsfw_policy.identity(a), state='adult', item=a, items=[a])
        row['id'] = storage.save(c, 'nsfw_reviews', row)
        self.assertIsNotNone(publication.plan(c, URL))
        for changed in (dict(state='pending'), dict(items=[a, dict(b, source_fingerprint='old')]),
                        dict(items=[a, dict(a, character='Other')]), dict(item=dict(a, age_restricted=True))):
            with self.subTest(changed=changed):
                storage.save(c, 'nsfw_reviews', dict(row, **changed))
                self.assertIsNone(publication.plan(c, URL, carry_photos=True))

    def test_manual_and_external_evidence_veto(self):
        c = self.c
        a, b, _ = self.store(pair())
        key = a['key']
        family = families.membership(c, key)['family']
        for meta in ('owner-variant-label:'+key, 'owner-family-presentation:'+family,
                     'manual-edition:'+a['lot'], 'owner-photo-scope:'+a['lot'],
                     'photo-assignment:'+a['lot'], 'edition:ambiguous:'+key,
                     'shared-gallery-owner:'+digest(URL), 'post-identity-review:'+digest(URL, 'first'),
                     'feed-composition-mixed:'+digest(URL, 'first'), 'nsfw:veto:'+nsfw_policy.identity(a)):
            with self.subTest(meta=meta):
                storage.remember(c, meta, True)
                self.assertIsNone(publication.plan(c, URL))
                c.execute('DELETE FROM metadata WHERE key=?', (meta,))
        for sql, args in [
                ('UPDATE editions SET manual=1 WHERE key=?', (key,)),
                ('UPDATE family_members SET manual=1 WHERE edition=?', (key,)),
                ('INSERT INTO duplicate_identity VALUES (?,?)', (key, 'old')),
                ('INSERT INTO duplicate_feedback VALUES (?,?,?,?,?)', (*sorted((key, b['key'])), 'distinct', '', 'old')),
                ('INSERT INTO family_members VALUES (?,?,?,?,?)', ('foreign', family, 'foreign', '', 0))]:
            with self.subTest(sql=sql):
                c.execute('SAVEPOINT manual')
                c.execute(sql, args)
                self.assertIsNone(publication.plan(c, URL))
                c.execute('ROLLBACK TO manual')
                c.execute('RELEASE manual')
        self.store([dict(pair()[0], url='https://t.me/fictional_shop/43')])
        self.assertIsNone(publication.plan(c, URL))

    def test_stale_revision_and_atomic_rollback(self):
        c = self.c
        a, _, _ = self.store(pair())
        plan = publication.plan(c, URL)
        c.execute("UPDATE albums SET files='[]' WHERE lot=?", (a['lot'],))
        with self.assertRaises(ValueError):
            publication.apply(c, URL, plan['revision'])
        current = publication.plan(c, URL)
        with patch('storage.remember', side_effect=RuntimeError('write failed')):
            with self.assertRaises(RuntimeError):
                publication.apply(c, URL, current['revision'])
        self.assertEqual(publication.plan(c, URL), current)
        self.assertFalse(c.execute('SELECT 1 FROM family_redirects').fetchone())
        self.assertFalse(c.execute('SELECT 1 FROM duplicate_identity').fetchone())
        self.assertEqual(json.loads(c.execute('SELECT value FROM listings WHERE lot=?', (a['lot'],)).fetchone()[0])['price'], None)
