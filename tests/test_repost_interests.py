"""Local character links are safe before a personal choice, even across restarts."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import feed_queue
import forum
import forum_inbox
import reposts
import storage as s
import worker
from domain import Settings
from test_repost_composition import prepare_pair


class RepostInterestTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'library.sqlite'
        s.setup(self.path)

    def prepare(self, c, number=11):
        # Keep the synthetic publication inside the default 12-month search window.
        standard, dlc = prepare_pair(c, number, date=s.now()[:10])
        choices = reposts.choice_labels(c, number, dlc['url'])
        return next(key for key, label in choices.items() if 'DLC' in label)

    def test_local_interest_is_inactive_for_daily_feed_and_notifications(self):
        with s.db(self.path) as c:
            token = self.prepare(c)
            q, = s.rows(c, 'interests')
            self.assertTrue(q['paused'] and q['repost_pending'])
            self.assertTrue(forum_inbox.awaiting_choice(c, q['id']))
            self.assertFalse(q['notify'])
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0], 2)
            self.assertFalse(c.execute('SELECT 1 FROM notices').fetchone())
            self.assertFalse(forum.routes(c)[0])
            self.assertFalse(s.rows(c, 'jobs'))
            shop, = s.rows(c, 'shops')
            source = shop['sources'][0]['url']
            feed_queue.enqueue(c, source, shop, [dict(url=source+'/9', source=source, text='Hero')])
            self.assertFalse(s.rows(c, 'jobs'))
            s.remember(c, 'schedule', dict(active=True, hour=0))
        s.setup(self.path)
        with patch.object(worker.ai, 'enabled', return_value=True), patch.object(worker.budget, 'remaining', return_value=10):
            worker.daily(self.path)
        with s.db(self.path) as c:
            self.assertFalse(s.rows(c, 'jobs'))
            self.assertTrue(reposts.bind_choice(c, 11, token))
            self.assertFalse(reposts.bind_choice(c, 11, token))
            active, = s.rows(c, 'interests')
            self.assertEqual(active['id'], q['id'])
            self.assertFalse(active['paused'])
            self.assertTrue(active['notify'])
            self.assertNotIn('repost_pending', active)
            self.assertFalse(forum_inbox.awaiting_choice(c, q['id']))
            job, = s.rows(c, 'jobs')
            self.assertEqual((job['mode'], job['target'], job['revision']), ('initial', active['id'], active['revision']))
            self.assertTrue(job['repost'])

    def test_owner_change_or_delete_is_not_reversed_by_choice(self):
        for action in ('changed', 'removed', 'paused'):
            with self.subTest(action=action), s.db(self.path) as c:
                token = self.prepare(c)
                q, = s.rows(c, 'interests')
                if action == 'removed':
                    c.execute('DELETE FROM records WHERE id=?', (q['id'],))
                    c.execute('DELETE FROM matches WHERE interest=?', (q['id'],))
                else:
                    q = dict(q, revision='manually-edited', notify=False, budget=15000)
                    if action == 'paused':
                        q.pop('repost_pending')
                    s.save(c, 'interests', q)
                self.assertEqual(reposts.pending(c)[0]['interest']['status'], 'removed' if action == 'removed' else 'changed')
                self.assertFalse(forum_inbox.awaiting_choice(c, q['id']))
                self.assertTrue(reposts.bind_choice(c, 11, token))
                self.assertEqual(s.rows(c, 'interests'), [] if action == 'removed' else [q])
                self.assertFalse(s.rows(c, 'jobs'))
                c.rollback()

    def test_existing_interest_and_its_settings_are_preserved(self):
        for paused in (True, False):
            with self.subTest(paused=paused), s.db(self.path) as c:
                q = dict(Settings(query='Hero', kind='Персонаж', notify=False, budget=15000).model_dump(),
                         franchise='Story', paused=paused, revision='current')
                q['id'] = s.save(c, 'interests', q)
                token = self.prepare(c)
                self.assertEqual(reposts.pending(c)[0]['interest']['status'], 'paused' if paused else 'active')
                self.assertTrue(reposts.bind_choice(c, 11, token))
                self.assertEqual(s.rows(c, 'interests'), [q])
                self.assertFalse(s.rows(c, 'jobs'))
                c.rollback()

    def test_no_job_permission_leaves_local_interest_inactive(self):
        with s.db(self.path) as c:
            token = self.prepare(c)
            self.assertTrue(reposts.bind_choice(c, 11, token, enqueue=False))
            q, = s.rows(c, 'interests')
            self.assertTrue(q['paused'])
            self.assertFalse(q['notify'])
            self.assertFalse(s.rows(c, 'jobs'))

    def test_dismissed_forward_never_activates_interest(self):
        with s.db(self.path) as c:
            token = self.prepare(c)
            self.assertTrue(reposts.dismiss(c, 11))
            self.assertFalse(forum_inbox.awaiting_choice(c, s.rows(c, 'interests')[0]['id']))
            self.assertFalse(reposts.bind_choice(c, 11, token))
            self.assertFalse(s.rows(c, 'jobs'))
            self.assertTrue(s.rows(c, 'interests')[0]['paused'])
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
