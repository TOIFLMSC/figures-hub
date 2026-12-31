from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

import families
import identity_merge
import storage
from domain import Settings, now
from duplicate_review_live import Review


class LiveReviewTests(TestCase):
    def test_character_interest_reuses_one_full_post_without_rewriting_it(self):
        from domain import Item
        q=dict(Settings(query='Алиса',kind='Персонаж',aliases=['Alice']).model_dump(),franchise='Story')
        raw=dict(name='Alice — вариант A, белые чулки',character='Alice',maker='Studio',franchise='Story',
                 url='https://t.me/channel/991',shop_id=4,vendor='Shop',date=now()[:10],price=200,currency='RUB',
                 status='preorder',deposit=50,scale='1/6',source_fingerprint='original',condition='new',
                 source_photo_count=6,photo_scope='shared',variant='A — белые чулки, сменные ноги')
        old=Item(**raw).normalized()
        replay=dict(raw,vendor='SHOP',source_photo_count=0,condition='unknown',character='Алиса',
                    variant='Вариант A, белые чулки и сменные ноги')
        with storage.db(self.path) as c:
            q['id']=storage.save(c,'interests',q)
            storage.store_item(c,old)
            def snapshot():
                return list(map(tuple,c.execute('SELECT lot,value,checked FROM listings ORDER BY lot')))
            before=snapshot()
            hits,bad=storage.transfer(c,'interests',q,[replay])
            self.assertEqual([r['lot'] for r in hits],[old['lot']])
            self.assertEqual(snapshot(),before)
            self.assertEqual(c.execute('SELECT lot FROM matches WHERE interest=?',(q['id'],)).fetchone()[0],old['lot'])
            for patch_data in (dict(price=180),dict(deposit=20),dict(status='stock'),dict(shop_id=5),
                               dict(source_fingerprint='edited'),dict(character='Bella'),dict(variant='B'),
                               dict(evidence='Доставка из Китая'),dict(scale='1/4'),dict(preorder_bonus='Значок')):
                other=Item(**dict(replay,**patch_data)).normalized()
                self.assertIsNone(storage.character_replay(c,q,other),patch_data)
            candidate=Item(**replay).normalized()
            plus=Item(**dict(replay,variant=replay['variant']+'+')).normalized()
            self.assertIsNone(storage.character_replay(c,q,plus))
            for prefix,field in (('lot:','lot'),('edition:','key')):
                key=prefix+candidate[field]
                storage.remember(c,key,'other')
                self.assertIsNone(storage.character_replay(c,q,candidate))
                c.execute('DELETE FROM metadata WHERE key=?',(key,))
            storage.remember(c,'owner-separated-families:test',dict(families=[candidate['key'],old['key']]))
            self.assertIsNone(storage.character_replay(c,q,candidate))

    def test_shared_post_suggests_choices_only_with_product_evidence(self):
        import manual_review as manual
        a=dict(name='Alice Look Up',franchise='Story',maker='Studio',url='https://t.me/shop/5',
               character='Alice',tags=['Look Up'],height_cm=11,price=4000,currency='JPY',variant='')
        b=dict(a,name='Bella Look Up',character='Bella')
        self.assertEqual(manual.shared_basis(a,b),'marker:Look Up')
        for marker in ('Standard Edition','1/6'):
            self.assertIsNone(manual.shared_basis(dict(a,name='Alice '+marker,tags=[marker]),
                                                   dict(b,name='Bella '+marker,tags=[marker])))
        for change in (dict(character='Alice'),dict(name='Bella'),dict(tags=[]),dict(franchise='Other'),
                       dict(height_cm=14),dict(price=3800),dict(scale='1/6'),dict(variant='A+')):
            self.assertIsNone(manual.shared_basis(a,dict(b,**change)),change)
        plain=dict(a,variant='Maid Suit',name='Alice Maid Suit',tags=[],height_cm=None)
        self.assertIsNone(manual.shared_basis(plain,dict(plain,character='Bella',name='Bella Maid Suit')))
        bundle=dict(a,character='Alice и Bella',variant='Парный набор',name='Alice & Bella',price=7200)
        self.assertEqual(manual.shared_basis(bundle,a),'bundle')
        self.assertEqual(manual.shared_basis(a,bundle),'bundle')
        self.assertIsNone(manual.shared_basis(bundle,dict(a,character='John')))

    def test_shared_album_is_one_manual_question_not_a_photo_assignment(self):
        import manual_review as manual, duplicate_review_queue as queue, albums
        from io import BytesIO
        from PIL import Image
        from types import SimpleNamespace
        folder=self.path.parent
        photos=[]
        for color in ('green','red'):
            data=BytesIO()
            Image.new('RGB',(50,50),color).save(data,format='PNG')
            photos.append(albums.cache(folder,data.getvalue()))
        keys=sorted(self.keys[:2])
        url='https://t.me/channel/1234'
        html='<div class="cards">'+''.join(f'<article data-edition="{k}">'+
            queue.gallery(['media/'+f for f in photos],set())+'</article>' for k in keys)+'</div>'
        spec=dict(id='ab',kind='review',keys=keys,identity_revision='v1',html=html)
        Review(self.path,dict(cases=[spec]))
        row=dict(keys=keys,stable=True,family_sizes=[1,1],related_cases=[['ab'],['ab']])
        with storage.db(self.path) as c,patch.object(queue,'identity_revision',return_value='v1'):
            groups={}
            for index,k in enumerate(keys):
                d=json.loads(c.execute('SELECT value FROM listings WHERE edition=?',(k,)).fetchone()[0])
                d.update(url=url,shop_id=1,source_fingerprint='original',photo_scope='shared',
                         source_photo_count=2,character=('Alice','Bella')[index])
                c.execute('UPDATE listings SET value=? WHERE edition=?',(json.dumps(d),k))
                albums.attach(c,d['lot'],photos)
                groups[k]=SimpleNamespace(offers=[d],manual=False,trusted=[])
            entry=manual.identity_candidate(c,folder,spec,row,groups)
            self.assertIsNotNone(entry)
            self.assertTrue(entry['shared'])
            storage.remember(c,'night-review:registry',dict(manual_queue={'ab':entry}))
            cards=manual.current(c,{'ab':spec},set(),set())
            self.assertEqual(cards['ab']['html'].count('class="zoom"'),1)
            self.assertIn('Общая галерея',cards['ab']['html'])
            self.assertIn('Один пост · общие фото A и B',cards['ab']['html'])
            self.assertIn('class="shared-source"',cards['ab']['html'])
            self.assertIn(f'href="{url}"',cards['ab']['html'])
            self.assertIn('Telegram',cards['ab']['html'])
            self.assertNotIn('Общие фото в карточке A',cards['ab']['html'])
            self.assertNotIn('Один пост',html)
            self.assertEqual(html.count('class="zoom"'),2)
            self.assertTrue(manual.recheck(c,folder,spec,entry))
            legacy={k:v for k,v in entry.items() if k not in ('basis','seller')}
            self.assertTrue(manual.recheck(c,folder,spec,legacy))
            self.assertFalse(manual.recheck(c,folder,spec,dict(entry,seller='Another shop')))
            self.assertFalse(manual.recheck(c,folder,spec,dict(legacy,url='https://t.me/channel/1235')))
            neighbor=dict(spec,id='ac',keys=[keys[0],self.keys[2]])
            self.assertFalse(manual.current(c,{'ab':spec,'ac':neighbor},set(),set()))
            c.execute("UPDATE listings SET value=json_set(value,'$.url',?) WHERE edition=?",(url,self.keys[2]))
            self.assertFalse(manual.recheck(c,folder,spec,entry))
            c.execute("UPDATE listings SET value=json_set(value,'$.url','https://other') WHERE edition=?",(self.keys[2],))
            c.execute("UPDATE listings SET value=json_set(value,'$.price',150) WHERE edition=?",(keys[0],))
            self.assertFalse(manual.recheck(c,folder,spec,legacy))
            self.assertFalse(manual.recheck(c,folder,spec,entry))
            c.execute("UPDATE albums SET files='[]' WHERE lot=?",(d['lot'],))
            self.assertIsNone(manual.identity_candidate(c,folder,spec,row,groups))

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'test.sqlite'
        storage.setup(self.path)
        with storage.db(self.path) as c:
            q = dict(Settings(query='Aragorn', kind='Персонаж').model_dump(), revision='test')
            q['id'] = storage.save(c, 'interests', q)
            entries = [dict(name=f'Aragorn {i}', maker='Forest', character='Aragorn',
                            franchise='Lord of the Rings', vendor='Shop', url=f'https://shop.example/{i}',
                            price=100, currency='RUB', status='stock', date=now()[:10])
                       for i in range(3)]
            items = storage.transfer(c, 'interests', q, entries)[0]
            self.keys = [d['key'] for d in items]

    def review(self, *cases):
        return Review(self.path, {'cases': [{'id': name, 'keys': [self.keys[i] for i in indices]}
                                             for name, indices in cases]})

    def memberships(self):
        with storage.db(self.path) as c:
            return [families.membership(c, key) for key in self.keys]

    def test_priority_changes_keep_manifest_offsets_and_include_favorite_without_active_interest(self):
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        for spec in review.specs.values():
            spec.update(kind='review',html='<div class="cards"></div>')
        with storage.db(self.path) as c:
            q=storage.rows(c,'interests')[0]
            storage.save(c,'interests',dict(q,paused=True))
        with patch('review_priority.ranks',return_value={self.keys[2]:0}):
            result=review.additions(2)
            self.assertEqual(result['archived'],['AB'])
            self.assertEqual(result['priorities'],{'AB':3,'BC':0,'AC':0})
            self.assertEqual([item['id'] for item in result['cases']],['AC'])
            self.assertEqual([item['id'] for item in review.manifest['cases']],['AB','BC','AC'])
            self.assertEqual(review.additions(3)['priorities'],result['priorities'])
        self.assertEqual(review.additions(3)['archived'],['AB','AC','BC'])

    def test_existing_report_is_reissued_with_priority_filter_and_same_case_ids(self):
        import duplicate_review_queue as queue
        review=self.review(('AB',(0,1)))
        spec=review.specs['AB']
        spec.update(kind='review',reason='Сравнение',html='<div class="cards"></div>')
        report=self.path.with_name('duplicate-review-current.html')
        report.write_text('<html>Старый отчёт</html>','utf-8')
        report.with_suffix('.json').write_text(json.dumps(review.manifest),'utf-8')
        with (patch('review_priority.ranks',return_value={self.keys[0]:0}),
              patch.object(queue,'current_sections',return_value=[])):
            updated=queue.refresh(self.path,report,review.manifest,'test',8792)
        self.assertEqual([item['id'] for item in updated['cases']],['AB'])
        html=report.read_text('utf-8')
        self.assertIn('value="priority">Приоритетные',html)
        self.assertIn('data-priority="0"',html)
        self.assertIn('queue.priorities',html)

    def test_unified_live_controls_only_include_current_signed_samples(self):
        import sqlite3
        from contextlib import closing
        from duplicate_review_pilot import pilot_signature
        from nightly_review import REGISTRY
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        for spec in review.specs.values():
            spec.update(kind='review',html='<div class="cards"></div>')
        with storage.db(self.path) as c:
            url='https://t.me/bookarinsfw/1'
            key=self.keys[1]
            item=json.loads(c.execute('SELECT value FROM listings WHERE edition=?',(key,)).fetchone()[0])
            item.update(url=url,price=12500,currency='JPY',vendor='')
            storage.store_item(c,item)
        review.specs['BC']['html']+=f'<article data-edition="{key}"><ul><li><a href="{url}">Telegram · Telegram</a> · Цена неизвестна</li></ul></article>'
        plan=dict(id='night',groups=[dict(id='group',sample=['AB','BC'],proposals=[
            dict(case_id=cid,kind='identity',keys=review.cases[cid],decision='same',confidence=.9)
            for cid in ('AB','BC','AC')])])
        with closing(sqlite3.connect(self.path.with_name('nsfw-retrained-audit.sqlite'))) as c:
            c.execute('CREATE TABLE family_review_plan(signature,plan_json)')
            c.execute('CREATE TABLE family_review_followups(signature,plan_json)')
            c.execute('CREATE TABLE family_review_answers(case_id)')
            family=dict(rows=[])
            c.execute('INSERT INTO family_review_plan VALUES (?,?)',(pilot_signature(family),json.dumps(family)))
            c.commit()
        with storage.db(self.path) as c:
            storage.remember(c,REGISTRY,dict(plans=['night']))
            storage.remember(c,'review-batch-plan:night',dict(plan=plan,signature='invalid',authorized=True))
        self.assertEqual(review.live_controls(set())['cases'],[])
        with storage.db(self.path) as c:
            storage.remember(c,'review-batch-plan:night',dict(plan=plan,signature=pilot_signature(plan),authorized=True))
        result=review.live_controls({'AB'})
        self.assertEqual(result['controls'],['AB','BC'])
        self.assertEqual([item['id'] for item in result['cases']],['BC'])
        self.assertIn('2 из 3',result['cases'][0]['html'])
        self.assertNotIn('90%',result['control_banners']['AB'])
        self.assertNotIn('Одна комплектация',result['control_banners']['AB'])
        self.assertNotIn('90%',result['cases'][0]['html'])
        self.assertNotIn('Одна комплектация',result['cases'][0]['html'])
        self.assertIn('Bookari NSFW 18+ · Telegram</a> · 12 500 JPY',result['cases'][0]['html'])
        self.assertIn('Цена неизвестна',review.specs['BC']['html'])
        self.assertEqual(review.live_controls({'AB','BC'})['cases'],[])
        import unified_review
        folder=self.path.parent
        (folder/'duplicate-review-current.json').write_text(json.dumps(review.manifest),'utf-8')
        proposals=[dict(case_id=cid,keys=review.cases[cid],algorithm=dict(decision='same',reason='Пилот'))
                   for cid in ('AB','AC')]
        with storage.db(self.path) as c:
            storage.remember(c,'duplicate-pilot-report:test',pilot_signature(proposals))
        with storage.db(self.path,read_only=True) as c, closing(sqlite3.connect(folder/'nsfw-retrained-audit.sqlite')) as audit:
            cards,_=unified_review.current_cases(folder,[],c,audit,[dict(id='test',proposals=proposals)])
        html={card['id']:card['html'] for card in cards}
        self.assertNotIn('Пилот',html['AB'])
        # AC is reserved by the signed batch, but is outside its owner sample.
        self.assertNotIn('AC',html)
        with patch('review_priority.ranks',return_value={self.keys[0]:2,self.keys[1]:2,self.keys[2]:0}):
            result=review.live_controls({'AB','BC'})
            self.assertEqual(result['controls'],['BC','AB'])
            self.assertEqual(result['priorities'],{'BC':0,'AB':2})
            self.assertEqual(result['cases'],[])
            self.assertEqual(review.live_controls(set())['controls'],['BC','AB'])
            self.assertEqual(review.live_controls(set(),versioned=True)['manual'],[])
            with storage.db(self.path) as c:
                storage.remember(c,'review-batch-result:group',dict(state='rechecked'))
            with storage.db(self.path,read_only=True) as c, closing(sqlite3.connect(folder/'nsfw-retrained-audit.sqlite')) as audit:
                cards,_=unified_review.current_cases(folder,[],c,audit,[dict(id='test',proposals=proposals)])
            self.assertIn('Пилот',next(card['html'] for card in cards if card['id']=='AC'))
            result=review.live_controls({'AB','BC'},versioned=True)
            self.assertEqual(result['manual'],['BC','AC'])
            self.assertEqual([item['id'] for item in result['cases']],['BC','AC'])
            revision=result['manual_revisions']['AC']
            self.assertNotIn('AC',[item['id'] for item in review.live_controls({'AC','AC@'+revision},versioned=True)['cases']])
            with storage.db(self.path) as c:
                storage.remember(c,'review-batch-result:group',{})
            answer={'AC':dict(decision='uncertain',manual_revision=revision)}
            with self.assertRaises(ValueError):review.submit(answer)
            with storage.db(self.path) as c:
                storage.remember(c,'review-batch-result:group',dict(state='rechecked'))
            with patch('duplicate_review_learning.predict_before_answer'):
                self.assertEqual(review.submit(answer)['AC']['status'],'review')
            self.assertNotIn('AC',review.live_controls(set(),versioned=True)['manual'])
            with storage.db(self.path) as c:
                storage.remember(c,'review-batch-result:group',{})
        review.specs['BC']['keys']=review.cases['AC']
        self.assertEqual(review.live_controls(set())['controls'],['AB'])
        with storage.db(self.path) as c:
            storage.remember(c,'review-batch-result:group',dict(state='rechecked'))
        self.assertEqual(review.live_controls({'AB','BC'})['controls'],[])

    def test_same_waits_for_overlapping_pair_and_applies_after_confirmation(self):
        review = self.review(('AB', (0, 1)), ('BC', (1, 2)), ('AC', (0, 2)))
        answer = {'decision': 'same', 'note': ''}
        self.assertEqual(review.submit({'AB': answer})['AB']['status'], 'applied')
        self.assertEqual(review.submit({'BC': answer})['BC']['status'], 'waiting')
        self.assertEqual(len({m['family'] for m in self.memberships()}), 2)
        state = review.submit({'AC': answer})
        self.assertTrue(all(v['status'] == 'applied' for v in state.values()))
        self.assertEqual(len({(m['family'], m['variant']) for m in self.memberships()}), 1)
        self.assertEqual(review.submit({'AC': answer}), state)
        self.assertEqual(self.review(('AB', (0, 1)), ('BC', (1, 2)), ('AC', (0, 2))).state(), state)

    def test_distinct_prevents_transitive_merge(self):
        review = self.review(('AB', (0, 1)), ('BC', (1, 2)), ('AC', (0, 2)))
        review.submit({'AB': {'decision': 'same'}, 'BC': {'decision': 'same'}})
        state = review.submit({'AC': {'decision': 'distinct'}})
        self.assertEqual(state['AC']['status'], 'applied')
        self.assertEqual(state['BC']['status'], 'waiting')
        self.assertEqual(len({m['family'] for m in self.memberships()}), 2)

    def test_variants_preserve_variant_ids(self):
        review = self.review(('AB', (0, 1)))
        before = self.memberships()
        self.assertEqual(review.submit({'AB': {'decision': 'variants'}})['AB']['status'], 'applied')
        after = self.memberships()
        self.assertEqual(after[0]['family'], after[1]['family'])
        self.assertEqual([m['variant'] for m in before], [m['variant'] for m in after])

    def test_singleton_duplicate_joins_only_the_matching_variant_of_existing_family(self):
        review=self.review(('AB',(0,1)),('AC',(0,2)))
        self.assertEqual(review.submit({'AB':{'decision':'variants'}})['AB']['status'],'applied')
        state=review.submit({'AC':{'decision':'same'}})
        self.assertEqual(state['AC']['status'],'applied')
        a,b,c=self.memberships()
        self.assertEqual(a['family'],b['family']);self.assertEqual(a['family'],c['family'])
        self.assertEqual(a['variant'],c['variant']);self.assertNotEqual(a['variant'],b['variant'])

    def test_fast_acknowledgment_persists_answer_and_wakes_background_application(self):
        review=self.review(('AB',(0,1)),('BC',(1,2)))
        state=review.submit({'AB':{'decision':'same','note':'owner note'}},acknowledge=True)
        self.assertEqual(set(state),{'AB'})
        self.assertEqual(state['AB']['status'],'waiting')
        self.assertEqual(state['AB']['note'],'owner note')
        self.assertTrue(review.wake.is_set())
        review.retry()
        self.assertEqual(review.state()['AB']['status'],'applied')

    def test_slow_benchmark_poll_does_not_block_saving_owner_answer(self):
        from threading import Event
        import nsfw_shadow
        review=self.review(('AB',(0,1)))
        started=Event();release=Event();finished=Event()
        def slow_stats(*args):
            started.set()
            if not release.wait(5):raise TimeoutError('benchmark still running')
            return [{'total':1}]
        original=review._refresh_benchmark
        def refresh(specs):
            try:original(specs)
            finally:finished.set()
        with patch.object(nsfw_shadow,'stats',side_effect=slow_stats) as stats, patch.object(review,'_refresh_benchmark',side_effect=refresh):
            try:
                self.assertIsNone(review.additions(0,background_metrics=True)['nsfw_benchmark'])
                self.assertTrue(started.wait(2))
                self.assertIsNone(review.additions(0,background_metrics=True)['nsfw_benchmark'])
                self.assertEqual(stats.call_count,1)
                self.assertEqual(review.submit({'AB':{'decision':'same'}},acknowledge=True)['AB']['status'],'waiting')
            finally:
                release.set()
                self.assertTrue(finished.wait(5))
            self.assertEqual(review.additions(0,background_metrics=True)['nsfw_benchmark'],[{'total':1}])

    def test_report_replace_retries_transient_windows_file_lock(self):
        from duplicate_review_queue import replace_report
        path=self.path.with_suffix('.html');path.write_text('old','utf-8')
        original=Path.replace;attempts=[]
        def temporarily_locked(source,target):
            attempts.append(target)
            if len(attempts)==1:raise PermissionError('file is open')
            return original(source,target)
        with patch.object(Path,'replace',temporarily_locked):replace_report(path,'new')
        self.assertEqual(path.read_text('utf-8'),'new')
        self.assertEqual(len(attempts),2)
        self.assertEqual(list(path.parent.glob('*.tmp')),[])

    def test_failed_proof_rolls_back_verified_partition(self):
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        with storage.db(self.path) as c:
            def fail():
                storage.remember(c,'test-evidence',True)
                raise ValueError('Changed gallery')
            with self.assertRaisesRegex(ValueError,'Changed gallery'):
                review._apply_partition(c,[[key] for key in self.keys],self.keys[0],{},fail,'test','test')
            self.assertFalse(storage.meta(c,'test-evidence'))
            self.assertEqual(c.execute('SELECT count(*) FROM duplicate_review_answers').fetchone()[0],0)
            self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0],3)

    def test_unpublished_replacement_blocks_verified_partition(self):
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        with storage.db(self.path) as c:
            storage.remember(c,'review-identity-replacement:AB','AB-v2')
            with self.assertRaises(ValueError):
                review._apply_partition(c,[self.keys[:2],self.keys[2:]],self.keys[0],{},lambda:None,'test','test')
            self.assertEqual(c.execute('SELECT count(*) FROM duplicate_review_answers').fetchone()[0],0)
            self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0],3)

    def test_unpublished_replacement_keeps_related_family_merge_waiting(self):
        review=self.review(('AB',(0,1)),('ABC',(0,1,2)))
        answer=dict(decision='variants')
        self.assertEqual(review.submit({'ABC':answer})['ABC']['status'],'waiting')
        with storage.db(self.path) as c:
            storage.remember(c,'review-identity-replacement:AB','AB-v2')
        review.retry()
        self.assertEqual(review.state()['ABC']['status'],'waiting')
        self.assertEqual(len({m['family'] for m in self.memberships()}),3)
        review.replace_manifest(dict(cases=[dict(review.specs['AB'],superseded=True),review.specs['ABC'],dict(id='AB-v2',keys=self.keys[:2],supersedes='AB')]))
        self.assertEqual(review.submit({'AB-v2':answer})['ABC']['status'],'applied')
        self.assertEqual(len({m['family'] for m in self.memberships()}),1)

    def test_pilot_validation_counts_owner_results_separately_from_derived_and_abstentions(self):
        from nsfw_review_pilot import pilot_results
        review=self.review(('AB',(0,1)),('BC',(1,2)))
        review.submit({'AB':{'decision':'same','note':'Same product'}})
        with storage.db(self.path) as c:
            pilot=dict(id='test',proposals=[dict(case_id='AB',kind='identity',decision='variants'),dict(case_id='BC',kind='identity',decision='uncertain')])
            report=pilot_results(c,pilot)
            self.assertEqual((report['total']['answered'],report['total']['compared'],report['total']['wrong']),(1,1,1))
            self.assertEqual(report['outcomes'][0]['owner_note'],'Same product')
            review.save_derived(c,'BC',review.cases['BC'],'derived')
            report=pilot_results(c,pilot)
            self.assertEqual((report['total']['answered'],report['total']['derived']),(1,1))

    def test_source_set_requires_complete_gallery_and_preserves_distinct_variants(self):
        import albums
        from io import BytesIO
        from PIL import Image
        source='https://t.me/example_shop/123'
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        with storage.db(self.path) as c:
            files=[]
            for color in ('green','red','blue'):
                buffer=BytesIO()
                Image.new('RGB',(40,60),color).save(buffer,format='PNG')
                files.append(albums.cache(self.path.parent,buffer.getvalue()))
            for key,character,price,height in zip(self.keys,['Hero, Partner','Hero','Partner'],[180,100,100],[None,34,38]):
                row=c.execute('SELECT lot,value FROM listings WHERE edition=?',(key,)).fetchone()
                item=json.loads(row['value'])
                item.update(name=character,character=character,variant='Парный набор' if height is None else '',
                            price=price,url=source,source_fingerprint='caption',photo_scope='shared',shop_id=1,
                            scale='1/6',height_cm=height,nsfw_status='excluded',source_photo_count=3)
                c.execute('UPDATE listings SET value=? WHERE lot=?',(storage.dump(item),row['lot']))
                albums.attach(c,row['lot'],files)
            albums.attach(c,row['lot'],files[:2])
            with self.assertRaises(ValueError):review.apply_explicit_set(c,source)
            albums.attach(c,row['lot'],files)
            with patch.object(albums,'usable',return_value=False):
                with self.assertRaises(ValueError):review.apply_explicit_set(c,source)
            storage.remember(c,'photo-assignment:'+row['lot'],[files[0]])
            with self.assertRaises(ValueError):review.apply_explicit_set(c,source)
            storage.remember(c,'photo-assignment:'+row['lot'],[])
            self.assertCountEqual(review.apply_explicit_set(c,source),['AB','BC','AC'])
            self.assertEqual(c.execute('SELECT count(*) FROM duplicate_feedback').fetchone()[0],0)
        self.assertEqual(len({m['family'] for m in self.memberships()}),1)
        self.assertEqual(len({m['variant'] for m in self.memberships()}),3)

    def test_confirmed_explicit_bundle_constituents_finish_three_configurations(self):
        with storage.db(self.path) as c:
            for key,name,character,variant,price in zip(self.keys,['Set','Hero','Partner'],['Hero, Partner','Hero','Partner'],['Набор из двух статуй','Отдельная статуя','Отдельная статуя'],[180,100,100]):
                row=c.execute('SELECT lot,value FROM listings WHERE edition=?',(key,)).fetchone();d=json.loads(row['value'])
                d.update(name=name,character=character,variant=variant,price=price,url='https://t.me/example_shop/123')
                c.execute('UPDATE listings SET value=? WHERE lot=?',(storage.dump(d),row['lot']))
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        answer={'decision':'variants','note':'Confirmed configuration'}
        review.submit({'AB':answer});review.submit({'AC':answer})
        self.assertTrue(all(review.state()[case]['status']=='applied' for case in ('AB','AC','BC')))
        with storage.db(self.path) as c:
            self.assertEqual(c.execute("SELECT kind FROM duplicate_review_derived WHERE case_id='BC'").fetchone()[0],'verified-bundle')
        self.assertEqual(len({m['family'] for m in self.memberships()}),1)
        self.assertEqual(len({m['variant'] for m in self.memberships()}),3)

    def test_mixed_completed_partition_preserves_existing_configurations(self):
        with storage.db(self.path) as c:
            identity_merge.merge(c,self.keys[:2],preserve_variants=True,owner_confirmed=True)
        review=self.review(('ordinary',(0,2)),('exclusive',(1,2)))
        state=review.submit({'ordinary':{'decision':'same'}})
        self.assertEqual(state['ordinary']['status'],'review')
        self.assertEqual(len({m['family'] for m in self.memberships()}),2)
        state=review.submit({'exclusive':{'decision':'variants'}})
        self.assertEqual([state[key]['status'] for key in ('ordinary','exclusive')],['applied','applied'])
        ordinary,exclusive,generic=self.memberships()
        self.assertEqual(len({m['family'] for m in (ordinary,exclusive,generic)}),1)
        self.assertEqual(ordinary['variant'],generic['variant'])
        self.assertNotEqual(exclusive['variant'],generic['variant'])

    def test_every_case_containing_an_overlapping_pair_must_be_answered(self):
        review = self.review(('AB', (0, 1)), ('ABC', (0, 1, 2)))
        self.assertEqual(review.submit({'ABC': {'decision': 'variants'}})['ABC']['status'], 'waiting')
        state = review.submit({'AB': {'decision': 'distinct'}})
        self.assertEqual(state['AB']['status'], 'review')
        self.assertEqual(len({m['family'] for m in self.memberships()}), 3)

    def test_apply_failure_does_not_lose_answer(self):
        review = self.review(('AB', (0, 1)))
        with patch.object(review, 'apply_waiting', side_effect=RuntimeError('test')), self.assertLogs('duplicate_review_live'):
            state = review.submit({'AB': {'decision': 'same', 'note': 'saved'}})
        self.assertEqual(state['AB']['note'], 'saved')
        self.assertEqual(state['AB']['status'], 'waiting')
        self.assertEqual(review.submit({'AB': {'decision': 'same', 'note': 'saved'}})['AB']['status'], 'applied')

    def test_confirmed_transitive_strong_pair_is_derived_not_owner_feedback(self):
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        with storage.db(self.path) as c:
            left,right=sorted((self.keys[0],self.keys[2]))
            c.execute('INSERT INTO duplicate_review_features(case_id,left_key,right_key,scope,features,captured) VALUES(?,?,?,?,?,?)',
                      ('AC',left,right,'scope',json.dumps(dict(strong=True,warnings=[],trusted=2)),now()))
        review.submit({'AB':{'decision':'same'}})
        state=review.submit({'BC':{'decision':'same'}})
        self.assertTrue(all(value['status']=='applied' for value in state.values()))
        self.assertIn('Автоматически',state['AC']['detail'])
        with storage.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM duplicate_feedback').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT case_id FROM duplicate_review_derived').fetchone()[0],'AC')

    def test_waiting_transitive_case_is_invalidated_by_conflicting_owner_answer(self):
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)),('ABC',(0,1,2)))
        with storage.db(self.path) as c:
            left,right=sorted((self.keys[0],self.keys[2]))
            c.execute('INSERT INTO duplicate_review_features(case_id,left_key,right_key,scope,features,captured) VALUES(?,?,?,?,?,?)',
                      ('AC',left,right,'scope',json.dumps(dict(strong=True,warnings=[],trusted=2)),now()))
        review.submit({'AB':{'decision':'same'},'BC':{'decision':'same'}})
        self.assertNotIn('AC',review.state())
        with storage.db(self.path) as c:
            self.assertEqual(c.execute("SELECT status FROM duplicate_review_answers WHERE case_id='AC'").fetchone()[0],'waiting')
        review.submit({'ABC':{'decision':'distinct'}})
        self.assertNotIn('AC',review.state())
        with storage.db(self.path) as c:
            self.assertFalse(c.execute("SELECT 1 FROM duplicate_review_derived WHERE case_id='AC'").fetchone())
        self.assertEqual(len({m['family'] for m in self.memberships()}),3)

    def test_transitive_owner_decisions_can_resolve_reported_height_disagreement(self):
        review=self.review(('AB',(0,1)),('BC',(1,2)),('AC',(0,2)))
        with storage.db(self.path) as c:
            left,right=sorted((self.keys[0],self.keys[2]))
            features=dict(strong=False,warnings=['Высота различается'],trusted=3,maker=True,character=True,
                          scale='same',jan='missing',option='missing')
            c.execute('INSERT INTO duplicate_review_features(case_id,left_key,right_key,scope,features,captured) VALUES(?,?,?,?,?,?)',
                      ('AC',left,right,'scope',json.dumps(features),now()))
        review.submit({'AB':{'decision':'same'}})
        result=review.submit({'BC':{'decision':'same'}})
        self.assertTrue(all(answer['status']=='applied' for answer in result.values()))
        self.assertIn('Автоматически',result['AC']['detail'])

    def test_paused_interest_keeps_waiting_review_archived(self):
        review=self.review(('AB',(0,1)),('ABC',(0,1,2)))
        self.assertEqual(review.submit({'AB':{'decision':'same'}})['AB']['status'],'waiting')
        with storage.db(self.path) as c:
            q=storage.rows(c,'interests')[0]
            storage.save(c,'interests',dict(q,paused=True))
        self.assertEqual(set(review.additions(0)['archived']),{'AB','ABC'})
        review.retry()
        self.assertEqual(review.state()['AB']['status'],'waiting')
        self.assertEqual(len({m['family'] for m in self.memberships()}),3)
