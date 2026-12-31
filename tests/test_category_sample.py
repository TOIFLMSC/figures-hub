from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import albums
import category_race as race
import category_sample as sample
import duplicate_review_queue as queue
import mlhub_release as rel
import nightly_review as nightly
import nsfw_policy as policy
import nsfw_shadow as shadow
import storage
from domain import Settings, now
from duplicate_review_live import Review
from duplicate_review_pilot import pilot_signature


class CategorySample(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.data/'personal.sqlite'
        self.root = self.data/'nsfw-vision'
        self.models = [['base'], ['new']]
        rel.save(self.root/rel.ROSTER, dict(models=self.models[0]))
        self.trial = dict(previous=rel.active(self.root), candidate=rel.version(self.models[1]),
                          revision=race.stamp(self.root), created=1, entries={})
        storage.setup(self.db)
        with storage.db(self.db) as c:
            storage.save(c, 'interests', dict(Settings(query='NSFW', kind='NSFW').model_dump(),
                                               revision='r', nsfw_confirmed_only=True))
        self.groups = {}
        self.labels = {}
        self.add(1)

    def add(self, count):
        with storage.db(self.db) as c:
            for i in range(len(self.groups), len(self.groups)+count):
                img = BytesIO()
                Image.new('RGB', (40, 60), (10+i, 40, 90)).save(img, format='PNG')
                photo = albums.cache(self.data, img.getvalue())
                offer = dict(name=f'Hero {i}', character=f'Hero {i}', franchise='Story', maker='Studio',
                             vendor='Shop', url=f'https://t.me/shop_example/{i+1}', price=100,
                             status='preorder', currency='RUB', date=now()[:10], nsfw_status='review',
                             source_fingerprint=f'fp{i}', gallery_cache={'https://shop.example/1.jpg': photo})
                rid = policy.remember_review(c, offer)
                row = storage.get(c, policy.REVIEW_KIND, rid)
                cycle, evidence, media, inp = shadow.current_revision(c, row, self.data)
                result = dict(id=rid, key=row['key'], cycle=cycle, evidence=evidence, media=media,
                              input=inp, text_input=shadow.text_revision(row), files=[photo],
                              families=[], characters=[str(i)])
                token = race.token(result)
                self.groups[token] = token
                self.trial['entries'][token] = dict(row=result, at='2025-01-01T00:00:00+03:00',
                                                    scores=[.9, .1])
        self.manifest = dict(cases=queue.current_sections(self.db, dict(cases=[]), {}))
        rel.save(self.data/'duplicate-review-current.json', self.manifest)
        self.review = Review(self.db, self.manifest)
        self.cid = self.manifest['cases'][0]['id']
        self.rid = self.manifest['cases'][0]['review_id']

    def sync(self, *, preferred=None, reserved=()):
        with storage.db(self.db) as c:
            return sample.sync(c, self.data, self.trial, self.groups, self.labels, minimum=10,
                               preferred=set(self.groups) if preferred is None else preferred,
                               models=self.models, reserved=set(reserved))

    def open(self):
        with storage.db(self.db, read_only=True) as c:
            return self.review.questions(c, self.manifest)

    def votes(self, trial=None, models=None):
        with storage.db(self.db, read_only=True) as c:
            trial = trial or self.trial
            reviews = {r['id']: r for r in storage.rows(c, policy.REVIEW_KIND)}
            selected = sample.controls(c, trial, models or self.models)
            return race.votes(c, self.data, trial, selected, reviews)

    def test_blind_single_answer_reused_only_for_earlier_forecasts(self):
        ordinary = self.open().questions[self.cid]['revision']
        self.assertEqual(self.sync(), 1)
        index = self.open()
        question = index.questions[self.cid]
        self.assertEqual(question['route'], 'control')
        self.assertEqual(index.open_ids, {self.cid})
        self.assertNotIn('pilot-proposal', index.cards[self.cid]['html'])
        self.assertNotIn('scores', json.dumps(self.review.live_questions(set())))
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.open().questions[self.cid]['revision'], question['revision'])
        self.assertEqual(self.votes(), {})
        with self.assertRaises(ValueError):
            self.review.submit({self.cid: dict(decision='excluded', question_revision=ordinary)})
        answer = {self.cid: dict(decision='excluded', question_revision=question['revision'])}
        with patch.object(shadow, 'record_owner_decision', return_value=[dict(model='base', prediction='adult')]):
            result = self.review.submit(answer, acknowledge=True)
        self.assertEqual(result[self.cid]['status'], 'applied')
        self.assertNotIn('модел', result[self.cid]['detail'])
        self.assertEqual(self.review.submit(answer, acknowledge=True), result)
        self.assertEqual(self.sync(), 0)
        self.assertFalse(self.open().open_ids)
        token = next(iter(self.groups))
        self.assertEqual(self.votes(), {token: 0})
        other = dict(self.trial, candidate=rel.version(['newer']),
                     entries={token: dict(self.trial['entries'][token], scores=[.9, .8])})
        self.assertEqual(self.votes(other, [self.models[0], ['newer']]), {token: 0})
        other['entries'][token]['at'] = result[self.cid]['updated']
        self.assertEqual(self.votes(other), {})
        self.assertEqual(self.votes(models=[['wrong'], ['new']]), {})

    def test_no_manual_or_package_overlap_and_priority_with_bounded_waves(self):
        self.add(7)
        tokens = list(self.groups)
        self.groups[tokens[1]] = self.groups[tokens[0]]
        specs = self.manifest['cases']
        manual = specs[2]
        package = specs[3]
        with storage.db(self.db) as c:
            storage.remember(c, nightly.REGISTRY, dict(plans=['p'], manual_queue={
                manual['id']: dict(kind='nsfw', review_id=manual['review_id'])}))
            plan = dict(groups=[dict(id='g', sample=[], proposals=[
                dict(kind='nsfw', review_id=package['review_id'], case_id=package['id'])])])
            storage.remember(c, 'review-batch-plan:p', dict(authorized=True, plan=plan,
                                                           signature=pilot_signature(plan)))
        self.assertEqual(self.sync(preferred={tokens[0]}, reserved={specs[4]['review_id']}), 4)
        with storage.db(self.db, read_only=True) as c:
            ids, reviews = sample.reserved(c)
            self.assertIn(self.cid, ids)
            self.assertNotIn(specs[1]['id'], ids)
            self.assertFalse(reviews.intersection(s['review_id'] for s in specs[2:5]))
            self.assertTrue(reviews <= nightly.reserved(c)[1])

    def test_old_page_and_changed_gallery_rejected_inside_write_transaction(self):
        self.assertEqual(self.sync(), 1)
        rev = self.open().questions[self.cid]['revision']
        answer = {self.cid: dict(decision='excluded', question_revision=rev)}
        photo = next(iter(self.trial['entries'].values()))['row']['files'][0]
        (self.data/'media'/photo).write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.review.submit(answer)
        with storage.db(self.db, read_only=True) as c:
            self.assertEqual(storage.get(c, policy.REVIEW_KIND, self.rid)['state'], 'pending')
            self.assertFalse(c.execute('SELECT 1 FROM duplicate_review_answers').fetchone())
        self.assertEqual(self.sync(), 0)

    def test_deficit_group_cap_and_shared_queue_survive_restart(self):
        self.add(15)
        tokens = list(self.groups)
        self.labels = {k: 1 for k in tokens[:9]}
        self.assertEqual(self.sync(), 1)
        self.labels = {}
        self.assertEqual(self.sync(), sample.MAX_OPEN)
        before = self.open()
        self.review = Review(self.db, self.manifest)
        self.assertEqual(self.open().open_ids, before.open_ids)
        with storage.db(self.db) as c:
            token = next(iter(storage.meta(c, sample.OPEN)['value']['items'].values()))['token']
            sample.prune(c, {token})
            self.assertEqual(len(sample.reserved(c)[0]), 1)
        self.assertEqual(self.sync(preferred=set()), sample.MAX_OPEN)

    def test_uncertain_and_unconfirmed_answers_never_vote(self):
        self.assertEqual(self.sync(), 1)
        rev = self.open().questions[self.cid]['revision']
        self.review.submit({self.cid: dict(decision='uncertain', question_revision=rev)})
        self.assertFalse(self.votes())
        self.assertEqual(self.sync(), 0)
        self.assertFalse(self.open().open_ids)
        with storage.db(self.db, read_only=True) as c:
            self.assertEqual(storage.get(c, policy.REVIEW_KIND, self.rid)['state'], 'pending')
            self.assertFalse(storage.meta(c, sample.ANSWER+self.cid))

    def test_owner_positive_and_changed_evidence_after_answer(self):
        self.assertEqual(self.sync(), 1)
        rev = self.open().questions[self.cid]['revision']
        self.review.submit({self.cid: dict(decision='adult', question_revision=rev)})
        token = next(iter(self.groups))
        self.assertEqual(self.votes(), {token: 1})
        with storage.db(self.db) as c:
            row = storage.get(c, policy.REVIEW_KIND, self.rid)
            storage.remember(c, 'nsfw:feedback:'+row['key'], dict(decision='adult', at=now()))
        self.assertFalse(self.votes())

    def test_family_preflight_cannot_race_individual_reservation(self):
        import nightly_family_forecasts as families
        row = dict(id='family', scope='pending-source-family', decision='uncertain', review_ids=[self.rid])
        def prepare(data, candidates, **kwargs):
            self.assertEqual(self.sync(), 1)
            return candidates, []
        with (patch.object(families, 'reserved_family_reviews', return_value=(set(), set())),
              patch.object(families, 'preflight', side_effect=prepare),
              patch('nsfw_retrained_audit.configure'), patch('nsfw_retrained_audit.RetrainedAudit'),
              patch('family_live_review.FamilyReview'), patch('pending_family_batch.register') as register,
              patch.object(queue.ReviewPriorities, 'family', return_value=3)):
            with self.assertRaisesRegex(ValueError, 'Состав очереди'):
                families.register_controls(self.data, manual=True, ready_ids=set(),
                                           report=dict(dataset_captured=now(), rows=[row]))
            register.assert_not_called()

    def test_veto_and_manual_switch_close_the_sample(self):
        self.assertEqual(self.sync(), 1)
        rev = self.open().questions[self.cid]['revision']
        answer = {self.cid: dict(decision='adult', question_revision=rev)}
        with storage.db(self.db) as c:
            row = storage.get(c, policy.REVIEW_KIND, self.rid)
            storage.remember(c, 'nsfw:veto:'+row['key'], 'manual')
        with self.assertRaises(ValueError):
            self.review.submit(answer)
        self.assertEqual(self.sync(), 0)
        with storage.db(self.db) as c:
            c.execute('DELETE FROM metadata WHERE key LIKE "nsfw:veto:%"')
        self.assertEqual(self.sync(), 1)
        rel.save(self.root/rel.ROSTER, dict(models=['manual']))
        with storage.db(self.db, read_only=True) as c:
            self.assertEqual(sample.reserved(c), (set(), set()))
        with self.assertRaises(ValueError):
            self.review.submit(answer)
