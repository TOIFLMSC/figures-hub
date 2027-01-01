"""The local quality counter compares the exact hint before the user's first save."""
from unittest import TestCase
from unittest.mock import patch

import photo_advice
import photo_quality
import storage
from tests import test_photo_clarification as fixture


class QualityTests(TestCase):
    def setUp(self):
        self.f = f = fixture.PhotoTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.payload = f.payload()
        self.payload['labels'][f.files[2]] = 'accessory'
        with storage.db(f.path) as c:
            index, _ = f.review.current_questions(c)
            album = index.photos['AB']['album']
            self.key = photo_advice._key(album)
            storage.remember(c, self.key, dict(zip(f.files, ('character', 'other', 'other', 'unsure', 'ad'))))

    def report(self):
        return self.f.client.get('/api/photo-quality').json()

    def test_exact_save_replay_and_exclusions(self):
        f = self.f
        self.assertEqual(f.client.get('/api/photo-quality', headers={'X-Review-Token':'bad'}).status_code, 403)
        self.assertEqual(f.client.post('/api/photos', json=dict(self.payload, revision='old')).status_code, 409)
        self.assertEqual(self.report()['albums'], 0)
        for _ in range(2):
            f.review.clarify_photos(self.payload)
        with storage.db(f.path) as c:
            storage.remember(c, self.key, {})
        self.assertEqual(self.report(), dict(albums=1, matched=1, different=1, accessory=1,
                                             owner_unsure=1, abstained=1, missing=0, unverified_albums=0))

    def test_missing_is_not_an_error(self):
        with storage.db(self.f.path) as c:
            storage.remember(c, self.key, {})
        self.f.review.clarify_photos(self.payload)
        self.assertEqual(self.report()['missing'], 3)
        self.assertEqual(self.report()['different'], 0)

    def test_old_reviews_need_matching_projection(self):
        with patch.object(photo_quality, 'record'):
            self.f.review.clarify_photos(self.payload)
        self.assertEqual(self.report()['matched'], 1)
        with storage.db(self.f.path) as c:
            storage.remember(c, self.key, {})
        self.assertEqual(self.report()['unverified_albums'], 1)
        self.assertEqual(self.report()['albums'], 0)
