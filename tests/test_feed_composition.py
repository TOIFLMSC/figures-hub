"""Exercise the real feed transaction on synthetic posts, without network or model calls."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import codex_bridge
import albums
import feed_composition
import feed_queue
import nsfw_policy
import review_media
import vk_dataset
import storage as s
import worker
from domain import Item, Settings, digest, dispatch_origin, now


STANDARD = """Стандартная версия
Депозит: 8 100 ₽
Полная стоимость: 21 600 ₽"""
DLC = """Версия с DLC (сменное тело 18+)
Комплектация: фигурка и сменное тело
Депозит: 13 200 руб.
Полная стоимость: 32 900 руб."""


class FeedCompositionTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'db.sqlite'
        s.setup(self.path)
        self.source = 'https://t.me/yumegram'
        self.url = self.source + '/1'
        self.post = dict(url=self.url, source=self.source, date=now(), photo_ids=list(range(6)),
                         text=f"""Фигурка Hero. Предзаказ открыт
Масштаб: 1/6
Персонаж: Hero
Производитель: Studio
Источник: Story

{STANDARD}

{DLC}

Депозит входит в полную стоимость
Доставка оплачивается отдельно
Артикул: 12345""")
        self.shop = dict(name='Shop', sources=[dict(url=self.source, role='Все данные')])
        with s.db(self.path) as c:
            self.shop['id'] = s.save(c, 'shops', self.shop)
            self.q = dict(Settings(query='NSFW', kind='NSFW', notify=True).model_dump(),
                          revision='one', nsfw_confirmed_only=True)
            self.q['id'] = s.save(c, 'interests', self.q)
        self.adult = dict(url=self.url, name='Hero — DLC', model_family='Hero', variant='DLC',
                          maker='Studio', franchise='Story', character='Hero', scale='1/6',
                          date=now()[:10], vendor='Shop', status='preorder', currency='RUB',
                          price=32900, deposit=13200, nsfw=True, nsfw_status='adult',
                          nsfw_reason='Подтверждена версия DLC', interest_ids=[self.q['id']])
        self.standard = dict(self.adult, name='Hero — Стандартная версия', variant='Стандартная версия',
                             price=21600, deposit=8100, nsfw=False, nsfw_status='', nsfw_reason='',
                             interest_ids=[])
        self.enterContext(patch.object(worker, 'config', return_value=dict(codex=True)))
        self.invoke = self.enterContext(patch.object(worker.budget, 'invoke'))

    def run_feed(self, items, *, historical=False, replay=False, repeat=False):
        with s.db(self.path) as c:
            if replay:
                s.remember(c, 'rebuild:collection', dict(phase='collecting', generation='one',
                           revisions={str(self.q['id']): self.q['revision']}))
            if repeat:
                job = dict(mode='feed', kind='feed', state='В работе', posts=[dict(
                           self.post, targets={str(self.q['id']): self.q['revision']})])
                job['id'] = s.save(c, 'jobs', job)
            else:
                job = feed_queue.enqueue(c, self.source, self.shop, [dict(self.post, historical=historical)])[0]
        self.invoke.return_value = dict(items=items, checks=[dict(url=self.url,
                                     status='parsed' if items else 'no_match', reason='')])
        worker.run_shared_feed(self.path, job, [self.shop], direct=not historical)
        with s.db(self.path) as c:
            return s.get(c, 'jobs', job['id'])

    def listings(self, c):
        return [json.loads(row[0]) for row in c.execute('SELECT value FROM listings ORDER BY lot')]

    def simulate_legacy_conflict(self, c, item, **changes):
        """A historical inconsistency can predate the current write guard."""
        changed = dict(item, **changes)
        with self.assertRaises(ValueError):
            s.store_item(c, changed.copy())
        c.execute('UPDATE listings SET value=? WHERE lot=?', (s.dump(changed), item['lot']))

    def test_approved_dlc_preserves_standard_without_enrolling_it_or_sending_an_alert(self):
        self.run_feed([self.adult, self.standard])
        with s.db(self.path) as c:
            offers = sorted(self.listings(c), key=lambda d: d['price'])
            self.assertEqual([(d['price'], d['deposit']) for d in offers], [(21600, 8100), (32900, 13200)])
            self.assertTrue(all(d['photo_scope'] == 'shared' and d['source_photo_count'] == 6 for d in offers))
            self.assertFalse(offers[0]['nsfw'])
            self.assertNotEqual(offers[0]['nsfw_status'], 'adult')
            self.assertEqual([row[0] for row in c.execute('SELECT lot FROM matches')], [offers[1]['lot']])
            self.assertFalse(c.execute('SELECT 1 FROM notices WHERE lot=?', (offers[0]['lot'],)).fetchone())
            self.assertEqual(c.execute('SELECT count(DISTINCT family),count(DISTINCT variant) FROM family_members').fetchone()[:], (1, 2))

    def test_recovered_row_on_historical_import_is_saved_without_a_second_review(self):
        self.run_feed([self.adult], historical=True)
        with s.db(self.path) as c:
            self.assertEqual({d['price'] for d in self.listings(c)}, {21600, 32900})
            self.assertFalse(s.rows(c, 'nsfw_reviews'))
            self.assertFalse(c.execute("SELECT 1 FROM notices WHERE status='Ожидает'").fetchone())

    def check_sugoi_import(self, *, single):
        self.source = 'https://t.me/sugoitoysuncensored'
        self.url = self.source + '/1'
        self.post.update(url=self.url, source=self.source, text="""Предзаказ открыт Studio 1:6 Hero
