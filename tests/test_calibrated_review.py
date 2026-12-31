from unittest import TestCase
from unittest.mock import patch
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

import batch_review as batch
import calibrated_review as cal
import duplicate_review_live
import storage


class CalibratedReviewTests(TestCase):
    def test_family_control_is_blind_but_regular_pilot_keeps_its_forecast(self):
        row = dict(id='F', previous='pending', decision='adult', confidence=.98,
                   method='gallery-adult', variants=2, card_html='<article>Family</article>',
                   provisional_adult=True)
        group = cal.make_group([dict(case_id='F', kind='family', decision='adult', row=row)], 3, 'sample')
        actual = dict(cal.family_rows(group)[0], number=7)
        folder = Path(self.enterContext(TemporaryDirectory()))
        storage.setup(folder/'personal.sqlite')
        plan = dict(policy=batch.CALIBRATED_POLICY, groups=[group])
        with storage.db(folder/'personal.sqlite') as c:
            storage.remember(c, cal.nightly.REGISTRY, dict(plans=['p']))
            storage.remember(c, 'review-batch-plan:p', dict(
                authorized=True, plan=plan, signature=cal.pilot.pilot_signature(plan)))
        card = cal.family_live_review.FamilyReview.render_specs([actual], 9, folder)[0]['html']
        self.assertIn('Семейство 7 из 9', card)
        self.assertIn('Пакет 1/1 · Карточка 1 из 1', card)
        self.assertNotIn('Новый прогноз', card)
        self.assertNotIn('Взрослая версия', card)
        self.assertNotIn('Взрослая категория', card)
        new = dict(actual, blind_control=True)
        self.assertNotIn('Новый прогноз', cal.family_live_review.FamilyReview.render_specs([new], 9)[0]['html'])
        pilot = dict(row, number=1, previous='excluded', method='mixed')
        self.assertIn('Новый прогноз', cal.family_live_review.FamilyReview.render_specs([pilot], 1)[0]['html'])

    def test_thresholds_and_abstention(self):
        required = {'a', 'b', 'c', 'd'}
        def prediction(values):
            return batch.calibrated_proposal(
                {mode:dict(score=score) for mode,score in zip(('a','b','c','d','text'),values)}, required)
        self.assertEqual(prediction([.4,.6,.6,.6,.2]),('adult',.6,'gallery-adult'))
        self.assertEqual(prediction([.35,.35,.35,.7,.35]),('excluded',.65,'gallery-ordinary'))
        self.assertIsNone(prediction([.39,.6,.6,.6,.9]))
        self.assertIsNone(prediction([.36,.35,.35,.7,.35]))
        self.assertIsNone(prediction([.4,.6,.6,.6]))
        self.assertIsNone(prediction([.4,.6,.6,.6,float('nan')]))

    def test_mixed_sample_requires_both_journals(self):
        rows = [dict(case_id=str(i),kind='nsfw',decision='adult') for i in range(14)]
        row = dict(id='F',input='proof',decision='excluded')
        rows.append(dict(case_id='F',kind='family',decision='excluded',row=row))
        group = cal.make_group(rows, 3, 'sample')
        actual = cal.family_rows(group)[0]
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(duplicate_review_live.SCHEMA)
        db.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
        db.execute('CREATE TABLE duplicate_review_derived(case_id TEXT)')
        for i in range(14):
            db.execute('INSERT INTO duplicate_review_answers VALUES (?,?,?,?,?,?,?)',
                       (str(i),'[]','adult','','applied','','now'))
        answers = {}
        with patch('calibrated_review.journal',return_value=({'F':actual},answers)):
            self.assertEqual(batch.sample_state(db,group)['state'],'checking')
            answers['F'] = dict(decision='adult')
            self.assertEqual(batch.sample_state(db,group)['state'],'failed')
            answers['F'] = dict(decision='excluded')
            self.assertEqual(batch.sample_state(db,group)['state'],'checking')
            storage.remember(db,'pending-family-application:F',
                             dict(source='pending-family-review',decision='excluded',family='f',input='proof'))
            with patch('family_category.confirmed_owner',return_value=dict(
                    category='excluded',source='pending-family-review',original_review=dict(id='F'))):
                self.assertEqual(batch.sample_state(db,group)['state'],'passed')
                actual['input']='changed'
                self.assertEqual(batch.sample_state(db,group)['state'],'stale')

    def test_reproducible_sample_keeps_all_proposals_and_includes_rare_strata(self):
        rows = [dict(case_id=str(i),kind='nsfw' if i<199 else 'family',decision='adult' if i else 'excluded') for i in range(200)]
        group = cal.make_group(rows, 5, 'sample')
        self.assertEqual(group,cal.make_group(rows, 5, 'sample'))
        self.assertEqual(len(group['sample']),15)
        self.assertEqual(len(set(group['sample'])),15)
        self.assertTrue({'0','199'}<=set(group['sample']))
        self.assertCountEqual(group['proposals'],rows)
        self.assertNotEqual(group['sample'],cal.make_group(rows, 7, 'sample')['sample'])
        for count in (1,7,15,16):
            self.assertEqual(len(cal.make_group(rows[:count],5,'sample')['sample']),min(15,count))

    def test_prepare_publishes_tail_and_keeps_existing_reservations(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        storage.setup(folder/'personal.sqlite')
        with storage.db(folder/'personal.sqlite') as db:
            db.executescript(duplicate_review_live.SCHEMA)
            db.execute('CREATE TABLE IF NOT EXISTS duplicate_review_derived(case_id TEXT)')
        rows=[dict(case_id=str(i),kind='nsfw',decision='adult',review_id=i) for i in range(201)]
        category=dict(captured='now',modes={'model':'text'})
        with (patch('nightly_review.candidates',return_value=(rows,[],{})),
              patch('nightly_review.current_category_forecasts',return_value=category),
              patch('nightly_review.read_json',return_value={'models':['model']}),
              patch('nightly_family_forecasts.reserved_family_reviews',return_value=(set(),set())),
              patch('review_priority.review_ranks',return_value={200:0}),
              patch('storage.get',return_value={'state':'pending'})):
            cal.prepare(folder,source=dict(rows=[],captured='now'))
            with cal.nightly.reader(folder) as db:
                groups=[plan['groups'][0] for plan in cal.nightly.active_plans(db)]
                self.assertEqual([len(group['sample']) for group in groups],[15,1])
                self.assertEqual([len(group['proposals']) for group in groups],[200,1])
                self.assertIn('200',{p['case_id'] for p in groups[0]['proposals']})
                self.assertEqual(groups[1]['proposals'][0]['case_id'],'199')
                self.assertEqual(cal.nightly.reserved(db)[0],{row['case_id'] for row in rows})
            with self.assertRaises(ValueError):
                cal.prepare(folder,source=dict(rows=[],captured='now'))
