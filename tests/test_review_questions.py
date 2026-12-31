from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from domain import Settings, now
from duplicate_review_live import Review
from duplicate_review_pilot import pilot_signature
import nightly_review
import review_questions
import storage


class QuestionTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'test.sqlite'
        storage.setup(self.path)
        with storage.db(self.path) as c:
            query = dict(Settings(query='Alice', kind='Персонаж').model_dump(), revision='test')
            query['id'] = storage.save(c, 'interests', query)
            offers = [dict(name=f'Alice {i}', maker='Studio', character='Alice', vendor='Shop',
                           url=f'https://shop.example/{i}', price=100, currency='RUB', status='stock',
                           date=now()[:10]) for i in range(4)]
            self.keys = [item['key'] for item in storage.transfer(c, 'interests', query, offers)[0]]
        self.manifest = dict(cases=[dict(id=cid, kind='review', keys=[self.keys[i] for i in pair],
                                         html='<div class="cards"></div>')
                                    for cid, pair in [('AB', (0, 1)), ('BC', (1, 2)), ('CD', (2, 3))]])
        self.review = Review(self.path, self.manifest)
        self.enterContext(patch('duplicate_review_learning.predict_before_answer'))

    def index(self, **kwargs):
        with storage.db(self.path, read_only=True) as c:
            return review_questions.build(c, self.manifest, **kwargs)

    def authorize(self, state=None, revision=None):
        proposals = [dict(case_id=cid, kind='identity', keys=self.review.cases[cid],
                          decision='distinct', confidence=.95) for cid in ('AB', 'BC')]
        if revision is not None:
            proposals[0]['revision'] = revision
        plan = dict(id='night', groups=[dict(id='group', sample=['AB'], proposals=proposals)])
        with storage.db(self.path) as c:
            storage.remember(c, nightly_review.REGISTRY, dict(plans=['night']))
            storage.remember(c, 'review-batch-plan:night',
                             dict(plan=plan, signature=pilot_signature(plan), authorized=True))
            storage.remember(c, 'review-batch-result:group', dict(state=state))

    def test_signed_control_precedes_ordinary_and_unsampled_never_becomes_a_question(self):
        with patch('review_priority.ranks', return_value={key: 0 for key in self.keys}):
            previous = self.index()
            self.assertEqual(previous.open_ids, {'AB', 'BC', 'CD'})
            self.authorize()
            index = self.index()
            self.assertEqual(index.comparisons, previous.comparisons)
            self.assertEqual(index.open_ids, {'AB', 'CD'})
            self.assertEqual(index.questions['AB']['route'], 'control')
            self.assertEqual(index.questions['BC']['state'], 'blocked')
            self.assertEqual(index.questions['CD']['route'], 'ordinary')
            self.assertIn('pilot-proposal', index.cards['AB']['html'])
            with self.assertRaises(ValueError):
                self.review.submit({'AB': dict(decision='distinct',
                    question_revision=previous.questions['AB']['revision'])})
            self.authorize('stale')
            self.assertEqual(self.index().open_ids, {'CD'})
            self.assertFalse(self.review.state())
            self.authorize('rechecked')
            self.assertEqual(self.index().open_ids, previous.open_ids)

    def test_saved_answer_closes_only_its_case_and_cannot_be_replaced(self):
        related = [dict(cases=['AB', 'BC', 'CD'], state='investigate', display_id='G01')]
        start = self.index(related=related)
        self.assertEqual(start.groups['G01'], ['AB', 'BC', 'CD'])
        answer = dict(decision='distinct', question_revision=start.questions['AB']['revision'])
        self.review.submit({'AB': answer}, acknowledge=True)
        index = self.index(related=related)
        self.assertEqual(index.questions['AB']['state'], 'waiting')
        self.assertEqual(index.groups['G01'], ['BC', 'CD'])
        self.assertNotIn('AB', self.review.live_questions(set())['question_revisions'])
        self.assertEqual(self.review.submit({'AB': answer})['AB']['status'], 'applied')
        with self.assertRaises(ValueError):
            self.review.submit({'AB': dict(answer, decision='same')})
        self.assertEqual(self.index().questions['AB']['decision'], 'distinct')

    def test_old_tab_cannot_submit_reserved_or_control_cases(self):
        self.authorize()
        for cid in ('BC', 'AB'):
            with self.subTest(case=cid), self.assertRaises(ValueError):
                self.review.submit({'CD': {'decision': 'distinct'}, cid: {'decision': 'same'}},
                                   acknowledge=True)
        with storage.db(self.path, read_only=True) as c:
            self.assertFalse(c.execute('SELECT 1 FROM duplicate_feedback').fetchone())
            self.assertFalse(c.execute('SELECT 1 FROM duplicate_review_answers').fetchone())
        answer = dict(decision='distinct', question_revision=self.index().questions['AB']['revision'])
        self.assertEqual(self.review.submit({'AB': answer}, acknowledge=True)['AB']['status'], 'waiting')

    def test_legacy_retry_survives_a_new_reservation(self):
        answer = {'BC': {'decision': 'distinct', 'note': 'Проверено'}}
        saved = self.review.submit(answer, acknowledge=True)
        self.authorize()
        self.assertEqual(self.review.submit(answer, acknowledge=True), saved)
        with self.assertRaises(ValueError):
            self.review.submit({'BC': {'decision': 'same'}}, acknowledge=True)
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(c.execute('SELECT decision FROM duplicate_feedback').fetchone()[0], 'distinct')

    def test_new_page_cannot_approve_a_control_with_changed_offer(self):
        import batch_review
        import identity_merge
        groups, _ = identity_merge.read_snapshot(self.path)
        self.authorize(revision=batch_review.identity_revision(groups, self.review.cases['AB']))
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.price',200) WHERE edition=?", (self.keys[0],))
        revision = self.index().questions['AB']['revision']
        with self.assertRaises(ValueError):
            self.review.submit({'AB': dict(decision='distinct', question_revision=revision)})
        self.assertFalse(self.review.state())

    def test_concurrent_tabs_have_one_journal_entry(self):
        other = Review(self.path, self.manifest)
        barrier = Barrier(2)
        version = self.index().questions['AB']['revision']
        def save(review):
            barrier.wait(timeout=5)
            try:
                return review.submit({'AB': dict(decision='distinct', question_revision=version)},
                                     acknowledge=True)['AB']['decision']
            except ValueError:
                return 'conflict'
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(save, (self.review, other))), ['distinct', 'distinct'])
        with storage.db(self.path, read_only=True) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM duplicate_review_answers').fetchone()[0], 1)

    def test_cosmetics_are_stable_but_changed_neighbor_rejects_whole_submission(self):
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.gallery_urls',json('[1,2]'))")
        before = self.index()
        self.review.specs['AB']['html'] = '<div class="cards">Другой текст</div>'
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.gallery_urls',json('[2,1]'),'$.vendor','SHOP')")
        self.assertEqual(before.questions['AB']['revision'], self.index().questions['AB']['revision'])
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.price',200) WHERE edition=?", (self.keys[3],))
        with self.assertRaises(ValueError):
            self.review.submit({cid: dict(decision='distinct', question_revision=before.questions[cid]['revision'])
                                for cid in ('AB', 'CD')})
        self.assertEqual(self.review.state(), {})

    def test_coverage_and_recovery_for_non_visible_comparisons(self):
        self.review.specs['BC']['media_ready'] = False
        self.review.specs['CD'].pop('html')
        rows = [dict(id='F1', previous='pending'), dict(id='F2', previous='pending'),
                dict(id='F3', previous='adult')]
        index = self.index(family_rows=rows, family_answers={'F2', 'F3'})
        self.assertEqual(index.comparisons, {'AB', 'BC', 'CD'})
        self.assertEqual(index.open_ids, {'F1'})
        self.assertEqual(index.questions['F2']['state'], 'waiting')
        self.assertEqual(index.questions['F3']['state'], 'archived')
        for cid in ('BC', 'CD'):
            self.assertEqual(index.questions[cid]['state'], 'recovery')
        for question in index.questions.values():
            self.assertTrue(all(question[field] for field in ('state', 'reason', 'actor', 'next_step')))

    def test_older_page_cannot_approve_replaced_card(self):
        revision = self.index().questions['AB']['revision']
        latest = json.loads(json.dumps(self.manifest))
        latest['cases'][0]['superseded'] = True
        self.path.with_name('duplicate-review-current.json').write_text(json.dumps(latest), 'utf-8')
        with self.assertRaises(ValueError):
            self.review.submit({'AB': dict(decision='distinct', question_revision=revision)})
        self.assertEqual(self.review.state(), {})
