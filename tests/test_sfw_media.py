"""Separate releases with incompatible categories on one shared source album."""
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import albums
import forum
import notifications
import storage as s
from app import PhotoAssignment, create_app
from domain import Item, Settings, now


class OrdinaryMediaTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / 'practice.sqlite'
        s.setup(self.path)
        self.enterContext(patch('app.config', return_value={}))
        routes = create_app(self.folder, background=False).routes
        self.state = next(r.endpoint for r in routes if getattr(r, 'path', None) == '/api/state')
        self.assign = next(r.endpoint for r in routes if getattr(r, 'path', None) == '/api/listing/photos')
        self.url = 'https://t.me/example/75'
        self.a, self.b = [self.photo(color) for color in ('red', 'blue')]
        with s.db(self.path) as c:
            self.standard = self.offer(c, 'Hero', 'excluded')
            self.dlc = self.offer(c, 'Other', 'adult')
            self.q = dict(Settings(query='Hero', kind='Персонаж', notify=True).model_dump(),
                          sfw_only=True, revision='test', paused=False)
            self.q['id'] = s.save(c, 'interests', self.q)
            s.remember_interest(c, self.q, self.standard, 100, live=True, local=True)
            s.save(c, 'searches', dict(self.q, id=0, results=[dict(self.standard, rank=100,
                   photos=['/api/media/'+self.a, '/api/media/'+self.b])]))
            for d, name in ((self.standard, self.a), (self.dlc, self.b)):
                albums.attach(c, d['lot'], [self.a, self.b])
                s.remember(c, 'photo-assignment:' + d['lot'], ['/api/media/' + name])

    def photo(self, color):
        data = BytesIO()
        Image.new('RGB', (120, 120), color).save(data, format='PNG')
        return albums.cache(self.folder, data.getvalue())

    def offer(self, c, name, status):
        d = Item(name=name, character=name, maker='Studio', franchise='Story', model_family=name,
                 price=15000, status='stock', date=now()[:10], url=self.url, photo_scope='shared',
                 nsfw=status=='adult', nsfw_status=status, nsfw_reason='Подтверждено').normalized()
        s.store_item(c, d)
        return d

    def test_visible_search_and_interest_only_use_assigned_media(self):
        state = self.state(demo=True)
        result = state['searches'][0]['results'][0]
        self.assertEqual(result['photos'], ['/api/media/'+self.a])
        self.assertNotIn(self.b, json.dumps(result))
        self.assertEqual(state['sfwMedia'], {self.standard['lot']: ['/api/media/'+self.a]})
        library = next(d for g in state['library'] for d in g['offers'] if d['lot']==self.standard['lot'])
        self.assertEqual(library['shared_photos'], ['/api/media/'+self.a, '/api/media/'+self.b])

    def test_delivery_never_falls_back_to_whole_album(self):
        with s.db(self.path) as c:
            notice = c.execute('SELECT * FROM notices').fetchone()
            item, q, error = notifications._current(c, notice)
            self.assertIsNone(error)
            route, entries = next((key, entries) for key, entries in forum.inventory(c)[1].items()
                                  if key[0].startswith('character:'))
        with (patch.object(notifications.tg, 'reader_enabled', return_value=True),
              patch.object(notifications.tg, 'album', return_value=[albums.cached(self.folder, self.a),
                                                                      albums.cached(self.folder, self.b)]) as download):
            pictures = notifications._media(self.path, item, 'https://t.me/example')
            download.assert_not_called()
        expected = [albums.telegram_photo(albums.cached(self.folder, self.a))]
        self.assertEqual(pictures, expected)
        self.assertEqual(forum._cached_media(self.path, entries), expected)
        with s.db(self.path) as c:
            s.remember(c, 'photo-assignment:'+self.standard['lot'], [])
        with patch.object(notifications, '_media') as fallback:
            self.assertEqual(forum._cached_media(self.path, entries), [])
            fallback.assert_not_called()

    def test_changed_album_invalidates_owner_binding_in_search_library_and_delivery(self):
        before = self.state(demo=True)
        lot = self.standard['lot']
        offer = next(d for g in before['library'] for d in g['offers'] if d['lot']==lot)
        self.assign(PhotoAssignment(lot=lot, version=offer['album_version'], positions=[1]), demo=True)
        with s.db(self.path) as c:
            notice = c.execute('SELECT * FROM notices').fetchone()
            selected, _, _ = notifications._current(c, notice)
            albums.attach(c, lot, [self.a, self.b, self.photo('green')])
        state = self.state(demo=True)
        self.assertEqual(state['sfwMedia'][lot], [])
        self.assertEqual(state['searches'][0]['results'][0]['photos'], [])
        with self.assertRaises(notifications.tg.TelegramError):
            notifications._media(self.path, selected, 'https://t.me/example')

    def test_overlapping_or_incomplete_assignments_cannot_expose_the_other_release(self):
        lot = self.standard['lot']
        for selection in ([], ['/api/media/'+self.b], ['/api/media/'+self.a, '/api/media/missing.jpg']):
            with self.subTest(selection=selection):
                with s.db(self.path) as c:
                    s.remember(c, 'photo-assignment:'+lot, selection)
                state = self.state(demo=True)
                self.assertEqual(state['sfwMedia'][lot], [])
                self.assertEqual(state['searches'][0]['results'][0]['photos'], [])

    def test_stale_neighbor_cannot_release_an_overlapping_frame(self):
        import sfw_media
        with s.db(self.path) as c:
            lot = self.standard['lot']
            s.remember(c, 'photo-assignment:'+lot, ['/api/media/'+self.b])
            for key in (lot,self.dlc['lot']):
                sfw_media.remember_binding(c,key)
            self.assertEqual(sfw_media.names(c,[self.standard])[lot], [])
            albums.attach(c,self.dlc['lot'],[self.a,self.b,self.photo('orange')])
            self.assertEqual(sfw_media.names(c,[self.standard])[lot], [])

    def test_forum_rejects_unverified_cover_even_if_it_exists(self):
        with s.db(self.path) as c:
            route, entries = next((key, entries) for key, entries in forum.inventory(c)[1].items()
                                  if key[0].startswith('character:'))
            with patch.object(forum.families, 'presentation_cover', return_value=self.b):
                self.assertIsNone(forum._root_cover(c, self.path, route[1], entries))
            self.assertEqual(forum.cached_media_names(c, self.standard, self.folder, set(), sfw_only=True), [self.a])

    def combined_notices(self, *, reverse=False):
        with s.db(self.path) as c:
            s.save(c, 'shops', dict(name='Example', sources=[dict(url='https://t.me/example', role='Все данные')]))
            s.remember(c, 'notifications:settings', dict(delivery_interval=0, coalesce_seconds=0))
            ordinary = dict(self.q, id=0, query='Story', kind='Тайтл', sfw_only=False)
            ordinary['id'] = s.save(c, 'interests', ordinary)
            s.remember_interest(c, ordinary, self.standard, 100, live=True, local=True)
            if reverse:
                c.execute('UPDATE notices SET id=id+100 WHERE interest=?', (self.q['id'],))
        self.enterContext(patch.dict('os.environ', FIGURES_HUB_ALERTS='1'))
        self.enterContext(patch.object(notifications.tg, '_bot', return_value=('test', '-100123')))
        self.enterContext(patch.object(notifications.tg, 'bot_enabled', return_value=True))
        self.send = self.enterContext(patch.object(notifications.tg, 'send', return_value=123))
        self.media = self.enterContext(patch.object(notifications, '_media', return_value=[b'frame']))

    def test_combined_notifications_keep_the_restriction_in_both_orders(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                if reverse:
                    with s.db(self.path) as c:
                        c.execute('DELETE FROM family_roots')
                        c.execute('DELETE FROM family_sent')
                        c.execute('DELETE FROM family_delivery')
                        c.execute("UPDATE notices SET status='Ожидает'")
                        c.execute('UPDATE notices SET id=id+100 WHERE interest=?', (self.q['id'],))
                    self.media.reset_mock()
                    self.send.reset_mock()
                else:
                    self.combined_notices()
                notifications.deliver(self.path)
                self.send.assert_called_once()
                self.media.assert_called_once()
                self.assertEqual(self.media.call_args.args[1].get('sfw_media'), [self.a])
                with s.db(self.path) as c:
                    self.assertEqual({r[0] for r in c.execute('SELECT status FROM notices')}, {'Отправлено', 'Учтено'})

    def test_covered_notice_is_rechecked_after_media_preparation(self):
        self.combined_notices()
        def change_interest(*args):
            with s.db(self.path) as c:
                s.save(c, 'interests', dict(self.q, paused=True))
            return [b'frame']
        self.media.side_effect = change_interest
        notifications.deliver(self.path)
        self.send.assert_not_called()
        with s.db(self.path) as c:
            self.assertFalse(c.execute('SELECT 1 FROM family_roots').fetchone())

    def test_restricted_retry_cannot_send_a_covered_copy_without_the_restriction(self):
        self.combined_notices(reverse=True)
        self.media.side_effect = notifications.tg.TelegramError('Ожидаем фото.', retry_after=300)
        notifications.deliver(self.path)
        self.media.side_effect = None
        notifications.deliver(self.path)
        self.send.assert_not_called()
        self.media.assert_called_once()
        with s.db(self.path) as c:
            waits = [json.loads(r[0]) for r in c.execute("SELECT value FROM metadata WHERE key GLOB 'media-wait:*'")]
            self.assertEqual(len(waits), 2)
            self.assertEqual(waits[0]['until'], waits[1]['until'])

    def test_adult_variant_cannot_join_an_ordinary_batch_during_preparation(self):
        self.combined_notices()
        def change_family(*args):
            with s.db(self.path) as c:
                family = c.execute('SELECT family FROM family_members WHERE edition=?', (self.standard['key'],)).fetchone()[0]
                c.execute('UPDATE family_members SET family=? WHERE edition=?', (family, self.dlc['key']))
            return [b'frame']
        self.media.side_effect = change_family
        notifications.deliver(self.path)
        self.send.assert_not_called()
