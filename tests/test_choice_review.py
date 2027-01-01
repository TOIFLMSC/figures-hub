"""End-to-end choice grouping from a comparison after photo clarification."""
import json
from unittest import TestCase

import choice_offers
import families
import photo_clarification
import photo_quality
import storage
from tests import test_photo_clarification as fixture


class ChoiceReview(TestCase):
    def setUp(self):
        self.f = f = fixture.PhotoTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        with storage.db(f.path) as c:
            for item, name, character in [
                (f.a, 'Nagisa Kaworu — Oshi Works Mini', 'Nagisa Kaworu'),
                (f.b, 'Oshi Works Mini Shinji Ikari / Kaworu Nagisa', 'Shinji Ikari и Kaworu Nagisa')]:
                row = json.loads(c.execute('SELECT value FROM listings WHERE lot=?', (item['lot'],)).fetchone()[0])
                row.update(name=name, character=character, height_cm=10, evidence='', scale='', variant='',
                           production='official', shop_id=1 if item is f.a else 2)
                c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(row), item['lot']))
            self.assertTrue(choice_offers.candidate(c, f.keys))
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (f.b['key'],))
        self.assertNotIn('value="choice"', f.review.live_questions(set())['cases'][0]['html'])
        p = f.payload()
        p['labels'][f.files[2]] = 'accessory'
        f.review.clarify_photos(p)
        info = f.review.live_questions(set())
        self.assertIn('value="choice"', info['cases'][0]['html'])
        self.body = {'AB':dict(decision='choice', question_revision=info['question_revisions']['AB'])}

    def test_one_group_preserves_the_bound_photos_and_scores(self):
        f = self.f
        for _ in range(2):
            result = f.client.post('/api/decisions?ack=1', json=self.body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()['AB']['status'], 'applied')
        with storage.db(f.path, read_only=True) as c:
            self.assertEqual(len({families.membership(c,k)['family'] for k in f.keys}), 1)
            self.assertEqual(len({families.membership(c,k)['variant'] for k in f.keys}), 2)
            self.assertFalse(c.execute('SELECT 1 FROM duplicate_feedback').fetchone())
            current = photo_clarification.Projection(c, f.keys).by_lot[f.a['lot']]
            self.assertEqual(current.assigned, {f.files[0]})
            self.assertEqual(current.accessories, {f.files[2]})
            self.assertEqual(photo_quality.summary(c)['albums'], 1)

    def test_unversioned_or_stale_cannot_group(self):
        f = self.f
        for answer in [dict(decision='choice'), dict(decision='choice', question_revision='old')]:
            self.assertEqual(f.client.post('/api/decisions?ack=1', json={'AB':answer}).status_code, 409)
        with storage.db(f.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.price',7)")
        self.assertEqual(f.client.post('/api/decisions?ack=1', json=self.body).status_code, 409)
        self.assertFalse(f.review.state())
