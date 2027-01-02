"""Synthetic review snapshots. Count expensive reads independently of machine speed."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import duplicate_review_queue as queue
import families
import historical_photos
import manual_review
import nsfw_policy
import nsfw_shadow
import publication_gallery
import review_questions
import same_post_quotes
import storage
from duplicate_review_live import Review


class QueueSpeed(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'test.sqlite'
        storage.setup(self.path)
        self.manifest = dict(cases=[])
        self.review = Review(self.path, self.manifest)
        self.addCleanup(self.review.close_history)
        with storage.db(self.path) as c:
            for i in range(6):
                self.add_pair(c, i)
            storage.remember(c, 'night-review:registry', dict(manual_queue={
                '0': dict(kind='identity', revision='old')}))

    def add_pair(self, c, i):
        keys = []
        for side in ('A', 'B'):
            key = f'{i}{side}'
            keys.append(key)
            item = dict(lot=key, key=key, name=f'Figure {i}', character=f'Figure {i}', franchise='Sky',
                        maker='Workshop', scale='1/6', height_cm=20, currency='RUB', price=5100,
                        shop_id=1 if side == 'A' else 2, status='preorder', date='2026-01-01',
                        url=f'https://shop{side.lower()}.example/{i}', source_fingerprint=key,
                        vendor='Shop', evidence='Предзаказ', nsfw=False)
            storage.store_item(c, item)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (key,))
        self.manifest['cases'].append(dict(id=str(i), keys=keys, kind='review', html='<div class="cards"></div>'))

    def test_one_archive_pass_for_manual_and_ordinary_questions(self):
        with storage.db(self.path, read_only=True) as c, \
                patch.object(queue, 'archived_cases', wraps=queue.archived_cases) as archive, \
                patch.object(same_post_quotes, 'current', wraps=same_post_quotes.current) as quotes, \
                patch.object(publication_gallery, 'current', wraps=publication_gallery.current) as groups:
            index = review_questions.build(c, self.manifest)
            self.assertEqual(index.open_ids, {'1', '2', '3', '4', '5'})
            self.assertEqual(index.questions['0']['state'], 'stale')
            archive.assert_called_once()
            quotes.assert_called_once()
            groups.assert_called_once()

    def test_separations_are_read_once_and_refreshed_after_a_write(self):
        with storage.db(self.path) as c:
            for i in range(1, 6):
                for side, title, character in [('A', 'Tiny Stars Alice', 'Alice'),
                                               ('B', 'Tiny Stars Alice / Blair', 'Alice and Blair')]:
                    c.execute("UPDATE listings SET value=json_set(value,'$.name',?,'$.character',?) WHERE lot=?",
                              (title, character, f'{i}{side}'))
            queries = []
            c.set_trace_callback(queries.append)
            try:
                index = review_questions.build(c, self.manifest)
            finally:
                c.set_trace_callback(None)
            self.assertEqual(index.open_ids, {'1', '2', '3', '4', '5'})
            self.assertIn('choice_revision', index.questions['1'])
            reads = [query for query in queries if 'FROM metadata' in query and 'separated-families:' in query]
            self.assertEqual(len(reads), 2)
            pair = self.manifest['cases'][1]['keys']
            roots = [families.membership(c, k)['family'] for k in pair]
            c.execute('INSERT INTO family_redirects VALUES (?,?)', ('previous', roots[0]))
            storage.remember(c, 'verified-separated-families:old', dict(families=['previous', roots[1]]))
            self.assertEqual(families.separation_reason(c, roots), 'В публикации подтверждены разные модели.')
            self.assertNotIn('choice_revision', review_questions.build(c, self.manifest).questions['1'])
            storage.remember(c, 'owner-separated-families:old', dict(families=roots))
            self.assertEqual(families.separation_reason(c, roots), 'Владелец подтвердил, что это разные модели.')
            c.execute("DELETE FROM metadata WHERE key GLOB '*-separated-families:*'")
            self.assertIsNone(families.separation_reason(c, roots))
            self.assertEqual(review_questions.build(c, self.manifest).questions['1']['choice_revision'],
                             index.questions['1']['choice_revision'])

    def test_history_is_loaded_once_per_build_and_new_warnings_take_effect(self):
        with storage.db(self.path) as c:
            for key in ('1A', '2A'):
                c.execute("UPDATE listings SET value=json_set(value,'$.photo_scope','shared') WHERE lot=?", (key,))
            with patch.object(historical_photos, 'warnings_by_url', wraps=historical_photos.warnings_by_url) as history:
                before = review_questions.build(c, self.manifest)
                history.assert_called_once()
                history.reset_mock()
                storage.save(c, 'jobs', dict(kind='feed', gaps=['Персонажу 17 лет'],
                                            decisions=[dict(url='https://shopa.example/1')]))
                after = review_questions.build(c, self.manifest)
                history.assert_called_once()
            self.assertEqual(before.photos['1']['step'], 'comparison')
            self.assertEqual(after.photos['1']['step'], 'waiting')
            self.assertEqual(before.questions['2'], after.questions['2'])

    def test_archive_subset_and_full_queue_have_identical_eligible_pairs(self):
        with storage.db(self.path) as c:
            self.manifest['cases'].extend(dict(id=f'old{i}', keys=['removed', 'empty'], kind='review',
                                               superseded=True) for i in range(30))
            self.assertEqual(review_questions.build(c, self.manifest).archived,
                             queue.archived_cases(c, self.manifest['cases']))
            c.execute("UPDATE editions SET favorite=0 WHERE key IN ('1A','1B')")
            self.assertIn('1', review_questions.build(c, self.manifest).archived)

    def test_manual_frame_checks_share_category_evidence_and_see_later_changes(self):
        with storage.db(self.path) as c:
            storage.save(c, 'interests', dict(kind='NSFW', query='NSFW', paused=False))
            records = storage.meta(c, 'night-review:registry')
            for i in range(2):
                item = dict(name=f'Example {i}', maker='Studio', character='Hero', franchise='Sky',
                            price=800, currency='RUB', status='preorder', vendor='Shop',
                            url=f'https://seller.example/{i}', source_fingerprint=f'revision-{i}')
                rid = storage.save(c, 'nsfw_reviews', dict(item=item, items=[item], state='pending',
                                                           key=nsfw_policy.identity(item)))
                row = storage.get(c, 'nsfw_reviews', rid)
                cycle, evidence, media, revision = nsfw_shadow.current_revision(c, row, self.path.parent)
                cid = f'category{i}'
                name = f'{i:064x}.jpg'
                self.manifest['cases'].append(dict(id=cid, kind='nsfw', review_id=rid, review_key=row['key'],
                    media_ready=True, cycle=cycle, evidence_revision=evidence, media_revision=media,
                    html=f'<div class="cards">media/{name}</div>'))
                records['manual_queue'][cid] = dict(kind='nsfw', review_id=rid, key=row['key'], media=media,
                    input=revision, signatures=manual_review._category_proof(c, row),
                    frame_review=dict(views=3, signals=[name]))
            storage.remember(c, 'night-review:registry', records)
            with patch.object(storage, 'rows', wraps=storage.rows) as rows:
                before = review_questions.build(c, self.manifest)
                self.assertIn('Сигнал модели', before.cards['category0']['html'])
                self.assertIn('Сигнал модели', before.cards['category1']['html'])
                self.assertLessEqual(sum(call.args[1] == 'nsfw_reviews' for call in rows.call_args_list), 1)
            other = dict(item, name='Second product')
            storage.save(c, 'nsfw_reviews', dict(item=other, state='pending', key=nsfw_policy.identity(other)))
            after = review_questions.build(c, self.manifest)
            self.assertNotIn('Сигнал модели', after.cards['category1']['html'])
            self.assertEqual(before.cards['category0'], after.cards['category0'])
