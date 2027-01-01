import json
from unittest import TestCase
import albums
import identity_merge
import learning_refresh
import nsfw_policy
import nsfw_visual_learning
import photo_clarification
import sfw_media
import storage
import photo_attribution
import library_state
from fh_web.hub import project
from tests import test_photo_clarification as fixture
from tests import test_choice_review


class FamilyAccessoryProjection(TestCase):
    def setUp(self):
        review = test_choice_review.ChoiceReview()
        self.addCleanup(review.doCleanups)
        review.setUp()
        self.f = review.f
        self.body = review.body

    def test_shared_frame_after_choice_is_only_an_accessory(self):
        f = self.f
        for photos in ([f.files[2]], [f.files[2], f.files[-1]]):
            with self.subTest(photos=photos):
                with storage.db(f.path) as c:
                    albums.attach(c, f.b['lot'], photos)
                if len(photos) == 1:
                    revision = f.review.live_questions(set())['question_revisions']['AB']
                    reply = f.client.post('/api/decisions?ack=1',
                                          json={'AB': dict(decision='choice', question_revision=revision)})
                    self.assertEqual(reply.status_code, 200, reply.text)
                remaining = photos[1:]
                with storage.db(f.path) as c:
                    offers = {d['lot']: d for g in storage.library(c) for d in g['offers']}
                    self.assertEqual(offers[f.a['lot']]['accessory_photos'], ['/api/media/' + f.files[2]])
                    self.assertEqual(offers[f.b['lot']]['photos'], ['/api/media/' + n for n in remaining])
                    self.assertNotIn('accessory_photos', offers[f.b['lot']])
                    self.assertEqual(photo_attribution.scoped(c, [f.b])[f.b['lot']], remaining)
                    item = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',
                                                (f.b['lot'],)).fetchone()[0])
                    key = nsfw_policy.identity(item)
                    row = dict(item=item, key=key, state='pending')
                    self.assertEqual(nsfw_visual_learning.current_gallery(
                        c, row, f.folder, {item['url']: {key}}, {item['url']: [item]}), remaining)
                    self.assertEqual(sfw_media.names(c, [item])[item['lot']], remaining)
                    index = photo_clarification.Projection(c, f.keys)
                    comparison = photo_clarification.project(index, f.spec)
                    self.assertNotIn(f.files[2], [n for side in comparison['sides'] for a in side
                                                  if a.lot == f.b['lot'] for n in a.shown])
                groups, _ = identity_merge.read_snapshot(f.path)
                json.dumps(vars(groups[f.b['key']]), sort_keys=True)
                self.assertEqual(set(groups[f.b['key']].photos), {'file:' + n for n in remaining})
                self.assertNotIn('file:' + f.files[2], groups[f.b['key']].trusted)
                with storage.db(f.path) as c:
                    self.assertTrue(identity_merge.snapshot_unchanged(c, groups, list(groups.values())))
                self.assertEqual(albums.for_delivery(f.path, f.b['lot']),
                                 [(f.folder / 'media' / n).read_bytes() for n in remaining])

    def test_family_accessory_in_remote_cache_cannot_become_a_portrait(self):
        f = self.f
        self.assertEqual(f.client.post('/api/decisions?ack=1', json=self.body).status_code, 200)
        with storage.db(f.path) as c:
            url = 'https://example.org/photo.png'
            c.execute("UPDATE listings SET value=json_set(value,'$.gallery_urls',json(?),"
                      "'$.gallery_cache',json(?),'$.image',?) WHERE lot=?",
                      (json.dumps([url]), json.dumps({url: f.files[2]}), url, f.b['lot']))
            group = next(g for g in storage.library(c) if g['key'] == f.b['key'])
            offer = group['offers'][0]
            self.assertEqual(offer['photos'], ['/api/media/' + f.files[-1]])
            self.assertFalse(offer['gallery_cache'])
            self.assertFalse(offer['gallery_urls'])
        groups, _ = identity_merge.read_snapshot(f.path)
        self.assertEqual(set(groups[f.b['key']].photos), {'file:' + f.files[-1]})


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

    def test_accessories_are_separate_from_portraits_and_learning(self):
        env = self.env
        payload = env.payload()
        payload['labels'] = dict(zip(env.files, ('accessory', 'character', 'accessory', 'ad', 'unsure')))
        env.review.clarify_photos(payload)
        with storage.db(env.path, read_only=True) as c:
            offers = {d['lot']: d for g in storage.library(c) for d in g['offers']}
            item = offers[env.a['lot']]
            self.assertEqual(item['photos'], ['/api/media/' + env.files[1]])
            self.assertEqual(item['accessory_photos'], ['/api/media/' + env.files[i] for i in (0, 2)])
            self.assertFalse(offers[env.b['lot']].get('accessory_photos'))
            key = nsfw_policy.identity(env.a)
            row = dict(item=env.a, key=key, state='pending')
            self.assertEqual(nsfw_visual_learning.current_gallery(
                c, row, env.folder, {env.url: {key}}, {env.url: [env.a]}), [env.files[1]])
            self.assertEqual(learning_refresh.assigned_owner_photos(c)['nsfw:feedback:' + key],
                             [(env.a['lot'], env.url, [env.files[1]])])
        groups, _ = identity_merge.read_snapshot(env.path)
        self.assertFalse(set(groups[env.a['key']].photos) & {'file:' + env.files[i] for i in (0, 2)})
        self.assertEqual(albums.for_delivery(env.path, env.a['lot']),
                         [(env.folder / 'media' / env.files[1]).read_bytes()])

    def test_listing_json_cannot_supply_accessories(self):
        env = self.env
        with storage.db(env.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.accessory_photos',json(?))",
                      (json.dumps(['/api/media/' + env.files[-1]]),))
            for group in storage.library(c):
                for offer in group['offers']:
                    self.assertNotIn('accessory_photos', offer)
        payload = env.payload()
        payload['labels'][env.files[2]] = 'accessory'
        env.review.clarify_photos(payload)
        with storage.db(env.path, read_only=True) as c:
            offers = {d['lot']: d for g in storage.library(c) for d in g['offers']}
            self.assertEqual(offers[env.a['lot']]['accessory_photos'], ['/api/media/' + env.files[2]])
            self.assertNotIn('accessory_photos', offers[env.b['lot']])

    def test_accessory_only_gallery_is_guarded_by_current_revision(self):
        env = self.env
        payload = env.payload()
        payload['labels'] = dict.fromkeys(env.files[:5], 'accessory')
        env.review.clarify_photos(payload)
        self.assertEqual(albums.for_delivery(env.path, env.a['lot']), [])
        with storage.db(env.path) as c:
            def current():
                return next(d for g in storage.library(c) for d in g['offers'] if d['lot'] == env.a['lot'])

            self.assertEqual(current()['photos'], [])
            self.assertEqual(current()['accessory_photos'], ['/api/media/' + n for n in env.files[:5]])
            albums.mark_promotional(env.folder, env.files[0], 'synthetic')
            self.assertEqual(current()['accessory_photos'], ['/api/media/' + n for n in env.files[1:5]])
            env.context(c, restricted=True)
            self.assertFalse(current().get('accessory_photos'))
            env.context(c)
            self.assertEqual(current()['accessory_photos'], ['/api/media/' + n for n in env.files[1:5]])
            storage.remember(c, 'feed-composition-media:album', env.files[1:5])
            self.assertFalse(current().get('accessory_photos'))

    def test_same_source_sibling_cannot_reuse_an_accessory(self):
        env = self.env
        with storage.db(env.path) as c:
            sibling = dict(env.a, lot='sibling', key='other', name='Other', character='Other')
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      ('sibling', 'other', json.dumps(sibling)))
            albums.attach(c, 'sibling', env.files[:5])
        payload = env.payload()
        payload['labels'][env.files[2]] = 'accessory'
        env.review.clarify_photos(payload)
        with storage.db(env.path, read_only=True) as c:
            projection = photo_clarification.Projection(c, env.keys)
            self.assertNotIn(env.files[2], projection.by_lot['sibling'].choices)
            self.assertFalse(photo_attribution.scoped(c, [sibling])['sibling'])
        self.assertEqual(albums.for_delivery(env.path, 'sibling'), [])
        with storage.db(env.path) as c:
            storage.remember(c, 'photo-assignment:sibling', ['/api/media/' + env.files[2]])
            self.assertEqual(photo_attribution.scoped(c, [env.a, sibling]), {env.a['lot']: [], 'sibling': []})
            self.assertFalse(photo_attribution.gallery(c, [env.a])[env.a['lot']][1])
        self.assertEqual(albums.for_delivery(env.path, 'sibling'), [])

    def prepare_accessory_cover(self):
        env = self.env
        payload = env.payload()
        payload['labels'][env.files[2]] = 'accessory'
        env.review.clarify_photos(payload)
        with storage.db(env.path) as c:
            family = c.execute('SELECT family FROM family_members WHERE edition=?', (env.a['key'],)).fetchone()[0]
            storage.remember(c, 'owner-family-presentation:' + family,
                             dict(title='Hero', cover=env.files[2]))

    def test_accessory_cannot_become_a_family_cover(self):
        self.prepare_accessory_cover()
        env = self.env
        url = '/api/media/' + env.files[2]

        def check(c, visible):
            grants = {}
            groups = project(storage.library(c), grants)
            group = next(g for g in groups if g['key'] == env.a['key'])
            self.assertNotIn('family_cover', group)
            self.assertNotIn('family_cover', group['offers'][0])
            self.assertEqual(group['offers'][0].get('accessory_photos', []), [url] if visible else [])
            self.assertEqual(url in grants, visible)
            self.assertEqual(photo_clarification.media_allowed(c, env.files[2]), visible)

        with storage.db(env.path) as c:
            check(c, True)
            env.context(c, restricted=True)
            check(c, False)
            env.context(c)
            check(c, True)
            storage.remember(c, 'feed-composition-media:album', env.files[3:5])
            check(c, False)

    def test_old_accessory_remains_excluded_after_lot_reimport(self):
        self.prepare_accessory_cover()
        env = self.env
        with storage.db(env.path) as c:
            c.execute("UPDATE listings SET lot='replacement', value=json_set(value,'$.lot','replacement') "
                      "WHERE lot=?", (env.a['lot'],))
            albums.attach(c, 'replacement', env.files[:5])
            family = c.execute('SELECT family FROM family_members WHERE edition=?', (env.a['key'],)).fetchone()[0]
            grants = {}
            group, = project(storage.library(c, family_ids={family}), grants)
            self.assertNotIn('family_cover', group)
            self.assertNotIn('family_cover', group['offers'][0])
            self.assertNotIn('/api/media/' + env.files[2], grants)

    def test_same_file_can_be_a_cover_for_an_independent_family(self):
        self.prepare_accessory_cover()
        env = self.env
        with storage.db(env.path) as c:
            family = c.execute('SELECT family FROM family_members WHERE edition=?', (env.b['key'],)).fetchone()[0]
            albums.attach(c, env.b['lot'], [env.files[2]])
            storage.remember(c, 'owner-family-presentation:' + family,
                             dict(title='Other Hero', cover=env.files[2]))
            groups = {g['key']: g for g in storage.library(c)}
            self.assertNotIn('family_cover', groups[env.a['key']])
            self.assertEqual(groups[env.b['key']]['family_cover'], '/api/media/' + env.files[2])
            self.assertEqual(groups[env.b['key']]['offers'][0]['photos'], ['/api/media/' + env.files[2]])
        groups, _ = identity_merge.read_snapshot(env.path)
        self.assertIn('file:' + env.files[2], groups[env.b['key']].photos)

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
