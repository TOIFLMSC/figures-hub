import json
from threading import Event
from unittest import TestCase
from unittest.mock import Mock

import httpx

import photo_advice as advice
import photo_sol
import storage
from tests import test_photo_clarification as fixture
from tests.test_photo_sol import response


class Advice(TestCase):
    def setUp(self):
        self.f = fixture.PhotoTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.data = self.f.folder
        photo_sol.initialize(self.data)
        photo_sol.enable(self.data)
        self.permit = self.data / advice.PERMITS
        self.grant = {advice.source(self.f.a): dict(characters={'Hero': 'Hero'}, files=self.f.files[:2])}
        self.permit.write_text(json.dumps(self.grant))
        self.hub = Mock()
        self.hub.usage.return_value = {'ok': True}
        self.handler = Mock(side_effect=self.respond)
        self.client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.handler)))

    def respond(self, req):
        body = json.loads(req.content)
        schema = body['text']['format']['schema']
        first, second = schema['required']
        self.assertEqual(len(schema['properties']), 2)
        return response(text=json.dumps({first: schema['properties'][first]['enum'][0], second: 'joint'}))

    def process(self):
        return advice.process(self.f.review, self.hub, Event(), client=self.client)

    def test_local_first_clean_hints_never_close_review(self):
        self.assertEqual(self.process(), 2)
        with storage.db(self.f.path, read_only=True) as c:
            index, _ = self.f.review.current_questions(c)
            self.assertIn('AB', index.open_ids)
            self.assertCountEqual(index.photos['AB']['suggestions'].values(),
                                  ['этот персонаж', 'совместное фото'])
            self.assertIsNone(c.execute('select 1 from duplicate_review_answers').fetchone())
        self.assertEqual(self.process(), 0)
        self.handler.assert_called_once()
        sent = self.handler.call_args.args[0].content
        for marker in (self.f.a['lot'], self.f.url, self.f.files[0], 'Shop', '37500'):
            self.assertNotIn(marker.encode(), sent)
        self.hub.usage.assert_called_once()

    def test_no_export_when_unchecked_changed_or_restricted(self):
        self.permit.unlink()
        self.assertFalse(self.process())
        for grant in self.grant.values():
            grant['characters']['Hero'] = 'contact@example.org'
        self.permit.write_text(json.dumps(self.grant))
        self.assertFalse(self.process())
        for grant in self.grant.values():
            grant['characters']['Hero'] = 'Hero'
        self.permit.write_text(json.dumps(self.grant))
        with storage.db(self.f.path) as c:
            self.f.context(c, restricted=True)
        self.assertFalse(self.process())
        self.handler.assert_not_called()

    def test_no_advice_on_control_or_revocation(self):
        self.f.control()
        self.assertEqual(self.process(), 0)
        self.handler.assert_not_called()

    def test_hint_expires_with_permission(self):
        self.assertEqual(self.process(), 2)
        self.permit.unlink()
        with storage.db(self.f.path, read_only=True) as c:
            index, _ = self.f.review.current_questions(c)
            self.assertFalse(index.photos['AB']['suggestions'])

    def test_permit_withdrawn_in_flight(self):
        def revoke(req):
            self.permit.write_text('{}')
            return self.respond(req)
        self.handler.side_effect = revoke
        self.assertEqual(self.process(), 0)
        self.handler.assert_called_once()
        self.hub.usage.assert_called_once()
        with storage.db(self.f.path, read_only=True) as c:
            self.assertIsNone(c.execute("select 1 from metadata where key glob 'photo-advice:*'").fetchone())
