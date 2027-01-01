import json
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx

import photo_advice as advice
import photo_quality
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
        self.hub = Mock()
        self.hub.usage.return_value = {'ok': True}
        self.handler = Mock(side_effect=self.respond)
        self.client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.handler)))

    def respond(self, req):
        body = json.loads(req.content)
        schema = body['text']['format']['schema']
        return response(text=json.dumps({
            f: schema['properties'][f]['enum'][0] if i == 0 else 'joint'
            for i, f in enumerate(schema['required'])}))

    def process(self):
        return advice.process(self.f.review, self.hub, Event(), client=self.client)

    def test_local_first_clean_hints_never_close_review(self):
        self.assertEqual(self.process(), 5)
        with storage.db(self.f.path, read_only=True) as c:
            index, _ = self.f.review.current_questions(c)
            self.assertIn('AB', index.open_ids)
            self.assertCountEqual(index.photos['AB']['suggestions'].values(),
                                  ['этот персонаж'] + ['совместное фото'] * 4)
            self.assertIsNone(c.execute('select 1 from duplicate_review_answers').fetchone())
        self.assertEqual(self.process(), 0)
        self.handler.assert_called_once()
        sent = self.handler.call_args.args[0].content
        for marker in (self.f.a['lot'], self.f.url, self.f.files[0], 'Shop', '37500'):
            self.assertNotIn(marker.encode(), sent)
        self.hub.usage.assert_called_once()

    def test_hints_are_committed_against_the_same_accessory_filter(self):
        f = self.f
        with storage.db(f.path) as c:
            storage.remember(c, 'photo-clarification:prior', dict(lot=f.a['lot'], source=f.url,
                              labels={f.files[2]: 'accessory'}))
        self.assertEqual(self.process(), 4)
        self.assertEqual(self.process(), 0)
        self.handler.assert_called_once()
        with storage.db(f.path, read_only=True) as c:
            step = f.review.current_questions(c)[0].photos['AB']
            self.assertNotIn(f.files[2], step['suggestions'])
            self.assertEqual(len(step['suggestions']), 4)

    def test_no_file_or_public_channel_list_needed(self):
        (self.data / 'photo-sol-public.json').write_text('invalid')
        for flag in ('nsfw', 'rights_restricted', 'no_forward'):
            self.f.a[flag] = True
        self.f.a.update(nsfw_status='adult', character='2B / Йорха')
        with storage.db(self.f.path) as c:
            c.execute('UPDATE listings SET value=? WHERE lot=?',
                      (json.dumps(self.f.a), self.f.a['lot']))
        groups, _ = fixture.identity_merge.read_snapshot(self.f.path)
        self.f.spec['identity_revision'] = fixture.queue.identity_revision(groups, self.f.keys)
        self.assertEqual(self.process(), 5)
        self.assertIn('2B', self.handler.call_args.args[0].content.decode())

    def test_technical_limits_and_non_latin_names(self):
        self.assertEqual(advice._character({'character':'Ферн / Fern'}),'Fern')
        self.assertEqual(advice._character({'character':'Рэй Аянами'}),'Рэй Аянами')
        self.assertEqual(advice._character({'character':'A2'}),'A2')
        self.assertEqual(advice._character({'character':'2B'}),'2B')
        self.assertEqual(advice._character({'character':'アンジェラ'}),'アンジェラ')

    def test_shared_publication_and_originals_without_a_title_skip_inference(self):
        f = self.f
        for character, franchise in [('', ''), ('Оригинальный персонаж', 'Art Unknown'), ('Nora', '')]:
            with self.subTest(character=character):
                with storage.db(f.path) as c:
                    c.execute("""UPDATE listings SET value=json_set(value,'$.name','Moonlight',
                              '$.character',?,'$.franchise',?) WHERE lot=?""", (character, franchise, f.a['lot']))
                self.assertEqual(self.process(), 0)
                self.assertNotIn('photo-form', f.review.live_questions(set())['cases'][0]['html'])
        f.shared_post()
        self.assertEqual(self.process(), 0)
        self.handler.assert_not_called()
        self.hub.usage.assert_not_called()

    def test_legacy_cast_preserves_hints_and_quality_but_only_named_candidates_are_sent(self):
        f = self.f
        with storage.db(f.path) as c:
            for i, (character, franchise) in enumerate([('', ''), ('Неизвестный', 'Story'),
                                                        ('Nora', 'Без тайтла'), ('A2', 'Story')]):
                sibling = dict(f.a, lot=f'sibling{i}', key=f'other{i}', character=character, franchise=franchise)
                c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                          (sibling['lot'], sibling['key'], storage.dump(sibling)))
            album = f.review.current_questions(c)[0].photos['AB']['album']
            cast = ('', 'A2', 'Hero', 'Nora', 'Неизвестный')
            key = 'photo-advice:' + advice._hash([album.proof, cast, 'sol-medium-2'])
            storage.remember(c, key, dict.fromkeys(album.choices, 'character'))
            request, _, _ = advice.candidate(album, f.folder, album.choices)
            self.assertCountEqual(request['candidates'].values(), ['Hero', 'A2'])
            self.assertEqual(advice._key(album), key)
        self.assertEqual(self.process(), 0)
        self.handler.assert_not_called()
        self.hub.usage.assert_not_called()
        with patch.object(photo_quality, 'record'):
            f.review.clarify_photos(f.payload())
        with storage.db(f.path, read_only=True) as c:
            score = photo_quality.summary(c)
            self.assertEqual(score['albums'], 1)
            self.assertEqual(score['matched'], 1)
            self.assertEqual(score['unverified_albums'], 0)

    def test_only_unresolved_frames_with_no_shared_claim_are_sent(self):
        f = self.f
        with storage.db(f.path) as c:
            storage.remember(c, 'owner-gallery-order:' + f.a['lot'],
                             dict(url=f.url, shared=['/api/media/' + f.files[0]]))
            album = f.review.current_questions(c)[0].photos['AB']['album']
            _, mapping, _ = advice.candidate(album, f.folder, f.files)
            self.assertCountEqual([v for frames in mapping.values() for v in frames], f.files[1:5])
        self.assertEqual(self.process(), 4)
        self.handler.assert_called_once()

    def test_other_offer_frames_are_skipped_even_if_they_are_in_the_mixed_album(self):
        f = self.f
        with storage.db(f.path) as c:
            fixture.albums.attach(c, f.b['lot'], [f.files[0]])
            c.execute("UPDATE listings SET value=json_set(value,'$.photo_scope','shared') WHERE lot=?",
                      (f.b['lot'],))
            jobs = list(advice.pending(c, f.review, f.folder))
        self.assertTrue(jobs)
        for *_, (_, mapping, _) in jobs:
            self.assertNotIn(f.files[0], [name for group in mapping.values() for name in group])
        self.assertEqual(self.process(), 4)

    def test_restricted_copy_in_another_publication_is_never_sent(self):
        f = self.f
        with storage.db(f.path) as c:
            blocked = dict(f.a, lot='blocked', key='other', url='https://t.me/other/22',
                           source_restricted=True, source_fingerprint='other')
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      (blocked['lot'], blocked['key'], storage.dump(blocked)))
            fixture.albums.attach(c, blocked['lot'], [f.files[0]])
        self.assertEqual(self.process(), 4)
        self.assertEqual(f.client.get('/media/' + f.files[0]).status_code, 404)
        with storage.db(f.path, read_only=True) as c:
            album = f.review.current_questions(c)[0].photos['AB']['album']
            self.assertNotIn(f.files[0], advice.suggestions(c, album))

    def test_no_unresolved_frames_when_source_removed(self):
        with storage.db(self.f.path) as c:
            self.f.context(c, restricted=True)
        self.assertFalse(self.process())
        self.handler.assert_not_called()

    def test_blind_control(self):
        self.f.control()
        self.assertEqual(self.process(), 0)
        self.handler.assert_not_called()

    def test_shared_control_precedes_ordinary_question(self):
        f = self.f
        with storage.db(f.path) as c:
            q = storage.rows(c, 'interests')[0]
            third, = storage.transfer(c, 'interests', q, [dict(
                name='Hero', character='Hero', maker='Studio', scale='1/6', franchise='Story',
                date=fixture.now()[:10], price=100, status='stock', vendor='Seller', currency='RUB',
                url='https://t.me/third/123', height_cm=33)])[0]
            fixture.albums.attach(c, third['lot'], [f.files[-1]])
        f.review.replace_manifest(dict(cases=[dict(id='AC', kind='review',
            keys=sorted([f.a['key'], third['key']]), html='<div class="cards"></div>'), f.spec]))
        f.control()
        # Keep the family journal available while the signed plan is still inactive.
        with storage.db(f.path) as c:
            registry = storage.meta(c, fixture.nightly_review.REGISTRY)
            storage.remember(c, fixture.nightly_review.REGISTRY, dict(plans=[]))
            index, _ = f.review.current_questions(c)
            self.assertEqual(index.questions['AC']['route'], 'group')
            self.assertGreaterEqual(index.questions['AC']['priority'], 2)
            storage.remember(c, advice._key(index.photos['AC']['album']), {f.files[0]: 'other'})
        before = f.review.live_controls({'AC'}, versioned=True)
        cards = {card['id']: card['html'] for card in before['cases']}
        self.assertIn('Подсказка Sol', cards['AC'])
        self.assertNotIn('AC', before['archived'])
        with storage.db(f.path) as c:
            storage.remember(c, fixture.nightly_review.REGISTRY, registry)
        during = f.review.live_controls({'AC'}, versioned=True)
        self.assertIn('AC', during['archived'])
        self.assertNotIn('AC', during['question_revisions'])
        self.assertEqual([card['id'] for card in during['cases']], ['AB'])
        self.assertNotIn('Подсказка Sol', during['cases'][0]['html'])
        with storage.db(f.path, read_only=True) as c:
            index, _ = f.review.current_questions(c)
            self.assertIn('AB', index.open_ids)
            self.assertNotIn('AC', index.open_ids)
        self.assertEqual(self.process(), 0)
        self.handler.assert_not_called()
        f.review.clarify_photos(f.payload())
        with storage.db(f.path, read_only=True) as c:
            index, _ = f.review.current_questions(c)
            self.assertEqual(index.photos['AB']['step'], 'comparison')
            self.assertEqual(index.photos['AC']['step'], 'comparison')
        after = f.review.live_controls({'AC'}, versioned=True)
        self.assertNotIn('AC', after['archived'])
        cards = {card['id']: card['html'] for card in after['cases']}
        self.assertIn('data-step="comparison"', cards['AC'])
        self.assertNotIn('Подсказка Sol', cards['AC'])

    def test_control_does_not_hide_unrelated_mixed_album(self):
        f = self.f
        with storage.db(f.path) as c:
            q = storage.rows(c, 'interests')[0]
            third, = storage.transfer(c, 'interests', q, [dict(
                name='Hero', character='Hero', maker='Studio', scale='1/6', franchise='Story',
                date=fixture.now()[:10], price=100, status='stock', vendor='Seller', currency='RUB',
                url='https://t.me/third/123', photo_scope='shared', source_fingerprint='third',
                source_photo_count=1, height_cm=33)])[0]
            fixture.albums.attach(c, third['lot'], [f.files[-1]])
        f.review.replace_manifest(dict(cases=[dict(id='BC', kind='review',
            keys=sorted([f.b['key'], third['key']]), html='<div class="cards"></div>'), f.spec]))
        f.control()
        with storage.db(f.path, read_only=True) as c:
            index, _ = f.review.current_questions(c)
            self.assertEqual(index.photos['BC']['album'].lot, third['lot'])
            self.assertTrue(index.photos['BC']['advice_allowed'])
            self.assertFalse(index.photos['AB']['advice_allowed'])

    def test_clean_character_labels(self):
        self.assertEqual(advice._character({'character': '@seller', 'name': 'Hero'}), 'Hero')
        self.assertEqual(advice._character({'name': 'Hero +7 (900) 123-45-67 vk.com/id123'}), 'Hero')

        self.assertEqual(advice._character({'name': 'Hero https://example.org/p'}), 'Hero')
        self.assertEqual(advice._character({'character': 'Hero contact@example.org'}), 'Hero')

    def test_partial_hint_does_not_block_remaining_frames(self):
        with storage.db(self.f.path) as c:
            album = self.f.review.current_questions(c)[0].photos['AB']['album']
            storage.remember(c, advice._key(album), {self.f.files[0]:'ad'})
        self.assertEqual(self.process(), 4)
        with storage.db(self.f.path, read_only=True) as c:
            labels = advice.suggestions(c,album)
            self.assertEqual(len(labels),5)
            self.assertEqual(labels[self.f.files[0]],'ad')

    def test_source_changed_in_flight(self):
        def change(req):
            with storage.db(self.f.path) as c:
                self.f.context(c, restricted=True)
            return self.respond(req)
        self.handler.side_effect = change
        self.assertEqual(self.process(), 0)
        self.handler.assert_called_once()
        self.hub.usage.assert_called_once()
        with storage.db(self.f.path, read_only=True) as c:
            self.assertIsNone(c.execute("select 1 from metadata where key glob 'photo-advice:*'").fetchone())

    def large_album(self):
        from io import BytesIO
        from PIL import Image
        import albums
        files = list(self.f.files[:5])
        for i in range(8):
            b = BytesIO()
            Image.new('RGB', (90, 90), (34, i * 30, 27)).save(b, 'PNG')
            files.append(albums.cache(self.data, b.getvalue()))
        with storage.db(self.f.path) as c:
            storage.remember(c, 'feed-composition-media:album', files)

    def test_unknown_batch_does_not_block_next_or_replay_on_later_ticks(self):
        self.large_album()

        def send(req):
            if self.handler.call_count == 1:
                raise httpx.ReadTimeout('synthetic provider detail')
            return self.respond(req)

        self.handler.side_effect = send
        self.assertEqual(self.process(), 0)
        self.assertEqual(self.process(), 1)
        self.assertEqual(self.process(), 0)
        self.assertEqual(self.handler.call_count, 2)
        self.assertEqual(self.hub.usage.call_count, 2)
        with photo_sol._ledger(self.data) as db:
            rows = db.execute('SELECT result FROM calls ORDER BY rowid').fetchall()
            self.assertEqual(json.loads(rows[0][0])['reason'], 'read_timeout')
            self.assertNotIn('synthetic provider detail', rows[0][0])
            self.assertEqual(json.loads(rows[1][0])['status'], 'ok')
        with storage.db(self.f.path, read_only=True) as c:
            index, _ = self.f.review.current_questions(c)
            self.assertEqual(len(index.photos['AB']['suggestions']), 1)
            self.assertIn('AB', index.open_ids)

    def test_large_album_is_split_without_losing_frames(self):
        self.large_album()
        self.assertEqual(self.process(), 12)
        self.assertEqual(self.process(), 1)
        self.assertEqual(self.process(), 0)
        self.assertEqual(self.handler.call_count, 2)

    def test_cached_bill_survives_missing_hints_without_another_charge(self):
        self.assertEqual(self.process(), 5)
        with storage.db(self.f.path) as c:
            c.execute("delete from metadata where key glob 'photo-advice:*'")
        self.assertEqual(self.process(), 5)
        self.handler.assert_called_once()
        self.hub.usage.assert_called_once()
