import json
from unittest import TestCase
import albums
import sfw_media
import storage
import photo_attribution
import library_state
from tests import test_photo_clarification as fixture


class LibraryProjection(TestCase):
    def setUp(self):
        self.env = fixture.PhotoTests()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()

    def inspect(self):
        env = self.env
        with storage.db(env.path, read_only=True) as c:
            assignment = photo_attribution.scoped(c,[env.a,env.b])
            self.assertNotIn(env.b['lot'], assignment)
            item = next(d for g in storage.library(c) for d in g['offers'] if d['lot']==env.a['lot'])
            self.assertEqual(item['photos'], ['/api/media/'+n for n in assignment[env.a['lot']]])
            self.assertNotIn('shared_photos',item)
            self.assertFalse(item.get('gallery_urls'))
            return library_state._signature(c,env.folder),item['photos']

    def test_only_current_owner_frames_reach_the_card(self):
        env=self.env
        before,empty=self.inspect()
        self.assertEqual(empty,[])
        env.review.clarify_photos(env.payload())
        after,photos=self.inspect()
        self.assertNotEqual(before,after)
        self.assertEqual(photos,['/api/media/'+env.files[0]])
        with storage.db(env.path) as c:
            env.context(c,restricted=True)
        self.assertEqual(self.inspect()[1],[])

    def test_only_answered_sources_use_the_override(self):
        env=self.env
        env.review.clarify_photos(env.payload())
        with storage.db(env.path) as c:
            storage.remember(c,'feed-composition-media:album',env.files[1:5])
        self.assertEqual(self.inspect()[1],[])

    def test_delivery_honours_legacy_selection_and_unassigned_sibling(self):
        env = self.env
        with storage.db(env.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            legacy = dict(env.a, lot='legacy', key='old', name='Other', character='Other',
                          source_fingerprint='', source_photo_count=5)
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      ('legacy', 'old', json.dumps(legacy)))
            albums.attach(c, 'legacy', env.files[:5])
            storage.remember(c,'photo-assignment:'+env.a['lot'],['/api/media/'+env.files[0]])
        self.assertEqual(len(albums.for_delivery(env.path,env.a['lot'])),1)
        self.assertEqual(albums.for_delivery(env.path,'legacy'),[])

    def test_clarification_isolates_other_legacy_lot_at_same_source(self):
        env = self.env
        with storage.db(env.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            legacy = dict(env.a, lot='legacy', key='old', name='Other', character='Other',
                          source_fingerprint='', source_photo_count=5)
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      ('legacy', 'old', json.dumps(legacy)))
            albums.attach(c, 'legacy', env.files[:5])
        env.review.clarify_photos(env.payload())
        self.assertEqual(len(albums.for_delivery(env.path,env.a['lot'])),1)
        self.assertEqual(albums.for_delivery(env.path,'legacy'),[])

    def test_dispatch_before_history_audit(self):
        env = self.env
        with storage.db(env.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            before = library_state._signature(c,env.folder)
            storage.save(c,'jobs',dict(kind='feed',gaps=['Персонажу 17 лет'],
                                      decisions=[dict(url=env.url)]))
            self.assertNotEqual(before,library_state._signature(c,env.folder))
        self.assertEqual(albums.for_delivery(env.path,env.a['lot']),[])
        with storage.db(env.path) as c:
            storage.remember(c,'photo-assignment:'+env.a['lot'],['/api/media/'+env.files[0]])
            sfw_media.remember_binding(c,env.a['lot'])
        self.assertEqual(albums.for_delivery(env.path,env.a['lot']),
                         [(env.folder/'media'/env.files[0]).read_bytes()])
