import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from batch_review import adult_age_conflict,apply_group,category_proposal,group_batches,sample_state
import batch_review
from duplicate_review_live import SCHEMA,Review
import duplicate_review_queue as queue
import duplicate_review_pilot as pilot
import nsfw_policy
import nsfw_shadow
import storage
from domain import Settings,now


class BatchReviewTests(TestCase):
    def test_full_gallery_cannot_replace_missing_head_configuration(self):
        from identity_merge import Edition
        def edition(key,label):
            offer=dict(lot=key,shop_id=key,url='https://t.me/shop/'+key,name='Hero',maker='Studio',
                       character='Hero',franchise='Story',variant=label,scale='1/6',height_cm=30,price=100,currency='RUB')
            files={f'file:frame{i}':None for i in range(5)}
            return Edition(key,'f'+key,'v'+key,0,offers=[offer],photos=files,trusted=files)
        groups={'a':edition('a',''),'b':edition('b','Реалистичная голова')}
        proposal=dict(keys=['a','b'],decision='same')
        with patch.object(pilot,'propose',return_value=dict(rule='cross-seller-full-gallery',decision='same')):
            self.assertIsNone(batch_review.identity_support(proposal,groups,None))
        with patch.object(pilot,'propose',return_value=dict(rule='same-post-named-options',decision='variants')):
            self.assertIsNone(batch_review.identity_support(dict(proposal,decision='variants'),groups,None))

    def test_nightly_groups_use_200_slots_and_sample_tail_without_replacement(self):
        proposals=[dict(case_id=str(i)) for i in range(407)]
        with patch.object(batch_review,'ROUND','night-test'):
            groups=batch_review.nightly_groups(proposals,123)
            self.assertEqual(groups,batch_review.nightly_groups(proposals,123))
        self.assertEqual([len(g['proposals']) for g in groups],[200,200,7])
        self.assertEqual([len(g['sample']) for g in groups],[15,15,7])
        self.assertEqual(len({cid for g in groups for cid in g['sample']}),37)
        full=batch_review.nightly_groups(proposals,123,review_all=True)
        self.assertEqual([len(g['sample']) for g in full],[200,200,7])
        self.assertEqual({cid for g in full for cid in g['sample']},{item['case_id'] for item in proposals})

    def test_nightly_report_contains_only_blind_sample_cards(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        storage.setup(folder/'personal.sqlite')
        (folder/'duplicate-review-live.key').write_text('test-token','ascii')
        proposals=[dict(case_id=str(i),kind='identity',keys=[str(i),'b'],decision='same',
                        confidence=.98,algorithm=dict(reason='Прогноз модели')) for i in range(200)]
        specs=[dict(id=p['case_id'],kind='review',keys=p['keys'],
                    html='<div class="cards"></div>') for p in proposals]
        (folder/'duplicate-review-current.json').write_text(json.dumps(dict(cases=specs)),'utf-8')
        with (patch.object(batch_review,'ROUND','night-test'),
              patch.object(batch_review,'sample_state',return_value=dict(state='checking')),
              patch.object(queue,'assemble') as assemble):
            groups=batch_review.nightly_groups(proposals,123)
            batch_review.render(folder,dict(groups=groups))
        cards=assemble.call_args_list[0].args[1]['cases']
        self.assertCountEqual([s['id'] for s in cards],groups[0]['sample'])
        self.assertEqual(len(cards),15)
        for card in cards:
            self.assertIn('15 из 200',card['html'])
            self.assertNotIn('98%',card['html'])
            self.assertNotIn('Прогноз модели',card['html'])
            self.assertNotIn(queue.IDENTITY_OPTIONS['same'],card['html'])

    def test_nightly_category_needs_all_four_visual_votes_and_text_agreement(self):
        required={'clip','dino','clip-max','dino-max'}
        scores={mode:{'score':.62} for mode in required};scores['text']={'score':.8}
        self.assertEqual(batch_review.night_category_proposal(scores,required),('adult',.62,'night-unanimous'))
        scores['text']['score']=.35
        self.assertIsNone(batch_review.night_category_proposal(scores,required))
        scores['text']['score']=.8;scores['dino']['score']=.55
        self.assertIsNone(batch_review.night_category_proposal(scores,required))
        scores['dino']['score']=.62;del scores['clip-max']
        self.assertIsNone(batch_review.night_category_proposal(scores,required))

    def test_absence_of_evidence_is_not_a_contradictory_age_claim(self):
        import nsfw_policy
        note='Сведений о несовершеннолетнем персонаже или изображении нет.'
        self.assertFalse(nsfw_policy.explicit_age_conflict(dict(nsfw_reason=note)))
        for claim in ('Персонаж несовершеннолетний.', 'Персонажу 16 лет.', 'underage'):
            self.assertTrue(nsfw_policy.explicit_age_conflict(dict(nsfw_reason=note+' '+claim)))

    def test_calibrated_positive_cannot_bypass_explicit_age_conflict(self):
        proposal = dict(key='test', decision='adult', method='gallery-adult', text_agreement=False)
        with patch('nsfw_policy.model_review_eligible',return_value=True), patch('batch_review.adult_age_conflict',return_value=True):
            self.assertFalse(batch_review.stable_category(None,dict(key='test'),proposal,None,None,None,None))

    def test_nightly_identity_requires_independent_family_and_unchanged_source(self):
        from identity_merge import Edition
        import duplicate_review_learning as identity
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        db.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
        db.execute('CREATE TABLE duplicate_feedback(left_key TEXT,right_key TEXT,decision TEXT)')
        db.execute('CREATE TABLE family_members(edition TEXT,family TEXT,variant TEXT)')
        db.execute('CREATE TABLE duplicate_review_features(case_id TEXT,left_key TEXT,right_key TEXT,scope TEXT,features TEXT,reconstructed INTEGER)')
        db.executemany('INSERT INTO family_members VALUES(?,?,?)',[('a','fa','va'),('b','fb','vb'),('z','fz','vz')])
        def group(key):
            offer=dict(lot=key,url='https://t.me/shop/'+key,name='Hero',maker='Studio',character='Hero',franchise='Story',variant='',scale='1/6',height_cm=30,price=100,currency='RUB')
            return Edition(key,'f'+key,'v'+key,0,offers=[offer],photos={'file:photo':None},trusted={'file:photo':None})
        groups={key:group(key) for key in 'abz'};keys=['a','b']
        scope,features=identity.pair_features(groups['a'],groups['b'])
        db.execute('INSERT INTO duplicate_review_features VALUES(?,?,?,?,?,0)',('a-b','a','b',scope,json.dumps(features)))
        proposal=dict(case_id='a-b',keys=keys,decision='same',method='night-consensus',model_scope='model-scope',source_features=features,
                      predictions=[dict(model=name,decision='same',confidence=.9) for name in ['logistic','forest']],revision=batch_review.identity_revision(groups,keys))
        plan=dict(identity_scope='model-scope');manifest=dict(cases=[dict(id='a-b',kind='identity',keys=keys)])
        def eligible():return batch_review.night_identity_eligible(db,manifest,groups,proposal,plan,answered=set(),archived=set())
        with patch.object(queue,'valid_files',return_value=['media/photo']):
            self.assertTrue(eligible())
            manifest['cases'].append(dict(id='a-z',kind='identity',keys=['a','z']))
            self.assertFalse(eligible());manifest['cases'].pop()
            db.execute("INSERT INTO duplicate_feedback VALUES('a','b','distinct')")
            self.assertFalse(eligible());db.execute('DELETE FROM duplicate_feedback')
            groups['a'].offers[0]['price']=120
            self.assertFalse(eligible());groups['a'].offers[0]['price']=100
            db.execute("INSERT INTO family_members VALUES('hidden','fb','other')")
            self.assertFalse(eligible())
            db.execute("DELETE FROM family_members WHERE edition='hidden'")
            for key,route in zip(keys,('Поставка из Китая','Поставка из Тайваня')):
                groups[key].offers[0].update(url='https://t.me/shop/1',shop_id=1,vendor='Shop',
                                             source_fingerprint='post',evidence=route,source_photo_count=2)
                groups[key].photos['file:second']=None
                files=['photo','second']
                groups[key].media_state[key]=(files,[],{})
            for variant in ('','Hero'):
                for key in keys:
                    offer=groups[key].offers[0]
                    offer['variant']=variant
                    storage.remember(db,'dispatch-album:'+key,dict(files=files,revision=nsfw_policy.model_signature(db,offer)))
                for label,expected in (('',True),(', DLC',False)):
                    with self.subTest(variant=variant,label=label):
                        groups['b'].offers[0]['evidence']='Поставка из Тайваня'+label
                        scope,features=identity.review_pair_features(groups['a'],groups['b'])
                        self.assertEqual(features['option'],'same' if variant else 'missing')
                        proposal.update(source_features=features,revision=batch_review.identity_revision(groups,keys))
                        db.execute('UPDATE duplicate_review_features SET scope=?,features=?',(scope,json.dumps(features)))
                        self.assertEqual(eligible(),expected)
                        self.assertEqual(pilot.propose(groups['a'],groups['b'],groups)['decision']=='same',expected)
            # Different shop IDs must not turn a conflicting route into a cross-seller match.
            for key in keys:
                group=groups[key]
                group.trusted=dict(group.photos)
                group.trusted['file:third']=group.photos['file:third']=None
            groups['b'].offers[0]['shop_id']=2
            self.assertEqual(pilot.propose(groups['a'],groups['b'],groups)['decision'],'uncertain')

    def test_changed_feed_blocks_frozen_dispatch_batches(self):
        import albums
        import discovery
        import duplicate_review_learning as learning
        import feed_queue
        import identity_merge
        for nightly in (False,True):
            round_id='night-fixture' if nightly else 'batch-round3-v3'
            with self.subTest(nightly=nightly), patch.object(batch_review,'ROUND',round_id), \
                    patch.object(queue,'valid_files',return_value=True), patch('albums.usable',return_value=True):
                folder=Path(self.enterContext(TemporaryDirectory()))
                database=folder/'personal.sqlite'
                storage.setup(database)
                source='https://t.me/sugoitoysuncensored'
                post=dict(url=source+'/100',source=source,text='Hero',photo_ids=[1,2])
                latest=feed_queue.latest_key(post)
                files=['a'*64+'.jpg','b'*64+'.jpg']
                with storage.db(database) as c:
                    interest=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='r')
                    interest['id']=storage.save(c,'interests',interest)
                    shop=storage.save(c,'shops',dict(name='Sugoi Toys',sources=[dict(url=source,role='Все данные')]))
                    common=dict(character='Hero',franchise='Story',maker='Studio',scale='1/6',height_cm=25,
                                vendor='Sugoi Toys',shop_id=shop,source_url=source,url=post['url'],
                                source_fingerprint=storage.digest(post['text']),source_photo_count=2,
                                status='preorder',date=now()[:10])
                    offers=[dict(common,name='Hero 1/6 — поставка из Китая',variant='Возможна цензура',price=100),
                            dict(common,name='Hero 1/6 — версия 18+',variant='Версия 18+ из Тайваня',price=150)]
                    listings=storage.transfer(c,'interests',interest,offers)[0]
                    storage.remember(c,latest,discovery.fingerprint(post))
                    for d in listings:albums.attach(c,d['lot'],files)
                groups,_=identity_merge.read_snapshot(database)
                keys=sorted(groups)
                manifest=dict(cases=[dict(id='route',kind='identity',keys=keys)])
                (folder/'duplicate-review-current.json').write_text(json.dumps(manifest),'utf-8')
                Review(database,manifest)
                a,b=(groups[key] for key in keys)
                algorithm=pilot.propose(a,b,groups)
                self.assertEqual(algorithm['rule'],'seller-dispatch')
                item=dict(case_id='route',kind='identity',keys=keys,decision='same',algorithm=algorithm,
                          revision=batch_review.identity_revision(groups,keys))
                sample=[f'owner-{i}' for i in range(15)]
                controls=[dict(case_id=cid,kind='identity',decision='same',keys=[]) for cid in sample]
                batch=dict(id='fixture',number=1,proposals=[*controls,item],sample=sample)
                plan=dict(groups=[batch],identity_scope='model-scope')
                with storage.db(database) as c:
                    if nightly:
                        scope,features=learning.review_pair_features(a,b)
                        c.execute('INSERT INTO duplicate_review_features(case_id,left_key,right_key,scope,features,captured) VALUES(?,?,?,?,?,?)',
                                  ('route',*keys,scope,json.dumps(features),now()))
                        item.update(method='night-consensus',source_features=features,model_scope='model-scope',
                                    predictions=[dict(model=name,decision='same',confidence=.9) for name in ('logistic','forest')])
                        item['support']=batch_review.identity_support(item,groups,c)
                        self.assertTrue(item['support'])
                        self.assertTrue(batch_review.night_identity_eligible(c,manifest,groups,item,plan))
                        workspace=folder/'nsfw-vision'
                        workspace.mkdir()
                        (workspace/'auto-identity-learning-report.json').write_text(json.dumps(dict(scope='model-scope')),'utf-8')
                    else:
                        with patch.object(pilot,'validated_proposals',return_value=[item]):
                            frozen,=batch_review.independent_identity(c,manifest,groups,[])
                        item.update(frozen)
                    storage.remember(c,'review-batch-plan:'+round_id,dict(plan=plan,authorized=True,signature=pilot.pilot_signature(plan)))
                    c.executemany("INSERT INTO duplicate_review_answers VALUES(?,'[]','same','','applied','','now')",
                                  [(cid,) for cid in sample])
                    storage.remember(c,latest,discovery.fingerprint(dict(post,photo_ids=[3,4])))
                    self.assertTrue(identity_merge.snapshot_unchanged(c,groups,[a,b]))
                    self.assertIsNone(batch_review.identity_support(item,groups,c))
                    if nightly:self.assertFalse(batch_review.night_identity_eligible(c,manifest,groups,item,plan))
                with patch.object(batch_review,'sample_state',return_value=dict(state='passed',stale=[])), \
                        patch.object(identity_merge,'merge') as merge:
                    result=apply_group(folder,batch)
                    self.assertEqual((result['state'],result['stale']),('stale',['route']))
                    merge.assert_not_called()
                    with storage.db(database) as c:
                        for d in listings:albums.attach(c,d['lot'],files)
                        c.execute('DELETE FROM metadata WHERE key=?',('review-batch-result:'+batch['id'],))
                    result=apply_group(folder,batch)
                    self.assertEqual((result['state'],result['stale']),('stale',['route']))
                    merge.assert_not_called()

    def test_nightly_archived_owner_sample_is_stale_even_if_answered(self):
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        db.execute(SCHEMA);db.execute('CREATE TABLE duplicate_review_derived(case_id TEXT PRIMARY KEY)')
        db.execute("INSERT INTO duplicate_review_answers VALUES('a','[]','adult','','applied','','now')")
        batch=dict(sample=['a'],proposals=[dict(case_id='a',decision='adult',kind='nsfw')])
        with patch.object(batch_review,'ROUND','night-test'),patch.object(queue,'archived_cases',return_value={'a'}):
            self.assertEqual(sample_state(db,batch,Path('.'),{'a':dict(id='a')},identity_index={})['state'],'stale')

    def test_watch_excludes_concurrent_worker_and_releases_lock(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        def attempt_second_worker(active):
            with self.assertRaises(OSError):
                batch_review.watch(active)
            return [dict(state='applied')]
        with patch.object(batch_review,'tick',side_effect=attempt_second_worker):
            batch_review.watch(folder)
        with patch.object(batch_review,'tick',return_value=[dict(state='applied')]):
            batch_review.watch(folder)

    def test_watch_exits_after_all_groups_are_applied_or_manually_completed(self):
        folder=Path(self.enterContext(TemporaryDirectory()))
        pending=[dict(state='checking'),dict(state='applied')]
        finished=[dict(state='manual-complete'),dict(state='applied')]
        with patch.object(batch_review,'tick',side_effect=[pending,finished]) as tick, patch.object(batch_review.time,'sleep') as delay:
            batch_review.watch(folder)
        self.assertEqual(tick.call_count,2)
        delay.assert_called_once_with(10)

    def test_seed_freezes_five_uniform_members_per_group(self):
        proposals=[dict(case_id=str(i),decision='adult') for i in range(250)]
        plan=group_batches(proposals,2026)
        self.assertEqual(plan,group_batches(proposals,2026))
        self.assertEqual(len(plan),5)
        self.assertEqual(sum(len(b['sample']) for b in plan),25)
        for b in plan:
            self.assertEqual(len(b['proposals']),50)
            self.assertEqual(len(set(b['sample'])),5)
            self.assertTrue(set(b['sample'])<={p['case_id'] for p in b['proposals']})

    def test_larger_round_samples_eight_and_keeps_uncertainty_visible(self):
        proposals=[dict(case_id=str(i),decision='excluded') for i in range(500)]
        batches=group_batches(proposals,2026,groups=5,size=100,sample=8)
        self.assertEqual([len(b['proposals']) for b in batches],[100]*5)
        self.assertEqual([len(b['sample']) for b in batches],[8]*5)
        self.assertEqual(len({cid for b in batches for cid in b['sample']}),40)
        scores={'a':{'score':.6},'b':{'score':.55}}
        self.assertIsNone(category_proposal(scores,set(scores)))
        self.assertEqual(category_proposal(scores,set(scores),strict=False),('adult',.55,'unanimous'))
        scores['b']['score']=.2
        self.assertEqual(category_proposal(scores,set(scores),strict=False),('excluded',.6,'mixed'))

    def test_positive_batch_accepts_unspecified_age_but_preserves_explicit_conflicts(self):
        self.assertFalse(adult_age_conflict({'item':{'nsfw_reason':'Возраст персонажа и стилизация требуют проверки.'}}))
        self.assertTrue(adult_age_conflict({'item':{'nsfw_reason':'Персонаж несовершеннолетний.'}}))
        self.assertFalse(adult_age_conflict({'item':{'nsfw_reason':'Возраст неясен.'}}))
        self.assertFalse(adult_age_conflict({'item':{'nsfw_reason':'Нет подтверждения совершеннолетия.'}}))
        self.assertTrue(adult_age_conflict({'item':{'nsfw_reason':'Персонажу 16 лет.'}}))
        self.assertFalse(adult_age_conflict({'item':{'nsfw_reason':'Стилизация конкретного издания требует проверки.'}}))

    def test_mismatch_fails_group_and_only_applied_owner_answers_count(self):
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        db.execute(SCHEMA);db.execute('CREATE TABLE duplicate_review_derived(case_id TEXT PRIMARY KEY)')
        batch=dict(sample=['a','b'],proposals=[dict(case_id='a',decision='adult'),dict(case_id='b',decision='adult')])
        def put(cid,choice,status):db.execute('INSERT OR REPLACE INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',(cid,'[]',choice,'',status,'','now'))
        put('a','adult','applied');put('b','adult','waiting')
        self.assertEqual(sample_state(db,batch)['state'],'checking')
        put('b','adult','applied');db.execute("INSERT INTO duplicate_review_derived VALUES('b')")
        self.assertEqual(sample_state(db,batch)['state'],'checking')
        db.execute('DELETE FROM duplicate_review_derived');self.assertEqual(sample_state(db,batch)['state'],'passed')
        db.execute("DELETE FROM duplicate_review_answers WHERE case_id='b'");put('a','excluded','applied')
        self.assertEqual(sample_state(db,batch)['state'],'failed')

    def test_owner_album_attribution_improves_without_changing_sample(self):
        from domain import digest
        files=['media/a.jpg','media/b.jpg']
        with patch.object(queue,'category_media',return_value=(files,False,digest('False',*files))):
            self.assertTrue(batch_review.owner_review_media_matches(None,None,None,None,digest('True',*files)))
            self.assertFalse(batch_review.owner_review_media_matches(None,None,None,None,digest('True','media/c.jpg')))
        with patch.object(queue,'category_media',return_value=(files,True,digest('True',*files))):
            self.assertFalse(batch_review.owner_review_media_matches(None,None,None,None,digest('False',*files)))

    def test_five_real_answers_apply_exactly_remaining_45_and_keep_training_labels_separate(self):
        self.exercise_batch(50,5,'batch-round1-v2')

    def test_third_round_variable_size_requires_all_sample_answers(self):
        with patch.object(batch_review,'ROUND','batch-round3-v3'):
            self.exercise_batch(13,8,'batch-round3-v3')

    def test_fourth_round_variable_size_requires_all_sample_answers(self):
        with patch.object(batch_review,'ROUND','batch-round4-v1'):
            self.exercise_batch(13,8,'batch-round4-v1')

    def test_nightly_variable_size_requires_all_fifteen_and_applies_frozen_consensus(self):
        with patch.object(batch_review,'ROUND','night-fixture'):
            self.exercise_batch(200,15,'night-fixture',nightly=True)

    def exercise_batch(self,total,sample_size,round_id,nightly=False):
        folder=Path(self.enterContext(TemporaryDirectory()));database=folder/'personal.sqlite';storage.setup(database)
        specs=[];proposals=[]
        with storage.db(database) as c:
            interest=dict(Settings(query='NSFW',kind='NSFW').model_dump(),revision='r',nsfw_confirmed_only=True)
            storage.save(c,'interests',interest);nsfw_shadow.setup(c)
            for i in range(total):
                offer=dict(name=f'Hero {i}',character=f'Hero {i}',franchise='Story',maker='Studio',vendor='Shop',url=f'https://t.me/shop_example/{i+1}',price=100,status='preorder',currency='RUB',date=now()[:10],nsfw_status='review',source_fingerprint=f'fp-{i}')
                nsfw_policy.remember_review(c,offer);rid=storage.meta(c,'nsfw:review:'+nsfw_policy.identity(offer));row=storage.get(c,nsfw_policy.REVIEW_KIND,rid)
                cycle,evidence,media,input_revision=nsfw_shadow.current_revision(c,row,folder);cid=f'{cycle}-case'
                spec=dict(id=cid,kind='nsfw',keys=[],review_id=rid,review_key=row['key'],cycle=cycle,evidence_revision=evidence,media_revision=media)
                forecast=dict(id=rid,cycle=cycle,evidence=evidence,media=media,input=input_revision,model='visual@fixture',score=.1,familiar=False)
                forecasts=[forecast]
                if nightly:
                    forecasts=[dict(forecast,model='visual@fixture'+str(i)) for i in range(4)]
                    forecasts.append(dict(forecast,model='text-fixture@fixture',input=nsfw_shadow.text_revision(row)))
                nsfw_shadow.record_predictions(c,forecasts,folder)
                specs.append(spec);proposals.append(dict(case_id=cid,kind='nsfw',review_id=rid,key=row['key'],decision='excluded',cycle=cycle,evidence=evidence,media=media,input=input_revision,source_signatures=[nsfw_policy.model_signature(c,row['item'])],forecasts=forecasts))
                if nightly:proposals[-1].update(method='night-unanimous',confidence=.9,text_agreement=True)
        manifest=dict(cases=specs);(folder/'duplicate-review-current.json').write_text(json.dumps(manifest),'utf-8')
        batch=dict(id='fixture',number=1,proposals=proposals,sample=[p['case_id'] for p in proposals[:sample_size]])
        plan=dict(groups=[batch]);
        if nightly:plan['models']={**{'visual@fixture'+str(i):'visual'+str(i) for i in range(4)},'text-fixture@fixture':'text'}
        if nightly:
            (folder/'nsfw-vision').mkdir(exist_ok=True)
            roster=folder/'nsfw-vision'/'active-shadow-models.json'
            roster.write_text(json.dumps(dict(models=['new'])),encoding='utf-8')
            self.assertFalse(batch_review.active_versions_match(folder,plan,proposals))
            roster.write_text(json.dumps(dict(models=list(plan['models']))),encoding='utf-8')
        with storage.db(database) as c:
            storage.remember(c,'review-batch-plan:'+round_id,dict(plan=plan,authorized=True,signature=pilot.pilot_signature(plan)))
        review=Review(database,manifest)
        review.submit({cid:dict(decision='excluded',note='owner') for cid in batch['sample'][:-1]})
        self.assertEqual(apply_group(folder,batch)['state'],'checking')
        review.submit({batch['sample'][-1]:dict(decision='excluded',note='owner')})
        with storage.db(database) as c:
            storage.remember(c,'review-batch-result:'+batch['id'],dict(state='stale',answered=sample_size,wrong=[],stale=[],error='database is locked'))
        remaining=total-sample_size
        result=apply_group(folder,batch);self.assertEqual((result['state'],result['automatic']),('applied',remaining))
        self.assertEqual(apply_group(folder,batch)['automatic'],remaining)
        with storage.db(database) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM duplicate_review_derived WHERE kind='batch-validated'").fetchone()[0],remaining)
            self.assertEqual(sum(bool(storage.meta(c,'nsfw:feedback:'+p['key'])) for p in proposals),sample_size)
            self.assertEqual(sum(storage.get(c,nsfw_policy.REVIEW_KIND,p['review_id']).get('decision_origin')=='model-rule' for p in proposals),remaining)
