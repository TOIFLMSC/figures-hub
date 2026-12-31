from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import category_race as race
import mlhub_release as rel


class PairedControls(TestCase):
    def test_threshold_and_false_negative_veto(self):
        ordinary = [(0,.9,.1)]*10
        adult = [(1,.5,.5)]*9
        self.assertEqual(race.verdict(race.metrics(ordinary+adult)), 'collecting')
        m = race.metrics(ordinary+adult+[(1,.5,.49)])
        self.assertGreater(m['candidate'],m['previous'])
        self.assertEqual(m['candidate_misses'],1)
        self.assertEqual(race.verdict(m),'rejected')
        self.assertEqual(race.verdict(race.metrics(ordinary+adult+[(1,.5,.5)])), 'passed')
        self.assertEqual(race.verdict(race.metrics([(0,.1,.9)]*10+adult+[(1,.5,.5)])), 'rejected')
        self.assertNotIn('candidate',race.metrics([]))

    def test_connected_group_only_once_even_if_multiple_answers(self):
        forecasts = {k:dict(at=k,scores=[.2,.9]) for k in 'abcd'}
        m = race.tally(forecasts, dict(a=1,b=1,c=2),dict(a=1,b=1,d=0))
        self.assertEqual((m['samples'],m['previous_misses'],m['candidate_misses']),(1,1,0))

    def test_source_neighbors_and_near_photos(self):
        reviews = {i:dict(id=i,key=str(i),item=dict(url=str(i//2))) for i in range(5)}
        scope = dict(key={'0'},families=set(),files={'old'},characters=set())
        rows = {str(i):dict(id=i,key=str(i),families=[],files=[str(i)],characters=[]) for i in [1,2,4]}
        with patch('albums.stored_fingerprint',side_effect=lambda d,f:(100,'ff' if f in ('old','4') else '00' if f=='1' else '66')),patch('albums.cached',return_value=b'valid'):
            self.assertEqual(race.independent(None,rows,scope,reviews),{'2':'2'})

    def test_pinned_while_new_heads_arrive_manual_switch_stops_trial(self):
        root=Path(self.enterContext(TemporaryDirectory()))
        rel.save(root/rel.ROSTER,dict(models=['old']))
        def stage(name, at):
            key=rel.version([name])
            rel.save(root/rel.HISTORY/(key+'.json'),dict(key=key,baseline=False,created=at,
                metrics=dict(against=rel.active(root),revision=race.stamp(root))))
            return key
        a=stage('A', 1)
        self.assertEqual(race.begin(root)['candidate'],a)
        stage('B', 2)
        self.assertEqual(race.begin(root)['candidate'],a)
        rel.save(root/rel.ROSTER,dict(models=['manual']))
        self.assertIsNone(race.begin(root))

    def test_actual_control_owner_answer_and_changed_evidence(self):
        import batch_review, duplicate_review_pilot, nightly_review, nsfw_policy, nsfw_shadow, storage
        from duplicate_review_live import Review
        from domain import Settings, now
        data=Path(self.enterContext(TemporaryDirectory()))
        db=data/'personal.sqlite'
        storage.setup(db)
        with storage.db(db) as c:
            storage.save(c,'interests',dict(Settings(query='NSFW',kind='NSFW').model_dump(),revision='r',nsfw_confirmed_only=True))
            offer=dict(name='Hero',character='Hero',franchise='Story',maker='Studio',vendor='Shop',
                       url='https://t.me/shop_example/1',price=100,status='preorder',currency='RUB',
                       date=now()[:10],nsfw_status='review',source_fingerprint='fp')
            nsfw_policy.remember_review(c,offer)
            row=storage.rows(c,nsfw_policy.REVIEW_KIND)[0]
            rid=row['id']
            cycle,evidence,media,inp=nsfw_shadow.current_revision(c,row,data)
            spec=dict(id='case',kind='nsfw',keys=[],review_id=rid,review_key=row['key'],cycle=cycle,evidence_revision=evidence,media_revision=media)
            p=dict(case_id='case',kind='nsfw',review_id=rid,key=row['key'],decision='adult',cycle=cycle,evidence=evidence,media=media,
                   input=inp,source_signatures=[nsfw_policy.model_signature(c,row['item'])])
            spec.update(html='<p class="reason">Оценка модели 98%</p><div class="cards"></div>',media_ready=True)
            p.update(confidence=.98)
            plan=dict(models=['base'],created=now(),policy=batch_review.CALIBRATED_POLICY,groups=[dict(id='trial',sample=['case'],proposals=[p])])
            storage.remember(c,'review-batch-plan:test',dict(authorized=True,plan=plan,signature=duplicate_review_pilot.pilot_signature(plan)))
            storage.remember(c,nightly_review.REGISTRY,dict(plans=['test']))
            entry=dict(at='2025-01-01T00:00:00+03:00',row=dict(p,id=rid,text_input=nsfw_shadow.text_revision(row)))
            trial=dict(entries={'f':entry},created=0)
        review=Review(db,dict(cases=[spec]))
        with storage.db(db,read_only=True) as c:
            index=review.questions(c,dict(cases=[spec]))
            question=index.questions['case']
        self.assertEqual(question['route'],'control')
        card=index.cards['case']['html']
        self.assertIn('пакет 1 · позиция 1/1', card)
        self.assertNotIn('98%', card)
        self.assertNotIn('Оценка модели', card)
        self.assertNotIn('Подтвердить категорию (взрослая фигурка)', card)
        with self.assertRaises(ValueError):
            review.submit({'case':dict(decision='excluded',note='owner')})
        with patch.object(nsfw_shadow, 'record_owner_decision', return_value=[dict(model='base',prediction='adult')]):
            saved=review.submit({'case':dict(decision='excluded',note='owner',question_revision=question['revision'])})
        self.assertNotIn('модел',saved['case']['detail'])
        with storage.db(db) as c:
            selected=race.controls(c,trial,[['base']])
            self.assertEqual(race.controls(c,trial,[['different']]),{})
            reviews={rid:storage.get(c,nsfw_policy.REVIEW_KIND,rid)}
            self.assertEqual(race.votes(c,data,trial,selected,reviews),{'f':0})
            with patch.dict(entry,at='2099-01-01T00:00:00+03:00'):
                self.assertEqual(race.votes(c,data,trial,selected,reviews),{})
            reviews[rid]['decision_origin']='model-rule'
            self.assertEqual(race.votes(c,data,trial,selected,reviews),{})

    def test_reserved_family_and_owner_only(self):
        import test_pending_family_resolution as fixture
        import pending_family_resolution as pending
        import storage
        example=fixture.PendingFamilyTests()
        self.addCleanup(example.doCleanups)
        example.setUp()
        r=dict(example.case,cycle='family',key=example.case['id'],families=[])
        cid=r['id']
        selected={cid:dict(kind='family',row=r)}
        w=example.folder/'nsfw-vision'
        rel.save(w/'dataset.json',dict(rows=[dict(id=i,origin='pending',files=[]) for i in r['review_ids']]))
        self.assertEqual(race.pending_rows(w,selected)[0],[r])
        trial=dict(entries={race.token(r):dict(row=r,at='2025-01-01T00:00:00+03:00')})
        answer=dict(decision='adult',updated='2026-01-01T00:00:00+03:00')
        with storage.db(example.database) as c, patch('calibrated_review.journal',return_value=({cid:r},{cid:answer})):
            self.assertEqual(race.votes(c,example.folder,trial,selected,{}),{})
            pending.materialize(c,example.folder,r,answer)
            self.assertEqual(race.votes(c,example.folder,trial,selected,{}),{race.token(r):1})
            answer['decision']='excluded'
            self.assertEqual(race.votes(c,example.folder,trial,selected,{}),{})

    def test_publish_verified_pair_once_and_recover_summary(self):
        import storage
        data=Path(self.enterContext(TemporaryDirectory()))
        root=data/'nsfw-vision'
        storage.setup(data/'personal.sqlite')
        models=[[str(i) for i in range(n,n+5)] for n in (0,5)]
        records={}
        for name in sum(models,[]):
            records[name]=dict(model=name,file=name+'.npz',scope=race.visual.training_scope([]))
        rel.save(root/rel.MANIFEST,list(records.values()))
        for r in records.values():
            (root/r['file']).write_bytes(b'fake')
        rel.save(root/rel.ROSTER,dict(models=models[0]))
        old=rel.remember(root,dict(models=models[0]),baseline=True)
        new=rel.remember(root,dict(models=models[1]),dict(against=old,revision=race.stamp(root)))
        trial=race.begin(root)
        labels={str(i):i%2 for i in range(20)}
        trial['entries']={k:dict(at='1',row={'id':int(k)},scores=[0,v]) for k,v in labels.items()}
        rel.save(root/race.STATE,trial)
        with patch.object(race,'votes',return_value=labels),patch.object(race,'pending_rows',return_value=([],{})),patch.object(race,'independent',return_value={k:k for k in labels}):
            self.assertEqual(race.check(data)['state'],'passed')
        self.assertEqual(rel.active(root),new)
        (root/race.STATUS).unlink()
        self.assertIsNone(race.begin(root))
        self.assertEqual(rel.read(root/race.STATUS)['state'],'passed')
        rel.switch(root,old,new)
        self.assertIsNone(race.begin(root))
        self.assertEqual(rel.active(root),old)


    def test_failed_roster_routes_only_unreviewed_remainder_to_manual(self):
        import calibrated_review as cal
        plan = dict(models=['a','b'])
        group = dict(sample=['voted'], proposals=[
            dict(case_id='voted',kind='nsfw',review_id=1),
            dict(case_id='solo',kind='nsfw',review_id=2),
            dict(case_id='family',kind='family',row=dict(review_ids=[3,4]))])
        state = {}
        cal.quarantine_remainder(state,plan,group)
        with patch('nightly_review.registry',return_value=state):
            self.assertEqual(cal.rejected_ids(None,['b','a']),{2,3,4})
            self.assertEqual(cal.rejected_ids(None,['new']),set())

    def test_missing_thumbnail_sidecar_cannot_let_training_copy_through(self):
        scope = dict(key=set(),families=set(),files={'old'},characters=set())
        row = dict(id=1,key='new',families=[],files=['reencoded'],characters=[])
        with patch('albums.stored_fingerprint',return_value=None),patch('albums.cached',return_value=b'raw'),patch('albums.fingerprint',return_value=(100,'ab')),patch('albums.file_fingerprint',return_value=(100,'ab')):
            self.assertEqual(race.independent(None,{'k':row},scope,{1:dict(id=1,key='new',item=dict(url='x'))}),{})
