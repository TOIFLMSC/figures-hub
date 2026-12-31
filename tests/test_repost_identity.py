"""Synthetic imports of the same post through the feed and a forwarded message."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
import json
from PIL import Image

import albums
import discovery
import edition_checks
import family_category
import feed_composition
import forum_inbox
import nsfw_policy
import storage
import stores
from domain import Item, Settings, Shop


class RepostIdentityTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'library.sqlite'
        storage.setup(self.path)
        self.url = 'https://t.me/synthetic_store/817'
        text = ('Статуя Nova Ray — Предзаказ открыт\nМасштаб: 1/6\nПерсонаж: Nova Ray / Нова Рэй\n'
                'Производитель: Forest Studio\nВысота: 29 см\nДепозит: 8 300 ₽\n'
                'Полная стоимость: 21 800 ₽\nАртикул: 13452')
        self.post = dict(url=self.url, source='https://t.me/synthetic_store', text=text,
                         images=[f'https://example.org/{i}.jpg' for i in range(5)], date='2026-05-14')
        common = dict(url=self.url, shop_id=42, source_url=self.post['source'], date=self.post['date'],
                      source_fingerprint=storage.digest(self.post['text']), source_photo_count=5,
                      gallery_urls=self.post['images'], maker='Forest Studio', scale='1/6', height_cm=29,
                      price=21800, deposit=8300, currency='RUB', status='preorder', expected_by='2027-09-30')
        self.heading = dict(common, name='Статуя Nova Ray - Forest от Forest Studio',
                            character='Nova Ray / Нова Рэй', franchise='Forest', vendor='SHOP',
                            evidence='Данные публикации. 3 квартал 2027.')
        self.detail = dict(common, name='Nova Ray 1/6', character='Нова Рэй / Nova Ray',
                           franchise='Midnight Forest', vendor='Shop', evidence='Артикул 13452.',
                           tags=['Артикул 13452'], nsfw=True, nsfw_status='adult', nsfw_reason='Категория подтверждена')
        self.files = []
        for color in ('red', 'blue', 'green', 'yellow', 'purple'):
            data = BytesIO()
            Image.new('RGB', (80, 100), color).save(data, format='PNG')
            self.files.append(albums.cache(self.path.parent, data.getvalue()))
        with storage.db(self.path) as c:
            self.q = dict(Settings(query='Nova Ray', kind='Персонаж').model_dump(), franchise='Forest')
            self.q['id'] = storage.save(c, 'interests', self.q)

    def ingest(self, c, item):
        hits, _ = storage.transfer(c, 'interests', self.q, [item])
        self.assertEqual(len(hits), 1)
        return hits[0]

    def save(self, c, item):
        d = Item.model_validate(item).normalized()
        edition_checks.resolve(c, d)
        storage.store_item(c, d)
        return d

    def check_saved(self, c, key, lot):
        rows = list(c.execute('SELECT value FROM listings'))
        self.assertEqual(len(rows), 1)
        saved = json.loads(rows[0][0])
        self.assertEqual((saved['key'], saved['lot']), (key, lot))
        self.assertEqual((saved['price'], saved['deposit']), (21800, 8300))
        self.assertEqual(saved['nsfw_status'], 'adult')
        self.assertEqual(family_category.project(c)[lot], 'adult')
        self.assertEqual(c.execute('SELECT favorite FROM editions WHERE key=?', (key,)).fetchone()[0], 1)
        self.assertEqual(json.loads(c.execute('SELECT files FROM albums WHERE lot=?', (lot,)).fetchone()[0]),
                         self.files)
        self.assertEqual(storage.meta(c, 'photo-assignment:' + lot), self.files[:2])
        self.assertEqual(len(storage.history(c, lot)), 1)
        self.assertEqual(c.execute('SELECT count(*) FROM matches WHERE lot=?', (lot,)).fetchone()[0], 1)

    def test_feed_and_forward_keep_first_lot_in_both_orders(self):
        for first, second in ((self.heading, self.detail), (self.detail, self.heading)):
            with self.subTest(first=first['name']), storage.db(self.path) as c:
                old = self.ingest(c, first)
                albums.attach(c, old['lot'], self.files)
                storage.remember(c, 'photo-assignment:' + old['lot'], self.files[:2])
                c.execute('UPDATE editions SET favorite=1 WHERE key=?', (old['key'],))
                for item in (second, first, second):
                    self.assertEqual(self.ingest(c, item)['lot'], old['lot'])
                self.check_saved(c, old['key'], old['lot'])
                c.rollback()

    def test_asuka_reversed_names_keep_the_same_offer_and_favorite(self):
        heading = dict(self.heading, character='Asuka Langley / Аска Лэнгли', franchise='Evangelion',
                       name='Статуя Asuka Langley - Evangelion от Forest Studio')
        detail = dict(self.detail, character='Аска Лэнгли / Asuka Langley', franchise='Neon Genesis Evangelion',
                      name='Asuka Langley 1/6')
        self.post['text'] = self.post['text'].replace('Nova Ray / Нова Рэй', heading['character']).replace(
            'Nova Ray', 'Asuka Langley')
        for item in (heading, detail):
            item['source_fingerprint'] = storage.digest(self.post['text'])
        self.q.update(query='Asuka Langley', franchise='Evangelion')
        with storage.db(self.path) as c:
            storage.save(c, 'interests', self.q)
            saved = self.ingest(c, heading)
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(1,'one',?,'Ожидает')", (self.url,))
            review = dict(detail, nsfw=False, nsfw_status='review', nsfw_reason='Нужна сверка')
            forum_inbox.commit(c, dict(id=1), [review], self.files, self.post)
            storage.remember(c, 'photo-assignment:' + saved['lot'], self.files[:2])
            row, = storage.rows(c, nsfw_policy.REVIEW_KIND)
            nsfw_policy.decide(c, row['id'], 'adult', 'Подтверждено')
        storage.setup(self.path)
        with storage.db(self.path) as c:
            for item in (detail, heading):
                self.assertEqual(self.ingest(c, item)['lot'], saved['lot'])
            self.check_saved(c, saved['key'], saved['lot'])
            self.assertEqual(c.execute('SELECT edition FROM forum_inbox').fetchone()[0], saved['key'])

    def test_two_writers_see_the_latest_offer_inside_the_write_transaction(self):
        ready = Barrier(2)
        def write(item):
            ready.wait(timeout=5)
            with storage.db(self.path) as c:
                return self.save(c, item)['lot']
        with ThreadPoolExecutor(max_workers=2) as pool:
            lots = list(pool.map(write, (self.heading, self.detail)))
        self.assertEqual(lots[0], lots[1])
        with storage.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 1)

    def test_direct_save_rechecks_a_previously_normalized_candidate(self):
        heading = Item.model_validate(self.heading).normalized()
        detail = Item.model_validate(self.detail).normalized()
        with storage.db(self.path) as c:
            storage.store_item(c, heading)
            storage.store_item(c, detail)
            self.assertEqual(detail['lot'], heading['lot'])
            self.assertEqual(family_category.project(c), {heading['lot']: 'adult'})
            self.assertEqual(len(storage.history(c, heading['lot'])), 1)

    def test_repeat_of_detailed_extraction_cannot_silently_replace_commercial_facts(self):
        with storage.db(self.path) as c:
            saved = self.ingest(c, self.heading)
            self.ingest(c, self.detail)
            for fields in (dict(price=26000), dict(deposit=9000), dict(evidence='SKU AB-999'),
                           dict(evidence='Персонажу 16 лет')):
                with self.subTest(fields=fields):
                    self.assertEqual(storage.transfer(c, 'interests', self.q,
                                                      [dict(self.detail, **fields)]), ([], 1))
            self.assertEqual(len(storage.history(c, saved['lot'])), 1)
            self.assertEqual(len(storage.post_identity_reviews(c)), 1)

    def test_route_prices_can_change_but_other_terms_must_match_the_same_route(self):
        china = dict(self.detail, evidence='Поставка из Китая', price=100, deposit=30)
        taiwan = dict(self.detail, evidence='Поставка из Тайваня', price=150, deposit=None)
        with storage.db(self.path) as c:
            (first, second), rejected = storage.transfer(c, 'interests', self.q, [china, taiwan])
            self.assertEqual(rejected, 0)
            changed = self.ingest(c, dict(taiwan, price=155))
            self.assertEqual(changed['lot'], second['lot'])
            for fields in (dict(deposit=None), dict(deposit=40), dict(currency='CNY', price=120),
                           dict(status='stock')):
                with self.subTest(fields=fields):
                    self.assertEqual(storage.transfer(c, 'interests', self.q, [dict(china, **fields)]), ([], 1))
            saved = {item['lot']: item for value, in c.execute('SELECT value FROM listings')
                     for item in [json.loads(value)]}
            self.assertEqual(set(saved), {first['lot'], second['lot']})
            self.assertEqual([saved[first['lot']][k] for k in ('price', 'deposit', 'currency', 'status')],
                             [100, 30, 'RUB', 'preorder'])
            self.assertEqual([d['price'] for d in storage.history(c, first['lot'])], [100])
            self.assertEqual([d['price'] for d in storage.history(c, second['lot'])], [155, 150])

    def test_named_route_keeps_its_terms_on_reimport_and_direct_write(self):
        china = dict(self.detail, variant='Поставка из Китая, возможна цензура',
                     evidence='Поставка из Китая', price=100, deposit=30)
        taiwan = dict(self.detail, variant='Поставка из Тайваня, 18+',
                      evidence='Поставка из Тайваня', price=150, deposit=None, currency='CNY')
        with storage.db(self.path) as c:
            (first, second), rejected = storage.transfer(c, 'interests', self.q, [china, taiwan])
            self.assertEqual(rejected, 0)
            self.assertNotEqual(first['lot'], second['lot'])
            self.assertEqual(self.ingest(c, dict(taiwan, price=155))['lot'], second['lot'])
            for fields in (dict(deposit=None), dict(currency='CNY', price=120), dict(status='stock')):
                with self.subTest(fields=fields):
                    candidate = dict(china, **fields)
                    self.assertEqual(storage.transfer(c, 'interests', self.q, [candidate]), ([], 1))
                    with self.assertRaises(ValueError):
                        storage.store_item(c, Item.model_validate(candidate).normalized())
            saved = [json.loads(row[0]) for row in c.execute('SELECT value FROM listings')]
            self.assertCountEqual([(d['lot'], d['price'], d['deposit'], d['currency'], d['status']) for d in saved],
                                  [(first['lot'], 100, 30, 'RUB', 'preorder'),
                                   (second['lot'], 155, None, 'CNY', 'preorder')])
            self.assertEqual([d['price'] for d in storage.history(c, first['lot'])], [100])
            self.assertEqual([d['price'] for d in storage.history(c, second['lot'])], [155, 150])

    def test_incomplete_route_replays_preserve_terms_and_media(self):
        for named in (False, True):
            with self.subTest(named=named), storage.db(self.path) as c:
                china = dict(self.detail, evidence='Поставка из Китая', price=100, deposit=30,
                             variant='Поставка из Китая, возможна цензура' if named else '')
                taiwan = dict(self.detail, evidence='Поставка из Тайваня', price=150, deposit=None,
                              variant='Поставка из Тайваня, 18+' if named else '', currency='CNY')
                (first, second), rejected = storage.transfer(c, 'interests', self.q, [china, taiwan])
                self.assertEqual(rejected, 0)
                for item, saved, change in ((china, first, dict(deposit=None)),
                                            (taiwan, second, dict(currency='RUB'))):
                    albums.attach(c, saved['lot'], self.files)
                    partial = dict(item, source_photo_count=0, gallery_urls=item['gallery_urls'][:1])
                    conflict = dict(partial, **change)
                    self.assertEqual(storage.transfer(c, 'interests', self.q, [conflict]), ([], 1))
                    with self.assertRaises(ValueError):
                        storage.store_item(c, dict(Item.model_validate(conflict).normalized(), lot=saved['lot']))
                    missing_date = dict(partial)
                    missing_date.pop('date')
                    for replay in (partial, missing_date, dict(partial, date='')):
                        with self.subTest(date=replay.get('date')):
                            hit = self.ingest(c, replay)
                            self.assertEqual(hit['lot'], saved['lot'])
                            self.assertEqual(hit['date'], item['date'])
                            storage.store_item(c, Item.model_validate(replay).normalized())
                            current = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                                           (saved['lot'],)).fetchone()[0])
                            for field in ('date', 'source_photo_count', 'gallery_urls'):
                                self.assertEqual(hit[field], item[field])
                            for field in ('date', 'deposit', 'currency', 'source_photo_count', 'gallery_urls'):
                                self.assertEqual(current[field], item[field])
                    self.assertEqual(len(storage.history(c, saved['lot'])), 1)
                    self.assertEqual(json.loads(c.execute('SELECT files FROM albums WHERE lot=?',
                                                          (saved['lot'],)).fetchone()[0]), self.files)
                saved = [json.loads(row[0]) for row in c.execute('SELECT value FROM listings')]
                self.assertCountEqual([(d['lot'], d['price'], d['deposit'], d['currency']) for d in saved],
                                      [(first['lot'], 100, 30, 'RUB'), (second['lot'], 150, None, 'CNY')])
                changed = self.ingest(c, dict(china, date='', source_photo_count=1,
                                              gallery_urls=china['gallery_urls'][:1]))
                self.assertEqual(changed['date'], china['date'])
                self.assertEqual(changed['source_photo_count'], 1)
                current = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                               (first['lot'],)).fetchone()[0])
                self.assertEqual(current['source_photo_count'], 1)
                c.rollback()

    def route_pair(self, named):
        urls = self.detail['gallery_urls'][:3]
        common = dict(self.detail, source_photo_count=3, gallery_urls=urls,
                      gallery_cache=dict(zip(urls, self.files)))
        china = dict(common, price=100, deposit=30, evidence='Поставка из Китая',
                     variant='Поставка из Китая, возможна цензура' if named else '')
        taiwan = dict(common, price=150, deposit=None, currency='CNY', evidence='Поставка из Тайваня',
                      variant='Поставка из Тайваня, 18+' if named else '')
        return china, taiwan

    def test_incomplete_or_conflicting_route_cannot_overwrite_either_quote(self):
        for named in (False, True):
            china, taiwan = self.route_pair(named)
            for pair in ((china, taiwan), (taiwan, china)):
                with self.subTest(named=named, first=pair[0]['currency']), storage.db(self.path) as c:
                    saved, rejected = storage.transfer(c, 'interests', self.q, pair)
                    self.assertEqual((len(saved), rejected), (2, 0))
                    before = list(c.execute('SELECT * FROM listings ORDER BY lot'))
                    changes = [dict(china, price=None), dict(china, shop_id=None, deposit=None),
                               dict(china, source_fingerprint='', deposit=None), dict(china, shop_id=99),
                               dict(taiwan, shop_id=None), dict(taiwan, source_fingerprint=''),
                               dict(taiwan, variant='', evidence='')]
                    if named:
                        changes.append(dict(china, variant='', deposit=None))
                    for candidate in changes:
                        with self.subTest(candidate=candidate['currency'], shop=candidate['shop_id']):
                            self.assertEqual(storage.transfer(c, 'interests', self.q, [candidate]), ([], 1))
                            with self.assertRaises(ValueError):
                                storage.store_item(c, Item.model_validate(candidate).normalized())
                            self.assertEqual(list(c.execute('SELECT * FROM listings ORDER BY lot')), before)
                    self.assertTrue(storage.post_identity_reviews(c))
                    self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0], 2)
                    c.rollback()

    def test_route_replays_preserve_provenance_and_partial_gallery(self):
        for named in (False, True):
            china, taiwan = self.route_pair(named)
            for pair in ((china, taiwan), (taiwan, china)):
                with self.subTest(named=named, first=pair[0]['currency']), storage.db(self.path) as c:
                    saved, rejected = storage.transfer(c, 'interests', self.q, pair)
                    self.assertEqual((len(saved), rejected), (2, 0))
                    for item, first in zip(pair, saved):
                        original = item['gallery_urls']
                        for count, urls in ((3, original[:1]), (0, [original[0], self.post['images'][3]])):
                            partial = dict(item, source_url='', source_photo_count=count,
                                           gallery_urls=urls, gallery_cache={})
                            for direct in (False, True):
                                if direct:
                                    storage.store_item(c, Item.model_validate(partial).normalized())
                                else:
                                    self.assertEqual(self.ingest(c, partial)['lot'], first['lot'])
                                current = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                                               (first['lot'],)).fetchone()[0])
                                self.assertEqual(current['source_url'], item['source_url'])
                                self.assertTrue(set(original) <= set(current['gallery_urls']))
                                self.assertTrue(set(urls) <= set(current['gallery_urls']))
                                self.assertEqual(current['source_photo_count'], 3)
                                self.assertEqual(current['gallery_cache'], item['gallery_cache'])
                        new = dict(item, source_photo_count=2, gallery_urls=self.post['images'][3:],
                                   gallery_cache={})
                        self.assertEqual(self.ingest(c, new)['lot'], first['lot'])
                        current = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                                       (first['lot'],)).fetchone()[0])
                        self.assertEqual(current['gallery_urls'], new['gallery_urls'])
                        self.assertEqual(current['source_photo_count'], 2)
                    c.rollback()

    def test_new_revision_and_separate_named_variant_use_the_right_lot(self):
        china, taiwan = self.route_pair(True)
        for pair in ((china, taiwan), (taiwan, china)):
            with self.subTest(first=pair[0]['currency']), storage.db(self.path) as c:
                saved, rejected = storage.transfer(c, 'interests', self.q, pair)
                self.assertEqual((len(saved), rejected), (2, 0))
                original = {d['currency']: d['lot'] for d in saved}
                update = dict(taiwan, source_fingerprint='next', price=160)
                storage.store_item(c, Item.model_validate(update).normalized())
                self.assertEqual(self.ingest(c, update)['lot'], original['CNY'])
                self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)
                extra = dict(china, variant='Deluxe · Поставка из Китая', price=200)
                storage.store_item(c, Item.model_validate(extra).normalized())
                self.assertNotIn(self.ingest(c, extra)['lot'], original.values())
                rows = [json.loads(row[0]) for row in c.execute('SELECT value FROM listings')]
                self.assertCountEqual([d['price'] for d in rows], [100, 160, 200])
                c.rollback()

    def test_shop_rename_and_source_removal_keep_route_lots(self):
        for named in (False, True):
            for role in ('Правила', 'Все данные'):
                with self.subTest(named=named, role=role), storage.db(self.path) as c:
                    source = dict(url=self.post['source'], role='Все данные')
                    shop = stores.upsert(c, Shop(name='Shop', sources=[source]), enqueue=False)
                    pair = [dict(item, shop_id=shop) for item in self.route_pair(named)]
                    first, second = storage.transfer(c, 'interests', self.q, pair)[0]
                    stores.upsert(c, Shop(id=shop, name='New name', sources=[source]), enqueue=False)
                    changed = stores.prepare(dict(pair[0], vendor='New name', price=135,
                                                  source_fingerprint='next'), storage.rows(c, 'shops'))
                    self.assertEqual(self.ingest(c, changed)['lot'], first['lot'])
                    self.assertEqual(storage.transfer(c, 'interests', self.q,
                                                      [dict(changed, vendor='Other seller')]), ([], 1))
                    replacement = dict(source, role=role)
                    if role == 'Все данные':
                        replacement['url'] = 'https://t.me/other_shop'
                    stores.upsert(c, Shop(id=shop, name='New name', sources=[replacement]), enqueue=False)
                    rows = [json.loads(row[0]) for row in c.execute('SELECT value FROM listings')]
                    self.assertCountEqual([(d['lot'], d['price'], d['deposit'], d['shop_id']) for d in rows],
                                          [(first['lot'], 135, 30, None), (second['lot'], 150, None, None)])
                    self.assertEqual(storage.transfer(c, 'interests', self.q,
                                                      [dict(changed, shop_id=None, deposit=None)]), ([], 1))
                    c.rollback()

    def test_unavailable_routes_archive_both_quotes_without_changing_terms(self):
        for named in (False, True):
            with self.subTest(named=named), storage.db(self.path) as c:
                saved, rejected = storage.transfer(c, 'interests', self.q, self.route_pair(named))
                self.assertEqual(rejected, 0)
                discovery.mark_unavailable(c, self.q, [self.url])
                for item in saved:
                    stored = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                                  (item['lot'],)).fetchone()[0])
                    self.assertEqual(stored['status'], 'archive')
                    for field in ('price', 'currency', 'deposit', 'key', 'lot', 'variant', 'gallery_cache'):
                        self.assertEqual(stored[field], item[field])
                c.rollback()

    def test_returning_post_restores_only_exact_system_archives(self):
        for named in (False, True):
            with self.subTest(named=named), storage.db(self.path) as c:
                pair = self.route_pair(named)
                saved, rejected = storage.transfer(c, 'interests', self.q, pair)
                self.assertEqual(rejected, 0)
                discovery.mark_unavailable(c, self.q, [self.url])
                for changes in (dict(status='stock'), dict(price=101), dict(deposit=None),
                                dict(source_fingerprint='changed'), dict(evidence='Поставка из Китая. DLC')):
                    with self.subTest(changes=changes):
                        self.assertEqual(storage.transfer(c, 'interests', self.q,
                                                          [dict(pair[0], **changes)]), ([], 1))
                restored, rejected = storage.transfer(c, 'interests', self.q, pair)
                self.assertEqual(rejected, 0)
                self.assertEqual([d['lot'] for d in restored], [d['lot'] for d in saved])
                for item in saved:
                    self.assertEqual([d['status'] for d in storage.history(c, item['lot'])],
                                     ['preorder', 'archive', 'preorder'])
                self.assertEqual(storage.transfer(c, 'interests', self.q, [dict(pair[0], status='stock')]), ([], 1))
                c.rollback()

    def test_manual_archive_does_not_allow_an_unverified_return(self):
        with storage.db(self.path) as c:
            item = self.route_pair(False)[0]
            saved = self.ingest(c, dict(item, status='archive'))
            self.assertEqual(storage.transfer(c, 'interests', self.q, [item]), ([], 1))
            self.assertEqual(storage.history(c, saved['lot'])[0]['status'], 'archive')

    def test_import_and_local_repricing_reject_conflicting_raw_delivery_evidence(self):
        with storage.db(self.path) as c:
            a, b = self.route_pair(False)
            first, second = storage.transfer(c, 'interests', self.q, [a, b])[0]
            conflict = dict(a, raw_costs=dict(evidence=b['evidence'], rate=1, fee=0, shipping=100))
            self.assertEqual(storage.transfer(c, 'interests', self.q, [conflict]), ([], 1))
            with self.assertRaises(ValueError):
                storage.store_item(c, Item.model_validate(conflict).normalized())
            old = json.loads(c.execute('SELECT value FROM listings WHERE lot=?', (first['lot'],)).fetchone()[0])
            for fields in (dict(evidence=b['evidence']), dict(shop_id=None), dict(raw_costs=conflict['raw_costs'])):
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    storage.store_repriced(c, old, dict(old, **fields), parcel=True)
            self.assertEqual(json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                                  (first['lot'],)).fetchone()[0]), old)
            self.assertEqual(storage.history(c, second['lot'])[0]['price'], 150)

    def test_parcel_for_legacy_route_reprices_only_the_selected_lot(self):
        from fastapi.testclient import TestClient
        from app import create_app
        with TestClient(create_app(self.path.parent, False)) as client:
            path = self.path.parent / 'practice.sqlite'
            with storage.db(path) as c:
                item = dict(self.route_pair(True)[0], shop_id=None, source_fingerprint='')
                saved = self.save(c, item)
            response = client.post('/api/parcel?demo=true', headers={'X-Tirazh': '1'},
                                   json=dict(lot=saved['lot'], weight_kg=1.5, evidence='test'))
            self.assertEqual(response.json(), {'ok': True})
            with storage.db(path) as c:
                row = json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
                self.assertEqual(row['weight_kg'], 1.5)
                for field in ('price', 'currency', 'deposit', 'key', 'lot', 'variant', 'gallery_cache'):
                    self.assertEqual(row[field], saved[field])
                # Simulate an already persisted contradictory cost snapshot.
                row['raw_costs'] = dict(evidence='Поставка из Тайваня', fee=0, rate=1, shipping=100)
                c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(row), saved['lot']))
            response = client.post('/api/parcel?demo=true', headers={'X-Tirazh': '1'},
                                   json=dict(lot=saved['lot'], weight_kg=2, evidence='test'))
            self.assertEqual(response.status_code, 409)
            with storage.db(path) as c:
                self.assertEqual(json.loads(c.execute('SELECT value FROM listings').fetchone()[0]), row)

    def test_local_actions_reject_stale_snapshots_and_changes_outside_their_scope(self):
        with storage.db(self.path) as c:
            first, second = storage.transfer(c, 'interests', self.q, self.route_pair(True))[0]
            original = json.loads(c.execute('SELECT value FROM listings WHERE lot=?', (first['lot'],)).fetchone()[0])
            for change in (dict(price=1), dict(lot=second['lot']), dict(currency='CNY'), dict(variant='Deluxe')):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    storage.store_repriced(c, original, dict(original, **change), parcel=True)
            with self.assertRaises(ValueError):
                storage.store_repriced(c, original, dict(original, weight_kg=1.5))
            self.ingest(c, dict(self.route_pair(True)[0], price=101))
            with self.assertRaises(ValueError):
                storage.archive_unavailable(c, original)
            with self.assertRaises(ValueError):
                storage.store_repriced(c, original, dict(original, weight_kg=1.5), parcel=True)
            current = json.loads(c.execute('SELECT value FROM listings WHERE lot=?', (first['lot'],)).fetchone()[0])
            self.assertEqual((current['price'], current['status'], current['weight_kg']), (101, 'preorder', None))

    def test_gallery_cache_survives_publication_edits_only_for_current_urls(self):
        for original in (*self.route_pair(True), *self.route_pair(False),
                         dict(self.detail, source_fingerprint='', shop_id=None, url='https://example.org/item',
                              gallery_cache=dict(zip(self.detail['gallery_urls'], self.files)))):
            with self.subTest(variant=original.get('variant')), storage.db(self.path) as c:
                saved = self.ingest(c, original)
                date_change = dict(date='2026-05-15')
                if original['source_fingerprint']:
                    date_change.update(source_photo_count=0, gallery_urls=original['gallery_urls'][:1])
                for changes in (date_change,
                                dict(source_fingerprint='next' if original['source_fingerprint'] else '',
                                     price=original['price'] + 10),
                                dict(gallery_urls=[])):
                    updated = dict(original, gallery_cache={}, **changes)
                    storage.store_item(c, Item.model_validate(updated).normalized())
                    current = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                                   (saved['lot'],)).fetchone()[0])
                    self.assertEqual(current['gallery_urls'], original['gallery_urls'])
                    self.assertEqual(current['gallery_cache'], original['gallery_cache'])
                urls = original['gallery_urls'][:2]
                storage.store_item(c, Item.model_validate(dict(original, gallery_cache={}, gallery_urls=urls,
                                                              source_photo_count=2)).normalized())
                current = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                               (saved['lot'],)).fetchone()[0])
                self.assertEqual(current['gallery_cache'], {url: original['gallery_cache'][url] for url in urls})
                c.rollback()

    def test_confirmation_after_the_feed_targets_the_saved_identity(self):
        with storage.db(self.path) as c:
            saved = self.ingest(c, self.heading)
            review = dict(self.detail, nsfw=False, nsfw_status='review', nsfw_reason='Нужна сверка')
            nsfw_policy.remember_review(c, review, self.post)
            row, = storage.rows(c, nsfw_policy.REVIEW_KIND)
            self.assertEqual(row['key'], nsfw_policy.identity(saved))
            nsfw_policy.decide(c, row['id'], 'adult', 'Подтверждено')
            self.assertEqual(family_category.project(c), {saved['lot']: 'adult'})
            self.ingest(c, self.heading)
            self.assertEqual(family_category.project(c), {saved['lot']: 'adult'})

    def test_forward_confirmation_preserves_offer_and_star_after_restart(self):
        with storage.db(self.path) as c:
            saved = self.ingest(c, self.heading)
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(1,'one',?,'Ожидает')", (self.url,))
            review = dict(self.detail, nsfw=False, nsfw_status='review', nsfw_reason='Нужна сверка')
            forum_inbox.commit(c, dict(id=1), [review], self.files, self.post)
            storage.remember(c, 'photo-assignment:' + saved['lot'], self.files[:2])
            row, = storage.rows(c, nsfw_policy.REVIEW_KIND)
            nsfw_policy.decide(c, row['id'], 'adult', 'Подтверждено')
            self.assertEqual(c.execute('SELECT edition FROM forum_inbox').fetchone()[0], saved['key'])
        storage.setup(self.path)
        with storage.db(self.path) as c:
            self.ingest(c, self.heading)
            self.check_saved(c, saved['key'], saved['lot'])

    def test_pending_review_before_the_feed_does_not_split_the_offer(self):
        with storage.db(self.path) as c:
            review = dict(self.detail, nsfw=False, nsfw_status='review', nsfw_reason='Нужна сверка')
            nsfw_policy.remember_review(c, review, self.post)
            saved = self.ingest(c, self.heading)
            row, = storage.rows(c, nsfw_policy.REVIEW_KIND)
            nsfw_policy.decide(c, row['id'], 'adult', 'Подтверждено')
            self.assertEqual(family_category.project(c), {saved['lot']: 'adult'})
            self.assertEqual(self.ingest(c, self.detail)['lot'], saved['lot'])

    def test_forward_then_decision_then_feed_keeps_review_and_original_offer(self):
        with storage.db(self.path) as c:
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(1,'one',?,'Ожидает')", (self.url,))
            review = dict(self.detail, nsfw=False, nsfw_status='review', nsfw_reason='Нужна сверка')
            forum_inbox.commit(c, dict(id=1), [review], self.files, self.post)
            row, = storage.rows(c, nsfw_policy.REVIEW_KIND)
            nsfw_policy.decide(c, row['id'], 'adult', 'Подтверждено')
            saved = json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
            self.assertEqual(c.execute('SELECT edition FROM forum_inbox').fetchone()[0], saved['key'])
            for _ in range(2):
                self.assertEqual(self.ingest(c, self.heading)['lot'], saved['lot'])
            self.assertEqual(family_category.project(c), {saved['lot']: 'adult'})
            self.assertEqual(c.execute('SELECT count(*) FROM editions WHERE favorite=1').fetchone()[0], 1)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 1)
            self.assertEqual(len(storage.history(c, saved['lot'])), 1)

    def test_explicit_separation_and_veto_prevent_matching_even_on_review(self):
        for protection in ('distinct', 'veto'):
            with self.subTest(protection=protection), storage.db(self.path) as c:
                saved = self.ingest(c, self.heading)
                candidate = Item.model_validate(self.detail).normalized()
                if protection == 'distinct':
                    c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?,?,?)',
                              (*sorted((candidate['key'], saved['key'])), 'distinct', '', '2026-01-01'))
                else:
                    storage.remember(c, 'nsfw:veto:' + nsfw_policy.identity(saved), 'Запрет')
                self.assertIsNone(nsfw_policy.existing_offer(c, candidate))
                self.assertEqual(storage.transfer(c, 'interests', self.q, [self.detail]), ([], 1))
                self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 1)
                self.assertEqual(family_category.project(c)[saved['lot']], 'review')
                c.rollback()

    def test_conflict_is_kept_once_outside_visible_offers(self):
        with storage.db(self.path) as c:
            saved = self.ingest(c, self.heading)
            conflicting = dict(self.detail, price=25000)
            for _ in range(2):
                self.assertEqual(storage.transfer(c, 'interests', self.q, [conflicting]), ([], 1))
            pending, = storage.post_identity_reviews(c)
            self.assertEqual(pending['existing_lots'], [saved['lot']])
            self.assertEqual([d['price'] for d in pending['candidates']], [25000])
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 1)
            self.assertEqual(storage.history(c, saved['lot'])[0]['price'], 21800)
            self.assertEqual(storage.transfer(c, 'interests', self.q, [dict(conflicting, price=26000)]), ([], 1))
            pending, = storage.post_identity_reviews(c)
            self.assertEqual([d['price'] for d in pending['candidates']], [25000, 26000])
            self.assertEqual(self.ingest(c, self.detail)['lot'], saved['lot'])
            self.assertEqual(storage.post_identity_reviews(c), [pending])

    def test_equal_prices_in_one_post_do_not_merge_different_characters(self):
        with storage.db(self.path) as c:
            a = self.save(c, self.heading)
            b = self.save(c, dict(self.detail, name='Other Hero 1/6', character='Other Hero'))
            self.assertNotEqual(a['lot'], b['lot'])
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)

    def test_feed_readback_checks_aliases_and_rejects_changed_codes_and_age(self):
        with storage.db(self.path) as c:
            saved = self.ingest(c, self.detail)
            def check(item):
                report = dict(url=self.url, offers=[Item.model_validate(item).model_dump()],
                              complete=True, verified_variants=False)
                return feed_composition._stored(c, report)
            for item in (self.detail, self.heading):
                result = check(item)
                self.assertTrue(result['stored_complete'])
                self.assertEqual(result['stored_lots'], [saved['lot']])
            for item in (self.heading, self.detail):
                for fields in (dict(evidence='Артикул 62012', tags=['Артикул 62012']),
                               dict(evidence=item['evidence'] + ' Персонажу 16 лет')):
                    with self.subTest(name=item['name'], fields=fields):
                        result = check(dict(item, **fields))
                        self.assertFalse(result['stored_complete'])
                        self.assertFalse(result['stored_lots'])

    def test_unresolved_conflicts_do_not_hide_or_overwrite_the_saved_offer(self):
        for fields in (dict(scale='1/7'), dict(price=21000), dict(deposit=8100),
                       dict(name='Nova Ray Deluxe 1/6'), dict(source_fingerprint='changed'),
                       dict(shop_id=43), dict(franchise='Forest II')):
            with self.subTest(fields=fields), storage.db(self.path) as c:
                a = self.save(c, self.heading)
                candidate = Item.model_validate(dict(self.detail, **fields)).normalized()
                edition_checks.resolve(c, candidate)
                self.assertNotEqual(a['lot'], candidate['lot'])
                self.assertTrue(candidate.get('identity_ambiguous'))
                self.assertTrue(candidate.get('identity_issue'))
                c.rollback()
