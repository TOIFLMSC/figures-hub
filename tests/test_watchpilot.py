"""Isolated store, session and Bot API for the local preview."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import private_config
import storage as s
import telegram_bridge as tg
import watchpilot as watch
from domain import now


SOURCE = 'https://t.me/test_shop'
BODY = 'Фигурка Каэдэ\nПредзаказ\nМасштаб 1/7\nДепозит 1 000 ₽\nПолная стоимость 5 000 ₽'


def message(n, text=BODY, album=None):
    return dict(id=n, text=text, date=now(), url=f'{SOURCE}/{n}', album=album, photo_ids=[n])


class PilotTests(TestCase):
    def test_full_price_and_merch(self):
        p=message(20,'Статуя Каэдэ\nДепозит: 20 юаней\nФулл цена: 80 юаней')
        with s.db(self.path) as c:
            shop=s.get(c,'shops',self.shop)
            hero=s.get(c,'interests',self.hero)
        rows=watch._events(SOURCE,[p,message(21,'Брелок Каэдэ')],shop,[hero],None,True)
        self.assertEqual(len(rows),1)
        self.assertIn('Полная цена: 80 юаней',rows[0]['text'])
        self.assertIn('до Москвы',rows[0]['text'])

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'test.sqlite'
        s.setup(self.path)
        with s.db(self.path) as c:
            self.shop = s.save(c, 'shops', dict(name='Store', sources=[
                dict(url=SOURCE, role='Все данные'),
                dict(url=SOURCE+'/55', role='Все данные'),
                dict(url='https://t.me/terms', role='Правила'),
                dict(url='https://vk.ru/shop', role='Все данные')]))
            self.hero = s.save(c, 'interests', dict(query='Каэдэ', kind='Персонаж', notify=False,
                              aliases=['Kaede', 'Обсерватория'], franchise='Обсерватория / Observatory'))
            s.save(c, 'interests', dict(query='Лена', kind='Персонаж', paused=True))
            s.save(c, 'interests', dict(query='Эми', kind='Персонаж', shop_ids=[1234]))
            s.remember(c, 'cursor:'+SOURCE, 77)
            s.remember(c, 'bot_test', {'state': 'Доставлено в Telegram'})
        app = FastAPI()
        watch.routes(app, self.path)
        self.client = self.enterContext(TestClient(app))
        self.enabled = self.enterContext(patch.object(tg, 'reader_enabled', return_value=True))
        self.poll = self.enterContext(patch.object(tg, 'poll'))
        self.send = self.enterContext(patch.object(tg, 'send', return_value=55))
        self.ai = self.enterContext(patch('budget.invoke'))

    def command(self, mode, demo=False):
        return self.client.post('/api/watchpilot', json={'mode': mode}, params={'demo': demo})

    def state(self):
        with s.db(self.path) as c:
            self.assertEqual(s.meta(c, 'cursor:'+SOURCE), 77)
            self.assertFalse(s.rows(c, 'jobs'))
            self.assertEqual(c.execute('select count(*) from notices').fetchone()[0], 0)
            self.ai.assert_not_called()
            return watch.report(c)

    def run_sample(self, posts=None):
        self.assertTrue(self.command('start').is_success)
        self.poll.side_effect = [([], 150), (posts if posts is not None else [message(150)], 150)]
        watch.tick(self.path)
        self.poll.assert_called_with(SOURCE, 50, 100)
        return self.state()['events']

    def test_disabled_by_default_and_requires_live_profile(self):
        watch.tick(self.path)
        self.assertEqual(self.command('start', demo=True).status_code, 403)
        self.assertEqual(self.command('poll').status_code, 409)
        self.enabled.return_value = False
        self.assertEqual(self.command('start').status_code, 409)
        self.assertEqual(self.command('send').status_code, 422)
        self.poll.assert_not_called()
        self.assertFalse(self.state()['active'])

    def test_sample_matches_aliases_without_hero_from_title_and_merges_albums(self):
        events = self.run_sample([message(140, 'Аканэ · Обсерватория'), message(141, 'Лена и Эми'),
                                  message(142, 'Kaede', 'album'), message(143, 'Каэдэ', 'album'),
                                  message(144, ''), message(150)])
        self.assertEqual(len(events), 2)
        self.assertTrue(all(e['sample'] for e in events))
        text = next(e['text'] for e in events if e['url'].endswith('/150'))
        self.assertIn('Масштаб 1/7', text)
        self.assertIn('5 000 ₽', text)
        self.assertIn('Каэдэ', text)
        self.assertIn(SOURCE+'/150', text)
        state = self.state()
        self.assertEqual(len(state['channels']), 1)
        self.assertEqual(state['channels'][0]['captions'], 5)
        self.assertEqual(state['channels'][0]['hits'], 2)
        self.send.assert_not_called()

    def test_replay_and_poll_dedup_and_pause(self):
        self.run_sample()
        watch.tick(self.path)
        self.assertEqual(self.poll.call_count, 2)
        self.assertTrue(self.command('replay').is_success)
        self.poll.side_effect = [([], 150), ([message(150)], 150)]
        watch.tick(self.path)
        self.assertEqual(self.state()['channels'][0]['hits'], 0)
        self.assertTrue(self.command('poll').is_success)
        self.poll.side_effect = [([message(151)], 151)]
        watch.tick(self.path)
        self.poll.assert_called_with(SOURCE, 150, 100)
        events = self.state()['events']
        self.assertEqual(len(events), 2)
        self.assertEqual(sum(not e['sample'] for e in events), 1)
        self.assertTrue(self.command('stop').is_success)
        self.poll.reset_mock()
        watch.tick(self.path)
        self.poll.assert_not_called()
        self.send.assert_not_called()

    def test_replay_does_not_skip_backlog_and_pause_discards_inflight_rows(self):
        self.run_sample()
        self.command('replay')
        self.poll.side_effect = [([], 450), ([message(151)], 151)]
        watch.tick(self.path)
        self.poll.assert_called_with(SOURCE, 150, 100)

        def pause(*args):
            self.command('stop')
            return [message(152)], 152
        self.command('poll')
        self.poll.side_effect = pause
        watch.tick(self.path)
        self.assertEqual(len(self.state()['events']), 2)
        self.assertFalse(self.state()['active'])

    def test_floodwait_backoff(self):
        self.command('start')
        self.poll.side_effect = tg.TelegramError('Пауза', retry_after=600)
        watch.tick(self.path)
        self.assertEqual(self.state()['channels'][0]['error'], 'Пауза')
        self.command('poll')
        watch.tick(self.path)
        self.poll.assert_called_once()

    def test_failed_caption_does_not_consume_cursor(self):
        self.run_sample()
        self.command('poll')
        self.poll.side_effect = [([dict(text='Каэдэ')], 151)]
        watch.tick(self.path)
        self.assertTrue(self.state()['channels'][0]['error'])
        self.command('poll')
        self.poll.side_effect = [([message(151)], 151)]
        watch.tick(self.path)
        self.poll.assert_called_with(SOURCE, 150, 100)
        self.assertEqual(len(self.state()['events']), 2)

    def test_person_not_triggered_by_alias_of_separate_title_interest(self):
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(query='Обсерватория', kind='Тайтл', aliases=['Observatory']))
            s.save(c, 'interests', dict(query='NSFW', kind='NSFW', aliases=['18+']))
        event, = self.run_sample([message(145, 'Рина. Обсерватория. 18 см.')])
        self.assertNotIn('Каэдэ', event['text'])
        self.assertNotIn('NSFW', event['text'])
        self.assertIn('Совпало · Обсерватория', event['text'])

    def prepare_delivery(self):
        event, = self.run_sample()
        self.enterContext(patch.object(tg, 'bot_enabled', return_value=True))
        self.enterContext(patch.object(tg, '_bot', return_value=('secret', '-123')))
        self.enterContext(patch.object(private_config, 'read', return_value=dict(token='secret', chat='-123')))
        self.check = self.enterContext(patch.object(tg, 'recheck', return_value=([message(150)], [])))
        self.album = self.enterContext(patch.object(tg,'album',return_value=[b'jpeg',b'jpeg2']))
        return event

    def test_requires_explicit_approval_saved_destination_and_current_post(self):
        event = self.prepare_delivery()
        with self.assertRaises(ValueError):
            watch.send_once(self.path, event['id'], '-123')
        with self.assertRaises(ValueError):
            watch.send_once(self.path, event['id'], '-456', approved=True)
        self.check.return_value = ([message(150, 'changed')], [])
        with self.assertRaises(ValueError):
            watch.send_once(self.path, event['id'], '-123', approved=True)
        self.send.assert_not_called()
        self.assertIsNone(self.state()['delivery'])

    def test_exactly_once_with_full_album(self):
        event = self.prepare_delivery()
        watch.send_once(self.path, event['id'], '-123', approved=True)
        with self.assertRaises(ValueError):
            watch.send_once(self.path, event['id'], '-123', approved=True)
        self.send.assert_called_once_with(event['text'], [b'jpeg',b'jpeg2'])
        self.assertEqual(self.state()['delivery']['photos'],2)
        self.assertNotIn('secret', str(self.state()))

    def test_unknown_outcome_blocks_retry(self):
        event = self.prepare_delivery()
        self.send.side_effect = tg.TelegramError('unknown', uncertain=True)
        watch.send_once(self.path, event['id'], '-123', approved=True)
        with self.assertRaises(ValueError):
            watch.send_once(self.path, event['id'], '-123', approved=True)
        self.assertEqual(self.state()['delivery']['status'], 'Исход неизвестен')
        self.send.assert_called_once()
