import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
from PIL import Image

import photo_sol as sol


def jpeg(**options):
    buf = BytesIO()
    Image.new('RGB', (12, 12)).save(buf, 'JPEG', **options)
    return base64.b64encode(buf.getvalue()).decode()


def album(n=1):
    return dict(id=f'A{n:08x}', candidates={'C00000001': 'Ada'},
                photos=[dict(id='F00000001', jpeg=jpeg())])


def response(*, tokens=20, model=sol.MODEL, text=None, **options):
    part = dict(type='output_text', text=text or '{"F00000001":"C00000001"}')
    body = dict(model=model, status='completed', usage=dict(input_tokens=tokens, output_tokens=0),
                output=[dict(type='message', content=[part])])
    body.update(options)
    return httpx.Response(200, json=body)


class Sol(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.ledger = self.data / sol.DB
        self.hub = Mock()
        self.hub.usage.return_value = {'ok': True}
        self.handler = Mock(side_effect=lambda request: response())
        self.client = httpx.Client(transport=httpx.MockTransport(self.handler))
        self.addCleanup(self.client.close)
        key = patch.object(sol.photo_key, 'read', side_effect=AssertionError('No credential access'))
        self.guard = key.start()
        self.addCleanup(key.stop)

    def init(self):
        sol.initialize(self.data)
        sol.enable(self.data)

    def ask(self, n=1, current=lambda: True):
        item = album(n)
        # Different paid requests must differ in the body, not just the local album ID.
        item['candidates']['C00000001'] += 'a' * (n - 1)
        return sol.run(self.data, item, current=current, hub=self.hub, client=self.client)

    def test_explicit_initialization_and_stop(self):
        self.assertFalse(sol.enabled(self.data))
        self.assertIsNone(self.ask())
        self.assertFalse(self.ledger.exists())
        sol.initialize(self.data)
        self.assertFalse(sol.enabled(self.data))
        self.assertIsNone(self.ask())
        sol.enable(self.data)
        self.assertTrue(sol.enabled(self.data))
        sol.disable(self.data)
        self.assertIsNone(self.ask())
        self.handler.assert_not_called()
        with self.assertRaises(FileExistsError):
            sol.initialize(self.data)

    def test_sol_and_receipt_without_content(self):
        self.init()
        self.assertEqual(self.ask(), {'F00000001': {'character': 'C00000001'}})
        request = self.handler.call_args.args[0]
        self.assertEqual(str(request.url), 'https://api.openai.com/v1/responses')
        body = json.loads(request.content)
        self.assertEqual(body['model'], 'gpt-6.2-sol')
        self.assertEqual(body['reasoning'], {'effort': 'medium'})
        self.assertFalse(body['store'])
        self.assertEqual(body['max_output_tokens'], 2048)
        key = request.headers['X-Client-Request-Id']
        self.assertRegex(key, r'^FH-SOL-[a-f0-9]{64}$')
        self.hub.usage.assert_called_once_with('figures.photo_sol', sol.MODEL, key, 20, 0.00004)
        for value in ('Ada', 'F00000001', 'jpeg', 'C00000001'):
            self.assertNotIn(value, str(self.hub.usage.call_args))
        self.assertNotIn(jpeg().encode(), self.ledger.read_bytes())

    def test_cached_success_and_receipt_retry_across_months(self):
        self.init()
        self.hub.usage.side_effect = OSError
        with patch.object(sol, '_month', return_value='2026-12'):
            first = self.ask()
        self.hub.usage.side_effect = None
        with patch.object(sol, '_month', return_value='2027-01'):
            self.assertEqual(self.ask(), first)
            self.assertEqual(self.ask(), first)
            self.assertIsNone(self.ask(current=lambda: False))
        self.assertEqual(self.handler.call_count, 1)
        self.assertEqual(self.hub.usage.call_count, 2)
        self.assertEqual(*self.hub.usage.call_args_list)
        sol.disable(self.data)
        self.assertIsNone(self.ask())

    def test_flush_only_retries_unconfirmed_receipts_while_disabled(self):
        self.assertFalse(sol.flush(self.data, self.hub))
        self.assertFalse(self.ledger.exists())
        self.init()
        self.assertTrue(sol.flush(self.data, self.hub))
        self.hub.usage.side_effect = [RuntimeError('Deferred'), {'ok': False}, {}, {'ok': True}]
        self.assertIsNotNone(self.ask())
        sol.disable(self.data)
        with patch.object(sol, '_client', side_effect=AssertionError('No paid transport')) as client:
            self.assertFalse(sol.flush(self.data, self.hub))
            self.assertFalse(sol.flush(self.data, self.hub))
            self.assertTrue(sol.flush(self.data, self.hub))
            self.assertTrue(sol.flush(self.data, self.hub))
            client.assert_not_called()
        self.assertEqual(self.hub.usage.call_count, 4)
        self.assertTrue(all(call == self.hub.usage.call_args for call in self.hub.usage.call_args_list))
        self.assertEqual(self.handler.call_count, 1)
        self.guard.assert_not_called()

    def test_flush_unpriced_receipt_keeps_unknown_key_quarantined(self):
        self.init()
        self.handler.side_effect = httpx.ReadTimeout('timeout')
        self.hub.usage.side_effect = OSError
        self.assertIsNone(self.ask())
        self.assertTrue(sol.enabled(self.data))
        self.hub.usage.side_effect = None
        self.assertTrue(sol.flush(self.data, self.hub))
        self.assertTrue(sol.flush(self.data, self.hub))
        self.assertEqual(self.hub.usage.call_count, 2)
        self.assertEqual(self.hub.usage.call_args.args[-2:], (None, None))
        self.assertTrue(sol.enabled(self.data))
        self.assertIsNone(self.ask())
        self.assertEqual(self.handler.call_count, 1)
        self.guard.assert_not_called()

    def test_current_and_stop_at_send_and_return(self):
        self.init()
        for check in (Mock(side_effect=[True, False]), Mock(side_effect=[True, RuntimeError()])):
            self.assertIsNone(self.ask(current=check))
            self.assertTrue(sol.enabled(self.data))
        self.handler.assert_not_called()
        self.assertIsNone(self.ask(current=Mock(side_effect=[True, True, False])))
        self.assertIsNotNone(self.ask())
        self.assertEqual(self.handler.call_count, 1)

        def stop(request):
            sol.disable(self.data)
            return response()

        self.handler.side_effect = stop
        self.assertIsNone(self.ask(2))
        self.assertFalse(sol.enabled(self.data))
        sol.enable(self.data)
        self.assertIsNotNone(self.ask(2))
        self.assertEqual(self.handler.call_count, 2)

    def test_stop_between_reservation_and_send(self):
        self.init()
        checks = iter([False, True])

        def current():
            if next(checks):
                sol.disable(self.data)
            return True

        self.assertIsNone(self.ask(current=current))
        self.handler.assert_not_called()
        self.assertFalse(sol.enabled(self.data))
        sol.enable(self.data)
        self.assertIsNotNone(self.ask())
        self.assertEqual(self.handler.call_count, 1)

    def test_reject_unsanitized_or_out_of_scope_albums(self):
        self.init()
        for item in (dict(album(), url='private'), dict(album(), candidates={'C00000001': '  '}),
                     dict(album(), photos=album()['photos'] * 13),
                     dict(album(), photos=[dict(id='F00000001', jpeg=jpeg(comment=b'text'))]),
                     dict(album(), photos=[dict(id='F00000001', jpeg=jpeg(exif=b'Exif\0\0private'))])):
            self.assertIsNone(sol.run(self.data, item, current=lambda: True, hub=self.hub, client=self.client))
        self.handler.assert_not_called()

    def test_additional_app0_and_trailing_bytes_rejected(self):
        self.init()
        original = base64.b64decode(jpeg())
        extra = b'\xff\xe0\x00\x06test'
        for raw in (original[:2] + extra + original[2:], original + b'test',
                    original + b'test\xff\xd9'):
            item = album()
            item['photos'][0]['jpeg'] = base64.b64encode(raw).decode()
            self.assertIsNone(sol.run(self.data, item, current=lambda: True, hub=self.hub, client=self.client))
        self.handler.assert_not_called()

    def test_same_post_under_another_album_id_uses_cache(self):
        self.init()
        first = self.ask(1)
        with patch.object(sol, '_month', return_value='2027-01'):
            self.assertEqual(sol.run(self.data, album(2), current=lambda: True,
                                     hub=self.hub, client=self.client), first)
        self.assertEqual(self.handler.call_count, 1)
        self.assertEqual(self.hub.usage.call_count, 1)

    def test_old_snapshot_with_original_marker_is_blocked(self):
        self.init()
        old = self.ledger.read_bytes()
        self.assertIsNotNone(self.ask())
        self.ledger.write_bytes(old)
        self.assertFalse(sol.enabled(self.data))
        self.assertFalse(sol.flush(self.data, self.hub))
        self.assertIsNone(self.ask())
        self.assertEqual(self.handler.call_count, 1)

    def test_marker_ahead_after_failed_commit_blocks_retry(self):
        self.init()
        marker = self.data / sol.MARKER
        previous = json.loads(marker.read_bytes())[1]
        checkpoint = sol._checkpoint

        def interrupt(*args):
            checkpoint(*args)
            raise OSError('Interrupted after marker replacement')

        with patch.object(sol, '_checkpoint', side_effect=interrupt):
            self.assertIsNone(self.ask())
        self.assertGreater(json.loads(marker.read_bytes())[1], previous)
        self.assertFalse(sol.enabled(self.data))
        self.assertIsNone(self.ask())
        self.handler.assert_not_called()

    def test_request_key_tracks_body_revision(self):
        self.init()
        self.assertIsNotNone(self.ask())
        payload = sol.photo_api.payload

        def revised(*args):
            body = payload(*args)
            body['input'][0]['content'][0]['text'] += ' Revised prompt.'
            return body

        with patch.object(sol.photo_api, 'payload', side_effect=revised):
            self.assertIsNotNone(self.ask())
            self.assertIsNotNone(self.ask())
        self.assertEqual(self.handler.call_count, 2)
        self.assertNotEqual(*[call.args[0].headers['X-Client-Request-Id']
                              for call in self.handler.call_args_list])

    def test_unknown_never_replays_but_other_jobs_continue_with_full_reserve(self):
        self.init()
        self.handler.side_effect = [httpx.ReadTimeout('sensitive'), response(),
                                    httpx.Response(503, text='sensitive'), response()]
        with patch.object(sol, '_month', return_value='2026-12'):
            self.assertIsNone(self.ask())
            self.hub.usage.assert_called_once_with(sol.PROFILE, sol.MODEL,
                self.handler.call_args.args[0].headers['X-Client-Request-Id'], None, None)
            self.assertTrue(sol.enabled(self.data))
            self.assertIsNone(self.ask())
            self.assertIsNotNone(self.ask(2))
            self.assertIsNone(self.ask(3))
            # Two full unknown reserves leave less than the cost bound for another call.
            self.assertIsNone(self.ask(4))
            self.assertIsNotNone(self.ask(2))
            self.assertEqual(self.handler.call_count, 3)
        with patch.object(sol, '_month', return_value='2027-01'):
            self.assertIsNone(self.ask())
            self.assertIsNone(self.ask(3))
            self.assertIsNotNone(self.ask(4))
        with closing(sqlite3.connect(self.ledger)) as db:
            failed = [json.loads(row[0]) for row in db.execute('SELECT result FROM calls WHERE settled IS NULL')]
        self.assertEqual([x['reason'] for x in failed], ['read_timeout', 'http_503'])
        self.assertNotIn('sensitive', str(failed))
        self.assertEqual(self.handler.call_count, 4)

    def test_old_terminal_unknown_compatible_across_months(self):
        self.init()
        item = album()
        item['candidates']['C00000001'] = 'Ada'
        key = sol._request(item)[0]
        with sol._ledger(self.data, write=True) as db:
            db.execute('INSERT INTO calls VALUES(?,?,?,NULL,?,1)',
                       (key, '2026-12', '5.28072', '{"status":"unknown"}'))
        with patch.object(sol, '_month', return_value='2027-01'):
            self.assertIsNone(self.ask())
            self.assertIsNotNone(self.ask(2))
            self.handler.assert_called_once()
            self.assertEqual(self.hub.usage.call_count, 1)

    def test_unknown_rollover_counts_in_both_months_and_keeps_cache(self):
        self.init()
        with patch.object(sol, '_month', return_value='2026-12') as month:
            def timeout(req):
                month.return_value = '2027-01'
                raise httpx.ReadTimeout('synthetic')
            self.handler.side_effect = timeout
            self.assertIsNone(self.ask())
            self.handler.side_effect = [response(), httpx.Response(504), response()]
            self.assertIsNotNone(self.ask(2))
            self.assertIsNone(self.ask(3))
            self.assertIsNone(self.ask(4))
            self.assertEqual(self.handler.call_count, 3)

    def test_explicit_cache_contract_cannot_silently_change(self):
        self.init()
        orig = sol.photo_api.payload
        def changed(*args):
            value = orig(*args)
            value['input'][0]['content'][0]['prompt_cache_breakpoint'] = {'mode':'explicit'}
            return value
        with patch.object(sol.photo_api, 'payload', changed):
            self.assertIsNone(self.ask())
        self.handler.assert_not_called()

    def test_refusal_and_malformed_answer_are_terminal(self):
        self.init()
        self.handler.side_effect = [response(output=[dict(type='message', content=[dict(type='refusal')])]),
                                    response(text='{"F00000001":"C00000002"}'), response(text='{}')]
        for n in range(1, 4):
            self.assertIsNone(self.ask(n))
            self.assertIsNone(self.ask(n))
        self.assertEqual(self.handler.call_count, 3)
        self.assertTrue(sol.enabled(self.data))

    def test_unpriced_usage_and_bad_model(self):
        for n, reply in enumerate((response(tokens=272001), response(model='other'),
                                   response(usage=dict(input_tokens=3, output_tokens=1,
                                                       input_tokens_details={'cache_write_tokens': 1})),
                                   httpx.Response(500)), 1):
            with self.subTest(n=n):
                self.data = self.ledger.parent / str(n)
                self.data.mkdir()
                self.init()
                self.handler.side_effect = [reply]
                self.assertIsNone(self.ask())
                self.assertTrue(sol.enabled(self.data))
                self.assertIsNone(self.ask())
                self.assertEqual(self.handler.call_count, n)

    def test_exact_monthly_budget_and_rollover(self):
        self.init()
        self.handler.side_effect = [response(tokens=250000)] * 11 + [response(tokens=134640), response(), response()]
        with patch.object(sol, '_month', return_value='2026-12'):
            for n in range(1, 14):
                self.assertIsNotNone(self.ask(n))
            self.assertIsNone(self.ask(14))
            self.assertEqual(self.handler.call_count, 13)
        with patch.object(sol, '_month', return_value='2027-01'):
            self.assertIsNotNone(self.ask(14))
            self.assertIsNotNone(self.ask(1))
        self.assertEqual(self.handler.call_count, 14)

    def test_reservation_competition_on_last_available_call(self):
        self.init()
        self.handler.side_effect = [response(tokens=250000)] * 11 + [response(tokens=134640), response()]
        for n in range(1, 13):
            self.assertIsNotNone(self.ask(n))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.ask, (13, 14)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.handler.call_count, 13)

    def test_reservation_expires_before_send_on_month_change(self):
        self.init()
        with patch.object(sol, '_month', side_effect=['2026-12', '2027-01']):
            self.assertIsNone(self.ask())
        self.handler.assert_not_called()
        self.assertTrue(sol.enabled(self.data))
        self.assertIsNotNone(self.ask())

    def test_reservation_crosses_month_and_blocks_competitor(self):
        self.init()
        started, finish = Event(), Event()

        def block(request):
            started.set()
            self.assertTrue(finish.wait(3))
            return response(tokens=250000)

        self.handler.side_effect = block
        with patch.object(sol, '_month', return_value='2026-12') as month, ThreadPoolExecutor(2) as pool:
            future = pool.submit(self.ask)
            try:
                self.assertTrue(started.wait(3))
                self.assertFalse(sol.enabled(self.data))
                with closing(sqlite3.connect(self.ledger)) as db:
                    self.assertEqual(db.execute('SELECT reserved_usd,settled FROM calls').fetchone(),
                                     ('4.23072', None))
                self.assertIsNone(pool.submit(self.ask, 2).result(timeout=2))
                month.return_value = '2027-01'
            finally:
                finish.set()
            self.assertIsNotNone(future.result(timeout=3))
        self.assertEqual(self.handler.call_count, 1)
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute('SELECT month,settled FROM calls').fetchone(), ('2026-12', '2027-01'))

    def test_crash_after_reservation_blocks_new_calls(self):
        self.init()
        with patch.object(sol, '_settle', side_effect=OSError):
            self.assertIsNone(self.ask())
        self.assertFalse(sol.enabled(self.data))
        self.assertIsNone(self.ask(2))
        self.assertEqual(self.handler.call_count, 1)

    def test_corruption_or_deleted_file_fail_closed(self):
        self.init()
        self.assertIsNotNone(self.ask())
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute('DELETE FROM calls')
        self.assertFalse(sol.enabled(self.data))
        self.assertIsNone(self.ask(2))
        self.assertEqual(self.handler.call_count, 1)
        self.ledger.unlink()
        self.assertIsNone(self.ask(2))
        self.assertFalse(self.ledger.exists())
        with self.assertRaises(FileExistsError):
            sol.initialize(self.data)
        self.ledger.write_bytes(b'bad data')
        self.assertIsNone(self.ask(2))
        self.assertFalse(sol.enabled(self.data))

    def test_missing_credentials_do_not_consume_reservation(self):
        self.init()
        self.guard.side_effect = OSError
        self.assertIsNone(sol.run(self.data, album(), current=lambda: True, hub=self.hub))
        self.guard.assert_called_once()
        self.assertTrue(sol.enabled(self.data))
        self.assertIsNotNone(self.ask())
