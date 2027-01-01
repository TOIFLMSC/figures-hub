from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
import sqlite3
import json

from duplicate_review_pilot import pilot_signature
from nightly_family_forecasts import source_components, reserved_family_reviews


class FamilyForecastTests(TestCase):
    def test_family_forecast_processes_favorite_frames_first_keeps_original_snapshot(self):
        import nightly_family_forecasts as family
        folder=Path(self.enterContext(TemporaryDirectory()))
        workspace=folder/'nsfw-vision'
        workspace.mkdir()
        import category_inference as inference
        import mlhub_release as rel
        from hashlib import sha256
        media=folder/'media'
        media.mkdir()
        files=[]
        for raw in (b'first',b'second'):
            name=sha256(raw).hexdigest()+'.jpg'
            (media/name).write_bytes(raw)
            files.append(name)
        rows=[dict(id=key,files=[file],label='pending',media='m',input='i')
              for key,file in zip(('old','new'),files)]
        snapshot=dict(rows=rows,coverage={},execution_order=['new','old'])
        rel.save(workspace/inference.FAMILY_SOURCE,snapshot)
        rel.save(workspace/rel.ROSTER,dict(models=['head']))
        rel.save(workspace/rel.MANIFEST,[dict(model='head',file='head.npz',encoder='text')])
        (workspace/'head.npz').write_bytes(b'dummy')
        with (patch('mlhub_link.configured',return_value=None),
              patch.object(family.visual,'ENCODERS',{}),
              patch.object(family.visual,'score_rows',return_value=[]) as score):
            family.forecast(folder)
        self.assertEqual(score.call_args.args[0],rows[::-1])
        from review_inference_cache import read_publication
        self.assertEqual(read_publication(workspace/inference.FAMILY_OUTPUT)[0]['snapshot']['rows'],rows)

    def test_report_uses_only_one_generation_and_accepts_complete_legacy_triplet(self):
        import category_inference as inference
        import mlhub_release as rel
        import nightly_family_forecasts as family
        folder=Path(self.enterContext(TemporaryDirectory()))
        root=folder/'nsfw-vision'
        root.mkdir()
        models=['text-owner@1','dinov2-image@1','dinov2-fusion@1','clip-image@1','clip-per-frame@1']
        row=dict(id='old',cycle='a',evidence='b',media='c',input='i',text_input='t',fusion_input='f')
        snapshot=dict(captured='old',coverage={'waiting_for_embeddings':0},rows=[row])
        predictions=[dict(row,model=m,input='t' if m.startswith('text') else 'f' if 'fusion' in m else 'i')
                     for m in models]
        rel.save(root/'nightly-family-model-input.json',snapshot)
        rel.save(root/'nightly-family-roster.json',dict(models=models))
        rel.save(root/'nightly-family-predictions.json',predictions)
        with patch('shared_gallery_resolution.family_results',return_value=dict(summary={})) as report:
            family.report(folder)
            self.assertEqual(report.call_args.args[1:3],(snapshot,predictions))
            rel.save(root/inference.FAMILY_SOURCE,dict(snapshot,captured='changed'))
            with self.assertRaisesRegex(ValueError,'Stale legacy'):
                family.report(folder)
            output=root/inference.FAMILY_OUTPUT
            rel.save(output,dict(snapshot=snapshot,models=models,predictions=predictions))
            with self.assertRaises(ValueError):
                family.report(folder)
            self.assertEqual(report.call_count,1)

    def test_short_complete_gallery_needs_identical_single_offer_and_distinct_frames(self):
        from model_family_link import short_gallery_match
        from unittest.mock import patch
        a=dict(name='Hero 1/4',character='Hero',franchise='Story',maker='Studio',scale='1/4',
               shop_id=1,url='https://t.me/shop/1',source_photo_count=4,source_fingerprint='first',variant='')
        b=dict(a,shop_id=2,url='https://t.me/other/1',source_fingerprint='other',character='Hero / Герой')
        frames=['one','two','three','four']
        def match(other,files=frames):
            return short_gallery_match(Path('.'),[(a,dict(files=frames))],[(other,dict(files=files))])
        with patch('albums.usable',return_value=True),patch('albums.stored_fingerprint',return_value=None):
            self.assertTrue(match(b))
            self.assertFalse(match(dict(b,model_family='Another model')))
            a['height_cm']=40
            self.assertFalse(match(dict(b,height_cm=40.5)))
            self.assertFalse(match(b,frames[:3]))
            self.assertFalse(match(b,frames[:3]+['other']))
            for change in (dict(name='Hero 2'),dict(variant='Deluxe'),dict(scale='1/6'),dict(maker='Other'),
                           dict(source_photo_count=5),dict(photo_scope='shared'),dict(character='Other')):
                self.assertFalse(match(dict(b,**change)))

    def test_parallel_scales_require_complete_quotes_and_matching_height(self):
        from model_family_link import parallel_scale_quotes
        base=dict(character='Hero',maker='Studio',franchise='Story',shop_id=1,model_family='Hero',
                  date='2026-12-25',expected_by='2027-03-31',currency='RUB',status='preorder')
        first=[dict(base,url='https://t.me/shop/1',source_fingerprint='one',name='Hero '+scale,
                    scale=scale,height_cm=height,price=price,deposit=price/2,variant='Версия '+scale)
               for scale,height,price in [('1/4',40,400),('1/6',30,200)]]
        second=[dict(d,url='https://vk.ru/wall-123_11',source_fingerprint='two',
                     variant=f"Версия высотой {d['height_cm']} см") for d in first]
        current=[(d,{}) for d in first]
        self.assertEqual(len(parallel_scale_quotes(second[::-1],current)),2)
        self.assertFalse(parallel_scale_quotes(second[:1],current))
        for change in (dict(height_cm=42),dict(price=399),dict(deposit=199),dict(shop_id=2),
                       dict(variant='Версия высотой 40 см, Deluxe'),dict(date='2026-12-24')):
            self.assertFalse(parallel_scale_quotes([dict(second[0],**change),second[1]],current))

    def test_parallel_single_offer_with_translated_option_and_different_gallery(self):
        from model_family_link import product_match
        item = dict(name='Hero Sitting Pose', character='Hero', maker='Studio', franchise='Story',
                    height_cm=24, date='2026-12-25', price=100, deposit=40, currency='RUB',
                    shop_id=4, url='https://vk.ru/wall-123_11', variant='Sitting Pose')
        other = dict(item, url='https://t.me/shop/1', variant='Сидячая поза (Sitting Pose)')
        def match(candidate):
            return product_match(Path('.'), [(item, dict(files=['a']))], [(candidate, dict(files=['b']))])
        self.assertTrue(match(other))
        from model_family_link import pending_partition
        offers = [dict(item,key='left',scale='1/7'),dict(other,key='right',scale='1/7')]
        self.assertEqual(pending_partition(Path('.'), offers, {item['url']:['a'],other['url']:['b']}),
                         [['left','right']])
        for change in (dict(height_cm=27), dict(shop_id=5), dict(deposit=41), dict(variant='Стоя (Standing)'),
                       dict(variant='Сидячая поза (Sitting Pose) + бонус'), dict(name='Hero Sitting Pose Deluxe'),
                       dict(variant='С бонусом (Sitting Pose)'),dict(variant='Расширенная версия (Sitting Pose)')):
            self.assertFalse(match(dict(other, **change)))

    def test_full_paired_statues_assemble_by_role_and_reject_missing_members(self):
        from model_family_link import pending_partition
        from unittest.mock import patch
        first='https://t.me/shop/1'
        second='https://vk.ru/wall-123_11'
        base=dict(maker='Studio',franchise='Story',scale='1/6',currency='RUB',price=1500,source_photo_count=5)
        offers=[]
        for shop,url,label in [(1,first,'Парный набор'),(2,second,'Набор из двух статуй')]:
            for name,variant,price in [('Hero','',1500),('Friend','',1500),('Hero, Friend',label,3000)]:
                offers.append(dict(base,shop_id=shop,url=url,key=name+str(shop),name=name,character=name,
                                   price=price,variant=variant,source_fingerprint=url))
        files={url:list('abcde') for url in (first,second)}
        with patch('albums.usable',return_value=True),patch('albums.stored_fingerprint',return_value=None):
            self.assertEqual(pending_partition(Path('.'),offers,files),[['Hero1','Hero2'],['Friend1','Friend2'],['Hero, Friend1','Hero, Friend2']])
            self.assertFalse(pending_partition(Path('.'),offers[:-1],files))
            different=[dict(d,name='Hero Version '+('A' if d['url']==first else 'B')) if d['character']=='Hero' else d for d in offers]
            self.assertFalse(pending_partition(Path('.'),different,files))
            self.assertFalse(pending_partition(Path('.'),offers,dict(files,**{first:list('abcd')})))
            self.assertFalse(pending_partition(Path('.'),offers[:-1]+[dict(offers[-1],variant='Набор из двух статуй с бонусом')],files))
            third='https://t.me/shop/3'
            middle=[dict(d,evidence='Артикул 12345') for d in offers[3:]]
            last=[dict(d,url=third,source_fingerprint=third,key=d['key']+'c',evidence='Артикул 54321') for d in middle]
            three=dict(files,**{third:list('abcde')})
            self.assertTrue(pending_partition(Path('.'),offers[:3]+last,{first:list('abcde'),third:list('abcde')}))
            self.assertFalse(pending_partition(Path('.'),offers[:3]+middle+last,three))

    def test_bundle_wording_does_not_collapse_paid_single_options(self):
        from model_family_link import option
        self.assertEqual(option(dict(variant='Сет версий A и B')),option(dict(variant='Набор A+B')))
        self.assertNotEqual(option(dict(variant='Набор A+B')),option(dict(variant='A')))
        self.assertNotEqual(option(dict(variant='Набор A+B')),option(dict(variant='Набор A+B с бонусом')))
        self.assertEqual(option(dict(variant='Парный набор')),option(dict(variant='Набор из двух статуй')))
        self.assertNotEqual(option(dict(variant='Simple Edition',maker='Other')),option(dict(variant='Standard Version')))

    def test_combined_model_allows_one_store_to_sell_only_the_standard_option(self):
        from model_family_link import pending_partition
        first='https://t.me/shop/1'
        second='https://vk.ru/wall-123_11'
        shared=dict(maker='Studio',character='Hero',franchise='Story',model_family='Hero Wave',
                    height_cm=32,scale='1/7',date='2026-12-23',price=1200,deposit=300,currency='RUB')
        offers=[dict(shared,url=first,shop_id=1,key='a',variant='Обычная версия'),
                dict(shared,url=first,shop_id=1,key='b',variant='Deluxe Version'),
                dict(shared,url=second,shop_id=2,key='c',variant='Стандартная комплектация')]
        files={first:['a','b','c','d','e'],second:['a','b','c','d','e']}
        from unittest.mock import patch
        with patch('albums.stored_fingerprint',return_value=None):
            self.assertEqual(pending_partition(Path('.'),offers,files),[['a','c'],['b']])
            self.assertFalse(pending_partition(Path('.'),[offers[0],offers[1],dict(offers[2],scale='1/6')],files))
            self.assertFalse(pending_partition(Path('.'),[offers[0],offers[1],dict(offers[2],model_family='Hero Moon')],files))

    def test_parallel_advertisements_allow_different_photos_but_not_conflicting_skus(self):
        from model_family_link import pending_partition
        first='https://t.me/shop/1'
        second='https://vk.ru/wall-123_11'
        item=dict(maker='Studio',character='Hero',franchise='Story',model_family='Hero Wave',
                  height_cm=32,scale='1/7',date='2026-12-23',price=1200,deposit=300,currency='RUB',
                  variant='Обычная версия',shop_id=1,evidence='Артикул 12345')
        offers=[dict(item,url=first,key='a'),dict(item,url=second,key='b')]
        files={first:['a','b'],second:['c']}
        self.assertEqual(pending_partition(Path('.'),offers,files),[['a','b']])
        offers[1]['evidence']='Артикул 54321'
        self.assertFalse(pending_partition(Path('.'),offers,files))

    def test_model_group_connects_different_dates_through_a_verified_gallery(self):
        from model_family_link import pending_partition
        from unittest.mock import patch
        first='https://t.me/shop/1'
        second='https://vk.ru/wall-123_11'
        third='https://t.me/other/2'
        item=dict(maker='Studio',character='Hero',franchise='Story',model_family='Hero Wave',
                  height_cm=32,scale='1/7',date='2026-12-23',price=1200,deposit=300,currency='RUB',
                  variant='Обычная версия',shop_id=1,key='a')
        offers=[dict(item,url=first),dict(item,url=second),dict(item,url=third,shop_id=2,date='2026-12-27')]
        files={first:['a','b','c','d','e','f'],second:['x'],third:['a','b','c','d','e','f']}
        with patch('albums.stored_fingerprint',return_value=None):
            self.assertEqual(pending_partition(Path('.'),offers,files),[['a']])
            offers[2]['model_family']='Hero Eclipse'
            self.assertFalse(pending_partition(Path('.'),offers,files))

    def test_first_scan_before_batch_table_exists(self):
        data=Path(self.enterContext(TemporaryDirectory()))
        plan=dict(rows=[dict(id='first',number=1,review_ids=[1,2])])
        with closing(sqlite3.connect(data/'nsfw-retrained-audit.sqlite')) as c:
            c.execute('CREATE TABLE family_review_plan(signature,plan_json)')
            c.execute('CREATE TABLE family_review_followups(signature,plan_json)')
            c.execute('INSERT INTO family_review_plan VALUES (?,?)',(pilot_signature(plan),json.dumps(plan)))
            c.commit()
        self.assertEqual(reserved_family_reviews(data),({'first'},{1,2}))

    def test_connected_sources_are_kept_in_one_component(self):
        sources={'a':dict(reviews={1,2}),'b':dict(reviews={2,3}),
                 'c':dict(reviews={3,4}),'d':dict(reviews={5,6})}
        self.assertEqual(list(source_components(sources)),[['a','b','c'],['d']])
