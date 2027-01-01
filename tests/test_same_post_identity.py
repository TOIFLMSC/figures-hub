from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image

import albums
from domain import Item, digest
import families
import feed_queue
import same_post_identity as identity
import same_post_options
import storage


URL = 'https://t.me/exampleshop/18'
BASE = dict(maker='Maple Dream Studio', url=URL, vendor='Example', shop_id=9,
            date='2026-10-08', status='preorder', height_cm=23, price=17740, deposit=6250,
            scale='1/4', franchise='Вечерняя звезда / Evening Star', nsfw=True,
            nsfw_status='adult', nsfw_reason='Проверенная категория студии',
            source_fingerprint='fingerprint', currency='RUB')


def offers():
    return [
        dict(name='Мира (Луна)', character='Мира (Луна) / Mira', tags=['Предзаказ', 'Luna', 'Луна', 'Мира'],
             source_fingerprint='', evidence='Сохранено в каталоге. Плановый релиз — первый - второй квартал 2027. '
                                             'Цена на дату поста. Доставка отдельно. Депозит входит в цену.'),
        dict(name='Предзаказ открыт Maple Dream Studio 1:4 Mira', character='Луна / Luna', scale='',
             evidence='Данные публикации. первый - второй квартал 2027; наличие и окончательная цена требуют сверки.'),
        dict(name='Mira', character='Mira (Luna)', franchise='Evening Star', production='studio', condition='new',
             source_photo_count=6, expected_by='2027-06-30', tags=['studio', 'тираж 199 экземпляров'],
             source_url=URL.rsplit('/', 1)[0], evidence='Полная стоимость 17740 ₽, депозит 6250 ₽ включён. '
                 'Высота 23 см. Релиз в I–II кварталах 2027 года. Доставка из Китая отдельно.'),
    ]


class SamePostTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder/'test.sqlite'
        storage.setup(self.path)
        self.c = self.enterContext(storage.db(self.path))
        self.files = []
        for color in ('red', 'blue', 'green', 'yellow', 'purple', 'black'):
            data = BytesIO()
            Image.new('RGB', (80, 100), color).save(data, format='PNG')
            self.files.append(albums.cache(self.folder, data.getvalue()))
        self.items = [self.store(row) for row in offers()]
        self.c.execute('UPDATE editions SET favorite=1 WHERE key=?', (self.items[0]['key'],))

    def store(self, row):
        item = Item(**(BASE | row)).normalized()
        storage.store_item(self.c, item)
        albums.attach(self.c, item['lot'], self.files)
        return item

    def change(self, index, **fields):
        item = self.items[index]
        stored = json.loads(self.c.execute('SELECT value FROM listings WHERE lot=?', (item['lot'],)).fetchone()[0])
        self.c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(stored | fields), item['lot']))

    def test_legacy_album_and_two_repeated_extractions_are_one_offer(self):
        c = self.c
        self.assertEqual(storage.reconcile_post_duplicates(c), [])
        self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0], 3)
        self.store(offers()[1] | dict(url='https://vk.ru/wall-100_1', source_fingerprint='other post'))
        before = c.total_changes
        plan, reason = identity.inspect(c, URL)
        self.assertEqual(reason, 'ok')
        self.assertEqual(plan, identity.plan(c, URL))
        self.assertEqual(plan['keys'], sorted(d['key'] for d in self.items))
        self.assertEqual(plan['lots'], sorted(d['lot'] for d in self.items))
        self.assertEqual(plan['files'], self.files)
        self.assertEqual(plan['fingerprint'], 'fingerprint')
        self.assertRegex(plan['revision'], r'^[0-9a-f]+$')
        self.assertEqual(c.total_changes, before)
        self.change(0, source_fingerprint='fingerprint')
        self.assertNotEqual(identity.plan(c, URL)['revision'], plan['revision'])

    def test_all_rows_must_be_compatible_including_hidden_siblings(self):
        self.store(dict(name='Other', character='Other', source_superseded=True))
        self.assertIsNone(identity.plan(self.c, URL))

    def test_reject_conflicting_terms_identity_and_revisions(self):
        for fields in (dict(price=9999), dict(deposit=6000), dict(currency='CNY'), dict(vendor='Other'),
                       dict(shop_id=12), dict(date='2026-10-10'), dict(status='stock'), dict(condition='open'),
                       dict(production='replica'), dict(expected_by='2028-01-01'), dict(height_cm=23.1),
                       dict(scale='1/6'), dict(name='Mira 1:6'), dict(name='Mira — Blue Dress'),
                       dict(variant='Deluxe'), dict(tags=['Версия B']), dict(evidence='Расширенная комплектация'),
                       dict(evidence='Доставка из Китая или из Тайваня'), dict(name='Mira & Luna'), dict(character='Mira (Alba)'),
                       dict(character='Petra'), dict(franchise='Other Story'), dict(maker='Another Studio'),
                       dict(nsfw=False), dict(nsfw_status='review'), dict(nsfw_reason='Персонажу 17 лет'),
                       dict(source_fingerprint='edited'), dict(source_superseded=True), dict(source_replaced=True),
                       dict(identity_ambiguous=True), dict(source_restricted=True), dict(photo_scope='shared'),
                       dict(source_photo_count=5), dict(gallery_source='https://t.me/example_shop/19')):
            with self.subTest(fields=fields):
                self.c.execute('SAVEPOINT changed')
                self.change(2, **fields)
                plan, reason = identity.inspect(self.c, URL)
                self.assertIsNone(plan)
                self.assertNotEqual(reason, 'ok')
                self.c.execute('ROLLBACK TO changed')
                self.c.execute('RELEASE changed')
        self.change(1, source_fingerprint='')
        self.change(2, source_fingerprint='')
        self.assertIsNone(identity.plan(self.c, URL))

    def test_legacy_heading_cannot_override_a_conflicting_option_or_release(self):
        for fields in (dict(name='Предзаказ открыт Maple Dream Studio 1:6 Mira'),
                       dict(evidence='Релиз в III квартале 2027'), dict(evidence='Доставка из Тайваня'),
                       dict(evidence='Цена 50 000 ₽'), dict(tags=['Deluxe Ver.']), dict(tags=['SKU 123']),
                       dict(character='Луна / Mira'), dict(name='Mira 2.0'), dict(condition='used'),
                       dict(source_url='https://t.me/other_shop'), dict(variant='Версия A')):
            with self.subTest(fields=fields):
                self.c.execute('SAVEPOINT changed')
                self.change(1, **fields)
                self.assertIsNone(identity.plan(self.c, URL))
                self.c.execute('ROLLBACK TO changed')
                self.c.execute('RELEASE changed')

    def test_reject_implicit_appearance_and_accessory_options(self):
        pairs = (
            ('С подсветкой', 'Без подсветки'), ('С открытыми глазами', 'С закрытыми глазами'),
            ('Сидя', 'Стоя'), ('С открыткой', 'Без открытки'), ('Фигурка', 'Фигурка с гобеленом'),
            ('Без связывания', 'Со связанными руками'), ('С чёлкой', 'Без чёлки'),
            ('Стеклянные глаза', 'Глаза-декали'), ('Открытые глаза', 'Закрытые глаза'),
            ('Босая', 'В чулках'), ('TF Edition', 'Simple Edition'), ('Transparent', 'Electroplating'),
            ('Светлые волосы', 'Тёмные волосы'), ('С подсветкой', 'Подсветка не включена'),
        )
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.c.execute('SAVEPOINT variants')
                self.change(0, evidence=left)
                self.change(1, evidence=right)
                self.assertEqual(identity.inspect(self.c, URL), (None, 'option'))
                self.c.execute('ROLLBACK TO variants')
                self.c.execute('RELEASE variants')
        self.change(0, tags=['с подсветкой'])
        self.change(1, tags=['без подсветки'])
        self.assertEqual(identity.inspect(self.c, URL), (None, 'option'))

    def test_option_markers_in_original_post_and_title(self):
        for text in ('Можно выбрать фигурку с подсветкой или без неё.', 'Вторая поза — сидя.',
                     'Подсветка не предусмотрена.', 'Выбор глаз: открытые или закрытые.'):
            with self.subTest(text=text):
                self.c.execute('SAVEPOINT variants')
                for i in range(3):
                    self.change(i, source_fingerprint=digest(text), source_text=text)
                self.assertEqual(identity.inspect(self.c, URL), (None, 'option'))
                self.c.execute('ROLLBACK TO variants')
                self.c.execute('RELEASE variants')
        self.change(2, name='Mira — с открытыми глазами')
        self.assertEqual(identity.inspect(self.c, URL), (None, 'option'))

    def test_text_screen_can_run_before_normalization(self):
        for text in ('Можно выбрать фигурку с подсветкой или без неё', 'На выбор два цвета',
                     'С закрытыми глазами', 'Продаются по отдельности', 'Доплата за пару'):
            self.assertTrue(same_post_options.possible(text), text)
        self.assertFalse(same_post_options.possible('Предзаказ открыт. Доставка отдельно. Депозит включён.'))

    def test_composition_requires_explicitly_complete_and_option_free_report(self):
        c = self.c
        key = 'feed-composition:single'
        report = dict(url=URL, fingerprint='observation', source_fingerprint='fingerprint',
                      complete=True, possible_options=False, separate_products=False, offers=[self.items[-1]])
        storage.remember(c, key, report)
        self.assertIsNotNone(identity.plan(c, URL))
        for field, values in (('complete', (False, None, 1)), ('possible_options', (True, None, 0))):
            with self.subTest(field=field, status='missing'):
                storage.remember(c, key, {k: v for k, v in report.items() if k != field})
                self.assertEqual(identity.inspect(c, URL), (None, 'composition'))
            for value in values:
                with self.subTest(field=field, value=value):
                    storage.remember(c, key, report | {field: value})
                    self.assertEqual(identity.inspect(c, URL), (None, 'composition'))

    def test_identical_terms_and_complete_album_without_a_legacy_row(self):
        for i in range(3):
            self.change(i, source_fingerprint='fingerprint', scale='1/4', production='studio', condition='new',
                        expected_by='2027-06-30', source_photo_count=6, source_url=URL.rsplit('/', 1)[0],
                        evidence='Полная стоимость 17740 ₽, депозит 6250 ₽ включён.')
        self.assertIsNotNone(identity.plan(self.c, URL))

    def test_missing_optional_strings_and_matching_categories(self):
        for status in ('', 'excluded'):
            with self.subTest(status=status):
                for i in range(3):
                    self.change(i, nsfw=False, nsfw_status=status, deadline=None if i == 0 else '',
                                released_on=None if i == 0 else '')
                if not status:
                    self.change(0, nsfw_status=None)
                self.assertIsNotNone(identity.plan(self.c, URL))
                self.change(1, nsfw_status='adult', nsfw=True)
                self.assertIsNone(identity.plan(self.c, URL))

    def test_matching_complete_heading_with_no_height_and_a_slash_in_the_title(self):
        url = 'https://t.me/example_shop/19'
        base = dict(url=url, maker='Cloud Castle Studio', height_cm=None, scale='1/7', price=21870,
                    deposit=7310, source_fingerprint='second', date='2026-12-23')
        a = self.store(base | dict(name='Guardian Mira', character='Мира (Mira)', franchise='Sky/Moon Story',
            production='studio', condition='new', source_photo_count=6, expected_by='2027-12-31',
            evidence='Предзаказ открыт. Полная стоимость 21 870 рублей, включая депозит 7 310 рублей. '
                     'Плановый релиз — IV квартал 2027 года. Доставка из Китая отдельно.'))
        b = self.store(base | dict(name='Предзаказ открыт Cloud Castle Studio 1:7 Guardian Mira',
            character='Мира / Mira', franchise='Небо/Лунная история / Sky/Moon Story',
            evidence='Данные публикации. четвертый квартал 2027; наличие и окончательная цена требуют сверки.'))
        plan = identity.plan(self.c, url)
        self.assertEqual(plan['keys'], sorted([a['key'], b['key']]))
        for fields in (dict(franchise='Sky/Other Story'), dict(name='Guardian Mira — Red Dress'),
                       dict(name='Guardian Mira 1:6'), dict(name='Guardian Mira 2.0'),
                       dict(character='Альба / Alba'), dict(evidence='Данные публикации.'),
                       dict(evidence='Данные публикации. первый квартал 2027.'), dict(source_fingerprint='')):
            with self.subTest(fields=fields):
                self.c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(b | fields), b['lot']))
                self.assertIsNone(identity.plan(self.c, url))

    def test_requires_complete_intact_albums_in_original_order(self):
        lot = self.items[0]['lot']
        for files in (self.files[1:], self.files[::-1], self.files+[self.files[0]], [], ['broken']):
            with self.subTest(files=files):
                self.c.execute('UPDATE albums SET files=? WHERE lot=?', (json.dumps(files), lot))
                self.assertIsNone(identity.plan(self.c, URL))
        albums.attach(self.c, lot, self.files)
        self.assertIsNotNone(identity.plan(self.c, URL))
        (self.folder/'media'/self.files[0]).write_bytes(b'changed')
        self.assertIsNone(identity.plan(self.c, URL))

    def test_current_album_requires_a_confirmed_count_and_matching_original(self):
        c = self.c
        key = 'review-original-album:'+digest(URL)
        original = dict(fingerprint='fingerprint', version='', files=sorted(self.files))
        storage.remember(c, key, original)
        self.assertIsNotNone(identity.plan(c, URL))
        for fields in (dict(files=self.files[:3]), dict(version='stale'), dict(fingerprint='old'),
                       dict(files=self.files+[self.files[0]])):
            with self.subTest(fields=fields):
                storage.remember(c, key, original | fields)
                self.assertEqual(identity.inspect(c, URL), (None, 'album'))
        c.execute('DELETE FROM metadata WHERE key=?', (key,))
        for fingerprint in ('', 'fingerprint'):
            key = 'photo-history-warning:'+digest(URL, fingerprint)
            storage.remember(c, key, True)
            self.assertEqual(identity.inspect(c, URL), (None, 'album'))
            c.execute('DELETE FROM metadata WHERE key=?', (key,))
        self.change(2, source_photo_count=0)
        self.assertEqual(identity.inspect(c, URL), (None, 'album'))
        self.change(0, source_photo_count=len(self.files))
        self.assertEqual(identity.inspect(c, URL), (None, 'album'))
        self.change(0, source_photo_count=0)
        for d in self.items:
            albums.attach(c, d['lot'], self.files[:2])
        self.assertEqual(identity.inspect(c, URL), (None, 'album'))

    def test_legacy_warning_blocks_both_empty_fingerprint_representations(self):
        c = self.c
        for missing, marker in ((False, None), (True, '')):
            with self.subTest(missing=missing, marker=marker):
                c.execute('SAVEPOINT legacy_warning')
                try:
                    if missing:
                        c.execute("UPDATE listings SET value=json_remove(value,'$.source_fingerprint') WHERE lot=?",
                                  (self.items[0]['lot'],))
                    self.assertIsNotNone(identity.plan(c, URL))
                    storage.remember(c, 'photo-history-warning:'+digest(URL, marker), True)
                    self.assertEqual(identity.inspect(c, URL), (None, 'album'))
                finally:
                    c.execute('ROLLBACK TO legacy_warning')
                    c.execute('RELEASE legacy_warning')

    def test_vendor_alias_requires_one_registered_owner_of_the_channel(self):
        c = self.c
        source = URL.rsplit('/', 1)[0]
        self.change(2, vendor='Example Shop')
        self.assertIsNone(identity.plan(c, URL))
        shop = dict(name='EXAMPLE', sources=[dict(url=source, role='Все данные')])
        shop_id = storage.save(c, 'shops', shop)
        self.assertIsNone(identity.plan(c, URL))
        for i in range(3):
            self.change(i, shop_id=shop_id)
        self.assertIsNotNone(identity.plan(c, URL))
        self.change(2, vendor='Example Shop Other')
        self.assertIsNone(identity.plan(c, URL))
        self.change(2, vendor='Example Shop')
        storage.save(c, 'shops', dict(shop, name='Another shop'))
        self.assertIsNone(identity.plan(c, URL))

    def test_owner_veto_and_composition_change(self):
        c = self.c
        a, b, _ = self.items
        family = families.membership(c, a['key'])['family']
        for key in ('manual-edition:'+a['lot'], 'owner-variant-label:'+a['key'],
                    'owner-family-presentation:'+family, 'post-identity-review:'+digest(URL, 'fingerprint'),
                    'feed-composition-mixed:'+digest(URL, 'fingerprint')):
            with self.subTest(key=key):
                storage.remember(c, key, True)
                self.assertIsNone(identity.plan(c, URL))
                c.execute('DELETE FROM metadata WHERE key=?', (key,))
        c.execute('INSERT INTO duplicate_feedback VALUES (?,?,?,?,?)',
                  (*sorted((a['key'], b['key'])), 'distinct', '', 'old'))
        self.assertIsNone(identity.plan(c, URL))
        c.execute('DELETE FROM duplicate_feedback')
        plan = identity.plan(c, URL)
        storage.remember(c, feed_queue.latest_key(dict(url=URL)), 'changed')
        self.assertNotEqual(identity.plan(c, URL)['revision'], plan['revision'])
        storage.remember(c, 'feed-composition:case', dict(url=URL, fingerprint='changed',
                         source_fingerprint='fingerprint', complete=True, separate_products=True))
        self.assertIsNone(identity.plan(c, URL))