Доставка из Китая
Обычная версия (в одежде)
Депозит: 1 200 рублей
Полная стоимость: 11 500 рублей
Депозит входит в полную стоимость
Доставка из Тайваня
Эксклюзивная версия (+ сменная грудь)
Полная стоимость: 16 000 рублей
Масштаб: 1/6
Персонаж: Герой / Hero
Источник: История / Story
Производитель: Studio""")
        self.shop.update(name='Sugoi Toys', sources=[dict(url=self.source, role='Все данные')])
        with s.db(self.path) as c:
            s.save(c, 'shops', self.shop)
        offer = dict(self.adult, url=self.url, vendor=self.shop['name'], model_family='Hero 1/6',
                     name='Hero — эксклюзивная версия', variant='Эксклюзивная версия со сменной деталью тела',
                     price=16000, deposit=None, evidence='Отправка из Тайваня.', query_match=True)
        self.assertNotIn('source_fingerprint', offer)
        if single:
            self.run_single('interests', 'NSFW', [offer])
        else:
            self.run_feed([offer])
        self.assertNotIn('source_fingerprint', offer)
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertTrue(report['verified_variants'])
            self.assertTrue(report['stored_complete'])
            rows = sorted(self.listings(c), key=lambda d: d['price'])
            self.assertEqual([(d['price'], d['deposit'], dispatch_origin(d)) for d in rows],
                             [(11500, 1200, 'Китай'), (16000, None, 'Тайвань')])
            self.assertEqual({d['source_fingerprint'] for d in rows}, {digest(self.post['text'])})
            self.assertFalse(rows[0]['nsfw'])

    def test_sugoi_feed_recovery_uses_current_source_revision(self):
        self.check_sugoi_import(single=False)

    def test_sugoi_initial_recovery_uses_current_source_revision(self):
        self.check_sugoi_import(single=True)

    def test_both_prompts_require_all_commercial_blocks_before_interest_matching(self):
        for kind in ('extract_feed', 'extract'):
            prompt = codex_bridge._prompt(kind, dict(posts=[self.post])).decode()
            self.assertIn('до отбора по интересу', prompt)
            self.assertIn('нулевом совпадении', prompt)
        self.assertIn('interest_ids=[]', codex_bridge._prompt('extract_feed', {}).decode())

    def test_unmatched_composition_is_retained_without_entering_library(self):
        neutral = dict(self.adult, nsfw=False, nsfw_status='', nsfw_reason='', interest_ids=[])
        self.run_feed([self.standard, neutral])
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertTrue(report['complete'])
            self.assertTrue(report['verified_variants'])
            self.assertFalse(report['stored_complete'])
            self.assertEqual(report['matches'], {})
            self.assertEqual(report['stored_lots'], [])
            self.assertEqual(report['photo_ids'], list(range(6)))
            self.assertEqual([d['price'] for d in report['offers']], [21600, 32900])
            self.assertEqual(self.listings(c), [])
            self.assertIsNone(feed_composition.read(c, dict(self.post, photo_ids=[7])))
            self.assertIsNone(feed_composition.read(c, dict(self.post, text='Редакция')))

    def test_incomplete_replay_keeps_earlier_evidence_and_owner_choice(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            original = self.listings(c)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (original[0]['key'],))
        job = self.run_feed([], replay=True)
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertTrue(report['complete'])
            self.assertTrue(report['stored_complete'])
            self.assertFalse(report['last_attempt']['complete'])
            self.assertEqual(self.listings(c), original)
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0], 1)
            self.assertEqual(c.execute('SELECT sum(favorite) FROM editions').fetchone()[0], 1)
            self.assertFalse(job['rebuild_coverage_complete'])
            self.assertTrue(job['gaps'])

    def test_unverified_neighbour_is_not_promoted(self):
        other = dict(self.standard, character='Other', name='Other — Стандартная версия')
        self.run_feed([other, self.adult])
        with s.db(self.path) as c:
            self.assertEqual([d['price'] for d in self.listings(c)], [32900])
            report = feed_composition.read(c, self.post)
            self.assertFalse(report['complete'])
            self.assertFalse(report['verified_variants'])
            self.assertFalse(report['stored_complete'])

    def test_veto_after_response_prevents_sibling_materialization(self):
        def reply(*args):
            with s.db(self.path) as c:
                s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.standard), 'Запрет владельца')
            return dict(items=[self.standard, self.adult])
        self.invoke.side_effect = reply
        self.run_feed([])
        with s.db(self.path) as c:
            self.assertEqual([d['price'] for d in self.listings(c)], [32900])
            self.assertEqual(len(feed_composition.read(c, self.post)['offers']), 1)
            self.assertFalse(feed_composition.read(c, self.post)['verified_variants'])
            self.assertFalse(c.execute("SELECT 1 FROM notices WHERE status='Ожидает'").fetchone())

    def test_source_revision_change_during_extraction_discards_old_result(self):
        def reply(*args):
            with s.db(self.path) as c:
                feed_queue.enqueue(c, self.source, self.shop, [dict(self.post, text='Новая редакция')])
            return dict(items=[self.standard, self.adult])
        self.invoke.side_effect = reply
        self.run_feed([])
        with s.db(self.path) as c:
            self.assertEqual(self.listings(c), [])
            self.assertIsNone(feed_composition.read(c, self.post))
            self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key LIKE 'feed-composition:%'").fetchone())

    def test_explicit_age_conflict_never_anchors_a_family(self):
        self.run_feed([dict(self.adult, nsfw_reason='Персонаж 17 лет'), self.standard])
        with s.db(self.path) as c:
            self.assertEqual(self.listings(c), [])
            self.assertFalse(feed_composition.read(c, self.post)['verified_variants'])
            self.assertEqual(len(s.rows(c, 'nsfw_reviews')), 1)

    def mixed_post(self):
        self.post['text'] = """Предзаказ открыт
