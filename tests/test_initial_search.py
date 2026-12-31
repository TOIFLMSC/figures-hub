from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from domain import Settings
import initial_search as search
from sample import fixtures
import storage as s
import worker


class Interrupted(BaseException):
    """Simulate process death without running the worker's exception handler."""


class InitialSearchTests(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / 'practice.sqlite'
        s.setup(self.path)
        with s.db(self.path) as c:
            q = dict(Settings(query='Kaede', kind='Персонаж', notify=True).model_dump(),
                     revision='revision', canonical='Kaede', franchise='Salt Observatory')
            self.target = s.save(c, 'interests', q)
            self.job_id = s.enqueue(c, 'interests', self.target)
        self.config = self.enterContext(patch.object(worker, 'config', return_value=dict(codex=True, telegram=False)))
        self.run = self.enterContext(patch.object(worker.ai, 'run', return_value=dict(items=list(fixtures()), gaps=[])))
        self.enterContext(patch.object(worker.vk_bridge, 'enabled', return_value=False))
        self.enterContext(patch.dict(worker.os.environ, TIRAZH_CALLS_PER_DAY='unlimited', FIGURES_HUB_CALL_CAP='unlimited'))

    def job(self):
        with s.db(self.path) as c:
            return search.public_job(c, s.get(c, 'jobs', self.job_id))

    def retry(self, info, confirm_charge=False):
        with s.db(self.path) as c:
            return search.retry(c, self.job_id, info['revision'], info['version'], confirm_charge=confirm_charge)

    def assert_applied_once(self):
        self.assertFalse(worker.run_job(self.path))
        self.assertEqual(self.job()['state'], 'Готово')
        with s.db(self.path) as c:
            self.assertTrue(s.get(c, 'interests', self.target)['checked'])
            self.assertTrue(c.execute('SELECT count(*) FROM matches').fetchone()[0])
            notices = c.execute('SELECT lot,status FROM notices').fetchall()
            self.assertTrue(notices)
            self.assertEqual(len(notices), len({row['lot'] for row in notices}))
            self.assertFalse(any(row['status'] == 'Ожидает' for row in notices))
            self.assertEqual(c.execute('SELECT count(*) FROM calls').fetchone()[0], 1)
            self.assertIsNone(s.meta(c, 'initial-search:' + str(self.job_id)))
        self.run.assert_called_once()

    def test_reboot_after_checkpoint_rolls_back_partial_write_and_resumes(self):
        transfer = s.transfer

        def crash(*args, **kwargs):
            transfer(*args, **kwargs)
            raise Interrupted()

        with patch.object(s, 'transfer', side_effect=crash):
            with self.assertRaises(Interrupted):
                worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertFalse(s.library(c))
            self.assertFalse(s.get(c, 'interests', self.target).get('checked'))
        self.assertEqual(self.job()['initial_search']['stage'], 'apply')
        s.setup(self.path)
        self.config.side_effect = AssertionError('must resume from the persisted result')
        self.assertTrue(worker.run_job(self.path))
        self.assert_applied_once()

    def test_crash_after_success_before_checkpoint_never_repeats_call(self):
        with patch.object(search.Search, 'checkpoint', side_effect=Interrupted()):
            with self.assertRaises(Interrupted):
                worker.run_job(self.path)
        s.setup(self.path)
        self.assertTrue(worker.run_job(self.path))
        self.assert_applied_once()

    def test_crash_during_call_needs_explicit_confirmation(self):
        self.run.side_effect = Interrupted()
        with self.assertRaises(Interrupted):
            worker.run_job(self.path)
        s.setup(self.path)
        self.assertFalse(worker.run_job(self.path))
        self.assertFalse(worker.run_job(self.path))
        job = self.job()
        info = job['initial_search']
        self.assertEqual((job['state'], job['retry'], info['code']), ('Ошибка', 0, 'interrupted'))
        self.assertIsNone(info['external_success'])
        self.assertTrue(info['manual_retry'] and info['may_charge'])
        self.run.assert_called_once()
        with self.assertRaises(ValueError):
            self.retry(info)
        self.assertEqual(self.retry(info, True), self.job_id)
        with self.assertRaises(ValueError):
            self.retry(info, True)
        self.run.side_effect = None
        self.assertTrue(worker.run_job(self.path))
        self.assertEqual(self.run.call_count, 2)

    def test_success_without_saved_reply_cannot_be_repeated_automatically(self):
        remember = s.remember

        def fail(c, key, value):
            if key.startswith('initial-search:'):
                raise sqlite3.OperationalError('database is locked')
            remember(c, key, value)

        with patch.object(s, 'remember', side_effect=fail):
            worker.run_job(self.path)
        s.setup(self.path)
        self.assertFalse(worker.run_job(self.path))
        job = self.job()
        self.assertEqual(job['state'], 'Ошибка')
        self.assertTrue(job['initial_search']['external_success'])
        self.assertTrue(job['initial_search']['may_charge'])
        self.run.assert_called_once()

    def test_missing_result_after_restart_requires_confirmation(self):
        with patch.object(s, 'transfer', side_effect=Interrupted()):
            with self.assertRaises(Interrupted):
                worker.run_job(self.path)
        with s.db(self.path) as c:
            c.execute('DELETE FROM metadata WHERE key=?', ('initial-search:' + str(self.job_id),))
        s.setup(self.path)
        self.assertTrue(worker.run_job(self.path))
        self.assertFalse(worker.run_job(self.path))
        info = self.job()['initial_search']
        self.assertEqual(info['code'], 'missing_result')
        self.assertTrue(info['may_charge'])
        self.run.assert_called_once()
        self.retry(info, True)
        self.assertTrue(worker.run_job(self.path))
        self.assertEqual(self.run.call_count, 2)

    def test_failed_call_does_not_expose_details_or_schedule_daily(self):
        self.run.side_effect = RuntimeError('private URL and token')
        worker.run_job(self.path)
        job = self.job()
        self.assertNotIn('private', s.dump(job))
        self.assertEqual((job['state'], job['retry'], job['initial_search']['code']), ('Ошибка', 0, 'call_failed'))
        with s.db(self.path) as c:
            s.remember(c, 'schedule', dict(hour=0))
            self.assertFalse(s.get(c, 'interests', self.target).get('checked'))
        worker.daily(self.path)
        self.assertFalse(worker.run_job(self.path))
        self.run.assert_called_once()

    def test_legacy_repost_failure_with_successful_call_requires_owner_confirmation(self):
        with s.db(self.path) as c:
            job = s.get(c, 'jobs', self.job_id)
            s.save(c, 'jobs', dict(job, state='Ошибка', repost=True, retry=1,
                                   gaps=['Не удалось выполнить поиск. Повторите позже.']))
            c.execute("INSERT INTO calls(job,kind,state) VALUES(?, 'extract', 'Готово')", (self.job_id,))
        s.setup(self.path)
        worker.daily(self.path)
        self.assertFalse(worker.run_job(self.path))
        job = self.job()
        info = job['initial_search']
        self.assertEqual((job['state'], job['retry'], info['code']), ('Ошибка', 0, 'missing_result'))
        self.assertTrue(info['external_success'] and info['manual_retry'] and info['may_charge'])
        self.assertEqual(job['gaps'], [search.MESSAGES['missing_result']])
        with self.assertRaises(ValueError):
            self.retry(info)
        self.run.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM calls').fetchone()[0], 1)
            self.assertFalse(s.get(c, 'interests', self.target).get('checked'))

    def test_legacy_failure_behind_journal_page_and_ordinary_duplicate(self):
        with s.db(self.path) as c:
            job = s.get(c, 'jobs', self.job_id)
            s.save(c, 'jobs', dict(job, state='Ошибка', retry=1))
            for index in range(81):
                s.save(c, 'jobs', dict(job, id=0, mode='daily', state='Готово'))
            q = s.get(c, 'interests', self.target)
            old = search.blocked(c, q)
            self.assertEqual(old['id'], self.job_id)
            info = search.public_job(c, old)['initial_search']
            self.assertTrue(info['may_charge'])
            s.enqueue(c, 'interests', self.target)
        self.assertTrue(worker.run_job(self.path))
        self.run.assert_not_called()
        self.retry(info, True)
        self.assertTrue(worker.run_job(self.path))
        self.assert_applied_once()

    def test_busy_backoff_is_bounded_and_only_retries_saved_application(self):
        with patch.object(s, 'transfer', side_effect=sqlite3.OperationalError('database is locked')):
            for attempt in range(1, search.MAX_ATTEMPTS + 1):
                self.assertTrue(worker.run_job(self.path))
                job = self.job()
                self.assertEqual(job['initial_search']['attempt'], attempt)
                if attempt < search.MAX_ATTEMPTS:
                    self.assertEqual(job['state'], 'В очереди')
                    self.assertFalse(worker.run_job(self.path))
                    with s.db(self.path) as c:
                        s.save(c, 'jobs', dict(job, retry=1))
        info = job['initial_search']
        self.assertEqual((job['state'], job['retry'], info['code']), ('Ошибка', 0, 'busy_exhausted'))
        self.assertFalse(info['may_charge'])
        self.retry(info)
        worker.run_job(self.path)
        self.assert_applied_once()

    def test_busy_inside_external_boundary_is_ambiguous(self):
        self.run.side_effect = sqlite3.OperationalError('database is locked')
        worker.run_job(self.path)
        self.assertEqual(self.job()['initial_search']['code'], 'call_failed')
        self.assertFalse(worker.run_job(self.path))
        self.run.assert_called_once()

    def test_partial_model_result_keeps_public_diagnostics_safe(self):
        self.run.return_value = dict(items=list(fixtures()), gaps=['secret token'])
        worker.run_job(self.path)
        job = self.job()
        self.assertNotIn('secret', s.dump(job))
        self.assertEqual(job['state'], 'Частично')
        self.assertTrue(job['initial_search']['external_success'])

    def test_paused_or_changed_interest_cannot_apply_saved_result(self):
        with patch.object(s, 'transfer', side_effect=Interrupted()):
            with self.assertRaises(Interrupted):
                worker.run_job(self.path)
        with s.db(self.path) as c:
            q = s.get(c, 'interests', self.target)
            s.save(c, 'interests', dict(q, paused=True, revision='new'))
        s.setup(self.path)
        self.assertFalse(worker.run_job(self.path))
        self.assertEqual(self.job()['state'], 'Отменено')
        with s.db(self.path) as c:
            self.assertFalse(s.library(c))
            self.assertIsNone(s.meta(c, 'initial-search:' + str(self.job_id)))
        self.run.assert_called_once()

    def test_reboot_between_two_model_calls_does_not_repeat_expansion(self):
        with s.db(self.path) as c:
            q = s.get(c, 'interests', self.target)
            q.pop('canonical')
            s.save(c, 'interests', q)
        self.run.side_effect = [dict(canonical='Kaede', aliases=[], franchise='Salt Observatory'),
                                dict(items=list(fixtures()))]
        with patch.object(worker, 'sources', side_effect=Interrupted()):
            with self.assertRaises(Interrupted):
                worker.run_job(self.path)
        s.setup(self.path)
        worker.run_job(self.path)
        self.assertEqual([call.args[0] for call in self.run.call_args_list], ['expand', 'discover'])
        self.assertEqual(self.job()['state'], 'Готово')
