import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from fastapi.testclient import TestClient

import nsfw_classified_audit as audit
from nsfw_retrained_audit import RetrainedAudit, prepare as prepare_retrained
import family_live_review as family_review
from domain import Item
import nsfw_policy
import nsfw_visual_learning as visual
import storage


class ClassifiedAuditTests(TestCase):
    def test_audit_covers_opposite_listing_label_without_training_on_it(self):
        folder=Path(self.enterContext(TemporaryDirectory()));database=folder/'personal.sqlite';storage.setup(database)
        item=Item(name='Fixture',character='Hero',franchise='Story',maker='Studio',vendor='Shop',url='https://t.me/example_shop/42',
                  price=100,status='preorder',nsfw_status='excluded').normalized()
        with storage.db(database) as c:
            storage.store_item(c,item)
            storage.save(c,'nsfw_reviews',dict(key=nsfw_policy.identity(item),state='adult',item=item,items=[item],decision_origin='owner'))
        output=folder/'audit.json';visual.build_dataset(database,output,audit_only=True)
        snapshot=json.loads(output.read_text('utf-8'))
        self.assertTrue(snapshot['audit_only'])
        self.assertEqual({row['previous'] for row in snapshot['rows']},{'adult','excluded'})
        self.assertEqual({row['label'] for row in snapshot['rows']},{'pending'})

    def test_random_controls_keep_each_chronological_block(self):
        rows=[dict(id=str(i)) for i in range(220)]
        groups=audit.packages(rows,2026)
        self.assertEqual(groups,audit.packages(rows,2026))
        self.assertEqual([len(g['proposals']) for g in groups],[100,100,20])
        self.assertEqual([len(g['sample']) for g in groups],[5,5,5])
        self.assertEqual([p['id'] for g in groups for p in g['proposals']],[p['id'] for p in rows])
        self.assertEqual(len({cid for g in groups for cid in g['sample']}),15)

    def test_disagreement_outside_sample_requires_full_review(self):
        group=dict(number=1,sample=['a'],proposals=[dict(id='a',previous='adult',decision='adult'),dict(id='b',previous='adult',decision='excluded'),dict(id='c',previous='adult',decision='adult')])
        answers={'a':dict(decision='adult'),'b':dict(decision='excluded')}
        status=audit.Audit.group_status(None,group,answers)
        self.assertEqual(status['state'],'failed')
        self.assertEqual(status['wrong_previous'],[])
        self.assertEqual(status['all_wrong_previous'],['b'])

    def test_retrained_control_uses_new_forecast_for_package_gate(self):
        store=RetrainedAudit.__new__(RetrainedAudit)
        group=dict(number=1,sample=['a'],proposals=[dict(id='a',previous='adult',decision='excluded'),
            dict(id='b',previous='excluded',decision='excluded')])
        answers={'a':dict(decision='excluded')}
        status=store.group_status(group,answers)
        self.assertEqual(status['state'],'validated')
        self.assertEqual(status['all_wrong_previous'],['a'])
        answers['a']['decision']='adult'
        self.assertEqual(store.group_status(group,answers)['state'],'failed')
        answers['b']=dict(decision='excluded')
        self.assertEqual(store.group_status(group,answers)['state'],'manual-complete')

    def test_retrained_control_cannot_open_original_audit_without_configuration(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        with self.assertRaisesRegex(RuntimeError,'separate retrained audit'):
            prepare_retrained(folder)
        self.assertEqual(list(folder.iterdir()),[])

    def test_family_review_persists_separately_and_keeps_frozen_numbers(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        plan=dict(id='fixture',review_only=True,models={},groups=[])
        (folder/audit.PLAN).write_text(json.dumps(plan),'utf-8')
        store=audit.Audit(folder)
        report=dict(created='test',dataset_captured='test',summary={'needs_review':2},rows=[
            dict(id=f'F-{i}',needs_review=True,method='mixed',variants=2,previous='excluded',decision='adult',
                 card_html=f'<article>Family {i}</article>') for i in (1,2)])
        path=folder/'shared-gallery-family-results.json';path.write_text(json.dumps(report),'utf-8')
        families=family_review.FamilyReview(store);families.render(audit.PORT)
        html=(folder/family_review.PAGE).read_text('utf-8')
        self.assertIn('Семейство 1 из 2',html);self.assertIn('Семейство 2 из 2',html)
        self.assertIn('value="split"',html);self.assertIn('reviewApiNamespace="family"',html)
        app=audit.create_app(store);family_review.add_routes(app,families)
        client=TestClient(app,base_url=f'http://127.0.0.1:{audit.PORT}')
        self.assertEqual(client.get('/api/family/state').status_code,403)
        self.assertNotIn('access-control-allow-origin',client.get('/'+family_review.PAGE,headers={'Origin':'null'}).headers)
        headers={'X-Review-Token':store.token}
        answer={'F-2':{'decision':'split','note':'Two different models'}}
        self.assertEqual(client.post('/api/family/decisions',headers=headers,json=answer).status_code,200)
        self.assertEqual(client.get('/api/state',headers=headers).json(),{})
        self.assertEqual(client.get('/api/family/state',headers=headers).json()['F-2']['status'],'review')
        self.assertEqual(client.post('/api/family/decisions',headers=headers,json=answer).status_code,200)
        self.assertEqual(client.post('/api/family/decisions',headers=headers,json={'F-2':{'decision':'adult'}}).status_code,409)
        self.assertEqual(client.post('/api/family/decisions',headers=headers,json={'F-1':{'decision':[]}}).status_code,409)
        report['rows'].reverse();path.write_text(json.dumps(report),'utf-8')
        reopened=family_review.FamilyReview(store)
        self.assertEqual([row['id'] for row in reopened.plan['rows']],['F-1','F-2'])
        self.assertEqual(reopened.state()['F-2']['note'],'Two different models')
        path.unlink()
        self.assertTrue(family_review.FamilyReview.available(store))
        self.assertEqual(family_review.FamilyReview(store).state()['F-2']['decision'],'split')
        followup=dict(created='later',dataset_captured='later',rows=[*report['rows'],
            dict(id='F-3',needs_review=True,method='strict',variants=2,previous='pending',decision='adult',card_html='<article>New</article>')])
        self.assertEqual(reopened.append_followup(followup,{'F-2','F-3'}),1)
        self.assertEqual(reopened.append_followup(followup,{'F-2','F-3'}),0)
        appended=client.get('/api/family/queue?offset=2',headers=headers).json()['cases']
        self.assertEqual([item['id'] for item in appended],['F-3'])
        self.assertEqual(client.post('/api/family/decisions',headers=headers,json={'F-3':{'decision':'excluded','note':'new'}}).status_code,200)
        reloaded=family_review.FamilyReview(store)
        self.assertEqual([(r['id'],r['number']) for r in reloaded.plan['rows']],[('F-1',1),('F-2',2),('F-3',3)])
        self.assertEqual(reloaded.state()['F-2']['decision'],'split')
        reloaded.render(audit.PORT)
        self.assertIn('Ожидает классификации',(folder/family_review.PAGE).read_text('utf-8'))
        self.assertEqual(reloaded.submit({'F-3':{'decision':'excluded','note':'new'}})['F-3']['decision'],'excluded')
        self.assertFalse((folder/'personal.sqlite').exists())

    def test_audit_answer_and_resolution_are_isolated_and_recoverable(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        proposals=[dict(id=f'A-{i}',previous='excluded',decision='excluded',method='text-only',confidence=.8,
                        forecasts=[dict(model='text-model',score=.2)],displayed_photos=0,shared=False,
                        trained_owner=False,trained_weak=False,familiar=False,card_html='<article>Fixture</article>') for i in range(6)]
        plan=dict(id='fixture',review_only=True,models={'text-model':'text'},groups=[dict(number=1,proposals=proposals,sample=['A-0','A-1'])])
        path=folder/audit.PLAN;path.write_text(json.dumps(plan),'utf-8')
        store=audit.Audit(folder);store.render(initial=True)
        store.submit({'A-0':dict(decision='uncertain',note='missing photo'),'A-1':dict(decision='excluded')})
        self.assertEqual(store.group_status(plan['groups'][0],store.state())['state'],'failed')
        self.assertIn('A-0-resolve',(folder/audit.REPAIR).read_text('utf-8'))
        store.submit({'A-0-resolve':dict(decision='excluded',note='verified')})
        self.assertEqual(store.state()['A-0']['decision'],'excluded')
        self.assertEqual(store.group_status(plan['groups'][0],store.state())['state'],'failed')
        store.submit({p['id']:dict(decision='excluded') for p in proposals[2:]})
        self.assertEqual(store.group_status(plan['groups'][0],store.state())['state'],'manual-complete')
        path.unlink()
        recovered=audit.Audit(folder)
        self.assertEqual(recovered.plan,plan)
        self.assertEqual(recovered.state()['A-0-resolve']['note'],'verified')
        self.assertFalse((folder/'personal.sqlite').exists())