Производитель: Studio
Источник: Story
Масштаб: 1/6
Персонаж: Hero
Артикул: 54321
Высота: 46,5 см
Персонаж: Other
Артикул: 54322
Высота: 42 см
Цена за одну фигурку: 32 900 ₽
Депозит: 13 200 ₽"""
        hero = dict(self.adult, name='Hero', variant='', height_cm=46.5, evidence='Артикул 54321',
                    query_match=True, image='https://images.example/1', gallery_urls=['https://images.example/1'])
        other = dict(hero, name='Other', model_family='Other', character='Other', height_cm=42,
                     evidence='Артикул 54322', nsfw_status='review', nsfw_reason='Персонажу 17 лет')
        return hero, other

    def check_mixed_post(self):
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertFalse(report['complete'])
            self.assertTrue(report['category_restriction'])
            self.assertEqual([p['state'] for p in report['products']], ['matched', 'restricted'])
            self.assertEqual([offer['character'] for offer in report['offers']], ['Hero'])
            self.assertNotIn('Other', json.dumps(report))
            self.assertNotIn('54322', json.dumps(report))
            self.assertFalse(s.rows(c, 'nsfw_reviews'))
            self.assertFalse(c.execute("SELECT 1 FROM notices WHERE status!='База'").fetchone())
            self.assertFalse(c.execute("SELECT 1 FROM albums WHERE files!='[]'").fetchone())
            saved, = self.listings(c)
            self.assertEqual(saved['character'], 'Hero')
            self.assertEqual(saved['photo_scope'], 'shared')
            self.assertFalse(saved['gallery_urls'])
            self.assertFalse(saved['image'])
            context = feed_composition.review_context(c, self.url, source_fingerprint=digest(self.post['text']))
            self.assertEqual(context, dict(product_count=2, mixed_reason='multiple_products',
                                           price_scope='unit', restricted_count=1))
            self.assertEqual(feed_composition.review_context(c, self.url), context)
            self.assertIsNone(feed_composition.review_context(c, self.url, source_fingerprint='previous'))
            s.remember(c, feed_queue.latest_key(self.post), 'new revision')
            self.assertIsNone(feed_composition.review_context(c, self.url))

    def test_mixed_feed_restricts_age_before_reviews_and_preserves_the_price(self):
        hero, other = self.mixed_post()
        self.run_feed([other, hero])
        self.check_mixed_post()

    def test_mixed_initial_search_respects_owner_veto_before_reviews(self):
        hero, other = self.mixed_post()
        other['nsfw_reason'] = 'Требуется подтверждение'
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(other), 'Запрет владельца')
        self.run_single('interests', 'NSFW', [hero, other])
        self.check_mixed_post()

    def test_mixed_feed_keeps_boundaries_when_extractor_skips_one_item(self):
        hero, _ = self.mixed_post()
        self.run_feed([hero])
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertFalse(report['complete'])
            self.assertEqual([p['state'] for p in report['products']], ['matched', 'unresolved'])
            self.assertEqual(self.listings(c)[0]['photo_scope'], 'shared')
            self.assertFalse(feed_composition.reusable(c, self.post, [self.q]))
            self.assertFalse(c.execute("SELECT 1 FROM notices WHERE status!='База'").fetchone())

    def test_mixed_feed_preserves_the_restricted_boundary_on_partial_replay(self):
        hero, other = self.mixed_post()
        self.run_feed([hero, other])
        self.run_feed([hero], repeat=True)
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertEqual([p['state'] for p in report['products']], ['matched', 'restricted'])
            self.assertEqual(feed_composition.review_context(c, self.url)['restricted_count'], 1)
            self.assertEqual(len(self.listings(c)), 1)

    def test_rebuild_without_a_price_keeps_existing_single_offer_and_its_interest(self):
        hero, _ = self.mixed_post()
        self.run_feed([hero])
        with s.db(self.path) as c:
            original = self.listings(c)
            matches = list(c.execute('SELECT * FROM matches'))
            self.assertEqual(len(matches), 1)
        self.post = dict(self.post, text=self.post['text'].split('Цена за одну')[0])
        job = self.run_feed([], replay=True)
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertFalse(report['complete'])
            self.assertFalse(job['rebuild_coverage_complete'])
            self.assertEqual(self.listings(c), original)
            self.assertEqual(list(c.execute('SELECT * FROM matches')), matches)

    def test_mixed_verified_composition_survives_partial_replay(self):
        hero, other = self.mixed_post()
        other.update(nsfw=False, nsfw_status='', nsfw_reason='', interest_ids=[])
        self.run_feed([hero, other])
        with s.db(self.path) as c:
            self.assertTrue(feed_composition.read(c, self.post)['complete'])
            original = self.listings(c)
        self.run_feed([hero], repeat=True)
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertTrue(report['complete'])
            self.assertFalse(report['last_attempt']['complete'])
            self.assertEqual(len(report['offers']), 2)
            self.assertEqual(self.listings(c), original)

    def test_mixed_feed_does_not_leak_a_rejected_neighbour_through_another_offer(self):
        hero, other = self.mixed_post()
        self.post['text'] += '\nБонус за предзаказ: открытка Other'
        hero['evidence'] += '. Другой товар Other запрещён'
        self.run_feed([hero, other])
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertFalse(report['offers'])
            self.assertNotIn('Other', json.dumps(report))
            self.assertFalse(self.listings(c))

    def test_explicit_set_only_survives_as_a_single_seller_offer(self):
        hero, _ = self.mixed_post()
        self.post['text'] = self.post['text'].replace('за одну фигурку', 'за комплект')
        bundle = dict(hero, name='Парный набор', character='Hero и Other', variant='Парный набор',
                      height_cm=None, evidence='Артикул 54321 и артикул 54322')
        self.run_feed([bundle])
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertTrue(report['complete'])
            self.assertEqual(report['price_scope'], 'set')
            self.assertEqual([d['character'] for d in self.listings(c)], ['Hero и Other'])
            self.assertIsNone(feed_composition.review_context(c, self.url))

    def test_mass_sale_is_excluded_before_any_composition_or_matching(self):
        hero, _ = self.mixed_post()
        self.post['text'] = """Распродажа
