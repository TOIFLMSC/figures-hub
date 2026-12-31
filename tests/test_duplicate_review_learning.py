from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import duplicate_review_learning as learning
import duplicate_review_queue as queue
import identity_merge as im
import nsfw_policy
import storage
from domain import Settings,now
from duplicate_review_live import Review


def edition(key,name='Adult Hero',maker='Forest Studio'):
    item=dict(name=name,maker=maker,character='Adult Hero',franchise='Example',scale='1/6',height_cm=30,
              url='https://example.org/'+key,variant='',nsfw=False)
    return im.Edition(key,key,key,0,[item],{'file:frame':None},{'file:frame':None})


class ReviewLearningTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
        storage.setup(self.path)

    def test_exact_name_anchor_and_negative_pattern(self):
        a,b=edition('a'),edition('b')
        e=im.pair_evidence(a,b)
        scope,features=learning.pair_features(a,b,e)
        self.assertFalse(e['strong'])
        self.assertTrue(learning.eligible_same(features))
        row=dict(case_id='confirmed',left_key='x',right_key='y',scope='different',features=features,
                 decision='same',reconstructed=0,predicted_eligible=0)
        model=learning.Model([row])
        self.assertEqual(model.predict(scope,features,'a','b'),('same',1,0))
        self.assertFalse(model.ready)
        self.assertFalse(model.automatic(a,b,e))
        self.assertTrue(model.automatic(a,b,e,{'a'}))
        different=edition('c','Adult Hero+')
        self.assertFalse(learning.eligible_same(learning.pair_features(a,different)[1]))
        self.assertFalse(model.automatic(a,different,im.pair_evidence(a,different),{'a'}))
        negative=learning.Model([dict(row,decision='variants')])
        self.assertFalse(negative.automatic(a,b,e,{'a'}))

    def test_votes_are_independent_and_conflicts_abstain(self):
        a,b=edition('a'),edition('b')
        scope,features=learning.pair_features(a,b)
        first=dict(case_id='case1',left_key='x',right_key='y',scope='p1',features=features,decision='same',reconstructed=0,predicted_eligible=0)
        second=dict(first,case_id='case2',left_key='y',right_key='z',scope='p2')
        third=dict(first,case_id='case3',left_key='u',right_key='v',scope='p3',decision='distinct')
        model=learning.Model([first,second])
        self.assertEqual(model.predict(scope,features,'a','b'),('same',1,0))
        self.assertEqual(model.predict(scope,features,'x','a'),('',0,None))
        self.assertEqual(learning.Model([first,second,third]).predict(scope,features,'a','b'),('',2,0))

    def test_persisted_features_are_frozen_and_owner_label_is_used(self):
        with storage.db(self.path) as c:
            q=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test')
            q['id']=storage.save(c,'interests',q)
            items=[dict(name='Adult Hero '+x,maker='Studio',character='Adult Hero',franchise='Example',scale='1/6',height_cm=30,
                        url='https://example.org/'+x,vendor='Example',status='stock',price=1000,date=now()[:10]) for x in ('A','B')]
            keys=[d['key'] for d in storage.transfer(c,'interests',q,items)[0]]
        manifest={'cases':[dict(id='D-example',keys=keys,kind='review')]}
        review=Review(self.path,manifest)
        groups,_=im.read_snapshot(self.path)
        with storage.db(self.path) as c:
            self.assertEqual(learning.capture(c,groups,manifest['cases']),1)
            saved=c.execute('SELECT features FROM duplicate_review_features').fetchone()[0]
        self.assertEqual(review.submit({'D-example':{'decision':'variants'}})['D-example']['status'],'applied')
        with storage.db(self.path) as c:
            self.assertEqual(learning.capture(c,groups,manifest['cases']),0)
            self.assertEqual(c.execute('SELECT features FROM duplicate_review_features').fetchone()[0],saved)
            self.assertEqual(learning.load(c).stats()['labels'],{'variants':1})

    def test_approved_pilot_applies_only_current_proof_as_derived(self):
        import albums
        import json
        import families
        from io import BytesIO
        from PIL import Image
        with storage.db(self.path) as c:
            q=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test')
            q['id']=storage.save(c,'interests',q)
            common=dict(maker='Studio',character='Adult Hero',franchise='Example',scale='1/6',height_cm=30,vendor='Yumegram',shop_id=5,status='stock',price=1000,date=now()[:10])
            items=[dict(common,name='Adult Hero Alpha',url='https://yumegram.ru/catalog/hero-10001/'),dict(common,name='Adult Hero Beta',url='https://t.me/yumegram/100'),dict(common,name='Adult Hero Gamma',url='https://vk.ru/wall-10_100')]
            offers=storage.transfer(c,'interests',q,items)[0]
            self.assertEqual(len({d['key'] for d in offers}),3)
            names=[]
            for color in ('red','blue','green'):
                out=BytesIO();Image.new('RGB',(32,32),color).save(out,'PNG')
                name=albums.cache(self.path.parent,out.getvalue());albums.file_fingerprint(self.path.parent.resolve(),name);names.append(name)
            for d in offers:albums.attach(c,d['lot'],names)
        keys=sorted(d['key'] for d in offers)
        groups,_=im.read_snapshot(self.path)
        with storage.db(self.path) as c:
            lot=offers[0]['lot'];storage.remember(c,'owner-gallery-order:'+lot,dict(url=offers[0]['url'],shared=['example']))
            self.assertFalse(im.snapshot_unchanged(c,groups,list(groups.values())))
            c.execute('DELETE FROM metadata WHERE key=?',('owner-gallery-order:'+lot,))
        site,tg,vk=(next(d['key'] for d in offers if d['url']==item['url']) for item in items)
        review=Review(self.path,{'cases':[dict(id='current',kind='review',keys=[site,tg]),dict(id='current-vk',kind='review',keys=[site,vk]),dict(id='parallel',kind='review',keys=[tg,vk])]})
        proposals=[dict(case_id='old-pilot',keys=['old-a','old-b'],algorithm=dict(rule='seller-cross-source-photos',decision='same'))]
        import duplicate_review_pilot as pilot
        with storage.db(self.path) as c:pilot.freeze_pilot(c,'test',proposals)
        with self.assertRaises(ValueError):review.apply_validated_pilot(proposals)
        self.assertEqual(review.apply_validated_pilot(proposals,report_id='test',approved=True)['applied'],[])
        with storage.db(self.path) as c:
            c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',('old-pilot',json.dumps(['old-a','old-b']),'same','','applied','',now()))
            c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?,?,?)',('old-a','old-b','same','',now()))
            c.executemany('INSERT INTO family_members(edition,family,variant) VALUES(?,?,?)',[(key,'old','old') for key in ('old-a','old-b')])
        result=review.apply_validated_pilot(proposals,report_id='test',approved=True)
        self.assertEqual(set(result['applied']),{'current','current-vk','parallel'},result)
        with storage.db(self.path) as c:
            members=[families.membership(c,k) for k in keys]
            self.assertEqual(len({(m['family'],m['variant']) for m in members}),1)
            self.assertEqual(c.execute('SELECT kind FROM duplicate_review_derived WHERE case_id=?',('current',)).fetchone()[0],'pilot-validated')
            self.assertEqual(c.execute('SELECT status FROM duplicate_review_answers WHERE case_id=?',('current',)).fetchone()[0],'applied')
            self.assertIsNone(c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',sorted((tg,vk))).fetchone())
        self.assertEqual(review.apply_validated_pilot(proposals,report_id='test',approved=True)['applied'],[])

    def test_pilot_does_not_treat_archived_unapplied_feedback_as_positive_evidence(self):
        from unittest.mock import patch
        import json
        import duplicate_review_pilot as pilot
        a,b,z=[edition(k) for k in ('a','b','z')]
        b.family=z.family='shared'
        batch=[dict(case_id='new',keys=['a','b'],algorithm=dict(rule='rule',decision='same',reason='proof'))]
        review=Review(self.path,{'cases':[dict(id='new',kind='review',keys=['a','b']),dict(id='archived',kind='review',keys=['a','q','z'])]})
        with storage.db(self.path) as c:
            c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',('archived',json.dumps(['a','q','z']),'variants','','review','',now()))
            c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?,?,?)',('a','z','variants','',now()))
            with patch.object(pilot,'validated_rules',return_value={('rule','same')}),patch.object(im,'snapshot_unchanged',return_value=True),patch.object(queue,'archived_cases',return_value={'archived'}),patch.object(im,'merge') as merge:
                reason=review.apply_pilot_component(c,[],{g.key:g for g in (a,b,z)},[a,b,z],batch)
                self.assertTrue(reason)
                merge.assert_not_called()

    def test_category_answer_reuses_owner_feedback_and_reopen_gets_new_id(self):
        item=dict(name='Adult Hero',character='Adult Hero',franchise='Example',maker='Studio',variant='A',scale='1/6',
                  url='https://t.me/example/100',vendor='Example',status='stock',price=1000,nsfw=False,nsfw_status='review',nsfw_reason='Needs review',date=now()[:10])
        with storage.db(self.path) as c:
            q=dict(Settings(query='NSFW',kind='NSFW').model_dump(),revision='test',paused=False)
            storage.save(c,'interests',q)
            nsfw_policy.remember_review(c,item)
            row=storage.rows(c,nsfw_policy.REVIEW_KIND)[0]
            cid=queue.nsfw_revision(c,row)
        spec=dict(id=cid,kind='nsfw',keys=[],review_id=row['id'],review_key=row['key'],html='<section></section>')
        review=Review(self.path,{'cases':[spec]})
        self.assertEqual(review.submit({cid:{'decision':'adult','note':'Reviewed'}})[cid]['status'],'applied')
        with storage.db(self.path) as c:
            self.assertEqual(nsfw_policy.examples(c)[0]['decision'],'adult')
            nsfw_policy.remember_review(c,item)
            reopened=storage.get(c,nsfw_policy.REVIEW_KIND,row['id'])
            self.assertEqual(reopened['state'],'pending')
            next_id=queue.nsfw_revision(c,reopened)
            self.assertNotEqual(cid,next_id)
        self.assertEqual(review.submit({cid:{'decision':'adult','note':'Reviewed'}})[cid]['status'],'applied')
        with storage.db(self.path) as c:self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,row['id'])['state'],'pending')
        review.replace_manifest({'cases':[spec,dict(spec,id=next_id)]})
        self.assertEqual(review.additions(1)['cases'][0]['id'],next_id)
        self.assertEqual(review.submit({next_id:{'decision':'excluded'}})[next_id]['status'],'applied')
        with storage.db(self.path) as c:self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,row['id'])['state'],'excluded')

    def test_archived_interests_are_not_committed_as_labels(self):
        with storage.db(self.path) as c:
            q=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test',paused=False)
            q['id']=storage.save(c,'interests',q)
            items=[dict(name='Adult Hero '+str(i),character='Adult Hero',franchise='Example',maker='Studio',scale='1/6',
                        url=f'https://example.org/{i}',vendor='Example',status='stock',price=1000,date=now()[:10]) for i in (1,2)]
            keys=[d['key'] for d in storage.transfer(c,'interests',q,items)[0]]
            c.execute('DELETE FROM matches WHERE interest=?',(q['id'],));c.execute('DELETE FROM records WHERE id=?',(q['id'],))
        spec=dict(id='D-archive',kind='review',keys=keys,html='<section></section>')
        review=Review(self.path,{'cases':[spec]})
        self.assertEqual(review.additions(0)['archived'],['D-archive'])
        self.assertEqual(review.submit({'D-archive':{'decision':'same'}}),{})
        with storage.db(self.path) as c:self.assertFalse(c.execute('SELECT 1 FROM duplicate_feedback').fetchone())

    def test_changed_category_evidence_invalidates_previous_screen(self):
        item=dict(name='Adult Hero',character='Adult Hero',franchise='Example',maker='Studio',url='https://example.org/1',
                  vendor='Example',status='stock',price=1000,nsfw=False,nsfw_status='review',nsfw_reason='First evidence',
                  source_fingerprint='fixed',gallery_urls=['https://example.org/a.jpg'],date=now()[:10])
        with storage.db(self.path) as c:
            storage.save(c,'interests',dict(Settings(query='NSFW',kind='NSFW').model_dump(),paused=False))
            nsfw_policy.remember_review(c,item)
            row=storage.rows(c,nsfw_policy.REVIEW_KIND)[0];cid=queue.nsfw_revision(c,row)
            spec=dict(id=cid,kind='nsfw',keys=[],review_id=row['id'],review_key=row['key'],cycle=cid,evidence_revision=queue.nsfw_evidence(row))
            nsfw_policy.remember_review(c,dict(item,gallery_urls=['https://example.org/b.jpg'],nsfw_reason='Changed evidence'))
        review=Review(self.path,{'cases':[spec]})
        self.assertEqual(review.additions(0)['archived'],[cid])
        review.submit({cid:{'decision':'adult'}})
        with storage.db(self.path) as c:
            self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,row['id'])['state'],'pending')
            self.assertFalse(nsfw_policy.examples(c))

    def test_clean_legacy_report_can_build_live_shell(self):
        import json
        with storage.db(self.path) as c:
            q=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test',paused=False);q['id']=storage.save(c,'interests',q)
            entries=[dict(name='Adult Hero '+str(i),character='Adult Hero',franchise='Example',maker='Studio',scale='1/6',url=f'https://example.org/{i}',vendor='Example',status='stock',price=1000,date=now()[:10]) for i in (1,2)]
            keys=[x['key'] for x in storage.transfer(c,'interests',q,entries)[0]]
        spec=dict(id='D-test',kind='review',keys=keys,reason='test',warnings=[])
        manifest={'cases':[spec]};Review(self.path,manifest)
        report=self.path.parent/'review.html';report.write_text('<html><script>const cases=[];</script></html>','utf-8')
        report.with_suffix('.json').write_text(json.dumps(manifest),'utf-8')
        updated=queue.refresh(self.path,report,manifest,'test-token',8792)
        self.assertEqual(len(updated['cases']),1)
        html=report.read_text('utf-8');self.assertIn('id="photo-dialog"',html);self.assertIn('id="queue-next"',html);self.assertIn('data-id="D-test"',html)

    def test_changed_identity_features_replace_unanswered_case_before_owner_decision(self):
        import json
        with storage.db(self.path) as c:
            interest=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test',paused=False)
            interest['id']=storage.save(c,'interests',interest)
            items=[dict(name='Adult Hero model '+str(i),character='Adult Hero',franchise='Example',maker='Studio',
                        scale='1/6',height_cm=30,url=f'https://example.org/{i}',vendor='Example',status='stock',price=1000,date=now()[:10]) for i in (1,2)]
            keys=sorted(d['key'] for d in storage.transfer(c,'interests',interest,items)[0])
        spec=dict(id='D-before',kind='review',keys=keys,reason='test',warnings=[])
        report=self.path.parent/'review.html';old=Review(self.path,dict(cases=[spec]))
        initial=queue.refresh(self.path,report,old.manifest,'test-token',8792)
        with storage.db(self.path) as c:
            row=c.execute('SELECT lot,value FROM listings WHERE edition=?',(keys[1],)).fetchone();item=json.loads(row['value']);item['height_cm']=42
            c.execute('UPDATE listings SET value=? WHERE lot=?',(storage.dump(item),row['lot']))
        updated=queue.refresh(self.path,report,initial,'test-token',8792)
        replacement=next(case for case in updated['cases'] if case.get('supersedes')=='D-before')
        self.assertTrue(next(case for case in updated['cases'] if case['id']=='D-before')['superseded'])
        self.assertIn('D-before',old.additions(0)['archived'])
        self.assertEqual(old.submit({'D-before':dict(decision='same')}),{})
        fresh=Review(self.path,updated);state=fresh.submit({replacement['id']:dict(decision='distinct')})
        self.assertEqual(state[replacement['id']]['status'],'applied')
        with storage.db(self.path) as c:
            rows={r['case_id']:json.loads(r['features'])['height'] for r in c.execute('SELECT case_id,features FROM duplicate_review_features')}
        self.assertEqual(rows['D-before'],'same')
        self.assertEqual(rows[replacement['id']],'different')

    def test_new_case_after_interrupted_publication_uses_new_evidence_id(self):
        import json
        from unittest.mock import patch
        with storage.db(self.path) as c:
            interest=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test',paused=False)
            interest['id']=storage.save(c,'interests',interest)
            items=[dict(name='Adult Hero model '+str(i),character='Adult Hero',franchise='Example',maker='Studio',
                        scale='1/6',height_cm=30,gallery_urls=['https://example.org/shared.jpg'],
                        url=f'https://example.org/{i}',vendor='Example',status='stock',price=1000,date=now()[:10]) for i in (1,2)]
            keys=sorted(d['key'] for d in storage.transfer(c,'interests',interest,items)[0])
        report=self.path.parent/'review.html';manifest=dict(cases=[]);Review(self.path,manifest)
        with patch.object(queue,'replace_report',side_effect=PermissionError('open file')):
            with self.assertRaises(PermissionError):queue.refresh(self.path,report,manifest,'token',8792)
        with storage.db(self.path) as c:
            old=c.execute('SELECT case_id FROM duplicate_review_features').fetchone()[0]
            row=c.execute('SELECT lot,value FROM listings WHERE edition=?',(keys[1],)).fetchone();item=json.loads(row['value']);item['height_cm']=42
            c.execute('UPDATE listings SET value=? WHERE lot=?',(storage.dump(item),row['lot']))
        updated=queue.refresh(self.path,report,manifest,'token',8792)
        replacement=next(case for case in updated['cases'] if case.get('supersedes')==old)
        self.assertTrue(next(case for case in updated['cases'] if case['id']==old)['superseded'])
        with storage.db(self.path) as c:
            captured={r['case_id']:json.loads(r['features'])['height'] for r in c.execute('SELECT case_id,features FROM duplicate_review_features')}
            self.assertEqual(captured[old],'same')
            self.assertEqual(captured[replacement['id']],'different')

    def test_route_pair_refresh_only_replaces_changed_evidence(self):
        import json
        from io import BytesIO
        from PIL import Image
        import albums

        with storage.db(self.path) as c:
            interest=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test',paused=False)
            interest['id']=storage.save(c,'interests',interest)
            source='https://t.me/sugoitoysuncensored'
            shop=storage.save(c,'shops',dict(name='Sugoi Toys',sources=[dict(url=source,role='Все данные')]))
            common=dict(character='Hero',franchise='Story',maker='Studio',scale='1/6',height_cm=25,
                        vendor='Sugoi Toys',shop_id=shop,source_url=source,url=source+'/100',
                        source_fingerprint='original',source_photo_count=2,status='preorder',date=now()[:10])
            offers=[dict(common,name='Hero 1/6 — поставка из Китая',variant='Возможна цензура',price=100),
                    dict(common,name='Hero 1/6 — версия 18+',variant='Версия 18+ из Тайваня',price=150)]
            listings=storage.transfer(c,'interests',interest,offers)[0]
            keys=sorted(d['key'] for d in listings)
            self.assertEqual(len(set(keys)),2)
            files=[]
            for color in ('red','blue'):
                image=BytesIO()
                Image.new('RGB',(32,32),color).save(image,'PNG')
                files.append(albums.cache(self.path.parent,image.getvalue()))
            for listing in listings:
                albums.attach(c,listing['lot'],files)

        report=self.path.parent/'review.html'

        def refresh(manifest):
            return queue.refresh(self.path,report,manifest,'token',8792)

        manifest=refresh(Review(self.path,dict(cases=[])).manifest)
        original,=manifest['cases']
        with storage.db(self.path) as c:
            saved=json.loads(c.execute('SELECT features FROM duplicate_review_features').fetchone()[0])
            self.assertTrue(saved['dispatch_pair'])
            self.assertEqual(saved['photos'],2)
        for _ in range(2):
            manifest=refresh(manifest)
            self.assertEqual([case['id'] for case in manifest['cases']],[original['id']])
            self.assertFalse(manifest['cases'][0].get('superseded'))
        html=report.read_text('utf-8')
        self.assertIn('Китай · возможна цензура</a> · 100 RUB',html)
        self.assertIn('Тайвань</a> · 150 RUB',html)
        for name in files:
            self.assertIn('media/'+name,html)

        with storage.db(self.path) as c:
            row=c.execute('SELECT lot,value FROM listings WHERE edition=?',(keys[1],)).fetchone()
            changed=dict(json.loads(row['value']),source_fingerprint='new-post')
            c.execute('UPDATE listings SET value=? WHERE lot=?',(storage.dump(changed),row['lot']))
        manifest=refresh(manifest)
        old,replacement=manifest['cases']
        self.assertTrue(old['superseded'])
        self.assertEqual(replacement['supersedes'],original['id'])
        self.assertTrue(replacement['id'].startswith('R-'))
        self.assertEqual(refresh(manifest)['cases'],manifest['cases'])
        with storage.db(self.path) as c:
            snapshots={row['case_id']:json.loads(row['features']) for row in c.execute('SELECT case_id,features FROM duplicate_review_features')}
            self.assertEqual(snapshots[original['id']],saved)
            self.assertNotIn('dispatch_pair',snapshots[replacement['id']])

    def test_identity_revision_does_not_publish_if_source_changes_during_refresh(self):
        import json
        from unittest.mock import patch
        with storage.db(self.path) as c:
            interest=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test',paused=False)
            interest['id']=storage.save(c,'interests',interest)
            items=[dict(name='Adult Hero model '+str(i),character='Adult Hero',franchise='Example',maker='Studio',
                        scale='1/6',height_cm=30,url=f'https://example.org/{i}',vendor='Example',status='stock',price=1000,date=now()[:10]) for i in (1,2)]
            keys=sorted(d['key'] for d in storage.transfer(c,'interests',interest,items)[0])
        def height(value):
            with storage.db(self.path) as c:
                row=c.execute('SELECT lot,value FROM listings WHERE edition=?',(keys[1],)).fetchone();item=json.loads(row['value']);item['height_cm']=value
                c.execute('UPDATE listings SET value=? WHERE lot=?',(storage.dump(item),row['lot']))
        manifest=dict(cases=[dict(id='D-race',kind='review',keys=keys,reason='test',warnings=[])])
        review=Review(self.path,manifest);report=self.path.parent/'review.html'
        initial=queue.refresh(self.path,report,manifest,'token',8792)
        height(42);original=queue.identity_revisions
        def revert(*args):
            result=original(*args);self.assertEqual(len(result),1);height(30);return result
        with patch.object(queue,'identity_revisions',side_effect=revert):
            pending=queue.refresh(self.path,report,initial,'token',8792)
        self.assertEqual(len(pending['cases']),1)
        self.assertIn('D-race',review.additions(0)['archived'])
        self.assertEqual(review.submit({'D-race':dict(decision='distinct')}),{})
        updated=queue.refresh(self.path,report,pending,'token',8792)
        replacement=next(case for case in updated['cases'] if case.get('supersedes')=='D-race')
        with storage.db(self.path) as c:
            captured=json.loads(c.execute('SELECT features FROM duplicate_review_features WHERE case_id=?',(replacement['id'],)).fetchone()[0])
            self.assertEqual(captured['height'],'same')

    def test_owner_split_prevents_generic_name_again_merging(self):
        with storage.db(self.path) as c:
            q=dict(Settings(query='Adult Hero',kind='Персонаж').model_dump(),revision='test',paused=False);q['id']=storage.save(c,'interests',q)
            base=dict(name='Adult Hero',model_family='Adult Hero',character='Adult Hero',franchise='Example',maker='Studio',scale='1/4',vendor='Example',status='stock',price=1000,date=now()[:10])
            entries=[dict(base,url=f'https://example.org/{i}') for i in (1,2)]
            old=storage.transfer(c,'interests',q,entries)[0]
            self.assertEqual(old[0]['key'],old[1]['key'])
            source=old[0]['key'];target=storage.split_model(c,source,[old[1]['lot']],'Adult Hero Blue','Adult Hero Swim')
            found=storage.transfer(c,'interests',q,[*entries,dict(base,url='https://example.org/3')])[0]
            self.assertEqual([d['key'] for d in found[:2]],[source,target]);self.assertEqual([d['name'] for d in found[:2]],['Adult Hero Blue','Adult Hero Swim'])
            self.assertNotIn(found[2]['key'],(source,target))
            import families
            self.assertNotIn(families.membership(c,found[2]['key'])['family'],(source,target))
            refreshed=storage.transfer(c,'interests',q,[dict(entries[1],name='Adult Hero Swim',price=1500)])[0][0]
            self.assertEqual(refreshed['lot'],old[1]['lot']);self.assertEqual(refreshed['key'],target)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],3)
