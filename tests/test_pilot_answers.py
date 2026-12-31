from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json

from fastapi.testclient import TestClient

import duplicate_review_live
import pilot_answers


class PilotAnswersTests(TestCase):
    trial = '0123456789abcdef'
    code = 'KП01'

    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.data = Path(root.name) / 'data'
        self.folder = self.data / 'remaining-review-v4'
        self.folder.mkdir(parents=True)
        self.manifest = self.folder / 'active-pilot.json'
        self.journal = self.folder / f'pilot-answers-{self.trial}.json'
        self.items = {
            self.code: {'id': 'sample', 'files': ['first.png', 'second.png'], 'meta': {}, 'reason': 'test'},
            'KП02': {'id': 'other', 'files': ['third.png']},
        }
        self.activate(self.trial)
        self.read = {'trial': self.trial}
        self.initial = dict(self.read, revision=0, answers={})
        self.first = dict(self.initial, revision=1, answers={self.code: 'В'})

    def activate(self, trial):
        data = dict(trial=trial, roster=list(self.items), items=self.items)
        self.manifest.write_text(json.dumps(data), encoding='utf-8')

    def exchange(self, payload):
        return pilot_answers.exchange(self.data, payload)

    def test_snapshots_retries_clearing_and_history(self):
        self.assertEqual(self.exchange(self.read), self.initial)
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.exchange(self.first), self.first)
        with patch.object(Path, 'replace', side_effect=AssertionError('unexpected replace')):
            self.assertEqual(self.exchange(self.first), self.first)
            self.assertEqual(self.exchange(dict(self.first, revision=0)), self.first)
        second = dict(self.first, revision=2, answers={self.code: 'фото-1,2', 'KП02': '?'})
        self.assertEqual(self.exchange(second), second)
        third = dict(self.first, revision=3, answers={'KП02': 'О'})
        self.assertEqual(self.exchange(third), third)
        self.assertEqual(self.exchange(self.read), third)
        self.assertEqual(self.exchange(dict(third, revision=2)), third)
        stored = json.loads(self.journal.read_text('utf-8'))
        self.assertEqual(stored['history'], [
            dict(revision=1, answers=self.first['answers']),
            dict(revision=2, answers=second['answers']),
        ])
        for revision in (0, 1, 2, 3, 5):
            with self.assertRaises(pilot_answers.Conflict):
                self.exchange(dict(self.first, revision=revision))
        with self.assertRaises(pilot_answers.Conflict):
            self.exchange(dict(third, revision=1))
        self.assertEqual(self.exchange(self.read), third)

    def test_invalid_payloads_do_not_create_journals(self):
        invalid = [
            None, [], {}, {'trial': self.trial, 'revision': 1},
            dict(self.first, extra=True), dict(self.read, answers={}),
            *(dict(self.read, trial=trial) for trial in (False, '../outside', 'f' * 16, self.trial + '\n')),
            *(dict(self.first, revision=revision) for revision in (True, -1, 1.0, '1', None)),
            *(dict(self.first, answers=answers) for answers in ([], None, {'КП01': 'В'}, {'KП03': 'В'})),
            *(dict(self.first, answers={self.code: choice}) for choice in (
                False, [], None, 'В ', 'B', 'фото-', 'фото-0', 'фото-01', 'фото-1,1', 'фото-3',
                'фото-1,3', 'фото-1,', 'фото-1\n', 'фото-١', 'фото-1, 2', 'first.png',
            )),
        ]
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.exchange(payload)
        self.assertFalse(self.journal.exists())

    def test_trial_rotation_and_reordered_files(self):
        self.exchange(self.first)
        original = self.journal.read_bytes()
        self.items[self.code]['files'].reverse()
        self.activate(self.trial)
        with self.assertRaises(pilot_answers.Conflict):
            self.exchange(self.read)
        other = 'a' * 16
        self.activate(other)
        with self.assertRaises(ValueError):
            self.exchange(self.first)
        self.assertEqual(self.exchange({'trial': other}), dict(self.initial, trial=other))
        self.exchange(dict(self.first, trial=other))
        self.assertEqual(self.journal.read_bytes(), original)

    def test_invalid_galleries_are_rejected(self):
        for files in ([], [True], [''], ['../sample.png'], ['a\\b.png'], ['a.png', 'A.png']):
            self.items[self.code]['files'] = files
            self.activate(self.trial)
            with self.subTest(files=files), self.assertRaises(ValueError):
                self.exchange(self.first)
        self.assertFalse(self.journal.exists())

    def test_missing_manifest_and_corrupt_journal_fail_closed(self):
        self.manifest.unlink()
        with self.assertRaises(ValueError):
            self.exchange(self.first)
        self.activate(self.trial)
        self.journal.write_text('{"broken":true}', 'utf-8')
        with self.assertRaises(ValueError):
            self.exchange(self.first)
        self.assertEqual(self.journal.read_text('utf-8'), '{"broken":true}')

    def test_evidence_changed_during_write_rejects_update(self):
        self.exchange(self.first)
        original = self.journal.read_bytes()
        second = dict(self.first, revision=2, answers={self.code: 'фото-1'})

        def change_gallery(fd):
            self.items[self.code]['files'].reverse()
            self.activate(self.trial)

        with patch('pilot_answers.os.fsync', side_effect=change_gallery):
            with self.assertRaises(pilot_answers.Conflict):
                self.exchange(second)
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertFalse(list(self.folder.glob('*.tmp')))

    def test_failed_replace_keeps_last_snapshot(self):
        self.exchange(self.first)
        second = dict(self.first, revision=2, answers={})
        with patch.object(Path, 'replace', side_effect=OSError), self.assertRaises(OSError):
            self.exchange(second)
        self.assertEqual(self.exchange(self.read), self.first)
        self.assertFalse(list(self.folder.glob('*.tmp')))

    def test_concurrent_edits_have_one_winner(self):
        def edit(payload):
            try:
                return self.exchange(payload)
            except pilot_answers.Conflict:
                return None

        other = dict(self.first, answers={self.code: 'О'})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, (self.first, other)))
        self.assertCountEqual(results, [None, self.exchange(self.read)])

    def local_client(self, token='test-token'):
        review = SimpleNamespace(database=self.data / 'synthetic.sqlite')
        app = duplicate_review_live.create_app(review, self.data / 'report.html', token, 8792)
        client = TestClient(app, base_url='http://127.0.0.1:8792')
        self.addCleanup(client.close)
        self.addCleanup(lambda: self.assertFalse(review.database.exists()))
        return client

    def test_separate_key_and_trial_scope(self):
        client = self.local_client()
        route = '/api/pilot-answers'
        key = self.folder / 'pilot-answers.key'
        pilot = {'x-review-token': 'a' * 43}
        service = {'x-review-token': 'test-token'}
        self.assertEqual(client.post(route, headers=pilot, json=self.read).status_code, 403)
        for invalid in (b'a' * 42, b'a' * 44, b'a' * 43 + b'\n', b'a' * 42 + b'+', b'\xff' * 43):
            key.write_bytes(invalid)
            self.assertEqual(client.post(route, headers=pilot, json=self.read).status_code, 403)
        key.write_bytes(b'a' * 43)
        self.assertEqual(client.post(route, headers=service, json=self.first).status_code, 403)
        self.assertEqual(client.get('/api/state', headers=pilot).status_code, 403)
        self.assertEqual(client.post('/api/decisions', headers=pilot, json={}).status_code, 403)
        foreign = dict(self.first, trial='f' * 16)
        self.assertEqual(client.post(route, headers=pilot, json=foreign).status_code, 403)
        self.assertFalse(self.journal.exists())
        self.assertEqual(client.post(route, headers=pilot, json=self.read).json(), self.initial)
        key.write_bytes(b'b' * 43)
        self.assertEqual(client.post(route, headers=pilot, json=self.read).status_code, 403)
        same_key = self.local_client('b' * 43)
        self.assertEqual(same_key.post(route, headers={'x-review-token': 'b' * 43}, json=self.read).status_code, 403)

    def test_local_api_auth_origin_and_safe_errors(self):
        client = self.local_client()
        route = '/api/pilot-answers'
        (self.folder / 'pilot-answers.key').write_bytes(b'a' * 43)
        auth = {'x-review-token': 'a' * 43, 'origin': 'null'}
        for headers in ({}, dict(auth, host='example.invalid'), dict(auth, origin='https://example.invalid')):
            self.assertEqual(client.post(route, headers=headers, json=self.first).status_code, 403)
        self.assertFalse(self.journal.exists())
        response = client.post(route, headers=auth, json=self.first)
        self.assertEqual(response.json(), self.first)
        self.assertEqual(response.headers['access-control-allow-origin'], 'null')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(client.post(route, headers=auth, json=self.read).json(), self.first)
        self.assertEqual(client.post(route, headers=auth, json=self.initial).status_code, 409)
        for body in ('{"trial":"secret","trial":"0123456789abcdef"}', '{"secret":', '["secret"]'):
            response = client.post(route, headers=auth, content=body)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('secret', response.text)