Alice от Studio 1
Артикул: 12345
Bob от Studio 2
Артикул: 23456
Rose от Studio 3
Артикул: 34567
Цена за одну фигурку: 32 900 ₽"""
        self.run_feed([hero])
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            self.assertIsNone(feed_composition.read(c, self.post))
            self.assertIsNone(feed_composition.review_context(c, self.url))
            self.assertFalse(self.listings(c))

    def test_mixed_telegram_album_is_cached_once_for_source_attribution_only(self):
        hero, other = self.mixed_post()
        self.run_feed([hero, other])
        blobs = [b'\xff\xd8\xff\xe0image' + bytes([i]) + b'\xff\xd9' for i in range(6)]
        with patch.object(albums.tg, 'album', return_value=blobs) as fetch:
            self.assertTrue(albums.process(self.path))
            self.assertFalse(albums.process(self.path))
            fetch.assert_called_once_with(self.source, 1, expected_fingerprint=digest(self.post['text']))
        with s.db(self.path) as c:
            saved, = self.listings(c)
            files = feed_composition.source_album(c, self.url, source_fingerprint=digest(self.post['text']))
            self.assertEqual(files, [albums.cache(self.path.parent, blob) for blob in blobs])
            self.assertFalse(feed_composition.source_album(c, self.url, source_fingerprint='previous'))
            s.remember(c, review_media.key(saved), dict(files=files))
            self.assertFalse(review_media.cached_files(c, saved))
            self.assertFalse(review_media.original_files(c, saved, self.path.parent))
            self.assertIsNone(review_media.listing_cache_candidate(c, saved['lot']))
            self.assertFalse(c.execute("SELECT 1 FROM albums WHERE files!='[]' OR retry IS NOT NULL").fetchone())
            s.remember(c, feed_queue.latest_key(self.post), 'new revision')
            self.assertFalse(feed_composition.source_album(c, self.url, source_fingerprint=digest(self.post['text'])))
        self.assertEqual(albums.for_delivery(self.path, saved['lot']), [])

    def test_mixed_telegram_album_cannot_bind_after_concurrent_revision_change(self):
        hero, other = self.mixed_post()
        self.run_feed([hero, other])

        def changed(*args, **kwargs):
            with s.db(self.path) as c:
                s.remember(c, feed_queue.latest_key(self.post), 'new revision')
            return [b'\xff\xd8\xff\xe0image' + bytes([i]) + b'\xff\xd9' for i in range(6)]

        with patch.object(albums.tg, 'album', side_effect=changed):
            self.assertTrue(albums.process(self.path))
            self.assertFalse(albums.process(self.path))
        with s.db(self.path) as c:
            self.assertFalse(c.execute("SELECT 1 FROM albums WHERE files!='[]'").fetchone())
            self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key LIKE 'feed-composition-media:%'").fetchone())

    def test_mixed_telegram_album_rechecks_photo_ids_even_if_the_caption_did_not_change(self):
        hero, other = self.mixed_post()
        self.run_feed([hero, other])
        edited = dict(self.post, photo_ids=list(range(10, 16)))
        old_blobs = [b'\xff\xd8\xff\xe0old' + bytes([i]) + b'\xff\xd9' for i in range(6)]
        new_blobs = [b'\xff\xd8\xff\xe0new' + bytes([i]) + b'\xff\xd9' for i in range(6)]

        def changed(*args, **kwargs):
            with s.db(self.path) as c:
                original = self.listings(c)
                s.remember(c, feed_queue.latest_key(edited), worker.discovery.fingerprint(edited))
                feed_composition.stage(c, edited, [hero, other], [self.q])
                self.assertEqual(self.listings(c), original)
            return old_blobs

        with patch.object(albums.tg, 'album', side_effect=changed) as fetch:
            self.assertTrue(albums.process(self.path))
            with s.db(self.path) as c:
                self.assertFalse(feed_composition.source_album(c, self.url, source_fingerprint=digest(edited['text'])))
                self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key LIKE 'feed-composition-media:%'").fetchone())
            fetch.side_effect = None
            fetch.return_value = new_blobs
            self.assertTrue(albums.process(self.path))
            self.assertFalse(albums.process(self.path))
            self.assertEqual(fetch.call_count, 2)
        with s.db(self.path) as c:
            files = feed_composition.source_album(c, self.url, source_fingerprint=digest(edited['text']))
            self.assertEqual(files, [albums.cache(self.path.parent, blob) for blob in new_blobs])

    def test_mixed_reimport_keeps_historical_album_but_blocks_unconfirmed_delivery(self):
        hero, other = self.mixed_post()
        blobs = [b'\xff\xd8\xff\xe0old' + bytes([i]) + b'\xff\xd9' for i in range(6)]
        files = [albums.cache(self.path.parent, blob) for blob in blobs]
        saved = Item.model_validate(dict(hero, source_url=self.source, source_fingerprint=digest(self.post['text']),
                                         source_photo_count=6, shop_id=self.shop['id'])).normalized()
        with s.db(self.path) as c:
            s.store_item(c, saved)
            albums.attach(c, saved['lot'], files)
        self.assertEqual(albums.for_delivery(self.path, saved['lot']), blobs)
        self.run_feed([hero, other])
        self.assertFalse(albums.for_delivery(self.path, saved['lot'], include_promotional=True))
        with s.db(self.path) as c:
            self.assertEqual(json.loads(c.execute('SELECT files FROM albums WHERE lot=?', (saved['lot'],)).fetchone()[0]),
                             files)

    def mixed_vk_post(self):
        hero, other = self.mixed_post()
        self.source = 'https://vk.ru/example_shop'
        self.url = 'https://vk.ru/wall-123_42'
        self.post.pop('photo_ids')
        self.post.update(url=self.url, source=self.source, origin='browser-visible', observed=now(),
                         images=['https://sun1.userapi.com/one.jpg', 'https://sun1.userapi.com/two.jpg'])
        self.shop.update(sources=[dict(url=self.source, role='Все данные')])
        with s.db(self.path) as c:
            s.save(c, 'shops', self.shop)
        blobs = [b'\xff\xd8\xff\xe0image1\xff\xd9', b'\xff\xd8\xff\xe0image2\xff\xd9']
        with patch.object(worker.vk_bridge, 'album', return_value=blobs) as fetch:
            self.run_feed([dict(hero, url=self.url), dict(other, url=self.url)])
            self.assertFalse(review_media.process_listing_vk(self.path))
            fetch.assert_called_once()
        return hero, other, blobs

    def check_mixed_vk_change(self, selection):
        self.mixed_vk_post()
        fingerprint = digest(self.post['text'])
        with s.db(self.path) as c:
            vk_dataset.enrich_observation(c, self.post)
            files = feed_composition.source_album(c, self.url, source_fingerprint=fingerprint)
            self.assertEqual(len(files), 2)
            vk_dataset.enrich_observation(c, dict(self.post, images=self.post['images'][selection]))
            self.assertFalse(feed_composition.source_album(c, self.url, source_fingerprint=fingerprint))
            self.assertFalse(self.listings(c)[0]['gallery_urls'])

    def test_mixed_vk_observation_rechecks_order_before_merging(self):
        self.check_mixed_vk_change(slice(None, None, -1))

    def test_mixed_vk_observation_rechecks_missing_frames_before_merging(self):
        self.check_mixed_vk_change(slice(1))

    def test_mixed_vk_gallery_only_enters_the_source_attribution_cache(self):
        hero, other, blobs = self.mixed_vk_post()
        with s.db(self.path) as c:
            saved, = self.listings(c)
            self.assertFalse(saved['image'])
            self.assertFalse(saved['gallery_urls'])
            self.assertFalse(c.execute("SELECT 1 FROM albums WHERE files!='[]'").fetchone())
            files = feed_composition.source_album(c, self.url, source_fingerprint=digest(self.post['text']))
            self.assertEqual(files, [albums.cache(self.path.parent, blob) for blob in blobs])
            s.remember(c, 'photo-assignment:' + saved['lot'], [files[0]])
            albums.attach(c, saved['lot'], [files[0]])
            vk_dataset.enrich_observation(c, dict(self.post, images=self.post['images'] +
                                                 ['https://sun1.userapi.com/third.jpg']))
            self.assertFalse(feed_composition.source_album(c, self.url, source_fingerprint=digest(self.post['text'])))
            self.assertFalse(self.listings(c)[0]['gallery_urls'])
            self.assertEqual(s.meta(c, 'photo-assignment:' + saved['lot']), [files[0]])
            self.assertEqual(json.loads(c.execute('SELECT files FROM albums').fetchone()[0]), [files[0]])
        with patch.object(worker.vk_bridge, 'album', return_value=blobs):
            self.run_feed([dict(hero, url=self.url), dict(other, url=self.url)], repeat=True)
        with s.db(self.path) as c:
            self.assertFalse(self.listings(c)[0]['gallery_urls'])
            self.assertEqual(s.meta(c, 'photo-assignment:' + saved['lot']), [files[0]])
            self.assertEqual(json.loads(c.execute('SELECT files FROM albums').fetchone()[0]), [files[0]])

    def test_partial_result_does_not_bind_an_inbox_repost_automatically(self):
        with s.db(self.path) as c:
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(1,'1',?,'Ожидает')", (self.url,))
        self.run_feed([dict(self.adult, model_family='')])
        with s.db(self.path) as c:
            self.assertFalse(feed_composition.read(c, self.post)['complete'])
            self.assertEqual(c.execute('SELECT edition FROM forum_inbox').fetchone()[0], '')
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())

    def test_approved_owner_family_exclusion_blocks_companion_and_new_alert(self):
        self.run_feed([dict(self.adult, model_family='')])
        with s.db(self.path) as c:
            family = c.execute('SELECT family FROM family_members').fetchone()[0]
            s.remember(c, 'family-category-owner:' + family, dict(category='excluded'))
        self.run_feed([self.adult, self.standard], replay=True)
        with s.db(self.path) as c:
            self.assertEqual(len(self.listings(c)), 1)
            self.assertFalse(c.execute("SELECT 1 FROM notices WHERE status='Ожидает'").fetchone())

    def test_partial_price_change_does_not_overwrite_a_verified_row(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            old = self.listings(c)
        self.run_feed([dict(self.adult, price=31000)], replay=True)
        with s.db(self.path) as c:
            self.assertEqual(self.listings(c), old)
            self.assertTrue(feed_composition.read(c, self.post)['stored_complete'])

    def test_actual_storage_is_rechecked_at_read_time(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertTrue(report['stored_complete'])
            self.assertEqual(len(report['stored_lots']), 2)
            self.assertEqual(len(report['matches'][str(self.q['id'])]), 1)
            item = next(d for d in self.listings(c) if not d['nsfw'])
            self.simulate_legacy_conflict(c, item, deposit=10000)
            self.assertFalse(feed_composition.read(c, self.post)['stored_complete'])
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.standard), 'Запрет')
            self.assertIsNone(feed_composition.read(c, self.post))

    def test_explicit_review_is_not_silently_converted_to_a_safe_companion(self):
        self.run_feed([self.adult, dict(self.standard, nsfw_status='review', nsfw_reason='Нужна проверка')])
        with s.db(self.path) as c:
            self.assertEqual([d['price'] for d in self.listings(c)], [32900])
            self.assertEqual(len(s.rows(c, 'nsfw_reviews')), 1)
            self.assertFalse(feed_composition.read(c, self.post)['stored_complete'])

    def test_seller_scope_is_checked_again_when_reading(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            s.save(c, 'shops', dict(self.shop, sources=[dict(url=self.source, role='Отзывы')]))
            self.assertIsNone(feed_composition.read(c, self.post))

    def test_confirmed_replay_reuses_current_materialization(self):
        self.run_feed([self.adult])
        with s.db(self.path) as c:
            before = self.listings(c)
            alerts = c.execute('SELECT count(*) FROM notices').fetchone()[0]
        job = self.run_feed([self.adult], repeat=True)
        self.invoke.assert_called_once()
        self.assertEqual(job['state'], 'Готово')
        with s.db(self.path) as c:
            self.assertEqual(self.listings(c), before)
            self.assertEqual(c.execute('SELECT count(*) FROM notices').fetchone()[0], alerts)
            self.assertFalse(s.rows(c, 'nsfw_reviews'))

    def test_prior_seller_is_returned_for_review_without_joining_or_notifying(self):
        old_post = dict(self.post, text=self.post['text'].replace(DLC, '') + '\nВысота: 35 см')
        self.post = old_post
        self.run_feed([dict(self.standard, height_cm=35)])
        with s.db(self.path) as c:
            self.assertFalse(self.listings(c))
            self.assertTrue(feed_composition.read(c, self.post)['complete'])
            self.source = 'https://t.me/other_shop'
            self.url = self.source + '/2'
            self.shop = dict(name='Other', sources=[dict(url=self.source, role='Все данные')])
            self.shop['id'] = s.save(c, 'shops', self.shop)
        self.post = dict(old_post, source=self.source, url=self.url, text=old_post['text'].replace(STANDARD, DLC))
        self.run_feed([dict(self.adult, url=self.url, vendor='Other', height_cm=35)])
        with s.db(self.path) as c:
            report = feed_composition.read(c, self.post)
            self.assertEqual([d['url'] for d in report['related']], [old_post['url']])
            self.assertEqual([d['price'] for d in self.listings(c)], [32900])
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0], 1)
            s.remember(c, feed_queue.latest_key(old_post), 'new')
            self.assertEqual(feed_composition.read(c, self.post)['related'], [])

    def test_new_price_revision_updates_existing_companion_and_preserves_choice(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            old = next(d for d in self.listings(c) if not d['nsfw'])
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (old['key'],))
        previous = self.post
        self.post = dict(previous, text=previous['text'].replace('21 600', '22 600'))
        self.run_feed([dict(self.standard, price=22600), self.adult])
        with s.db(self.path) as c:
            current = next(d for d in self.listings(c) if not d['nsfw'])
            self.assertEqual(current['price'], 22600)
            self.assertEqual(current['lot'], old['lot'])
            self.assertTrue(feed_composition.read(c, self.post)['stored_complete'])
            self.assertIsNone(feed_composition.read(c, previous))
            self.assertEqual(c.execute('SELECT sum(favorite) FROM editions').fetchone()[0], 1)
            self.assertEqual(len(self.listings(c)), 2)

    def test_existing_age_conflict_and_manual_split_block_reuse(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            old = next(d for d in self.listings(c) if not d['nsfw'])
            c.execute('UPDATE family_members SET manual=1 WHERE edition=?', (old['key'],))
            self.assertFalse(feed_composition.reusable(c, self.post, [self.q]))
            self.simulate_legacy_conflict(c, old, nsfw_status='review', nsfw_reason='Имя относится к персонажу 16 лет')
            self.assertFalse(feed_composition.read(c, self.post)['stored_complete'])

    def test_no_extra_synthetic_row_from_excluded_offer(self):
        self.run_feed([dict(self.adult, nsfw_status='excluded', nsfw=False)])
        with s.db(self.path) as c:
            self.assertFalse(self.listings(c))
            report = feed_composition.read(c, self.post)
            self.assertEqual(report['offers'], [])
            self.assertFalse(report['verified_variants'])

    def test_invalid_row_cannot_poison_a_good_post_in_the_same_batch(self):
        other = dict(self.post, url=self.source + '/3')
        with s.db(self.path) as c:
            job = feed_queue.enqueue(c, self.source, self.shop, [self.post, other])[0]
        self.invoke.return_value = dict(items=[dict(self.adult, height_cm=5000),
                                               dict(self.adult, url=other['url'])])
        worker.run_shared_feed(self.path, job, [self.shop])
        with s.db(self.path) as c:
            self.assertEqual([d['url'] for d in self.listings(c)], [other['url'], other['url']])
            self.assertIsNone(feed_composition.read(c, self.post))
            self.assertTrue(feed_composition.read(c, other)['stored_complete'])

    def test_source_owner_exclusion_blocks_new_adult_alert_and_all_companions(self):
        with s.db(self.path) as c:
            s.remember(c, 'shared-gallery-owner:' + s.digest(self.url),
                       dict(category='excluded', grouping='variants'))
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            self.assertFalse(self.listings(c))
            self.assertIsNone(feed_composition.read(c, self.post))
            self.assertFalse(c.execute('SELECT 1 FROM notices').fetchone())

    def test_explicit_age_conflict_in_the_listing_itself_disables_enrollment(self):
        self.post = dict(self.post, text=self.post['text'] + '\nВозраст персонажа: 16 лет')
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            self.assertFalse(self.listings(c))
            self.assertFalse(c.execute('SELECT 1 FROM notices').fetchone())

    def test_changed_gallery_is_not_a_confirmed_snapshot(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            item = next(d for d in self.listings(c) if not d['nsfw'])
            s.store_item(c, dict(item, source_photo_count=1))
            self.assertFalse(feed_composition.read(c, self.post)['stored_complete'])

    def run_single(self, kind, query_kind, items, mode='initial'):
        query = dict(Settings(query='Особый стиль', kind=query_kind, web=False).model_dump(),
                     revision='single', results=[], nsfw_confirmed_only=query_kind == 'NSFW')
        with s.db(self.path) as c:
            query['id'] = s.save(c, kind, query)
            s.enqueue(c, kind, query['id'], mode)
        self.invoke.return_value = dict(items=items)
        with patch.object(worker, 'config', return_value=dict(telegram=True, codex=True)), \
             patch.object(worker.discovery, 'collect', return_value=([self.post], {}, [])), \
             patch.object(worker.vk_bridge, 'enabled', return_value=False):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            return s.get(c, kind, query['id'])

    def test_single_query_fallback_requires_its_own_match_flag(self):
        other = dict(self.standard, character='Other', name='Other', query_match=False)
        found = dict(self.adult, query_match=True, nsfw=False, nsfw_status='', nsfw_reason='')
        query = self.run_single('searches', 'Тема', [other, found])
        self.assertEqual([item['character'] for item in query['results']], ['Hero'])
        self.assertNotIn('Только подходящие модели', self.invoke.call_args.args[3]['mode'])
        with s.db(self.path) as c:
            self.assertEqual(len(feed_composition.read(c, self.post)['offers']), 2)
            self.assertFalse(self.listings(c))

    def test_initial_and_refresh_preserve_a_verified_sibling_for_nsfw(self):
        for mode in ('initial', 'refresh'):
            self.run_single('interests', 'NSFW', [dict(self.adult, query_match=True),
                                                 dict(self.standard, query_match=False)], mode)
            with s.db(self.path) as c:
                self.assertEqual({d['price'] for d in self.listings(c)}, {21600, 32900})
                self.assertTrue(feed_composition.read(c, self.post)['stored_complete'])

    def test_edited_caption_with_partial_price_does_not_overwrite_previous_sale(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            old = self.listings(c)
            notices = list(c.execute('SELECT lot,status FROM notices'))
        self.post = dict(self.post, text=self.post['text'] + '\nДоставка уточняется')
        self.run_feed([dict(self.adult, price=31000)])
        with s.db(self.path) as c:
            self.assertEqual(self.listings(c), old)
            self.assertEqual(list(c.execute('SELECT lot,status FROM notices')), notices)
            self.assertFalse(feed_composition.read(c, self.post)['complete'])

    def test_character_interest_cannot_enroll_a_prohibited_seed_or_its_recovery(self):
        with s.db(self.path) as c:
            self.q.update(kind='Персонаж', query='Hero', nsfw_confirmed_only=False)
            s.save(c, 'interests', self.q)
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.adult), 'Запрещено')
        self.run_feed([self.adult])
        with s.db(self.path) as c:
            self.assertEqual(self.listings(c), [])
            self.assertFalse(c.execute('SELECT 1 FROM matches').fetchone())
            self.assertEqual(feed_composition.read(c, self.post)['offers'], [])

    def test_owner_confirmed_ordinary_row_survives_even_with_a_banned_neighbour(self):
        with s.db(self.path) as c:
            hero = dict(Settings(query='Hero', kind='Персонаж').model_dump(), revision='hero')
            hero['id'] = s.save(c, 'interests', hero)
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.adult), 'Запрещено')
            s.remember(c, 'nsfw:feedback:' + nsfw_policy.identity(self.standard),
                       dict(decision='excluded', reason='Обычная версия'))
        self.run_feed([self.adult, self.standard])
        with s.db(self.path) as c:
            self.assertEqual([d['price'] for d in self.listings(c)], [21600])
            self.assertEqual([r[0] for r in c.execute('SELECT interest FROM matches')], [hero['id']])

    def test_semantic_fallback_requires_explicit_true_even_if_the_field_is_absent(self):
        query = self.run_single('interests', 'Стиль', [self.standard, dict(self.adult, query_match=True)])
        with s.db(self.path) as c:
            self.assertEqual([d['price'] for d in self.listings(c)], [32900])
            self.assertEqual([r[0] for r in c.execute('SELECT interest FROM matches')], [query['id']])

    def test_related_access_is_current_and_visible_to_job_report(self):
        old_post = dict(self.post, text=self.post['text'].replace(DLC, '') + '\nВысота: 35 см')
        self.post = old_post
        self.run_feed([dict(self.standard, height_cm=35)])
        with s.db(self.path) as c:
            self.source = 'https://t.me/other_shop'
            self.url = self.source + '/2'
            self.shop = dict(name='Other', sources=[dict(url=self.source, role='Все данные')])
            self.shop['id'] = s.save(c, 'shops', self.shop)
        self.post = dict(old_post, source=self.source, url=self.url, text=old_post['text'].replace(STANDARD, DLC))
        job = self.run_feed([dict(self.adult, url=self.url, vendor='Other', height_cm=35)])
        self.assertEqual(job['decisions'][0]['related_count'], 1)
        with s.db(self.path) as c:
            keys = job['decisions'][0]['related_keys']
            self.assertEqual(len(keys), 1)
            self.assertEqual(s.meta(c, keys[0])['url'], old_post['url'])
            self.assertEqual(feed_composition.read(c, self.post)['related_keys'], keys)
            self.assertEqual([d['url'] for d in feed_composition.related(c, self.post)], [old_post['url']])
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.standard), 'Запрет')
            self.assertEqual(feed_composition.related(c, self.post), [])
            self.assertEqual(feed_composition.read(c, self.post)['related_keys'], [])

    def test_saved_family_projects_both_offers_in_nsfw_search_without_relabeling(self):
        self.run_feed([self.standard, self.adult])
        result = self.run_single('searches', 'NSFW', [dict(self.adult, query_match=True),
                                                    dict(self.standard, query_match=False)])
        self.assertEqual({d['price'] for d in result['results']}, {21600, 32900})
        self.assertFalse(next(d for d in result['results'] if d['price'] == 21600)['nsfw'])
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0], 1)

    def test_unknown_caption_in_rebuild_does_not_archive_previous_variants(self):
        self.run_feed([self.standard, self.adult])
        with s.db(self.path) as c:
            original = self.listings(c)
            matches = list(c.execute('SELECT * FROM matches'))
            notices = list(c.execute('SELECT * FROM notices'))
        caption = 'Hero. Предзаказ открыт. Подробности у продавца.'
        for text, items, complete in (
                (caption, [self.standard], None),
                (caption + ' Уточнение.', [], None),
                ('Спецверсия\nПолная стоимость: 21 600 ₽', [], False)):
            with self.subTest(text=text, items=items):
                self.post = dict(self.post, text=text)
                job = self.run_feed(items, replay=True)
                with s.db(self.path) as c:
                    self.assertEqual(self.listings(c), original)
                    self.assertEqual(list(c.execute('SELECT * FROM matches')), matches)
                    self.assertEqual(list(c.execute('SELECT * FROM notices')), notices)
                    report = feed_composition.read(c, self.post)
                    self.assertIs(report['complete'], complete)
                    if complete is False:
                        self.assertEqual(report['blocks'][0]['status'], 'ambiguous')
                    self.assertFalse(job['rebuild_coverage_complete'])

    def test_query_refresh_removes_vetoed_unsaved_adult_result(self):
        self.post = dict(self.post, text=self.post['text'].replace(STANDARD, ''))
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:feedback:' + nsfw_policy.identity(self.adult),
                       dict(decision='adult', reason='Подтверждённая версия'))
        with patch.object(worker.local_extract, 'extract', return_value=(None, '')):
            search = self.run_single('searches', 'NSFW', [dict(self.adult, query_match=True)])
        self.assertEqual(len(search['results']), 1)
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.adult), 'Запрет')
            s.enqueue(c, 'searches', search['id'], 'refresh')
        self.invoke.return_value = dict(items=[])
        with patch.object(worker, 'config', return_value=dict(telegram=False, codex=True)), \
             patch.object(worker.vk_bridge, 'enabled', return_value=False):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertEqual(s.get(c, 'searches', search['id'])['results'], [])

    def test_query_refresh_retains_owner_confirmed_ordinary_unsaved_result(self):
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:feedback:' + nsfw_policy.identity(self.standard),
                       dict(decision='excluded', reason='Обычная версия'))
            q = dict(Settings(query='Hero', kind='Персонаж', web=False).model_dump(),
                     sfw_only=True, results=[], revision='ordinary')
            q['id'] = s.save(c, 'searches', q)
            s.enqueue(c, 'searches', q['id'], 'refresh')
        self.invoke.return_value = dict(items=[dict(self.standard, query_match=True)])
        self.post = dict(self.post, text=self.post['text'].replace(DLC, ''))
        with patch.object(worker, 'config', return_value=dict(telegram=True, codex=True)), \
             patch.object(worker.local_extract, 'extract', return_value=(None, '')), \
             patch.object(worker.discovery, 'collect', return_value=([self.post], {}, [])), \
             patch.object(worker.vk_bridge, 'enabled', return_value=False):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertEqual([d['price'] for d in s.get(c, 'searches', q['id'])['results']], [21600])
            self.assertFalse(self.listings(c))
