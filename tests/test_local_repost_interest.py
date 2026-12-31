from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException

import app
import storage
from test_repost_priority import fixture


class PendingInterestTests(TestCase):
    def test_retry_obeys_target_category_permission(self):
        from fh_web.hub import Hub
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / 'personal.sqlite'
        storage.setup(path)
        with storage.db(path) as c:
            interest = dict(app.Settings(query='#nsfw', kind='Тема').model_dump(),
                            revision='rev', paused=False)
            number = storage.save(c, 'interests', interest)
            key = storage.enqueue(c, 'interests', number)
            job = storage.get(c, 'jobs', key)
            storage.save(c, 'jobs', dict(job, state='Ошибка'))
            info = app.journal_jobs(c)[0]['initial_search']
        payload = dict(id=key, revision=info['revision'], version=info['version'], confirm_charge=True)
        hub = Hub(path, ('write', 'jobs'))
        self.addCleanup(hub.close)
        endpoint, args = hub.prepare('jobs/retry-initial', payload)
        with self.assertRaises(HTTPException) as err:
            endpoint(**args)
        self.assertEqual(err.exception.status_code, 403)
        with storage.db(path) as c:
            self.assertEqual(storage.get(c, 'jobs', key)['state'], 'Ошибка')

    def test_budget_edit_does_not_lift_technical_pause(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = fixture(folder)
        with patch('app.config', return_value={}):
            routes = app.create_app(folder, background=False).routes
        api = {r.path: r.endpoint for r in routes if hasattr(r, 'endpoint')}
        with storage.db(path) as c:
            q = next(q for q in storage.rows(c, 'interests') if q.get('repost_pending'))
        settings = {k: v for k, v in q.items() if k in app.Settings.model_fields}
        api['/api/interests'](app.Settings(**dict(settings, budget=12000)))
        with self.assertRaises(HTTPException) as err:
            api['/api/interest/{action}']('pause', app.Action(id=q['id']))
        self.assertEqual(err.exception.status_code, 409)
        with storage.db(path) as c:
            self.assertTrue(storage.get(c, 'interests', q['id'])['paused'])
            self.assertFalse(storage.rows(c, 'jobs'))

    def test_older_failed_search_requires_explicit_action_and_current_permission(self):
        from domain import Settings, now
        from fh_web.hub import Hub
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / 'personal.sqlite'
        storage.setup(path)
        with storage.db(path) as c:
            interest = dict(Settings(query='Alice',kind='Персонаж').model_dump(),revision='rev',paused=False)
            number = storage.save(c,'interests',interest)
            key = storage.enqueue(c,'interests',number)
            job = storage.get(c,'jobs',key)
            storage.save(c,'jobs',dict(job,state='Ошибка',posts=['private'],retry=123))
            for _ in range(85):
                storage.save(c,'jobs',dict(kind='shops',mode='refresh',target=1,state='Готово',created=now()))
            jobs = app.journal_jobs(c)
            self.assertEqual(len(jobs),81)
            self.assertNotIn('posts',jobs[-1])
            info = jobs[-1]['initial_search']
            self.assertTrue(info['manual_retry'] and info['may_charge'])
        for permissions in [('write',),('write','jobs')]:
            hub = Hub(path,permissions)
            self.addCleanup(hub.close)
            payload = dict(id=key, revision=info['revision'], version=info['version'])
            if 'jobs' not in permissions:
                with self.assertRaises(HTTPException) as err:
                    hub.prepare('jobs/retry-initial',payload)
                self.assertEqual(err.exception.status_code,403)
                continue
            endpoint, args = hub.prepare('jobs/retry-initial',payload)
            with self.assertRaises(HTTPException) as err:
                endpoint(**args)
            self.assertEqual(err.exception.status_code,409)
            endpoint, args = hub.prepare('jobs/retry-initial',dict(payload,confirm_charge=True))
            self.assertEqual(endpoint(**args),{'id':key})
            with self.assertRaises(HTTPException) as err:
                endpoint(**args)
            self.assertEqual(err.exception.status_code,409)
        with storage.db(path) as c:
            self.assertEqual(len(storage.rows(c,'jobs')),86)
            self.assertEqual(storage.get(c,'jobs',key)['state'],'В очереди')

    def test_pause_button_cannot_start_an_unselected_repost(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = fixture(folder)
        with patch('app.config', return_value={}):
            routes = app.create_app(folder, background=False).routes
        api = {r.path: r.endpoint for r in routes if hasattr(r, 'endpoint')}
        with storage.db(path) as c:
            interest = next(q for q in storage.rows(c, 'interests') if q.get('repost_pending'))
        key = app.Action(id=interest['id'])
        for action in ('pause', 'refresh', 'more'):
            with self.assertRaises(HTTPException) as err:
                api['/api/interest/{action}'](action, key)
            self.assertEqual(err.exception.status_code, 409)
        with storage.db(path) as c:
            self.assertEqual(storage.get(c, 'interests', key.id), interest)
            self.assertFalse(storage.rows(c, 'jobs'))
        api['/api/repost/dismiss'](app.Action(id=11))
        api['/api/interest/{action}']('pause', key)
        with storage.db(path) as c:
            self.assertFalse(storage.get(c, 'interests', key.id).get('repost_pending'))
            self.assertFalse(storage.get(c, 'interests', key.id)['paused'])
            self.assertEqual(len(storage.rows(c, 'jobs')), 1)
