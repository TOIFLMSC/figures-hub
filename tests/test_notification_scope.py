"""Delivery restrictions on synthetic pending notices and original media."""
import json
from unittest import TestCase
from unittest.mock import patch

import albums
import families
import notifications
import sfw_media
import storage as s
from domain import Item
from tests import test_photo_clarification as fixture


class NotificationScopeTests(TestCase):
    def setUp(self):
        env = self.env = fixture.PhotoTests()
        self.addCleanup(env.doCleanups)
        env.setUp()
        self.blobs = [albums.cached(env.folder, name) for name in env.files[:5]]
        self.enterContext(patch.dict('os.environ', FIGURES_HUB_ALERTS='1'))
        self.enterContext(patch.object(notifications.tg, '_bot', return_value=('test', '-100123')))
        self.enterContext(patch.object(notifications.tg, 'bot_enabled', return_value=True))
        self.enterContext(patch.object(notifications.tg, 'reader_enabled', return_value=True))
        self.recheck = self.enterContext(patch.object(notifications.tg, 'recheck',
                                                      return_value=([dict(text='Synthetic gallery')], [])))
        self.album = self.enterContext(patch.object(notifications.tg, 'album', return_value=self.blobs))
        self.send = self.enterContext(patch.object(notifications.tg, 'send', return_value=123))
        with s.db(env.path) as c:
            s.remember(c, 'notifications:settings', dict(delivery_interval=0, coalesce_seconds=0))
            q, = s.rows(c, 'interests')
            q.update(notify=True, sfw_only=False)
            s.save(c, 'interests', q)
            s.remember_interest(c, q, env.a, 100, live=True, local=True)
            self.signature = c.execute('SELECT signature FROM notices').fetchone()[0]

    def warning(self, c):
        s.save(c, 'jobs', dict(kind='feed', gaps=['Персонажу 17 лет'], decisions=[dict(url=self.env.url)]))

    def test_existing_notice_never_downloads_or_sends_a_held_album(self):
        env = self.env
        with s.db(env.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            self.warning(c)
        self.assertEqual(albums.for_delivery(env.path, env.a['lot']), [])
        with self.assertRaises(notifications.tg.TelegramError):
            notifications._media(env.path, env.a, env.source)
        notifications.deliver(env.path)
        self.album.assert_not_called()
        self.send.assert_not_called()
        with s.db(env.path, read_only=True) as c:
            self.assertEqual(tuple(c.execute('SELECT signature,status FROM notices').fetchone()),
                             (self.signature, 'Ожидает'))

    def test_confirmed_portrait_is_the_only_frame_for_both_routes(self):
        env = self.env
        env.review.clarify_photos(env.payload())
        with s.db(env.path, read_only=True) as c:
            names = sfw_media.names(c, [env.a])[env.a['lot']]
            self.assertEqual(names, env.files[:1])
        self.assertEqual(notifications._media(env.path, dict(env.a, sfw_media=names), env.source), self.blobs[:1])
        notifications.deliver(env.path)
        self.album.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[1], self.blobs[:1])

    def test_sfw_notice_retries_after_clarification_without_fetching_full_album(self):
        env = self.env
        with s.db(env.path) as c:
            q, = s.rows(c, 'interests')
            s.save(c, 'interests', dict(q, sfw_only=True))
        with patch('family_category.project', return_value={env.a['lot']: 'excluded'}):
            notifications.deliver(env.path)
            self.send.assert_not_called()
            env.review.clarify_photos(env.payload())
            with s.db(env.path) as c:
                c.execute("DELETE FROM metadata WHERE key GLOB 'media-wait:*'")
            notifications.deliver(env.path)
        self.album.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[1], self.blobs[:1])

    def test_restriction_cannot_disappear_between_claim_and_download(self):
        env = self.env
        prepare = notifications._media
        def change(*args):
            with s.db(env.path) as c:
                c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            return prepare(*args)
        with patch.object(notifications, '_media', side_effect=change):
            notifications.deliver(env.path)
        self.album.assert_not_called()
        self.send.assert_not_called()

    def test_vk_download_and_gallery_fallback_are_both_blocked(self):
        env = self.env
        url = 'https://vk.ru/wall-100_1'
        item = dict(env.a, url=url, source_url='https://vk.ru/example',
                    source_observed=s.now(), gallery_urls=['https://example.org/1.jpg'])
        with s.db(env.path) as c:
            c.execute('UPDATE listings SET value=? WHERE lot=?', (s.dump(item), item['lot']))
            s.remember(c, 'photo-history-warning:' + s.digest(url, item['source_fingerprint']), True)
        with (patch.object(notifications.vk_bridge, 'enabled') as enabled,
              patch.object(notifications.vk_bridge, 'recheck', return_value=[dict(url=url, text='Synthetic gallery')]),
              patch.object(notifications.vk_bridge, 'album', return_value=self.blobs) as download):
            for enabled.return_value in (True, False):
                with self.assertRaises(notifications.tg.TelegramError):
                    notifications._media(env.path, item, item['source_url'])
            download.assert_not_called()

    def test_recheck_cannot_release_an_album_after_new_warning(self):
        env = self.env
        with s.db(env.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
        def change(*args):
            with s.db(env.path) as c:
                self.warning(c)
            return [dict(text='Synthetic gallery')], []
        self.recheck.side_effect = change
        notifications.deliver(env.path)
        self.album.assert_not_called()
        self.send.assert_not_called()

    def test_warning_during_download_prevents_sending_prepared_frames(self):
        env = self.env
        with s.db(env.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
        def change(*args):
            with s.db(env.path) as c:
                self.warning(c)
            return self.blobs
        self.album.side_effect = change
        notifications.deliver(env.path)
        self.album.assert_called_once()
        self.send.assert_not_called()
        with s.db(env.path, read_only=True) as c:
            self.assertFalse(c.execute('SELECT 1 FROM family_roots').fetchone())
            self.assertEqual(c.execute('SELECT status FROM notices').fetchone()[0], 'Ожидает')

    def test_new_restriction_after_preparation_invalidates_the_portrait(self):
        env = self.env
        env.review.clarify_photos(env.payload())
        prepare = notifications._media
        def change(*args):
            frames = prepare(*args)
            with s.db(env.path) as c:
                env.context(c, restricted=True)
            return frames
        with patch.object(notifications, '_media', side_effect=change):
            notifications.deliver(env.path)
        self.send.assert_not_called()
        with s.db(env.path, read_only=True) as c:
            self.assertEqual(sfw_media.names(c, [env.a])[env.a['lot']], [])
            self.assertEqual(json.loads(c.execute('SELECT value FROM notices').fetchone()[0])['lot'], env.a['lot'])

    def test_failed_sibling_removes_earlier_portrait_from_the_batch(self):
        env = self.env
        sibling = Item.model_validate(dict(env.a, name='Hero — Версия B', variant='Версия B', price=42000)).normalized()
        other = dict(env.b, source_fingerprint=s.digest('different'))
        self.assertNotEqual(sibling['lot'], env.a['lot'])
        with s.db(env.path) as c:
            s.store_item(c, sibling)
            c.execute('UPDATE listings SET value=? WHERE lot=?', (s.dump(other), other['lot']))
            albums.attach(c, sibling['lot'], env.files[:5])
            family = families.membership(c, env.a['key'])['family']
            for item in (sibling, other):
                c.execute('UPDATE family_members SET family=?,variant=? WHERE edition=?',
                          (family, item['key'], item['key']))
                s.remember_interest(c, s.rows(c, 'interests')[0], item, 100, live=True, local=True)
            s.save(c, 'shops', dict(name='Seller', sources=[dict(url='https://t.me/seller', role='Все данные')]))
            s.remember(c, 'photo-assignment:' + env.a['lot'], ['/api/media/' + env.files[0]])
            sfw_media.remember_binding(c, env.a['lot'])
        self.assertEqual(albums.for_delivery(env.path, env.a['lot']), self.blobs[:1])
        self.assertEqual(albums.for_delivery(env.path, sibling['lot']), [])
        original = albums.cached(env.folder, env.files[-1])
        self.recheck.side_effect = lambda source, ids: ([dict(text='Synthetic gallery' if ids == [100] else 'different')], [])
        def fetch(source, number):
            self.assertEqual(number, 123)
            with s.db(env.path) as c:
                env.context(c, restricted=True)
            return [original]
        self.album.side_effect = fetch
        notifications.deliver(env.path)
        self.send.assert_called_once()
        self.assertEqual(len(self.send.call_args.args[1]), 1)
        self.assertEqual(self.send.call_args.args[1][0], original)
        with s.db(env.path, read_only=True) as c:
            statuses = dict(c.execute('SELECT lot,status FROM notices'))
            self.assertEqual(statuses, {env.a['lot']: 'Ожидает', sibling['lot']: 'Ожидает',
                                        other['lot']: 'Отправлено'})
