import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import albums
import catalog_bridge
import comparisons
import identity_merge
import public_media
import review_media
import storage as s
from domain import Item, Settings, digest


class RepostMediaTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'db.sqlite'
        self.enterContext(patch.dict(os.environ, FIGURES_HUB_HOME=str(self.path.parent / 'config')))
        s.setup(self.path)
        self.tg = 'https://t.me/example_shop'
        self.vk = 'https://vk.ru/example_shop'
        with s.db(self.path) as c:
            s.save(c, 'shops', dict(name='Shop', sources=[
                dict(url=url, role='Все товары') for url in (self.tg, self.vk, catalog_bridge.YUME)
            ]))
            self.interest = s.save(c, 'interests', Settings(query='Mira').model_dump())

    def listing(self, c, number, url, priority, **fields):
        item = Item(name=f'Figure {number}', character=f'Hero {number}', franchise='Story',
                    maker='Studio', vendor='Shop', price=1500, url=url,
                    source_fingerprint=digest(url), **fields).normalized()
        s.store_item(c, item)
        if priority < 2:
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (item['key'],))
        if priority == 0:
            c.execute('INSERT INTO forum_inbox(id,album,url,state,edition) VALUES(?,?,?,?,?)',
                      (number, str(number), url, 'Добавлено', item['key']))
        if priority == 2:
            c.execute('INSERT INTO matches VALUES(?,?,?)', (self.interest, item['lot'], 100))
        return item

    def test_album_priority_before_limit_preserves_retry_and_ties(self):
        with s.db(self.path) as c:
            for number, priority in enumerate((3, 2, 1, 0, 0, 0), 1):
                item = self.listing(c, number, f'{self.tg}/{number}', priority)
                c.execute('UPDATE albums SET retry=? WHERE lot=?',
                          (1e12 if number == 6 else 0, item['lot']))
        with patch.object(albums.tg, 'album', return_value=[]) as fetch:
            for _ in range(5):
                self.assertTrue(albums.process(self.path))
            self.assertFalse(albums.process(self.path))
        self.assertEqual([call.args[1] for call in fetch.call_args_list], [4, 5, 3, 2, 1])

    def test_empty_polls_do_not_read_priorities(self):
        with s.db(self.path) as c:
            s.save(c, 'interests', Settings(query='NSFW', kind='NSFW').model_dump())
        with patch('review_priority.ranks') as ranks:
            self.assertFalse(albums.process(self.path))
            self.assertFalse(comparisons.process(self.path))
            self.assertFalse(review_media.process(self.path, 'telegram'))
            self.assertFalse(review_media.process_listing_vk(self.path))
            self.assertFalse(public_media.hydrate_one(self.path))
            self.assertFalse(catalog_bridge.hydrate_one(self.path))
            self.assertFalse(catalog_bridge.cache_gallery_one(self.path))
            ranks.assert_not_called()

    def test_pending_url_outranks_empty_gallery_but_respects_pause_and_retry(self):
        with s.db(self.path) as c:
            interest = Settings(query='NSFW', kind='NSFW').model_dump()
            interest['id'] = s.save(c, 'interests', interest)
            offers = []
            for number in (1, 2):
                url = f'{self.tg}/{number}'
                offer = Item(name=f'Figure {number}', url=url, source_fingerprint=digest(url),
                             source_photo_count=2, nsfw_status='review').model_dump()
                s.save(c, 'nsfw_reviews', dict(state='pending', item=offer))
                offers.append(offer)
            first, forwarded = offers
            c.execute('INSERT INTO forum_inbox(id,album,url,state) VALUES(?,?,?,?)',
                      (2, '2', forwarded['url'], 'Нужна проверка'))
            s.remember(c, review_media.key(forwarded), dict(files=['partial.jpg']))
            with patch.object(albums, 'usable', return_value=True):
                self.assertEqual(review_media.next_offer(c, self.path.parent, 'telegram'), forwarded)
                c.execute('UPDATE forum_inbox SET dismissed=1')
                self.assertEqual(review_media.next_offer(c, self.path.parent, 'telegram'), first)
                c.execute('UPDATE forum_inbox SET dismissed=0')
                s.remember(c, review_media.key(forwarded), dict(retry=1e12))
                self.assertEqual(review_media.next_offer(c, self.path.parent, 'telegram'), first)
                s.save(c, 'interests', dict(interest, paused=True))
                self.assertIsNone(review_media.next_offer(c, self.path.parent, 'telegram'))

    def test_vk_priority_keeps_source_eligibility(self):
        with s.db(self.path) as c:
            for number, priority in enumerate((2, 1, 0, 0), 1):
                self.listing(c, number, f'https://vk.ru/wall-123_{number}', priority,
                             source_url=self.vk if number != 3 else 'https://vk.ru/other',
                             gallery_urls=[f'https://sun1.userapi.com/{number}.jpg'])
        with patch.object(review_media, '_download', return_value=[]) as download:
            self.assertTrue(review_media.process_listing_vk(self.path))
        self.assertEqual(download.call_args.args[2]['url'], 'https://vk.ru/wall-123_4')

    def test_public_gallery_before_newer_listing(self):
        with s.db(self.path) as c:
            first = self.listing(c, 1, 'https://www.goodsmile.com/1', 0)
            self.listing(c, 2, 'https://www.goodsmile.com/2', 1)
        with patch.object(public_media, 'recover') as recover:
            self.assertTrue(public_media.hydrate_one(self.path))
        self.assertEqual(recover.call_args.args[1], first['lot'])

    def test_catalog_priority_before_recency_and_match(self):
        with s.db(self.path) as c:
            for number, priority in enumerate((0, 2, 1), 1):
                url = f'{catalog_bridge.YUME}/catalog/{number}/'
                self.listing(c, number, url, priority,
                             gallery_urls=[f'{catalog_bridge.YUME}/{number}.jpg'])
        with patch.object(catalog_bridge, 'photos', return_value=[]) as photos:
            self.assertTrue(catalog_bridge.hydrate_one(self.path))
        photos.assert_called_once_with(f'{catalog_bridge.YUME}/catalog/1/')
        with patch.object(public_media, 'fetch', side_effect=ValueError) as fetch:
            self.assertTrue(catalog_bridge.cache_gallery_one(self.path))
        self.assertEqual(fetch.call_args.args[0], f'{catalog_bridge.YUME}/1.jpg')

    def test_comparison_prefers_repost_over_earlier_favorite(self):
        with s.db(self.path) as c:
            for number, priority in enumerate((1, 0), 1):
                item = self.listing(c, number, f'{self.tg}/{number}', priority)
                s.remember(c, comparisons.PREFIX + item['key'],
                           dict(queued=f'2026-01-0{number}', pending=[self.tg]))
        with patch.object(comparisons.tg, 'reader_enabled', return_value=False), \
                patch.object(comparisons, 'record') as record:
            comparisons.process(self.path)
        self.assertEqual(record.call_args.args[1], item['key'])

    def test_duplicate_sweep_prioritizes_either_side_of_eligible_pair(self):
        with s.db(self.path) as c:
            keys = [self.listing(c, i, f'{self.tg}/{i}', 3)['key'] for i in range(1, 5)]
            families = sorted((r['family'], r['edition']) for r in c.execute('SELECT * FROM family_members'))
            pairs = [(families[i][1], families[i+1][1]) for i in (0, 2)]
            forwarded = pairs[1][1]
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (forwarded,))
            c.execute('INSERT INTO forum_inbox(id,album,url,state,edition) VALUES(?,?,?,?,?)',
                      (10, '10', f'{self.tg}/{1+keys.index(forwarded)}', 'Добавлено', forwarded))
        evidence = [dict(left=a, right=b, strong=True) for a, b in pairs]
        with patch.object(identity_merge, 'candidates', return_value=evidence), \
                patch('duplicate_review_learning.load') as model, \
                patch.object(identity_merge, 'merge') as merge:
            model.return_value.automatic.return_value = True
            self.assertTrue(identity_merge._admitted_sweep(self.path))
        self.assertEqual(merge.call_args.args[1], set(pairs[1]))
