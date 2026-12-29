from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
import albums
from domain import Item
import duplicate_review_live
import family_category
import nsfw_policy
import review_media
import source_alignment as a
import storage as s


class SourceAlignment(TestCase):
    def setUp(self):
        self.folder=Path(self.enterContext(TemporaryDirectory()))
        self.path=self.folder/'personal.sqlite'
        s.setup(self.path)
        tg='https://t.me/example_shop'
        vk='https://vk.ru/example_shop'
        with s.db(self.path) as c:
            c.executescript(duplicate_review_live.SCHEMA)
            shop=s.save(c,'shops',dict(name='Example',sources=[dict(url=u,role='Каталог') for u in [tg,vk]]))
            self.anchor=Item(name='Circus Girl',maker='PartyLook',character='Circus Girl',scale='1/4',
                        height_cm=25,source_url=tg,url=tg+'/42',shop_id=shop,vendor='Example',currency='RUB',
                        price=25000,date='2026-10-29',status='preorder',nsfw_status='adult',nsfw=True,
                        evidence='Поставка из Тайваня',source_photo_count=2,source_fingerprint='tg').normalized()
            s.store_item(c,self.anchor)
            s.remember(c,'nsfw:feedback:'+nsfw_policy.identity(self.anchor),dict(decision='adult'))
            def photo(color):
                fp=BytesIO()
                Image.new('RGB',(200,250),color).save(fp,format='PNG')
                return albums.cache(self.folder,fp.getvalue())
            albums.attach(c,self.anchor['lot'],[photo('red'),photo('green')])
            self.vk=Item.model_validate(dict(self.anchor,name='Circus Girl 1/4',character='Циркачка / Circus Girl',
                source_url=vk,url='https://vk.ru/wall-123_10',source_photo_count=1,source_fingerprint='vk',
                nsfw_status='review',nsfw=False)).model_dump()
            self.cn=dict(self.vk,evidence='Поставка из Китая',price=21000,deposit=10000)
            self.row=dict(key=nsfw_policy.identity(self.vk),item=self.vk,items=[self.cn,self.vk],state='pending')
            self.rid=s.save(c,'nsfw_reviews',self.row)
            s.remember(c,review_media.key(self.vk),dict(files=[photo('blue')]))
        self.enterContext(patch('mlhub_link.gate',return_value=__import__('contextlib').nullcontext()))
        self.pixel=self.enterContext(patch('source_alignment.pixel_matches',
                 return_value={self.vk['url']:[dict(tiles=20,score=.9)]}))

    def test_real_storage_and_repeat(self):
        self.assertEqual(len(a.run(self.path)['applied']),1)
        with s.db(self.path,read_only=True) as c:
            self.assertEqual(s.get(c,'nsfw_reviews',self.rid)['state'],'pending')
        result=a.run(self.path,commit=True)
        self.assertEqual(len(result['applied']),1,result)
        with s.db(self.path,read_only=True) as c:
            self.assertEqual(s.get(c,'nsfw_reviews',self.rid)['state'],'family-resolved')
            self.assertFalse(s.meta(c,'nsfw:feedback:'+self.row['key']))
            self.assertTrue(family_category.confirmed_owner(c,result['applied'][0]['family']))
            entries=list(c.execute('SELECT edition,value,files FROM listings JOIN albums USING(lot)'))
            self.assertEqual(len(entries),3)
            self.assertEqual(len({r['edition'] for r in entries}),1)
            self.assertEqual(sorted(len(a.json.loads(r['files'])) for r in entries),[1,1,2])
            self.assertEqual({a.quote(a.json.loads(r['value'])) for r in entries},{a.quote(self.vk),a.quote(self.cn)})
        self.assertEqual(a.run(self.path,commit=True)['applied'],[])

    def test_labels_and_routes(self):
        self.assertTrue(a.compatible(dict(self.anchor,name='Circus Shoujo',maker='Party Look'),self.anchor))
        self.assertTrue(a.parallel([self.cn,self.vk],[self.anchor]))
        for edit in [dict(maker='Another'),dict(name='Circus Girl Deluxe 1/4'),dict(variant='B'),
                     dict(scale='1/6'),dict(price=26000),dict(currency='JPY'),dict(deposit=12000),
                     dict(evidence=''),dict(shop_id=3),dict(height_cm=28),dict(date='2026-10-30')]:
            self.assertIsNone(a.parallel([dict(self.vk,**edit)],[self.anchor]),edit)
        self.assertIsNone(a.parallel([self.vk,self.vk],[self.anchor]))
        self.assertIsNone(a.parallel([self.vk],[self.anchor,self.anchor]))

    def test_missing_anchor_option(self):
        another=dict(self.anchor,name='Other')
        self.assertIsNone(a.parallel([self.vk],[self.anchor,another]))
        self.assertEqual([i for _,i in a.parallel([dict(self.vk,name='Other'),self.vk],[self.anchor,another])],[1,0])

    def test_one_character_is_not_the_same_pair(self):
        x=dict(self.vk,name='Pair',variant='Парный набор',character='Аска / Asuka и Рей / Rei')
        y=dict(x,character='Мари / Mari и Рей / Rei')
        self.assertFalse(a.compatible(x,y))

    def test_distinct_products_do_not_become_shipping_options(self):
        for edit in [dict(evidence='Из Китая, дополнительная голова'),dict(production='replica'),
                     dict(evidence='Из Китая, SKU 76543'),dict(deposit=24000)]:
            self.assertIsNone(a.parallel([dict(self.cn,**edit),self.vk],[self.anchor]))
        self.assertIsNone(a.parallel([dict(self.vk,evidence='Из Тайваня, SKU 1234')],
                                     [dict(self.anchor,evidence='Из Тайваня, SKU 5678')]))

    def test_prior_separation_and_photo_assignment(self):
        with s.db(self.path) as c:
            s.remember(c,'owner-separated-families:test',dict(families=[
                Item.model_validate(self.vk).normalized()['key'],self.anchor['key']]))
        self.assertFalse(a.run(self.path,commit=True)['applied'])
        with s.db(self.path) as c:
            c.execute("DELETE FROM metadata WHERE key='owner-separated-families:test'")
            s.remember(c,'photo-assignment:'+self.anchor['lot'],['manual'])
        self.assertFalse(a.run(self.path,commit=True)['applied'])

    def test_activation_and_archive_proof(self):
        self.assertFalse(a.run(self.path,commit=True,after_id=self.rid)['applied'])
        with patch('source_alignment.reservations',return_value=({self.rid},set())):
            previous=a.run(self.path,archive=True)
        with self.assertRaisesRegex(ValueError,'reviewed snapshot'):
            a.run(self.path,archive=True,commit=True,expected=previous['signature'])
        with s.db(self.path,read_only=True) as c:
            self.assertEqual(s.get(c,'nsfw_reviews',self.rid)['state'],'pending')

    def test_veto_and_wrong_image(self):
        self.pixel.return_value={}
        self.assertFalse(a.run(self.path,commit=True)['applied'])
        self.pixel.assert_called_once()
        self.pixel.reset_mock()
        with s.db(self.path) as c:s.remember(c,'nsfw:veto:'+self.row['key'],'excluded')
        self.assertFalse(a.run(self.path,commit=True)['applied'])
        self.pixel.assert_not_called()

    def test_archive_scale_bijection_and_shipping(self):
        from catalog_crop_audit import mapping
        x=dict(self.vk,franchise='Story',height_cm=36,variant='1/4, 36 см')
        y=dict(x,scale='1/6',name='Circus Girl 1/6',height_cm=24,variant='1/6, 24 см',price=12000)
        a1=dict(self.anchor,franchise='Story',height_cm=36,variant='1/4')
        a2=dict(a1,scale='1/6',height_cm=24,variant='1/6',price=12000)
        self.assertEqual(mapping([x,y],[a2,a1]),[(0,1),(1,0)])
        for edit in [dict(price=12500),dict(variant='1/6, 25 см'),dict(variant='1/6 с бонусом'),
                     dict(evidence='Из Китая'),dict(scale='1/4'),dict(deposit=8000)]:
            self.assertFalse(mapping([x,dict(y,**edit)],[a2,a1]))
        self.assertFalse(mapping([x],[a1,a2]))
        self.assertFalse(mapping([dict(x,evidence='')],[a1]))
        self.assertTrue(mapping([dict(x,evidence='',nsfw=True,nsfw_status='adult')],[a1]))

    def test_pixel_cache_does_not_bypass_new_decision(self):
        cache={}
        self.assertTrue(a.run(self.path,cache=cache)['applied'])
        with patch('source_alignment.reservations',return_value=({self.rid},set())):
            self.assertFalse(a.run(self.path,cache=cache,commit=True)['applied'])
        self.pixel.assert_called_once()

    def test_busy_review(self):
        with patch('source_alignment.reservations',return_value=({self.rid},set())):
            self.assertFalse(a.run(self.path,commit=True)['applied'])
        with s.db(self.path,read_only=True) as c:
            self.assertEqual(s.get(c,'nsfw_reviews',self.rid)['state'],'pending')

    def test_data_changed_while_scoring(self):
        def change(*args):
            with s.db(self.path) as c:s.remember(c,'nsfw:veto:'+self.row['key'],'excluded')
            return {self.vk['url']:[dict(tiles=20)]}
        self.pixel.side_effect=change
        with self.assertRaisesRegex(ValueError,'changed'):a.run(self.path,commit=True)
        with s.db(self.path,read_only=True) as c:self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)

    def test_rollback_after_failed_gallery_validation(self):
        with patch('family_category.confirmed_owner',return_value={}):
            self.assertFalse(a.run(self.path,commit=True)['applied'])
        with s.db(self.path,read_only=True) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
            self.assertEqual(s.get(c,'nsfw_reviews',self.rid)['state'],'pending')
