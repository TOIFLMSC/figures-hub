from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

from domain import now
from duplicate_review_live import Review
import nsfw_policy
import nsfw_shadow
import nsfw_visual_learning as visual
import storage


class ShadowTests(TestCase):
    def test_history_is_not_visual_consensus(self):
        from duplicate_review_live import shadow_summary
        rows=[dict(model=f'text-comments-source@{i}',prediction='adult' if i<46 else 'excluded') for i in range(48)]
        self.assertIn('по тексту совпало 46 из 48, прогнозов по фото нет',shadow_summary(rows,'adult'))
        rows.append(dict(model='clip-image-comments@1',prediction='excluded'))
        self.assertIn('по тексту совпало 2 из 48, с учётом фото совпало 1 из 1',shadow_summary(rows,'excluded'))
        self.assertEqual(shadow_summary([], 'adult'),'')

    def test_live_snapshot_with_no_photos_needs_no_text_only_predictions(self):
        import nightly_review
        folder=Path(self.enterContext(TemporaryDirectory()))
        workspace=folder/'nsfw-vision'
        workspace.mkdir()
        for filename,record in (
            ('active-shadow-models.json',dict(models=['text-v1','a','b','c','d'])),
            ('dataset.json',dict(captured='now',rows=[dict(id=1,origin='pending',files=[])])),
            ('shadow-predictions.json',[])):
            (workspace/filename).write_text(json.dumps(record),'utf-8')
        result=nightly_review.current_category_forecasts(folder)
        self.assertEqual(result['prediction_revision'],(workspace/'shadow-predictions.json').stat().st_mtime_ns)
        self.assertEqual(result['predictions'],{})

    def test_shadow_model_roster_keeps_frozen_consensus_and_current_challengers(self):
        workspace=Path(self.enterContext(TemporaryDirectory()))
        (workspace/'trained-models.json').write_text(json.dumps([{'model':name} for name in ('current','baseline','obsolete')]),'utf-8')
        (workspace/'consensus-policy.json').write_text(json.dumps({'models':['baseline']}),'utf-8')
        (workspace/'active-shadow-models.json').write_text(json.dumps({'models':['current']}),'utf-8')
        self.assertEqual(nsfw_shadow.active_shadow_models(workspace),['baseline','current'])
        (workspace/'active-shadow-models.json').write_text(json.dumps({'models':['missing']}),'utf-8')
        with self.assertRaises(ValueError):nsfw_shadow.active_shadow_models(workspace)

    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        storage.setup(self.path)
        item=dict(name='Example statue',character='Example',franchise='Example work',maker='Studio',
                  vendor='Shop',url='https://shop.example/figure',price=100,currency='RUB',status='stock',date=now()[:10])
        with storage.db(self.path) as c:
            self.number=storage.save(c,nsfw_policy.REVIEW_KIND,dict(key=nsfw_policy.identity(item),state='pending',item=item,items=[item]))
            nsfw_shadow.setup(c)

    def prediction(self,c,score=.85):
        row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number)
        cycle,evidence,media,revision=nsfw_shadow.current_revision(c,row,self.path.parent)
        return dict(id=self.number,cycle=cycle,evidence=evidence,media=media,input=revision,model='clip@abc',score=score,familiar=False)

    def test_abstention_reaches_manual_queue_and_stale_media_is_rejected(self):
        import nightly_review as nightly
        import manual_review
        import duplicate_review_queue as queue
        import unified_review
        import sqlite3
        from contextlib import closing
        from duplicate_review_pilot import pilot_signature
        from PIL import Image
        from io import BytesIO
        import albums

        data=self.path.parent
        img=BytesIO()
        Image.new('RGB',(40,60),'green').save(img,format='PNG')
        photo=albums.cache(data,img.getvalue())
        with storage.db(self.path) as c:
            storage.save(c,'interests',dict(kind='NSFW',query='NSFW',paused=False))
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number)
            row['item']['gallery_cache']={'https://shop.example/1.jpg':photo}
            row['items']=[row['item']]
            storage.save(c,nsfw_policy.REVIEW_KIND,row)
            prediction=self.prediction(c)
        spec=dict(id='category',kind='nsfw',review_id=self.number,review_key=row['key'],keys=[],
                  cycle=prediction['cycle'],evidence_revision=prediction['evidence'],
                  media_revision=prediction['media'],media_ready=True,html='<div class="cards"></div>')
        manifest={'cases':[spec]}
        review=Review(self.path,manifest)
        modes={'a':'a','b':'b','c':'c','d':'d','text':'text'}
        category=dict(modes=modes,pending={self.number:dict(prediction,key=row['key'],files=[photo])},
                      predictions={self.number:{k:dict(prediction,score=.5) for k in modes}})
        with storage.db(self.path) as c:
            manual={}
            ready,_,counts=nightly.candidates(c,data,manifest,{},dict(rows=[],model_scope='current'),
                                               category,manual_queue=manual)
            self.assertEqual(ready,[])
            self.assertEqual(counts['category_uncertain'],1)
            self.assertEqual(list(manual),['category'])
            storage.remember(c,nightly.REGISTRY,dict(plans=[],category_policy='gallery-consensus-v1'))
            for score in category['predictions'][self.number].values():score['score']=.38
            manual={}
            nightly.candidates(c,data,manifest,{},dict(rows=[],model_scope='current'),category,
                               manual_queue=manual)
            self.assertEqual(list(manual),['category'])
            storage.remember(c,nightly.REGISTRY,dict(plans=[],manual_queue=manual))
            self.assertFalse(manual_review.current(c,review.specs,set(),{self.number}))
        with closing(sqlite3.connect(data/'nsfw-retrained-audit.sqlite')) as audit:
            audit.execute('CREATE TABLE family_review_plan(signature,plan_json)')
            audit.execute('CREATE TABLE family_review_followups(signature,plan_json)')
            audit.execute('CREATE TABLE family_review_answers(case_id)')
            plan=dict(rows=[])
            audit.execute('INSERT INTO family_review_plan VALUES (?,?)',(pilot_signature(plan),json.dumps(plan)))
            audit.commit()
        result=review.live_controls(set())
        self.assertEqual(result['controls'],[])
        self.assertEqual(result['manual'],['category'])
        self.assertEqual([d['id'] for d in result['cases']],['category'])
        self.assertEqual(review.live_controls({'category'})['cases'],[])
        version=result['manual_revisions']['category']
        self.assertFalse(review.live_controls({'category','category@'+version},versioned=True)['cases'])
        changed=review.live_controls({'category','category@obsolete'},versioned=True)
        self.assertEqual([entry['id'] for entry in changed['cases']],['category'])
        with self.assertRaises(ValueError):
            review.submit({'category':dict(decision='excluded',manual_revision='obsolete')})
        with patch.object(nsfw_shadow,'current_revision',return_value=('', '', 'changed', 'changed')):
            with self.assertRaises(ValueError):
                review.submit({'category':dict(decision='excluded')})
        self.assertEqual(review.state(),{})
        answer=dict(decision='excluded',manual_revision=result['manual_revisions']['category'])
        self.assertEqual(review.submit({'category':answer})['category']['status'],'applied')
        self.assertFalse(review.live_controls(set())['manual'])
        with storage.db(self.path) as c:
            self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,self.number)['decision_origin'],'owner')
            self.assertFalse(nightly.registry(c)['plans'])

    def test_precommitted_prediction_matches_owner_answer_only_once(self):
        with storage.db(self.path) as c:
            p=self.prediction(c)
            self.assertEqual(nsfw_shadow.record_predictions(c,[p],self.path.parent),1)
            self.assertEqual(nsfw_shadow.record_predictions(c,[dict(p,score=.1)],self.path.parent),0)
            self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,self.number)['state'],'pending')
            result=nsfw_policy.decide(c,self.number,'excluded','owner preference')
            self.assertEqual(result['shadow'],[dict(model='clip@abc',prediction='adult')])
            self.assertEqual(nsfw_shadow.record_predictions(c,[dict(p,model='another')],self.path.parent),0)
            stats=nsfw_shadow.stats(c)[0]
            self.assertEqual((stats['total'],stats['correct'],stats['false_adult'],stats['novel']), (1,0,1,1))

    def test_changed_model_input_never_scores_old_prediction(self):
        with storage.db(self.path) as c:
            p=self.prediction(c)
            nsfw_shadow.record_predictions(c,[p],self.path.parent)
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number)
            row['items'][0]['evidence']='Changed description'
            storage.save(c,nsfw_policy.REVIEW_KIND,row)
            changed=self.prediction(c)
            self.assertEqual(p['media'],changed['media'])
            self.assertNotEqual(p['input'],changed['input'])
            self.assertEqual(nsfw_shadow.record_predictions(c,[dict(p,model='another')],self.path.parent),0)
            self.assertEqual(nsfw_shadow.record_predictions(c,[changed],self.path.parent),1)
            nsfw_policy.decide(c,self.number,'excluded','owner preference')
            self.assertEqual(nsfw_shadow.stats(c)[0]['total'],1)
            self.assertIsNone(c.execute('SELECT owner_decision FROM nsfw_shadow_predictions WHERE input_revision=?',(p['input'],)).fetchone()[0])

    def test_import_of_frozen_predictions_needs_no_writer(self):
        with storage.db(self.path) as c:
            prediction=self.prediction(c)
            nsfw_shadow.record_predictions(c,[prediction],self.path.parent)
        (self.path.parent/'shadow-predictions.json').write_text(json.dumps([prediction]),'utf-8')
        with patch.object(storage,'db',side_effect=AssertionError('unnecessary write lock')):
            nsfw_shadow.import_predictions(self.path,self.path.parent)

    def test_evaluation_compares_models_on_the_same_answered_cards(self):
        with storage.db(self.path) as c:
            p=self.prediction(c)
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number)
            nsfw_shadow.record_predictions(c,[p,dict(p,model='text-owner@abc',score=.2,input=nsfw_shadow.text_revision(row))],self.path.parent)
            nsfw_policy.decide(c,self.number,'excluded','owner preference')
            result=nsfw_shadow.evaluation(c)
            self.assertEqual((result['cases'],result['common_cases']),(1,1))
            self.assertEqual(result['common_models']['clip@abc']['false_adult'],1)
            self.assertEqual(result['common_models']['text-owner@abc']['correct'],1)

    def test_text_prediction_survives_unrelated_visual_attribution_change(self):
        with storage.db(self.path) as c:
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number);p=self.prediction(c)
            text=dict(p,model='text-owner@abc',score=.2,input=nsfw_shadow.text_revision(row))
            self.assertEqual(nsfw_shadow.record_predictions(c,[p,text],self.path.parent),2)
            # Shared listing/assignment metadata can change after another
            # variant is approved while this card's text and media stay equal.
            with patch.object(nsfw_shadow,'current_revision',return_value=(p['cycle'],p['evidence'],p['media'],'different visual input')):
                result=nsfw_policy.decide(c,self.number,'excluded','owner preference')
            self.assertEqual(result['shadow'],[dict(model='text-owner@abc',prediction='excluded')])

    def test_model_is_scored_once_when_legacy_and_text_revisions_both_match(self):
        with storage.db(self.path) as c:
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number);p=self.prediction(c)
            legacy=dict(p,model='text-owner@abc',score=.2)
            current=dict(legacy,input=nsfw_shadow.text_revision(row))
            self.assertEqual(nsfw_shadow.record_predictions(c,[legacy,current],self.path.parent),2)
            result=nsfw_policy.decide(c,self.number,'excluded','owner preference')
            self.assertEqual(len(result['shadow']),1)
            self.assertEqual(nsfw_shadow.stats(c)[0]['total'],1)

    def test_changed_classifier_text_invalidates_text_prediction(self):
        with storage.db(self.path) as c:
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number);p=self.prediction(c)
            p=dict(p,model='text-owner@abc',score=.2,input=nsfw_shadow.text_revision(row))
            nsfw_shadow.record_predictions(c,[p],self.path.parent)
            spec=dict(kind='nsfw',review_id=self.number,cycle=p['cycle'],evidence_revision=p['evidence'],media_revision=p['media'])
            self.assertEqual(nsfw_shadow.stats(c,[spec])[0]['pending'],1)
            row['items'][0]['evidence']='New description';storage.save(c,nsfw_policy.REVIEW_KIND,row)
            self.assertEqual(nsfw_shadow.stats(c,[spec])[0]['pending'],0)
            self.assertEqual(nsfw_policy.decide(c,self.number,'excluded','owner preference')['shadow'],[])
            self.assertEqual(nsfw_shadow.stats(c)[0]['total'],0)

    def test_consensus_uses_only_same_revision_and_future_owner_answers(self):
        with storage.db(self.path) as c:
            p=self.prediction(c,.8);other=dict(p,model='dino@abc',score=.7)
            nsfw_shadow.record_predictions(c,[p,other],self.path.parent)
            policy=dict(models=[p['model'],other['model']],threshold=.6,activated='2000-01-01T00:00:00+00:00')
            snapshot=dict(rows=[dict(p,label='pending')])
            self.assertEqual(nsfw_shadow.consensus_evaluation(c,policy,snapshot)['pending']['covered'],1)
            nsfw_policy.decide(c,self.number,'excluded','owner choice')
            report=nsfw_shadow.consensus_evaluation(c,policy,snapshot)
            self.assertEqual((report['prospective']['total'],report['prospective']['covered'],report['prospective']['false_adult']),(1,1,1))
            self.assertEqual(report['pending']['total'],0)
            policy['activated']='2099-01-01T00:00:00+00:00'
            report=nsfw_shadow.consensus_evaluation(c,policy,snapshot)
            self.assertEqual((report['exploratory']['total'],report['prospective']['total']),(1,0))

    def test_consensus_abstains_when_one_model_disagrees(self):
        with storage.db(self.path) as c:
            p=self.prediction(c,.8);other=dict(p,model='dino@abc',score=.2)
            nsfw_shadow.record_predictions(c,[p,other],self.path.parent)
            policy=dict(models=[p['model'],other['model']],threshold=.6,activated='2000-01-01T00:00:00+00:00')
            snapshot=dict(rows=[dict(p,label='pending')])
            self.assertEqual(nsfw_shadow.consensus_evaluation(c,policy,snapshot)['pending']['covered'],0)
            nsfw_policy.decide(c,self.number,'excluded','owner choice')
            report=nsfw_shadow.consensus_evaluation(c,policy,snapshot)
            self.assertEqual((report['prospective']['total'],report['prospective']['covered']),(1,0))

    def test_consensus_sample_balances_predicted_classes_and_keeps_rows_pending(self):
        with storage.db(self.path) as c:
            first=self.prediction(c,.8)
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number)
            item=dict(row['item'],name='Second statue',character='Second',url='https://shop.example/second')
            self.number=storage.save(c,nsfw_policy.REVIEW_KIND,dict(key=nsfw_policy.identity(item),state='pending',item=item,items=[item]))
            second=self.prediction(c,.2)
            for p in (first,second):nsfw_shadow.record_predictions(c,[p,dict(p,model='dino@abc')],self.path.parent)
            policy=dict(id='example',models=['clip@abc','dino@abc'],threshold=.6,activated='2000-01-01T00:00:00+00:00')
            snapshot=dict(rows=[dict(p,label='pending',shops=['shop'],characters=[str(p['id'])],families=[]) for p in (first,second)])
            manifest=dict(cases=[dict(kind='nsfw',id='N-'+str(p['id']),review_id=p['id'],cycle=p['cycle'],evidence_revision=p['evidence'],media_revision=p['media']) for p in (first,second)])
            sample=nsfw_shadow.consensus_sample(c,policy,snapshot,manifest,2)
            self.assertEqual({row['prediction'] for row in sample['cases']},{'adult','excluded'})
            self.assertEqual({row['state'] for row in storage.rows(c,nsfw_policy.REVIEW_KIND)},{'pending'})

    def test_failed_benchmark_does_not_block_owner(self):
        with storage.db(self.path) as c:
            nsfw_shadow.record_predictions(c,[self.prediction(c)],self.path.parent)
            with patch.object(nsfw_shadow,'current_revision',side_effect=ValueError('changed')), self.assertLogs():
                nsfw_policy.decide(c,self.number,'excluded','owner preference')
            self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,self.number)['state'],'excluded')
            self.assertEqual(nsfw_shadow.stats(c)[0]['total'],0)

    def test_live_review_records_and_reports_comparison(self):
        with storage.db(self.path) as c:
            storage.save(c,'interests',dict(kind='NSFW',query='NSFW',paused=False))
            p=self.prediction(c);nsfw_shadow.record_predictions(c,[p],self.path.parent)
            row=storage.get(c,nsfw_policy.REVIEW_KIND,self.number)
            spec=dict(id='case',kind='nsfw',keys=[],review_id=self.number,review_key=row['key'],
                      cycle=p['cycle'],evidence_revision=p['evidence'],media_revision=p['media'])
        review=Review(self.path,dict(cases=[spec]))
        before=review.additions(0)['nsfw_benchmark'][0]
        self.assertEqual((before['pending'],before['total']),(1,0))
        answer=review.submit({'case':dict(decision='excluded')})['case']
        self.assertEqual(answer['status'],'applied');self.assertIn('0 из 1',answer['detail'])
        after=review.additions(0)['nsfw_benchmark'][0]
        self.assertEqual((after['pending'],after['total'],after['correct']),(0,1,0))

    def test_weak_labels_never_cross_held_groups(self):
        rows=[dict(origin='owner',group='a'),dict(origin='seller-18plus',group='a'),dict(origin='seller-18plus',group='b')]
        self.assertEqual(visual.weak_training(rows,[0]),[2])
        rows=[dict(id=1,characters=[],families=['family'],files=['x']),dict(id='weak',characters=[],families=['family'],files=['y'])]
        groups=visual.connected_groups(rows,{1:'a','weak':'b'},{},lambda *_:False)
        self.assertEqual(groups[1],groups['weak'])
