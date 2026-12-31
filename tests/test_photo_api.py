import base64
import io
import json
import sqlite3
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import httpx
from PIL import Image
import photo_api as api


class Pilot(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        img = io.BytesIO()
        Image.new('RGB', (12, 12)).save(img, 'JPEG')
        self.album = dict(id='A00000001', candidates={'C00000001': 'Ada'},
                          photos=[dict(id='F00000001', jpeg=base64.b64encode(img.getvalue()).decode())])
        self.data = json.dumps([self.album]).encode()
        self.digest = sha256(self.data).hexdigest()
        (self.folder/'sanitized.json').write_bytes(self.data)
        self.hub = Mock()

    def reply(self, request):
        obj = json.loads(request.content)
        self.assertFalse(obj['store'])
        self.assertEqual(obj['reasoning']['effort'], 'medium')
        self.assertEqual(request.url.host, 'api.openai.com')
        text = json.dumps({'F00000001': 'C00000001'})
        return httpx.Response(200, json=dict(model=obj['model'], status='completed',
                              usage=dict(input_tokens=20, output_tokens=10),
                              output=[dict(type='message', content=[dict(type='output_text', text=text)])]))

    def test_resume_and_receipt(self):
        mock = Mock(side_effect=self.reply)
        with httpx.Client(transport=httpx.MockTransport(mock)) as client:
            self.hub.usage.side_effect = OSError
            self.assertEqual(api.run(self.folder, self.digest, client, self.hub), 3)
            self.hub.usage.side_effect = None
            self.assertEqual(api.run(self.folder, self.digest, client, self.hub), 0)
            self.assertEqual(mock.call_count, 3)
        models = json.loads((self.folder/'api.json').read_bytes())['models']
        report = json.loads((self.folder/'telemetry.json').read_bytes())
        self.assertEqual(report['completed'], report['total'])
        self.assertEqual([e['receipt'] for e in report['events']], [True]*3)
        self.assertFalse(any(s in json.dumps(report) for s in ('Ada','A00000001','F00000001','jpeg')))
        self.assertEqual(models[0]['results'][0]['frames']['F00000001'], {'character':'C00000001'})

    def test_ambiguous_charge_blocks_repeat(self):
        mock = Mock(side_effect=httpx.ReadTimeout('test'))
        with httpx.Client(transport=httpx.MockTransport(mock)) as client:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    api.run(self.folder, self.digest, client, self.hub)
        self.assertEqual(mock.call_count, 1)
        report = json.loads((self.folder/'telemetry.json').read_bytes())
        self.assertEqual(report['unresolved'], 1)
        self.assertIsNone(report['events'][0]['usd'])

    def test_private_data_and_change(self):
        with self.assertRaises(ValueError):
            api.approved(self.data, 'wrong')
        raw = json.dumps([dict(self.album, url='private')]).encode()
        with self.assertRaises(ValueError):
            api.approved(raw, sha256(raw).hexdigest())

    def test_failed_final_call_is_not_success_on_restart(self):
        def handler(request):
            if json.loads(request.content)['model'] == api.MODELS['Sol']:
                return httpx.Response(400)
            return self.reply(request)
        mock = Mock(side_effect=handler)
        with httpx.Client(transport=httpx.MockTransport(mock)) as client:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    api.run(self.folder, self.digest, client, self.hub)
        self.assertEqual(mock.call_count, 3)

    def test_ceiling(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE calls(id,name,result,sent)')
        db.execute('INSERT INTO calls VALUES(1,2,?,1)', (json.dumps(dict(status='ok', reserved_usd='19.95')),))
        db.commit()
        with self.assertRaises(RuntimeError):
            api.checkpoint(db, 'new', 'Luna', 'album')

    def test_unpriced_or_unexpected_results(self):
        for data in [dict(model='unapproved'),dict(model='gpt-6-luna', usage=dict(input_tokens=280000,
                     output_tokens=32)),dict(model='gpt-6-luna', usage=dict(input_tokens=22, output_tokens=1,
                     input_tokens_details={'cache_write_tokens': 5}))]:
            row = {}
            api.decode(data, 'Luna', self.album, row)
            self.assertNotIn('amount', row)
