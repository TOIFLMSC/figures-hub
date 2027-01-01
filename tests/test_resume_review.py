from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import storage
import related_review as rr
import verified_components as vc
import source_gallery_proof as gallery
import review_inference_cache as cache
import codex_bridge as bridge


class ResumeTests(TestCase):
    def test_entire_source_must_be_disabled(self):
        with TemporaryDirectory() as path:
            db=Path(path)/'test.sqlite'
            storage.setup(db)
            with storage.db(db) as c:
                c.execute('create temp table listings(edition,lot,value)')
                def insert(key,lot,**kw):
                    c.execute('insert into listings values(?,?,?)',(key,lot,json.dumps(kw)))
                insert('k',1,url='https://yumegram.ru/catalog/a',source_disabled=True)
                self.assertFalse(rr.retired_members(c,{'k','unknown'}))
                storage.remember(c,'sources:yumegram-website-disabled',True)
                self.assertEqual(set(rr.retired_members(c,{'k','unknown'})),{'k'})
                insert('k',2,url='https://t.me/yumegram/123')
                self.assertFalse(rr.retired_members(c,{'k'}))

    def test_history_never_attached_by_position(self):
        m={'a':('A',1),'b':('B',2),'c':('B',3),'old':('B',2)}
        self.assertEqual(vc.extend([['a','b'],['c']],['old'],m),[['a','b','old'],['c']])
        self.assertIsNone(vc.extend([['a'],['c']],['old'],m))
        rows=[dict(offers=[1,2]),dict(offers=[3]),dict(offers=[4])]
        self.assertEqual(vc.partition(['a','b','c'],rows,[1,1,2,1]),[['a','c'],['b']])
        self.assertIsNone(vc.partition(['a','b','c'],rows,[1,2,2,1]))

    def test_sol_cannot_override_thresholds(self):
        r=dict(stable=True,case_size=2,predictions=[dict(model=m,decision='same',confidence=.8) for m in ('forest','logistic')])
        self.assertTrue(vc.local_support(r,'same'))
        self.assertFalse(vc.local_support(dict(r,protected=True),'same'))
        self.assertFalse(vc.local_support(r,'variants'))
        r['predictions'][0]['confidence']=.7999
        self.assertFalse(vc.local_support(r,'same'))

    def test_missing_or_invalid_sol_rows(self):
        p={'groups':[dict(index=0,offers=[dict(name='A',token='never'),dict(name='B')])]}
        self.assertNotIn(b'never',bridge._prompt('compare_offers',p))
        for opts in ([1],[1,2],[-1,-1]):
            with self.assertRaises(ValueError):
                bridge._validate('compare_offers',json.dumps(dict(comparisons=[dict(index=0,verdict='single',options=opts,reason='x')])),p)
        with self.assertRaises(ValueError):bridge._validate('compare_offers','{"comparisons":[]}',p)

    def test_one_sculpture(self):
        d=dict(url='https://t.me/yumegram/12',character='Hero',maker='Studio',price=1000,status='preorder',currency='RUB')
        text='Статуя Hero - Example от Studio\nПерсонаж: Hero / Герой\nПроизводитель: Studio\nОбычная версия\nПолная стоимость: 1 000 руб.'
        self.assertTrue(gallery.one_model(d,text))
        for alt in (text.replace('Статуя Hero','Статуя Hero и Bella'),text.replace('Герой','Bella'),
                    text.replace('Hero / Герой','A / Б'),text.replace('1 000','2 000'),text+'\n1. Other',text+'\nПерсонаж: X'):
            self.assertFalse(gallery.one_model(d,alt),alt)
        self.assertFalse(gallery.one_model(dict(d,variant='Отдельное тело'),text))

    def test_skip_repeats_but_not_changed_or_incomplete_results(self):
        with TemporaryDirectory() as root:
            p=Path(root); w=p/'nsfw-vision';w.mkdir()
            from category_inference import SHADOW_OUTPUT
            source=w/'dataset.json';out=w/SHADOW_OUTPUT
            row=dict(id=1,label='pending',files=['photo'],cycle='a',evidence='b',media='c',input='d')
            def save():source.write_text(json.dumps(dict(rows=[row])),'utf8')
            save()
            calls=[]
            def run():
                calls.append(1)
                out.write_text(json.dumps(cache.publication([dict(row,model='m')],cache.digest([row]))),'utf8')
            with patch('nsfw_shadow.active_shadow_models',return_value=['m']),patch.object(cache,'signature',side_effect=lambda d,r,m:cache.digest(r)):
                self.assertFalse(cache.cached_run(p,run))
                self.assertTrue(cache.cached_run(p,run))
                row['input']='e';save()
                self.assertFalse(cache.cached_run(p,run))
                out.write_text('[]','utf8')
                self.assertFalse(cache.cached_run(p,run))
                self.assertEqual(len(calls),3)
                self.assertFalse(cache.complete([row],['m'],[dict(row,model='m',cycle='y')]))

    def test_neighbor_cache_invalidates_on_protection_and_photo_changes(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'personal.sqlite'
            storage.setup(path)
            before=cache.neighbor_inputs(path)
            with storage.db(path) as c:
                storage.remember(c,'owner-variant-label:hero','unrelated')
            changed=cache.neighbor_inputs(path)
            self.assertNotEqual(before,changed)
            (path.parent/'media'/'.fingerprints').mkdir(parents=True,exist_ok=True)
            self.assertNotEqual(changed,cache.neighbor_inputs(path))

    def test_priority_comparison_precedes_batch_limit(self):
        import comparison_advice as adv
        folder=Path(self.enterContext(TemporaryDirectory()))
        storage.setup(folder/'personal.sqlite')
        workspace=folder/'nsfw-vision'
        workspace.mkdir()
        jobs=[dict(state='investigate',keys=['common',str(i)],cases=[str(i)]) for i in range(21)]
        editions={key:dict(offers=[dict(name=key,url='https://example.org/'+key)])
                  for job in jobs for key in job['keys']}
        (workspace/'related-review-plan.json').write_text(json.dumps(dict(groups=jobs,editions=editions)))
        (workspace/'shared-gallery-ledger.json').write_text('{"sources":{}}')
        with (patch('review_priority.ranks',return_value={'20':0}),
              patch('comparison_advice.subprocess.run') as login,
              patch('codex_bridge.enabled',return_value=True),
              patch('budget.invoke',return_value={'comparisons':[]}) as call):
            login.return_value.returncode=0
            login.return_value.stdout=b'Logged in using ChatGPT'
            login.return_value.stderr=b''
            adv.process(folder,{},limit=1,background=True)
            groups=call.call_args.args[3]['groups']
            self.assertEqual(len(groups),20)
            self.assertEqual(groups[0]['offers'][1]['name'],'20')

    def test_no_new_sol_call_for_unchanged_suggestion(self):
        import comparison_advice as adv
        safe=adv.brief([dict(url='private',name='A https://example.com',bonus='t.me/foo @contact',files=['image'])])
        self.assertEqual(safe,dict(offers=[dict(source=1,name='A …',bonus='… …')],post=''))
        with TemporaryDirectory() as folder:
            p=Path(folder);w=p/'nsfw-vision';w.mkdir()
            job=dict(state='investigate',keys=['a','b'],cases=['case'])
            editions={key:dict(offers=[dict(name=key,url='https://example.org/'+key)]) for key in job['keys']}
            (w/'related-review-plan.json').write_text(json.dumps(dict(groups=[job],editions=editions)))
            (w/'shared-gallery-ledger.json').write_text('{"sources":{}}')
            with patch('comparison_advice.subprocess.run') as login,patch('codex_bridge.enabled',return_value=True),patch('budget.invoke') as call:
                login.return_value.returncode=0
                login.return_value.stdout=b'Logged in using an API key'
                login.return_value.stderr=b''
                with self.assertRaises(RuntimeError):adv.process(p,{})
                call.assert_not_called()
                login.return_value.stdout=b'Logged in using ChatGPT'
                call.return_value=dict(comparisons=[dict(index=0,verdict='uncertain',options=[],reason='check')])
                self.assertTrue(adv.process(p,{},background=True))
                self.assertFalse(adv.process(p,{},background=True))
                call.assert_called_once()
