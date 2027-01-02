"""Synthetic mixed albums for the ordinary and sampled review paths."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

import albums
import batch_review
import category_recheck
import duplicate_review_queue as queue
import feed_composition
import identity_merge
import historical_photos
import nightly_review
import nsfw_policy
import photo_clarification
import review_media
import storage
from domain import Settings, digest, now
from duplicate_review_live import Review, create_app
from duplicate_review_pilot import pilot_signature


class PhotoTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / 'personal.sqlite'
        storage.setup(self.path)
        self.files = []
        for color in ('red', 'green', 'blue', 'gold', 'black', 'white'):
            buffer = BytesIO()
            Image.new('RGB', (80, 80), color).save(buffer, 'PNG')
            self.files.append(albums.cache(self.folder, buffer.getvalue()))
        self.source = 'https://t.me/figures'
        self.url = self.source + '/100'
        self.fingerprint = digest('Synthetic gallery')
        self.report = self.folder / 'review.html'
        with storage.db(self.path) as c:
            q = dict(Settings(query='Hero', kind='Персонаж').model_dump(), revision='test')
            q['id'] = storage.save(c, 'interests', q)
            shop = dict(name='Shop', sources=[dict(url=self.source, role='Все данные')])
            shop['id'] = storage.save(c, 'shops', shop)
            base = dict(name='Hero', character='Hero', maker='Studio', scale='1/6', franchise='Story',
                        date=now()[:10], price=37500, status='preorder', vendor='Shop', currency='RUB',
                        shop_id=shop['id'])
            self.a, self.b = storage.transfer(c, 'interests', q, [
                dict(base, url=self.url, source_fingerprint=self.fingerprint, source_photo_count=5,
                     photo_scope='shared', height_cm=30, evidence='Артикул 12345'),
                dict(base, url='https://t.me/seller/123', source_fingerprint='different', height_cm=31,
                     evidence='Артикул 12346', vendor='Seller', source_photo_count=1)])[0]
            albums.attach(c, self.a['lot'], self.files[:5])
            albums.attach(c, self.b['lot'], [self.files[-1]])
            self.context(c)
        self.keys = sorted([self.a['key'], self.b['key']])
        groups, _ = identity_merge.read_snapshot(self.path)
        self.spec = dict(id='AB', kind='review', keys=self.keys, reason='Совпадение кадров',
                         identity_revision=queue.identity_revision(groups, self.keys))
        self.spec['html'] = queue.section(self.spec, [
            queue.identity_card(groups[key], self.folder, chr(65+i)) for i, key in enumerate(self.keys)])
        self.manifest = dict(cases=[self.spec])
        self.review = Review(self.path, self.manifest)
        self.addCleanup(self.review.close_history)
        self.enterContext(patch('duplicate_review_learning.predict_before_answer'))
        self.client = TestClient(create_app(self.review, self.report, 'test-token', 8792),
                                 base_url='http://127.0.0.1:8792', headers={'X-Review-Token': 'test-token'})

    def context(self, c, restricted=False):
        report = dict(url=self.url, source=self.source, version=feed_composition.VERSION,
                      source_fingerprint=self.fingerprint, fingerprint='post', revision='album',
                      mixed_reason='multiple_products', price_scope='unit',
                      products=[dict(state='matched'), dict(state='restricted' if restricted else 'matched')])
        storage.remember(c, feed_composition._context_key(self.url), 'feed-composition:test')
        storage.remember(c, 'feed-composition:test', report)
        storage.remember(c, 'feed-composition-mixed:' + digest(self.url, self.fingerprint), True)
        storage.remember(c, 'feed-composition-media:album', self.files[:5])

    def control(self):
        groups, _ = identity_merge.read_snapshot(self.path)
        item = dict(case_id='AB', kind='identity', keys=self.keys, decision='distinct', confidence=.97,
                    revision=batch_review.identity_revision(groups, self.keys))
        plan = dict(id='night', groups=[dict(id='group', sample=['AB'], proposals=[item])])
        with storage.db(self.path) as c:
            storage.remember(c, nightly_review.REGISTRY, dict(plans=['night']))
            storage.remember(c, 'review-batch-plan:night',
                             dict(plan=plan, signature=pilot_signature(plan), authorized=True))
        with closing(sqlite3.connect(self.path.with_name('nsfw-retrained-audit.sqlite'))) as c, c:
            c.execute('CREATE TABLE family_review_plan(signature,plan_json)')
            c.execute('CREATE TABLE family_review_followups(signature,plan_json)')
            c.execute('CREATE TABLE family_review_answers(case_id)')
            family = dict(rows=[])
            c.execute('INSERT INTO family_review_plan VALUES (?,?)', (pilot_signature(family), json.dumps(family)))

    def payload(self):
        version = self.review.live_questions(set())['question_revisions']['AB']
        return dict(case_id='AB', revision=version,
                    labels=dict(zip(self.files, ('character', 'shared', 'other', 'ad', 'unsure'))))

    def assert_deferred(self, reason=None):
        with storage.db(self.path, read_only=True) as c:
            index, _ = self.review.current_questions(c)
            self.assertNotIn('AB', index.open_ids)
            self.assertEqual(index.questions['AB']['state'], 'recovery')
            self.assertEqual(index.photos['AB']['step'], 'waiting')
            if reason:
                self.assertEqual(index.photos['AB']['reason'], reason)
        for mode in ('questions', 'nightly', 'nightly&versioned=1'):
            if mode.startswith('nightly') and not self.path.with_name('nsfw-retrained-audit.sqlite').exists():
                continue
            for known in ('', 'AB,AB#previous'):
                response = self.client.get('/api/queue?controls=' + mode + '&known=' + known)
                self.assertEqual(response.status_code, 200)
                result = response.json()
                self.assertEqual(result['cases'], [])
                self.assertNotIn('AB', result['controls'])
                self.assertNotIn('AB', result.get('manual', []))
                self.assertNotIn('AB', result['question_revisions'])
                self.assertNotIn('AB', result.get('manual_revisions', {}))
                self.assertNotIn('AB', result.get('control_banners', {}))
                if known:
                    self.assertIn('AB', result['archived'])
                    self.assertIn('AB', result['deferred'])
        legacy = self.review.additions(0)
        self.assertEqual(legacy['cases'], [])
        self.assertEqual(legacy['total'], 0)
        self.assertIn('AB', legacy['archived'])
        self.assertEqual(self.review.additions(1)['archived'], ['AB'])
        queue.assemble(self.report, self.manifest, 'test-token', 8792, set())
        html = self.report.read_text('utf-8')
        self.assertNotIn('data-id="AB"', html)
        self.assertNotIn(self.url, html)
        self.assertNotIn(self.files[0], html)

    def test_restricted_control_is_hidden_then_returns_to_the_same_open_tab(self):
        import unified_review
        self.control()
        before = self.payload()
        known = {'AB', 'AB#' + before['revision']}
        with storage.db(self.path) as c:
            self.context(c, restricted=True)
        self.assert_deferred(photo_clarification.PROTECTED)
        (self.folder / 'duplicate-review-current.json').write_text(json.dumps(self.manifest), 'utf-8')
        with storage.db(self.path, read_only=True) as c, closing(sqlite3.connect(
                self.path.with_name('nsfw-retrained-audit.sqlite'))) as audit:
            cards, _ = unified_review.current_cases(self.folder, [self.spec], c, audit, [])
            self.assertEqual(cards, [])
        self.assertEqual(self.client.post('/api/photos', json=before).status_code, 409)
        with storage.db(self.path) as c:
            self.context(c)
        for result in (self.review.live_controls(known, versioned=True), self.review.live_questions(known)):
            self.assertNotIn('AB', result['archived'])
            self.assertEqual(result['controls'], ['AB'])
            self.assertEqual(result['question_revisions']['AB'], before['revision'])
        self.assertFalse(self.review.state())

    def test_ordinary_stages_are_separate_from_owner_decisions(self):
        info = self.review.live_questions(set())
        html = info['cases'][0]['html']
        self.assertIn('data-step="photos"', html)
        self.assertIn('На каких фото только Hero?', html)
        self.assertIn('Цена за одну фигурку', html)
        self.assertNotIn('class="decision"', html)
        self.assertEqual(html.count('class="photo-check"'), 5)
        self.assertEqual(self.client.post('/api/decisions', json={'AB': {'decision': 'same'}}).status_code, 409)
        payload = self.payload()
        self.assertEqual(self.client.post('/api/photos', json=payload, headers={'X-Review-Token': 'other'}).status_code, 403)
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 200)
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 200)
        self.assertEqual(self.client.post('/api/photos', json=dict(payload, labels={})).status_code, 409)
        self.assertFalse(self.review.state())
        info = self.review.live_questions({'AB#' + payload['revision']})
        html = info['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertNotIn('class="photo-check"', html)
        self.assertIn('Совместный кадр', html)
        for frame in self.files[2:5]:
            self.assertNotIn(frame, html)
        self.assertNotEqual(info['question_revisions']['AB'], payload['revision'])
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(photo_clarification.confirmed(c, self.a, self.files), ['/api/media/' + self.files[0]])
            self.assertEqual(c.execute("SELECT count(*) FROM metadata WHERE key LIKE 'photo-clarification:%'").fetchone()[0], 1)
            self.assertFalse(c.execute('SELECT 1 FROM duplicate_feedback').fetchone())
        with self.assertRaises(ValueError):
            self.review.submit({'AB': {'decision': 'same', 'question_revision': payload['revision']}})
        self.assertEqual(self.review.submit({'AB': {'decision': 'distinct',
            'question_revision': info['question_revisions']['AB']}}, acknowledge=True)['AB']['status'], 'waiting')
        self.assertEqual(self.review.additions(0)['total'], 1)
        self.assertNotIn('AB', self.review.live_questions(set())['question_revisions'])

    def test_suggestions_are_read_only_and_never_select_or_close_a_question(self):
        first = self.review.live_questions(set())
        notes = dict(zip(self.files, ('character', 'other', 'shared', 'ad', 'unsure', 'character')))
        notes['unrelated.png'] = 'other'
        provider = SimpleNamespace(suggestions=lambda c, album: notes)
        with patch.dict(sys.modules, photo_advice=provider):
            current = self.review.live_questions(set())
            self.assertEqual(first['question_revisions'], current['question_revisions'])
            html = current['cases'][0]['html']
            self.assertEqual(html.count('Подсказка Sol'), 5)
            self.assertIn('другой персонаж', html)
            self.assertNotIn('unrelated.png', html)
            self.assertNotIn(self.files[-1], html)
            self.assertNotIn(' checked', html)
            self.assertNotIn(' selected', html)
            self.assertEqual(self.client.get('/api/queue?controls=questions',
                headers={'X-Review-Token': 'other'}).status_code, 403)
            self.assertEqual(self.client.get('/api/queue?controls=nightly&versioned=1',
                headers={'X-Review-Token': 'other'}).status_code, 403)
            self.assertFalse(self.review.state())
            with storage.db(self.path, read_only=True) as c:
                self.assertFalse(c.execute('SELECT 1 FROM duplicate_feedback').fetchone())
                self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key LIKE 'photo-clarification:%'").fetchone())
            labels = dict(zip(self.files[:5], ('other', 'character', 'shared', 'ad', 'unsure')))
            self.review.clarify_photos(dict(case_id='AB', revision=first['question_revisions']['AB'], labels=labels))
            html = self.review.live_questions(set())['cases'][0]['html']
            self.assertNotIn('Подсказка Sol', html)
            self.assertIn(self.files[1], html)
            self.assertNotIn(self.files[0], html)

    def test_control_never_shows_cached_advice_from_an_ordinary_question(self):
        import photo_advice
        with storage.db(self.path) as c:
            index, _ = self.review.current_questions(c)
            album = index.photos['AB']['album']
            storage.remember(c, photo_advice._key(album), {self.files[0]: 'other'})
        ordinary = self.review.live_questions(set())
        self.assertIn('Подсказка Sol', ordinary['cases'][0]['html'])
        saved = dict(self.spec, html=ordinary['cases'][0]['html'])
        self.control()
        old = {'AB', 'AB#' + ordinary['question_revisions']['AB']}
        for result in (self.review.live_controls(old, versioned=True), self.review.live_questions(old)):
            self.assertIn('data-step="photos"', result['cases'][0]['html'])
            self.assertNotIn('Подсказка Sol', result['cases'][0]['html'])
        with storage.db(self.path, read_only=True) as c:
            index, _ = self.review.current_questions(c)
            self.assertEqual(index.photos['AB']['suggestions'], {})
        queue.assemble(self.report, dict(cases=[saved]), 'test-token', 8792, set(), pilot=True)
        self.assertNotIn('Подсказка Sol', self.report.read_text('utf-8'))

    def test_advice_is_limited_to_current_allowed_choices(self):
        def suggestions(c, album):
            return {self.files[0]: 'character', self.files[1]: 'other', self.files[2]: '<script>',
                    self.files[3]: ['character'], self.files[-1]: 'shared'}
        with patch.dict(sys.modules, photo_advice=SimpleNamespace(suggestions=suggestions)):
            html = self.review.live_questions(set())['cases'][0]['html']
            self.assertEqual(html.count('Подсказка Sol'), 2)
            self.assertNotIn('<script>', html)
            with storage.db(self.path) as c:
                storage.remember(c, 'feed-composition-media:album', self.files[1:5])
            html = self.review.live_questions(set())['cases'][0]['html']
            self.assertEqual(html.count('Подсказка Sol'), 1)
            self.assertNotIn(self.files[0], html)
            with storage.db(self.path) as c:
                self.context(c, restricted=True)
            self.assert_deferred(photo_clarification.PROTECTED)
        with patch.dict(sys.modules, photo_advice=SimpleNamespace()):
            with storage.db(self.path) as c:
                self.context(c)
            self.assertNotIn('Подсказка Sol', self.review.live_questions(set())['cases'][0]['html'])

    def test_control_keeps_case_and_sample_and_requires_fresh_revision(self):
        self.control()
        result = self.review.live_controls(set(), versioned=True)
        self.assertEqual(result['controls'], ['AB'])
        self.assertIn('data-step="photos"', result['cases'][0]['html'])
        payload = self.payload()
        self.review.clarify_photos(payload)
        result = self.review.live_controls({'AB', 'AB#' + payload['revision']}, versioned=True)
        self.assertEqual(result['controls'], ['AB'])
        self.assertIn('data-step="comparison"', result['cases'][0]['html'])
        self.assertIn('pilot-proposal', result['cases'][0]['html'])
        self.assertNotIn('97%', result['cases'][0]['html'])
        self.assertNotIn(queue.IDENTITY_OPTIONS['distinct'], result['control_banners']['AB'])
        self.assertNotIn('97%', result['control_banners']['AB'])
        self.assertFalse(self.review.state())
        self.assertEqual(self.review.submit({'AB': {'decision': 'distinct',
            'question_revision': result['question_revisions']['AB']}}, acknowledge=True)['AB']['status'], 'waiting')

    def test_waiting_owner_answer_is_rechecked_before_merge(self):
        self.review.clarify_photos(self.payload())
        version = self.review.live_questions(set())['question_revisions']['AB']
        answer = dict(decision='same', question_revision=version, note='Сверено')
        self.assertEqual(self.review.submit({'AB': answer}, acknowledge=True)['AB']['status'], 'waiting')
        with storage.db(self.path) as c:
            self.context(c, restricted=True)
        self.review.retry()
        saved = self.review.state()['AB']
        self.assertEqual((saved['status'], saved['decision'], saved['note']), ('review', 'same', 'Сверено'))
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0], 2)
            self.assertNotEqual(c.execute('SELECT decision FROM duplicate_feedback').fetchone()[0], 'same')
        self.review.retry()
        self.assertEqual(self.review.state()['AB'], saved)

    def test_waiting_owner_answer_survives_restart_and_reordered_files(self):
        self.review.clarify_photos(self.payload())
        version = self.review.live_questions(set())['question_revisions']['AB']
        self.review.submit({'AB': dict(decision='same', question_revision=version)}, acknowledge=True)
        with storage.db(self.path) as c:
            storage.remember(c, 'feed-composition-media:album', self.files[:5][::-1])
        reopened = Review(self.path, self.manifest)
        reopened.retry()
        self.assertEqual(reopened.state()['AB']['status'], 'applied')

    def test_stale_waiting_answer_cannot_close_a_strong_transitive_pair(self):
        self.review.clarify_photos(self.payload())
        with storage.db(self.path) as c:
            q = storage.rows(c, 'interests')[0]
            third, = storage.transfer(c, 'interests', q, [dict(
                name='Hero', character='Hero', maker='Studio', scale='1/6', franchise='Story',
                date=now()[:10], price=100, status='stock', vendor='Seller', currency='RUB',
                url='https://t.me/third/123', height_cm=33)])[0]
            albums.attach(c, third['lot'], [self.files[-1]])
        cases = [self.spec, dict(id='BC', kind='review', keys=sorted([self.b['key'], third['key']]),
                                 html='<div class="cards"></div>'),
                 dict(id='AC', kind='review', keys=sorted([self.a['key'], third['key']]),
                      html='<div class="cards"></div>')]
        self.review.replace_manifest(dict(cases=cases))
        with storage.db(self.path) as c:
            c.execute('''INSERT INTO duplicate_review_features(case_id,left_key,right_key,scope,features,captured)
                         VALUES(?,?,?,?,?,?)''', ('AC', *cases[-1]['keys'], 'scope',
                         json.dumps(dict(strong=True, warnings=[], trusted=2)), now()))
        revision = self.review.live_questions(set())['question_revisions']['AB']
        self.review.submit({'AB': dict(decision='same', question_revision=revision),
                            'BC': dict(decision='same')}, acknowledge=True)
        with storage.db(self.path) as c:
            storage.remember(c, 'feed-composition-media:album', self.files[1:5])
        self.review.retry()
        self.assertEqual(self.review.state()['AB']['status'], 'review')
        self.assertNotIn('AC', self.review.state())
        with storage.db(self.path, read_only=True) as c:
            self.assertFalse(c.execute('SELECT 1 FROM duplicate_review_derived').fetchone())
            self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0], 3)

    def test_restricted_neighbor_never_leaks_to_html_or_queue(self):
        with storage.db(self.path) as c:
            self.context(c, restricted=True)
        self.assert_deferred(photo_clarification.PROTECTED)
        with self.assertRaises(ValueError):
            self.review.submit({'AB': {'decision': 'same'}})
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 404)

    def test_source_only_album_survives_reordering_but_not_file_change(self):
        with storage.db(self.path) as c:
            c.execute('DELETE FROM albums WHERE lot=?', (self.a['lot'],))
        payload = self.payload()
        with storage.db(self.path) as c:
            storage.remember(c, 'feed-composition-media:album', self.files[:5][::-1])
        self.assertEqual(self.payload(), payload)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 200)
        with storage.db(self.path) as c:
            storage.remember(c, 'feed-composition-media:album', self.files[1:])
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 409)

    def test_old_detached_frame_stays_blocked_after_source_album_reset(self):
        with storage.db(self.path) as c:
            c.execute('DELETE FROM albums WHERE lot=?', (self.a['lot'],))
            self.context(c, restricted=True)
        path = '/media/' + self.files[0]
        self.assertEqual(self.client.get(path).status_code, 404)
        with storage.db(self.path) as c:
            c.execute("DELETE FROM metadata WHERE key='feed-composition-media:album'")
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_category_only_frame_requires_current_receipt(self):
        with storage.db(self.path) as c:
            item = dict(self.b, url='https://t.me/other/34', photo_scope='')
            storage.save(c, 'nsfw_reviews', dict(item=item, items=[item], state='pending',
                                                  key=nsfw_policy.identity(item)))
            name = self.files[0]
            c.execute('DELETE FROM albums WHERE lot=?', (self.a['lot'],))
            c.execute("DELETE FROM metadata WHERE key='feed-composition-media:album'")
            storage.remember(c, review_media.key(item), dict(files=[name], feed_version='fresh'))
            storage.remember(c, 'feed:latest:' + digest(item.get('source_url') or 'https://t.me/other', item['url']), 'fresh')
        self.assertEqual(self.client.get('/media/' + name).status_code, 200)
        with storage.db(self.path) as c:
            storage.remember(c, 'feed:latest:' + digest(item.get('source_url') or 'https://t.me/other', item['url']), 'changed')
        self.assertEqual(self.client.get('/media/' + name).status_code, 404)

    def test_category_media_uses_only_clarified_portrait_for_detached_or_old_album(self):
        with storage.db(self.path) as c:
            c.execute('DELETE FROM albums WHERE lot=?', (self.a['lot'],))
        self.review.clarify_photos(self.payload())
        row = dict(item=self.a, items=[self.a], key=nsfw_policy.identity(self.a))
        with storage.db(self.path) as c:
            files, shared, _ = queue.category_media(c, row, self.folder)
            self.assertEqual(files, ['media/' + self.files[0]])
            self.assertFalse(shared)
            albums.attach(c, self.a['lot'], self.files[:5])
            self.assertEqual(queue.category_media(c, row, self.folder)[0], ['media/' + self.files[0]])
            storage.remember(c, 'feed-composition-media:album', self.files[1:5])
            self.assertEqual(queue.category_media(c, row, self.folder)[0], [])

    def test_restricted_category_is_hidden_and_original_category_actions_return(self):
        with storage.db(self.path) as c:
            storage.save(c, 'interests', dict(kind='NSFW', query='NSFW', paused=False))
            row = dict(item=self.a, items=[self.a], state='pending', key=nsfw_policy.identity(self.a))
            row['id'] = storage.save(c, nsfw_policy.REVIEW_KIND, row)
            cid = queue.nsfw_revision(c, row)
            spec = dict(id=cid, kind='nsfw', reason='Сверка', review_id=row['id'], review_key=row['key'], keys=[])
            spec['html'] = queue.section(spec, [])
            self.context(c, restricted=True)
        self.review.replace_manifest(dict(cases=[spec]))
        for result in (self.review.live_questions({cid}), self.review.additions(0)):
            self.assertEqual(result['cases'], [])
            self.assertIn(cid, result['archived'])
        self.assertEqual(self.client.post('/api/decisions', json={cid: {'decision': 'adult'}}).status_code, 409)
        with storage.db(self.path) as c:
            self.context(c)
        result = self.review.live_questions({cid})
        self.assertNotIn(cid, result['archived'])
        self.assertEqual(result['cases'][0]['id'], cid)
        self.assertIn('value="adult"', result['cases'][0]['html'])
        self.assertIn('value="excluded"', result['cases'][0]['html'])
        self.assertFalse(self.review.state())

    def test_category_age_restrictions_cover_reason_feedback_and_secondary_sources(self):
        with storage.db(self.path) as c:
            item = dict(self.b, url='https://t.me/other/34', photo_scope='')
            row = dict(item=item, items=[item, self.a], state='pending', key=nsfw_policy.identity(item))
            row['id'] = storage.save(c, 'nsfw_reviews', dict(row, reason='Персонажу 17 лет'))
            name = self.files[0]
            c.execute('DELETE FROM albums WHERE lot=?', (self.a['lot'],))
            c.execute("DELETE FROM metadata WHERE key='feed-composition-media:album'")
            storage.remember(c, review_media.key(item), dict(files=[name]))
        self.assertEqual(self.client.get('/media/' + name).status_code, 404)
        self.assert_deferred(photo_clarification.PROTECTED)
        with storage.db(self.path) as c:
            storage.save(c, 'nsfw_reviews', row)
            storage.remember(c, 'nsfw:feedback:' + row['key'], dict(reason='Персонажу 17 лет'))
        self.assertEqual(self.client.get('/media/' + name).status_code, 404)
        self.assert_deferred(photo_clarification.PROTECTED)

    def test_protected_source_never_passes_legacy_no_html_check(self):
        self.spec.pop('html')
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.url','https://t.me/c/100/3') WHERE lot=?",
                      (self.a['lot'],))
        self.assert_deferred(photo_clarification.PROTECTED)
        self.assertEqual(self.client.post('/api/decisions', json={'AB': {'decision': 'same'}}).status_code, 409)

    def shared_post(self, *, detached=False):
        """Two originals sold from the same album with individual prices."""
        with storage.db(self.path) as c:
            if not detached:
                c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            for item, name, price in [(self.a, 'Aimu', 698), (self.b, 'Sino', 720)]:
                offer = dict(item, name=name+' 1/6', character=name, maker='Workshop',
                             franchise='', url=self.url, vendor='Shop', photo_scope='shared',
                             source_fingerprint=self.fingerprint, source_photo_count=5,
                             price=price, currency='CNY', evidence=f'За одну фигурку — {price} CNY')
                c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(offer), item['lot']))
                if detached:
                    c.execute('DELETE FROM albums WHERE lot=?', (item['lot'],))
                else:
                    albums.attach(c, item['lot'], self.files[:5])

    def test_one_publication_has_one_gallery_and_two_quotes(self):
        for detached in (False, True):
            with self.subTest(detached=detached):
                with storage.db(self.path) as c:
                    self.context(c)
                self.shared_post(detached=detached)
                with patch.object(photo_clarification, 'media_allowed', side_effect=AssertionError('per-frame lookup')):
                    info = self.review.live_questions(set())
                html = info['cases'][0]['html']
                self.assertIn('data-step="comparison"', html)
                self.assertIn('Общая галерея публикации', html)
                self.assertEqual(html.count('class="zoom"'), 1)
                for term in ('Aimu', 'Sino', '698 CNY', '720 CNY', 'За одну фигурку'):
                    self.assertIn(term, html)
                for name in self.files[:5]:
                    self.assertIn(name, html)
                self.assertNotIn(self.files[-1], html)
                self.assertNotIn('Фото с подтверждённой привязкой', html)
                self.assertNotIn('photo-form', html)
                with storage.db(self.path, read_only=True) as c:
                    self.assertIsNone(photo_clarification.confirmed(c, self.a, self.files))
                    self.assertFalse(c.execute('SELECT 1 FROM duplicate_feedback').fetchone())
                    self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key GLOB 'photo-clarification:*'").fetchone())

    def package_comparison(self, *, reverse=False, changes=None):
        self.shared_post()
        with storage.db(self.path) as c:
            values = [
                dict(variant='', evidence='Цена позиции 14 820 ₽. Другая комплектация — 19 500 ₽. Остаток 9 200 ₽.'),
                dict(variant='С плащом', evidence='Полная стоимость комплектации с плащом 14 820 ₽.'),
            ]
            for i, key in enumerate(self.keys):
                fields = dict(name='Moonlight', character='Lyra', franchise='Sky', price=14820,
                              currency='RUB', height_cm=24, **values[i])
                fields.update((changes or {}).get(i, {}))
                row = json.loads(c.execute('SELECT value FROM listings WHERE edition=?', (key,)).fetchone()[0])
                c.execute('UPDATE listings SET value=? WHERE edition=?', (storage.dump(row | fields), key))
            projection = photo_clarification.Projection(c, self.keys)
            spec = dict(self.spec, keys=self.keys[::-1] if reverse else self.keys)
            photos = photo_clarification.project(projection, spec)
            self.assertEqual(photos['step'], 'comparison')
            self.assertTrue(photos['gallery'])
            return spec, photos

    def test_shared_comparison_separates_unknown_package_from_another_price(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                spec, photos = self.package_comparison(reverse=reverse)
                before = photo_clarification.comparison_proof(spec, photos)
                html = queue.photo_card(spec, photos, 'fresh')['html']
                header, cards = html.split('<div class="cards">', 1)
                empty, named = ('B', 'A') if reverse else ('A', 'B')
                for text in (f'{empty} · 14 820 ₽ · Комплектация не указана',
                             f'{named} · 14 820 ₽ · С плащом'):
                    self.assertIn(text, header)
                    self.assertIn(text, cards)
                self.assertIn(f'В {empty} тоже «С плащом»? Обе записи по 14 820 ₽.', header)
                self.assertIn(f'В примечании {empty} сумма 19 500 ₽ относится к другой комплектации.', header)
                self.assertIn('<p class="shared-question" data-package-hint>', header)
                self.assertIn('<span data-package-hint>В примечании', header)
                self.assertEqual(html.count('data-package-hint'), 2)
                self.assertNotIn('Остаток', header)
                self.assertEqual(html.count('<details'), 2)
                for side in photos['sides']:
                    self.assertIn(side[0].item['evidence'], html)
                self.assertEqual(before, photo_clarification.comparison_proof(spec, photos))
                self.assertEqual(html.count('class="zoom"'), 1)

    def test_shared_terms_show_verified_price_labels_only_for_the_missing_lot(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                spec, photos = self.package_comparison(reverse=reverse)
                empty, named = (1, 0) if reverse else (0, 1)
                item = photos['sides'][empty][0].item
                other = photos['sides'][named][0].item
                photos['price_labels'] = {item['lot']: 'С плащом', other['lot']: 'Ошибочный ярлык'}
                html = queue.photo_card(spec, photos, 'fresh')['html']
                letter = 'AB'[empty]
                self.assertEqual(html.count(f'{letter} · 14 820 ₽ · С плащом (по цене в посте)'), 2)
                self.assertNotIn('Комплектация не указана', html)
                self.assertNotIn('Ошибочный ярлык', html)
                self.assertNotIn('тоже «', html)
                self.assertIn(f'В примечании {letter} сумма 19 500 ₽', html)
                self.assertEqual(item['variant'], '')
                self.assertEqual(html.count('data-package-label'), 2)
                self.assertEqual(html.count('class="zoom"'), 1)
                self.assertIn('value="uncertain"', html)
                self.assertNotIn(' selected', html)

    def test_price_label_is_escaped_and_excluded_from_signed_cards(self):
        spec, photos = self.package_comparison()
        lot = photos['sides'][0][0].lot
        photos['price_labels'] = {lot: '<em>С плащом</em> & "значок"'}
        spec['html'] = '<p class="shared-question">Проверить состав набора?</p>' + spec['html']
        html = queue.photo_card(spec, photos, 'fresh')['html']
        self.assertIn(queue.esc(photos['price_labels'][lot]), html)
        self.assertNotIn('<em>', html)
        self.assertIn('Проверить состав набора?', html)
        for marker in (dict(signed_pilot=True), dict(nightly_control=True), dict(reason='Контрольная выборка.')):
            html = queue.photo_card(dict(spec, **marker), photos, 'fresh')['html']
            self.assertNotIn('по цене в посте', html)
            self.assertNotIn('data-package-label', html)
            self.assertIn('Проверить состав набора?', html)
            self.assertIn('A · 14 820 ₽ · Комплектация не указана', html)
            self.assertIn('B · 14 820 ₽ · С плащом', html)
        photos['price_labels'] = {lot: ' ', 'unrelated': 'Чужая версия'}
        html = queue.photo_card(spec, photos, 'fresh')['html']
        self.assertNotIn('по цене в посте', html)
        self.assertNotIn('Чужая версия', html)
        self.assertIn('Комплектация не указана', html)

    def test_shared_terms_accept_a_localized_title_and_preserve_missing_fields(self):
        spec, photos = self.package_comparison(changes={
            0: dict(character='Лира / Lyra', franchise='Небо / Sky', price=14820.0),
            1: dict(character='Лира', franchise='Sky', model_family='Lyra 1/6', price=14820.0)})
        first = photos['sides'][0][0].item
        del first['variant']
        html = queue.photo_card(spec, photos, 'fresh')['html']
        self.assertIn('В A тоже «С плащом»? Обе записи по 14 820 ₽.', html)
        for field, value in [('price', None), ('currency', None), ('price', '14820'), ('price', False)]:
            with self.subTest(field=field, value=value):
                for side in photos['sides']:
                    item = side[0].item
                    original = item[field]
                    if value is None:
                        del item[field]
                    else:
                        item[field] = value
                    html = queue.photo_card(spec, photos, 'fresh')['html']
                    self.assertIn('Цена неизвестна', html)
                    self.assertNotIn('Обе записи по', html)
                    item[field] = original

    def test_shared_terms_do_not_infer_a_package_from_conflicting_or_missing_data(self):
        for changes in ({1: dict(price=18000)}, {0: dict(price=None)}, {0: dict(currency='')},
                        {1: dict(currency='CNY')}, {1: dict(character='Luna')},
                        {1: dict(maker='Other Studio')}, {1: dict(model_family='Summer'), 0: dict(model_family='Winter')},
                        {0: dict(variant='Без плаща')}, {1: dict(variant='  ')}):
            with self.subTest(changes=changes):
                spec, photos = self.package_comparison(changes=changes)
                html = queue.photo_card(spec, photos, 'fresh')['html']
                self.assertNotIn('тоже «', html)
                self.assertNotIn('Обе записи по', html)
                if changes.get(0, {}).get('price', 1) is None or changes.get(0, {}).get('currency') == '':
                    self.assertIn('A · Цена неизвестна · Комплектация не указана', html)
                    self.assertNotIn('В примечании A сумма', html)

    def test_shared_evidence_is_quoted_once_and_other_prices_need_an_explicit_statement(self):
        for text in ('Другая комплектация — 14 820 ₽.', 'Другая комплектация — 19 500 CNY.',
                     'Другая комплектация — 19 500 ₽ или 20 100 ₽.', 'Остаток 19 500 ₽.',
                     'Другая комплектация — 19 500 ₽. Другая комплектация — 22 000 ₽.',
                     'Другая комплектация — 19 500 ₽?', 'Другая комплектация — 19 500 ₽ за две штуки.'):
            with self.subTest(text=text):
                spec, photos = self.package_comparison(changes={0: dict(evidence=text)})
                html = queue.photo_card(spec, photos, 'fresh')['html']
                self.assertNotIn('В примечании A сумма', html)
                self.assertEqual(html.count(text), 1)
        evidence = 'Стоимость <b>не уточнена</b> & источник\nДругая комплектация — 19 500 ₽.'
        label = 'С плащом <img src=x> & "значок"'
        spec, photos = self.package_comparison(changes={0: dict(evidence=evidence), 1: dict(variant=label)})
        html = queue.photo_card(spec, photos, 'fresh')['html']
        self.assertNotIn('<b>не уточнена</b>', html)
        self.assertNotIn('<img src=x>', html)
        self.assertEqual(html.count(queue.esc(evidence)), 1)
        self.assertIn(queue.esc(label), html)

    def test_shared_comparison_preserves_specialized_and_blind_questions(self):
        spec, photos = self.package_comparison()
        question = 'Проверить состав набора и бонусы?'
        spec['html'] = f'<p class="shared-question">{question}</p>' + spec['html']
        html = queue.photo_card(spec, photos, 'fresh')['html']
        self.assertIn(f'<p class="shared-question">{question}</p>', html)
        self.assertEqual(html.count('data-package-hint'), 1)
        self.assertIn('<span data-package-hint>В примечании', html)
        self.assertNotIn('тоже «', html)
        for flag in ('nightly_control', 'signed_pilot'):
            html = queue.photo_card(dict(spec, **{flag: True}), photos, 'fresh')['html']
            self.assertNotIn('data-package-hint', html)
            self.assertNotIn('тоже «', html)
            self.assertNotIn('В примечании A сумма', html)
        spec, photos = self.package_comparison()
        photos['basis'] = 'В одной публикации отдельно указаны набор и входящая в него фигурка'
        html = queue.photo_card(spec, photos, 'fresh')['html']
        self.assertIn(photos['basis'], html)
        self.assertNotIn('тоже «', html)

    def test_blocked_reparse_revokes_previous_complete_album(self):
        import feed_queue
        self.shared_post()
        report = dict(url=self.url, source=self.source, fingerprint='post',
                      source_fingerprint=self.fingerprint, complete=True)
        with storage.db(self.path) as c:
            storage.remember(c, feed_queue.latest_key(report), 'post')
            storage.remember(c, 'feed-composition:active', report)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 200)
        with storage.db(self.path) as c:
            report['last_attempt'] = dict(category_restriction=True, complete=False)
            storage.remember(c, 'feed-composition:active', report)
            self.assertFalse(photo_clarification.allowed_frames(c, self.files[:5]))
        self.assert_deferred(photo_clarification.PROTECTED)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 404)
        with storage.db(self.path) as c:
            storage.remember(c, feed_queue.latest_key(report), 'new')
            self.assertEqual(photo_clarification.allowed_frames(c, self.files[:5]), set(self.files[:5]))
            c.execute('DELETE FROM metadata WHERE key=?', (feed_queue.latest_key(report),))
            self.assertFalse(photo_clarification.allowed_frames(c, self.files[:5]))
            storage.remember(c, 'feed-composition:active', dict(report, source_fingerprint='older'))
            self.assertEqual(photo_clarification.allowed_frames(c, self.files[:5]), set(self.files[:5]))

    def test_unnamed_originals_and_placeholder_aliases_skip_photo_questions(self):
        for character, franchise in [('Без имени', 'Без тайтла'), ('Неизвестный', 'Не указано'),
                                     ('Nora', 'Оригинальный персонаж'), ('Nora', 'Без тайтла'),
                                     ('Без имени / Unknown', 'Story'), ('Nora', 'Без тайтла / No title')]:
            with self.subTest(character=character, franchise=franchise):
                with storage.db(self.path) as c:
                    c.execute("""UPDATE listings SET value=json_set(value,'$.character',?,'$.franchise',?)
                              WHERE lot=?""", (character, franchise, self.a['lot']))
                with patch('photo_advice.suggestions', side_effect=AssertionError('Unexpected advice')):
                    html = self.review.live_questions(set())['cases'][0]['html']
                self.assertNotIn('photo-form', html)
        for name in ('A2', '2B', 'Йорха / 2B', 'Рэй Аянами / Rei Ayanami'):
            self.assertTrue(photo_clarification._named_character(dict(character=name, franchise='Story')))

    def test_shared_album_change_invalidates_review_and_hides_foreign_or_restricted_frames(self):
        self.shared_post()
        version = self.review.live_questions(set())['question_revisions']['AB']
        with storage.db(self.path) as c:
            albums.attach(c, self.b['lot'], self.files[1:])
        self.assert_deferred(photo_clarification.VERSIONS)
        self.assertEqual(self.client.post('/api/decisions', json={'AB': dict(
            decision='same', question_revision=version)}).status_code, 409)
        with storage.db(self.path) as c:
            albums.attach(c, self.b['lot'], self.files[:5])
            c.execute("UPDATE listings SET value=json_set(value,'$.source_restricted',1) WHERE lot=?",
                      (self.b['lot'],))
        self.assert_deferred(photo_clarification.PROTECTED)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 404)

    def test_shared_album_respects_prior_exclusions_and_owner_selection(self):
        self.shared_post()
        with storage.db(self.path) as c:
            storage.remember(c, 'photo-assignment:' + self.a['lot'], ['/api/media/' + self.files[0]])
            storage.remember(c, 'photo-clarification:prior', dict(lot=self.b['lot'], source=self.url,
                              labels={self.files[2]: 'accessory'}))
            albums.mark_promotional(self.folder, self.files[3], 'Test')
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertIn(self.files[0], html)
        self.assertIn(self.files[1], html)
        self.assertNotIn(self.files[2], html)
        self.assertNotIn(self.files[3], html)
        self.assertNotIn('Фото с подтверждённой привязкой', html)

    def test_shared_album_excludes_third_item_and_unknown_source_revision(self):
        self.shared_post()
        with storage.db(self.path) as c:
            other = dict(self.a, lot='third', key='other', name='Other', character='Other')
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      (other['lot'], other['key'], storage.dump(other)))
            albums.attach(c, other['lot'], self.files[:5])
            storage.remember(c, 'photo-assignment:third', ['/api/media/' + self.files[0]])
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertNotIn(self.files[0], html)
        self.assertIn(self.files[1], html)
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.source_fingerprint','new') WHERE lot='third'")
        self.assert_deferred(photo_clarification.VERSIONS)

    def test_shared_album_preserves_a_portrait_marked_other_by_the_second_lot(self):
        self.shared_post()
        with storage.db(self.path) as c:
            projection = photo_clarification.Projection(c, self.keys)
            for item, label in [(self.a, 'character'), (self.b, 'other')]:
                album = projection.by_lot[item['lot']]
                storage.remember(c, album.journal_key, dict(lot=album.lot, source=self.url,
                                 labels={self.files[0]: label, self.files[1]: 'other'},
                                 ownership=pilot_signature(album.ownership)))
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn(self.files[0], html)
        self.assertNotIn(self.files[1], html)
        self.assertNotIn('Фото с подтверждённой привязкой', html)

    def test_same_post_with_only_one_confirmed_portrait_compares_without_new_labels(self):
        self.shared_post()
        with storage.db(self.path) as c:
            albums.attach(c, self.b['lot'], self.files[1:5])
            storage.remember(c, 'photo-assignment:' + self.a['lot'], ['/api/media/' + self.files[0]])
        with patch('photo_advice.suggestions', side_effect=AssertionError('Unexpected advice')):
            html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertIn('Сверьте состав и условия предложений', html)
        self.assertIn('Фото с подтверждённой привязкой', html)
        self.assertIn(self.files[0], html)
        for name in self.files[1:]:
            self.assertNotIn(name, html)
        self.assertNotIn('photo-form', html)

    def test_shared_post_does_not_replace_a_blind_control(self):
        self.shared_post()
        self.control()
        result = self.review.live_controls(set(), versioned=True)
        self.assertEqual(result['controls'], ['AB'])
        html = result['cases'][0]['html']
        self.assertIn('data-step="photos"', html)
        self.assertNotIn('Подсказка Sol', html)
        self.assertNotIn('97%', html)
        self.assertFalse(self.review.state())

    def test_cross_shop_full_description_is_enough_without_a_variant_label(self):
        with storage.db(self.path) as c:
            c.execute("""UPDATE listings SET value=json_set(value,'$.shop_id',99,
                      '$.height_cm',30,'$.evidence','','$.name','Hero · Moonlight') WHERE lot=?""",
                      (self.b['lot'],))
            c.execute("UPDATE listings SET value=json_set(value,'$.evidence','','$.name','Hero · Moonlight') WHERE lot=?",
                      (self.a['lot'],))
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertIn('производитель', html)
        self.assertNotIn(self.files[0], html)
        self.assertNotIn('Фото с подтверждённой привязкой', html)
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.variant','Deluxe') WHERE lot=?", (self.a['lot'],))
        self.assertIn('data-step="photos"', self.review.live_questions(set())['cases'][0]['html'])

    def test_independent_barcode_allows_comparison_without_guessing_gallery(self):
        with storage.db(self.path) as c:
            c.execute("""UPDATE listings SET value=json_set(value,'$.jan','4901234567894',
                      '$.height_cm',30,'$.evidence','')""")
        result = self.review.live_questions(set())
        html = result['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertIn('JAN', html)
        self.assertNotIn(self.files[0], html)
        self.assertNotIn('Фото с подтверждённой привязкой', html)
        self.assert_incompatible_offers_need_photos()

    def assert_incompatible_offers_need_photos(self):
        for field, first, second in [('production','official','replica'), ('model_family','One','Two')]:
            with self.subTest(field=field):
                with storage.db(self.path) as c:
                    for lot,value in [(self.a['lot'], first), (self.b['lot'], second)]:
                        c.execute("UPDATE listings SET value=json_set(value,?,?) WHERE lot=?",
                                  ('$.'+field,value,lot))
                self.assertIn('data-step="photos"', self.review.live_questions(set())['cases'][0]['html'])
                with storage.db(self.path) as c:
                    c.execute("UPDATE listings SET value=json_remove(value,?)", ('$.'+field,))

    def test_only_an_independently_assigned_duplicate_is_a_reference(self):
        with storage.db(self.path) as c:
            c.execute("""UPDATE listings SET value=json_set(value,'$.variant','A',
                      '$.evidence','Артикул 12345')""")
            c.execute("UPDATE listings SET value=json_set(value,'$.shop_id',99,'$.height_cm',30.5) WHERE lot=?",
                      (self.b['lot'],))
            albums.attach(c, self.b['lot'], [self.files[0]])
            storage.remember(c, 'photo-assignment:' + self.b['lot'], ['/api/media/' + self.files[0]])
        result = self.review.live_questions(set())
        html = result['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertIn('Точная копия привязанного кадра другого продавца', html)
        self.assertNotIn(self.files[1], html)
        self.assert_incompatible_offers_need_photos()
        with storage.db(self.path) as c:
            self.assertIsNone(photo_clarification.confirmed(c, self.a, self.files))
            storage.remember(c, 'photo-assignment:' + self.b['lot'], [])
        self.assertIn('data-step="photos"', self.review.live_questions(set())['cases'][0]['html'])

    def test_no_photo_left_means_waiting_even_in_signed_control(self):
        self.control()
        revision = self.payload()['revision']
        with storage.db(self.path) as c:
            storage.remember(c, 'feed-composition-media:album', [])
        self.assert_deferred()
        self.assertEqual(self.client.post('/api/decisions', json={'AB': {'decision': 'same',
            'question_revision': revision}}).status_code, 409)

    def test_old_shared_album_without_context_needs_owner_photo(self):
        with storage.db(self.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('data-step="photos"', html)
        self.assertIn('В публикации общая галерея', html)
        self.assertNotIn('Цена за одну фигурку', html)
        self.assertNotIn('Фото с подтверждённой привязкой', html)

    def test_single_surviving_shared_offer_is_held_by_batch_warning_only(self):
        self.control()
        with storage.db(self.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
        first = self.review.live_controls(set(), versioned=True)
        self.assertIn('data-step="photos"', first['cases'][0]['html'])
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 200)
        with storage.db(self.path) as c:
            storage.save(c, 'jobs', dict(kind='feed', gaps=['Персонажу 17 лет'],
                                        decisions=[dict(url=self.url), dict(url=self.b['url'])]))
        with patch.object(historical_photos, 'warnings_by_url', wraps=historical_photos.warnings_by_url) as read:
            self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 404)
            live = self.review.live_controls(set(), versioned=True)
            self.assertEqual(read.call_count, 1)
            for frame in self.files[:5]:
                self.assertEqual(self.client.get('/media/' + frame).status_code, 404)
            self.assertEqual(self.client.get('/media/' + self.files[-1]).status_code, 200)
            self.assertEqual(read.call_count, 1)
        self.assertEqual(live['cases'], [])
        self.assert_deferred(photo_clarification.PROTECTED)
        for name in self.files[:5]:
            self.assertNotIn(name, self.report.read_text('utf-8'))
        with storage.db(self.path, read_only=True) as c:
            projection = photo_clarification.Projection(c, self.keys)
            self.assertFalse(projection.by_lot[self.b['lot']].protected)
            self.assertFalse(storage.meta(c, 'nsfw:veto:' + nsfw_policy.identity(self.a)))
        with self.assertRaises(ValueError):
            self.review.submit({'AB': {'decision':'same', 'question_revision':first['question_revisions']['AB']}})

    def test_offline_hold_survives_missing_job_history(self):
        with storage.db(self.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            storage.remember(c, 'photo-history-warning:' + digest(self.url, self.fingerprint), True)
        self.assert_deferred(photo_clarification.PROTECTED)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 404)

    def legacy_pair(self):
        self.shared_post()
        with storage.db(self.path) as c:
            c.execute("""UPDATE listings SET value=json_set(value,'$.source_photo_count',6,
                      '$.name','Hero 1/6','$.character','Hero','$.franchise','Story')""")
            c.execute("UPDATE listings SET value=json_remove(value,'$.source_fingerprint') WHERE lot=?",
                      (self.b['lot'],))
            for item in (self.a, self.b):
                albums.attach(c, item['lot'], self.files)
            self.assign_current_album(c)

    def assign_current_album(self, c):
        projection = photo_clarification.Projection(c, self.keys)
        album = projection.by_lot[self.a['lot']]
        storage.remember(c, album.journal_key, dict(lot=album.lot, source=self.url, method='owner',
                         labels=dict.fromkeys(self.files, 'character'), ownership=pilot_signature(album.ownership)))

    def test_legacy_duplicate_shares_complete_album_without_assigning_old_lot(self):
        self.legacy_pair()
        info = self.review.live_questions(set())
        html = info['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertIn('Общий альбом A и B', html)
        self.assertIn('Общая галерея публикации', html)
        self.assertEqual(html.count('class="zoom"'), 1)
        self.assertNotIn('ещё не сохранены', html)
        self.assertNotIn('Фото с подтверждённой привязкой', html)
        for name in self.files:
            self.assertIn(name, html)
        with storage.db(self.path, read_only=True) as c:
            projection = photo_clarification.Projection(c, self.keys)
            old = projection.by_lot[self.b['lot']]
            self.assertTrue(old.legacy)
            self.assertFalse(old.assigned or old.shown or old.choices or old.answer)
            self.assertIsNone(photo_clarification.confirmed(c, old.item, self.files))
            self.assertFalse(storage.meta(c, 'photo-assignment:' + old.lot))
            self.assertFalse(c.execute('SELECT 1 FROM duplicate_feedback').fetchone())
        self.assertEqual(albums.for_delivery(self.path, old.lot), [])

    def test_legacy_pair_requires_a_count_on_one_current_sibling_and_all_identical_copies(self):
        self.legacy_pair()
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_remove(value,'$.source_photo_count') WHERE lot=?",
                      (self.b['lot'],))
            c.execute("UPDATE listings SET value=json_set(value,'$.source_photo_count',0) WHERE lot=?",
                      (self.a['lot'],))
            third = dict(self.a, key='third', lot='third', source_photo_count=6, maker='Workshop',
                         source_url=self.source)
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      (third['lot'], third['key'], storage.dump(third)))
            albums.attach(c, third['lot'], self.files)
            self.assign_current_album(c)
            projection = photo_clarification.Projection(c, self.keys)
            pair = [projection.by_lot[d['lot']] for d in (self.a, self.b)]
            self.assertEqual(pair[0].assigned, set(self.files))
            self.assertEqual(photo_clarification.legacy_gallery(projection, pair), self.files)
            html = queue.photo_card(self.spec, photo_clarification.project(projection, self.spec), '')['html']
            self.assertIn('Общая галерея публикации', html)
            c.execute("UPDATE listings SET value=json_set(value,'$.source_photo_count',0) WHERE lot='third'")
            projection = photo_clarification.Projection(c, self.keys)
            pair = [projection.by_lot[d['lot']] for d in (self.a, self.b)]
            self.assertFalse(photo_clarification.legacy_gallery(projection, pair))
            html = queue.photo_card(self.spec, photo_clarification.project(projection, self.spec), '')['html']
            self.assertIn('Общий альбом не подтверждён', html)
            self.assertNotIn('ещё не сохранены', html)
            c.execute("UPDATE listings SET value=json_set(value,'$.source_photo_count',6) WHERE lot='third'")
            albums.attach(c, third['lot'], self.files[::-1])
        self.assert_deferred(photo_clarification.VERSIONS)

    def test_legacy_pair_rejects_corrupt_or_restricted_copies(self):
        self.legacy_pair()
        with storage.db(self.path) as c:
            blocked = dict(self.a, lot='blocked', key='other', url='https://t.me/other/22',
                           source_restricted=True, source_fingerprint='other')
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      (blocked['lot'], blocked['key'], storage.dump(blocked)))
            albums.attach(c, blocked['lot'], [self.files[0]])
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertNotIn('Общая галерея публикации', html)
        self.assertNotIn(self.files[0], html)
        self.assertIn('Общий альбом не подтверждён', html)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 404)
        with storage.db(self.path) as c:
            c.execute("DELETE FROM listings WHERE lot='blocked'")
        path = self.folder / 'media' / self.files[0]
        path.write_bytes((self.folder / 'media' / self.files[1]).read_bytes())
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertNotIn('Общая галерея публикации', html)
        self.assertNotIn(self.files[0], html)
        self.assertIn('Общий альбом не подтверждён', html)

    def test_legacy_permissions_are_batched_once_for_requested_pairs_only(self):
        self.legacy_pair()
        with storage.db(self.path) as c:
            pairs = [self.keys]
            files = [self.files]
            for i in (1, 2):
                image = BytesIO()
                Image.new('RGB', (80, 80), (10, 20, i)).save(image, 'PNG')
                frames = [*self.files[:5], albums.cache(self.folder, image.getvalue())]
                files.append(frames)
                keys = []
                for suffix, fingerprint in [('new', self.fingerprint), ('old', '')]:
                    key = f'{suffix}{i}'
                    item = dict(self.a, lot=key, key=key, source_fingerprint=fingerprint,
                                 url=f'{self.source}/{100+i}', source_photo_count=6)
                    c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                              (key, key, storage.dump(item)))
                    albums.attach(c, key, frames)
                    keys.append(key)
                pairs.append(keys)
            warnings = {}
            with patch.object(photo_clarification, 'allowed_frames', wraps=photo_clarification.allowed_frames) as check, \
                    patch.object(historical_photos, 'warnings_by_url', wraps=historical_photos.warnings_by_url) as history:
                projection = photo_clarification.Projection(c, set(pairs[0]+pairs[1]+[pairs[2][0]]), warnings=warnings)
                for keys, expected in zip(pairs[:2], files):
                    step = photo_clarification.project(projection, dict(keys=keys))
                    self.assertEqual(step['gallery'], expected)
                check.assert_called_once()
                self.assertEqual(set(check.call_args.args[1]), set(files[0]+files[1]))
                self.assertIs(check.call_args.kwargs['warnings'], warnings)
                history.assert_not_called()
                check.reset_mock()
                narrow = photo_clarification.Projection(c, self.keys)
                self.assertEqual(photo_clarification.project(narrow, self.spec)['gallery'], self.files)
                check.assert_called_once()
                self.assertEqual(set(check.call_args.args[1]), set(self.files))
                history.assert_called_once()

    def test_legacy_history_warning_matches_both_empty_fingerprint_encodings(self):
        self.legacy_pair()
        with storage.db(self.path) as c:
            for stored, marker in ((None, ''), ('', None)):
                with self.subTest(stored=stored, marker=marker):
                    c.execute("UPDATE listings SET value=json_set(value,'$.source_fingerprint',?) WHERE lot=?",
                              (stored, self.b['lot']))
                    key = 'photo-history-warning:' + digest(self.url, marker)
                    storage.remember(c, key, True)
                    projection = photo_clarification.Projection(c, self.keys)
                    step = photo_clarification.project(projection, self.spec)
                    self.assertNotIn('gallery', step)
                    c.execute('DELETE FROM metadata WHERE key=?', (key,))

    def test_legacy_album_does_not_change_blind_sample(self):
        self.legacy_pair()
        self.control()
        with storage.db(self.path, read_only=True) as c:
            index, _ = self.review.current_questions(c)
            self.assertEqual(index.photos['AB']['step'], 'waiting')
            self.assertEqual(index.photos['AB']['reason'], photo_clarification.MISSING)
            self.assertFalse(list(queue.display_cases(c, [dict(self.spec, signed_pilot=True)])))
        self.assertFalse(self.review.live_controls(set(), versioned=True)['cases'])
        self.assertFalse(self.review.state())

    def test_identical_ordered_album_preserves_only_current_owner_photo(self):
        with storage.db(self.path) as c:
            c.execute("DELETE FROM metadata WHERE key GLOB 'feed-composition-*'")
            legacy = dict(self.a, lot='legacy', key='old', name='Other', character='Other',
                          source_fingerprint='', source_photo_count=5)
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      ('legacy', 'old', json.dumps(legacy)))
            albums.attach(c, 'legacy', self.files[:5])
            storage.remember(c, 'photo-assignment:' + self.a['lot'], ['/api/media/' + self.files[0]])
            projection = photo_clarification.Projection(c, self.keys)
            self.assertEqual(projection.by_lot[self.a['lot']].assigned, {self.files[0]})
            self.assertFalse(projection.by_lot['legacy'].assigned)
            self.assertFalse(projection.by_lot['legacy'].choices)
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertIn(self.files[0], html)
        self.assertNotIn(self.files[1], html)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 200)
        with storage.db(self.path) as c:
            albums.attach(c, 'legacy', self.files[:5][::-1])
        self.assert_deferred(photo_clarification.VERSIONS)
        self.assertEqual(self.client.get('/media/' + self.files[0]).status_code, 404)
        with storage.db(self.path) as c:
            albums.attach(c, 'legacy', self.files[:5])
            c.execute("UPDATE listings SET value=json_set(value,'$.source_fingerprint','new') WHERE lot='legacy'")
        self.assert_deferred(photo_clarification.VERSIONS)
        with storage.db(self.path) as c:
            c.execute("""UPDATE listings SET value=json_set(value,'$.source_fingerprint','',
                      '$.nsfw_reason','Персонажу 17 лет') WHERE lot='legacy'""")
        self.assert_deferred(photo_clarification.PROTECTED)

    def test_batch_permissions_match_individual_lookups_with_one_projection(self):
        self.review.clarify_photos(self.payload())
        with storage.db(self.path) as c:
            blocked = dict(self.a, lot='blocked', key='other', url='https://t.me/other/22',
                           source_restricted=True, source_fingerprint='other')
            c.execute('INSERT INTO listings(lot,edition,value) VALUES(?,?,?)',
                      (blocked['lot'], blocked['key'], storage.dump(blocked)))
            albums.attach(c, blocked['lot'], [self.files[1]])
            item = dict(self.b, url='https://t.me/other/34', photo_scope='')
            storage.save(c, 'nsfw_reviews', dict(item=item, items=[item], state='pending',
                                                  key=nsfw_policy.identity(item)))
            image = BytesIO()
            Image.new('RGB', (80, 80), 'orange').save(image, 'PNG')
            extra = albums.cache(self.folder, image.getvalue())
            storage.remember(c, review_media.key(item), dict(files=[extra]))
            names = self.files + [extra, 'bad.png', self.files[0]]
            expected = {self.files[0], self.files[-1], extra}
            with patch.object(photo_clarification, 'Projection', wraps=photo_clarification.Projection) as project, \
                    patch.object(historical_photos, 'warnings_by_url', wraps=historical_photos.warnings_by_url) as history:
                self.assertEqual(photo_clarification.allowed_frames(c, names), expected)
                project.assert_called_once()
                history.assert_called_once()
            self.assertEqual({n for n in names if photo_clarification.media_allowed(c, n)}, expected)
            storage.remember(c, 'feed-composition-media:orphan', [extra, self.files[-1]])
            self.assertEqual(photo_clarification.allowed_frames(c, names), {self.files[0]})
            self.assertEqual(photo_clarification.allowed_frames(c, []), set())

    def test_cached_category_frame_only_checks_its_own_review(self):
        with storage.db(self.path) as c:
            target = dict(self.a, url='https://t.me/other/33', photo_scope='', nsfw_reason='Персонажу 17 лет')
            other = dict(self.b, url='https://t.me/other/34', photo_scope='')
            for item in (target, other):
                storage.save(c, 'nsfw_reviews', dict(item=item, items=[item], state='pending',
                                                      key=nsfw_policy.identity(item)))
            storage.remember(c, review_media.key(target), dict(files=[self.files[-1]]))
        with patch.object(photo_clarification, 'blocked_category', wraps=photo_clarification.blocked_category) as check:
            self.assertEqual(self.client.get('/media/' + self.files[-1]).status_code, 404)
            self.assertEqual(check.call_count, 1)
            self.assertEqual(check.call_args.args[1]['item']['url'], target['url'])

    def test_retry_rechecks_saved_category_under_write_lock_and_fresh_reservations(self):
        self.control()
        specs = [dict(id='old', kind='nsfw', review_id=12, superseded=True),
                 dict(id='current', kind='nsfw', review_id=12)]
        self.review.replace_manifest(dict(cases=specs))
        with storage.db(self.path) as c:
            c.execute("INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)",
                      ('current', '[]', 'excluded', 'Сохранённый ответ', 'review', category_recheck.BLOCKED, now()))
        with patch('nightly_family_forecasts.reserved_family_reviews', return_value=({'family'}, {12})), \
                patch.object(category_recheck, '_apply') as apply:
            self.review.retry()
            apply.assert_not_called()
        def apply(c, spec, answer):
            self.assertTrue(c.in_transaction)
            self.assertEqual(spec, specs[1])
            self.assertEqual(answer['note'], 'Сохранённый ответ')
            with self.assertRaises(sqlite3.OperationalError):
                with storage.db(self.path, timeout=0):
                    self.fail('Ожидалась блокировка записи')
        with patch.object(category_recheck, '_apply', side_effect=apply) as operation, \
                patch.object(category_recheck, 'retry', wraps=category_recheck.retry) as retry:
            self.review.retry()
            self.review.retry()
            self.assertEqual(operation.call_count, 1)
            self.assertEqual(retry.call_count, 1)
            self.assertEqual(retry.call_args.args[1], self.review.specs)
            self.assertIn('AB', retry.call_args.kwargs['reserved_cases'])
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(c.execute("SELECT status FROM duplicate_review_answers").fetchone()[0], 'applied')

    def test_retry_never_replays_a_missing_or_changed_manifest(self):
        self.review.replace_manifest(dict(cases=[dict(id='only', kind='nsfw', review_id=12)]))
        with storage.db(self.path) as c:
            c.execute("INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)",
                      ('unknown', '[]', 'excluded', '', 'review', category_recheck.BLOCKED, now()))
        with patch.object(category_recheck, 'retry') as retry:
            self.review.retry()
            retry.assert_not_called()
            with storage.db(self.path) as c:
                c.execute("UPDATE duplicate_review_answers SET case_id='only'")
            self.path.with_name('duplicate-review-current.json').write_text(json.dumps(dict(
                cases=[dict(id='only', kind='nsfw', review_id=12, superseded=True)])), 'utf-8')
            self.review.retry()
            retry.assert_not_called()

    def test_post_checks_live_component_without_rendering_other_cards(self):
        with storage.db(self.path) as c:
            q = storage.rows(c, 'interests')[0]
            third, = storage.transfer(c, 'interests', q, [dict(
                name='Hero', character='Hero', maker='Studio', scale='1/6', franchise='Story',
                date=now()[:10], price=100, status='stock', vendor='Seller', currency='RUB',
                url='https://t.me/third/123', height_cm=33)])[0]
            albums.attach(c, third['lot'], [self.files[-1]])
        self.review.replace_manifest(dict(cases=[self.spec, dict(id='AC', kind='review',
            keys=sorted([self.a['key'], third['key']]), html='<div class="cards"></div>')]))
        payload = self.payload()
        with storage.db(self.path) as c:
            original = c.execute('SELECT value FROM listings WHERE lot=?', (third['lot'],)).fetchone()[0]
            c.execute("UPDATE listings SET value=json_set(value,'$.price',200) WHERE lot=?", (third['lot'],))
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 409)
        with storage.db(self.path) as c:
            c.execute('UPDATE listings SET value=? WHERE lot=?', (original, third['lot']))
        with patch.object(queue, 'photo_card', side_effect=AssertionError('unneeded HTML')):
            reply = self.client.post('/api/photos', json=payload).json()
            self.assertTrue(reply['saved'])
            self.assertEqual(reply['affected_ids'], ['AB', 'AC'])
            self.assertEqual(self.client.post('/api/photos', json=payload).json(), reply)

    def test_legacy_screenshot_uses_gallery_from_another_url(self):
        from review_questions import _uses_source
        screenshot = dict(url='https://t.me/other/33', evidence='Скриншот')
        self.assertTrue(_uses_source(dict(item=screenshot), {self.url}))
        screenshot['source_fingerprint'] = 'current'
        self.assertFalse(_uses_source(dict(item=screenshot), {self.url}))

    def test_category_waits_for_fresh_gallery_after_photo_answer(self):
        with storage.db(self.path) as c:
            row = dict(item=self.a, items=[self.a], key=nsfw_policy.identity(self.a), state='pending')
            row['id'] = storage.save(c, 'nsfw_reviews', row)
            category = dict(id=queue.nsfw_revision(c, row), kind='nsfw', review_id=row['id'],
                            review_key=row['key'], media_revision='old-shared-gallery',
                            html='<div class="cards">old album</div>', media_ready=True)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (self.a['key'],))
        self.review.replace_manifest(dict(cases=[self.spec, category]))
        payload = self.payload()
        with patch.object(photo_clarification, '_suggestions', side_effect=AssertionError('hints on POST')):
            reply = self.review.clarify_photos(payload)
        self.assertIn(category['id'], reply['affected_ids'])
        self.assertIn(category['id'], self.review.live_questions(set())['deferred'])
        with storage.db(self.path, read_only=True) as c:
            category['media_revision'] = queue.category_media(c, row, self.folder)[2]
        self.assertIn(category['id'], self.review.live_questions(set())['question_revisions'])

    def test_photo_post_rechecks_family_signature(self):
        self.control()
        payload = self.payload()
        with closing(sqlite3.connect(self.path.with_name('nsfw-retrained-audit.sqlite'))) as c, c:
            c.execute("UPDATE family_review_plan SET signature='broken'")
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 409)

    def test_manifest_replacement_invalidates_photo_validation_and_rolls_back(self):
        path = self.path.with_name('duplicate-review-current.json')
        path.write_text(json.dumps(self.manifest), encoding='utf-8')
        payload = self.payload()
        self.review._photo_manifest()
        replacement = path.with_suffix('.tmp')
        replacement.write_text(json.dumps(dict(cases=[dict(self.spec, superseded=True)])), encoding='utf-8')
        original = photo_clarification.save

        def swap(*args):
            answer = original(*args)
            replacement.replace(path)
            return answer

        with patch.object(photo_clarification, 'save', side_effect=swap):
            self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 409)
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 409)
        with storage.db(self.path, read_only=True) as c:
            self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key GLOB 'photo-clarification:*'").fetchone())

    def test_stale_tab_and_partial_payload_cannot_change_assignments(self):
        payload = self.payload()
        incomplete = dict(payload, labels={self.files[0]: 'character'})
        with self.assertRaises(ValueError):
            self.review.clarify_photos(incomplete)
        with storage.db(self.path) as c:
            storage.remember(c, 'photo-assignment:' + self.a['lot'], ['/api/media/' + self.files[0]])
        with self.assertRaises(ValueError):
            self.review.clarify_photos(payload)
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(storage.meta(c, 'photo-assignment:' + self.a['lot']), ['/api/media/' + self.files[0]])
            self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key LIKE 'photo-clarification:%'").fetchone())

    def test_changed_source_cannot_reuse_old_labels(self):
        payload = self.payload()
        self.review.clarify_photos(payload)
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.source_fingerprint','edited') WHERE lot=?",
                      (self.a['lot'],))
            self.assertIsNone(photo_clarification.confirmed(c, self.a, self.files))
        with self.assertRaises(ValueError):
            self.review.clarify_photos(payload)

    def test_one_submission_wins_between_tabs(self):
        payload = self.payload()
        second = Review(self.path, self.manifest)
        def post(review, label):
            try:
                review.clarify_photos(dict(payload, labels=dict(payload['labels'], **{self.files[0]: label})))
                return 'saved'
            except ValueError:
                return 'conflict'
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(post, (self.review, second), ('character', 'shared')), ['saved', 'conflict'])

    def test_accessory_is_a_lot_label_not_a_comparison_frame(self):
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('<option value="accessory">Элемент комплектации</option>', html)
        payload = self.payload()
        payload['labels'][self.files[2]] = 'accessory'
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 200)
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 200)
        html = self.review.live_questions(set())['cases'][0]['html']
        self.assertIn('data-step="comparison"', html)
        self.assertNotIn(self.files[2], html)
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(photo_clarification.confirmed(c, self.a, self.files), ['/api/media/' + self.files[0]])
            row = dict(item=self.a, key=nsfw_policy.identity(self.a), state='pending')
            self.assertEqual(queue.category_media(c, row, self.folder)[0], ['media/' + self.files[0]])

    def test_only_accessories_leave_the_comparison_unresolved(self):
        payload = self.payload()
        payload['labels'] = dict.fromkeys(self.files[:5], 'accessory')
        self.review.clarify_photos(payload)
        self.assert_deferred(photo_clarification.UNRESOLVED)
        self.assertFalse(self.review.state())
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(photo_clarification.confirmed(c, self.a, self.files), [])

    def test_uncertain_input_waits_without_repeating_question(self):
        payload = self.payload()
        payload['labels'][self.files[0]] = 'unsure'
        self.review.clarify_photos(payload)
        self.assert_deferred()
        self.assertFalse(self.review.state())
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(photo_clarification.confirmed(c, self.a, self.files), [])

    def test_owner_veto_blocks_old_and_new_pages(self):
        payload = self.payload()
        with storage.db(self.path) as c:
            storage.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.a), 'Запрет')
        self.assertEqual(self.client.post('/api/photos', json=payload).status_code, 409)
        self.assert_deferred(photo_clarification.PROTECTED)
