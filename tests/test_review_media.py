from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

from PIL import Image
import albums
from domain import Item,Settings,digest
from duplicate_review_queue import category_media,gallery,strip_promotional_galleries
import duplicate_review_queue as queue
import nsfw_policy
from promotion_ocr import advertising_reason
import review_media
import storage as s


class PendingReviewMediaTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite';s.setup(self.path)
        self.source='https://t.me/example_shop';self.url=self.source+'/42';self.fingerprint=digest('source publication')
        self.offer=Item(name='Figure A',character='A',franchise='Story',maker='Studio',vendor='Shop',url=self.url,
                        source_url=self.source,source_fingerprint=self.fingerprint,source_photo_count=1,nsfw_status='review').model_dump()
        self.review=dict(key=nsfw_policy.identity(self.offer),state='pending',item=self.offer,items=[self.offer])
        with s.db(self.path) as c:
            s.save(c,'shops',dict(name='Shop',sources=[dict(url=self.source,role='Все товары')]))
            s.save(c,'interests',dict(Settings(query='NSFW',kind='NSFW').model_dump(),revision='r'))
            self.review['id']=s.save(c,nsfw_policy.REVIEW_KIND,self.review)
        buffer=BytesIO();Image.new('RGB',(32,32),'red').save(buffer,'PNG');self.blob=buffer.getvalue()

    def test_gallery_index_preserves_local_changes_and_source_evidence(self):
        from nsfw_visual_learning import model_rows
        def store(image,format):
            data=BytesIO()
            image.save(data,format=format)
            return albums.cache(self.path.parent,data.getvalue())
        base=Image.new('RGB',(256,256),(70,90,140))
        changed=base.copy()
        changed.paste((180,180,180),(70,70,77,77))
        first=store(base,'PNG')
        repeat=store(base,'JPEG')
        other=store(changed,'PNG')
        names=[first,repeat,other]
        self.assertTrue(albums.same_fingerprint(albums.stored_fingerprint(self.path.parent,first),
                                                albums.stored_fingerprint(self.path.parent,other)))
        row=dict(files=names,media='original',input='proof')
        result=model_rows(self.path.parent,[row],build=True)[0]
        self.assertEqual(result['files'],[first,other])
        self.assertEqual(row['files'],names)
        self.assertEqual(result['media'],row['media'])
        self.assertEqual(result['input'],row['input'])
        card=gallery(['media/'+name for name in names])
        projected=queue.distinct_galleries(card+card,self.path.parent)
        self.assertEqual(projected.count('data-img='),4)
        self.assertNotIn(repeat,projected)
        self.assertIn(other,projected)
        self.assertEqual(len(albums.unique_photos([albums.cached(self.path.parent,n) for n in names])),2)

    def test_pending_card_waits_for_product_media_and_returns_when_downloaded(self):
        manifest={'cases':queue.current_sections(self.path,{'cases':[]},{})}
        self.assertEqual(len(manifest['cases']),1)
        empty=manifest['cases'][0]
        with s.db(self.path) as c:
            self.assertIn(empty['id'],queue.archived_cases(c,manifest['cases']))
            self.assertEqual(s.get(c,nsfw_policy.REVIEW_KIND,self.review['id'])['state'],'pending')
            name=albums.cache(self.path.parent,self.blob)
            s.remember(c,review_media.key(self.offer),dict(files=[name]))
        filled=queue.current_sections(self.path,manifest,{})
        self.assertEqual(len(filled),1)
        self.assertNotEqual(filled[0]['id'],empty['id'])
        with s.db(self.path) as c:
            archived=queue.archived_cases(c,[*manifest['cases'],*filled])
            self.assertIn(empty['id'],archived)
            self.assertNotIn(filled[0]['id'],archived)

    def test_repost_category_keeps_photo_gate_without_category_interest(self):
        with s.db(self.path) as c:
            interest=s.rows(c,'interests')[0]
            s.save(c,'interests',dict(interest,paused=True))
        self.assertEqual(queue.current_sections(self.path,{'cases':[]},{}),[])
        with patch('reposts.priority_urls',return_value={self.url}):
            cases=queue.current_sections(self.path,{'cases':[]},{})
            with s.db(self.path) as c:
                self.assertEqual(queue.archived_cases(c,cases),{cases[0]['id']})
                name=albums.cache(self.path.parent,self.blob)
                s.remember(c,review_media.key(self.offer),dict(files=[name]))
            ready=queue.current_sections(self.path,{'cases':cases},{})
            with s.db(self.path) as c:
                self.assertEqual(queue.archived_cases(c,ready),set())
                self.assertEqual(queue.ReviewPriorities(c).case(ready[0]),0)
        with s.db(self.path) as c:
            self.assertEqual(queue.archived_cases(c,ready),{ready[0]['id']})

    def test_accepted_telegram_offer_reuses_verified_review_cache(self):
        name=albums.cache(self.path.parent,self.blob)
        with s.db(self.path) as c:
            item=Item(**self.offer).normalized();s.store_item(c,item)
            s.remember(c,review_media.key(self.offer),dict(files=[name]))
        with patch.object(review_media.tg,'album') as fetch:
            self.assertTrue(albums.process(self.path));fetch.assert_not_called()
        self.assertEqual(albums.for_delivery(self.path,item['lot']),[self.blob])
        with s.db(self.path) as c:
            row=c.execute('SELECT retry FROM albums WHERE lot=?',(item['lot'],)).fetchone()
            self.assertIsNone(row['retry'])

    def test_split_offer_reuses_only_compatible_sibling_album(self):
        name=albums.cache(self.path.parent,self.blob)
        with s.db(self.path) as c:
            sibling=Item(**{**self.offer,'name':'Figure A Standard','variant':'A','photo_scope':'shared'}).normalized();s.store_item(c,sibling)
            albums.attach(c,sibling['lot'],[name])
            shared=Item(**{**self.offer,'name':'Figure A Deluxe','variant':'B','photo_scope':'shared'}).normalized();s.store_item(c,shared)
            unrelated=Item(**{**self.offer,'name':'Unrelated','character':'Other','variant':'C','photo_scope':''}).normalized();s.store_item(c,unrelated)
            edited=Item(**{**self.offer,'name':'Figure A Limited','variant':'D','photo_scope':'shared','source_fingerprint':digest('edited')}).normalized();s.store_item(c,edited)
            self.assertIsNone(review_media.listing_cache_candidate(c,unrelated['lot']))
            self.assertIsNone(review_media.listing_cache_candidate(c,edited['lot']))
        result=review_media.reuse_listing_cache(self.path,shared['lot'])
        self.assertEqual(result,dict(copied=1,complete=True))
        self.assertEqual(albums.for_delivery(self.path,shared['lot']),[self.blob])

    def test_promotional_banner_is_removed_from_product_gallery(self):
        def frame(header,body):
            picture=Image.new('RGB',(100,100),body);picture.paste(header,(0,0,100,36))
            result=BytesIO();picture.save(result,'PNG');return result.getvalue()
        folder=self.path.parent
        advertisement=albums.cache(folder,frame('red','white'))
        albums.register_promotion_template(folder,advertisement)
        new_price=albums.cache(folder,frame('red','gold'))
        figure_blob=frame('green','black');figure=albums.cache(folder,figure_blob)
        self.assertEqual(albums.promotional_frames(folder),{advertisement,new_price})
        with s.db(self.path) as c:
            s.remember(c,review_media.key(self.offer),dict(files=[advertisement,figure,new_price]))
            paths,_,_=category_media(c,self.review,folder)
            self.assertEqual(paths,['media/'+figure])
            product=dict(self.offer,photo_scope='',gallery_urls=['https://example.com/banner','https://example.com/figure'],
                         gallery_cache={'https://example.com/banner':advertisement,'https://example.com/figure':figure},image='https://example.com/banner')
            s.annotate_gallery_media(c,product,folder)
            self.assertEqual(product['gallery_urls'],['https://example.com/figure'])
            self.assertFalse(product['image'])
            stored=Item(**self.offer).normalized();s.store_item(c,stored)
            albums.attach(c,stored['lot'],[advertisement,figure,new_price])
        self.assertEqual(albums.for_delivery(self.path,stored['lot']),[figure_blob])
        old=gallery(['media/'+advertisement,'media/'+figure,'media/'+new_price])
        self.assertEqual(strip_promotional_galleries(old,albums.promotional_frames(folder)),gallery(['media/'+figure]))

    def test_ocr_distinguishes_commercial_artwork_from_product_information(self):
        def line(text,width,height,area):return dict(text=text,width=width,height=height,area=area)
        self.assertTrue(advertising_reason([line('ОТ ПРОИЗВОДИТЕЛЯ',.60,.05,.03),line('5 900',.48,.13,.053),
                                          line('7 000',.48,.13,.052),line('СПЕЦЦЕНА',.96,.24,.23)]))
        self.assertTrue(advertising_reason([line('В ОДНОМ ПОСТЕ',.4,.08,.03),line('АКТУАЛЬНАЯ ПОДБОРКА',.7,.04,.03),
                                          line('ВЫГОДНОЙ ЦЕНЕ',.4,.1,.04)]))
        self.assertFalse(advertising_reason([line('Фигурка 1/8',.5,.04,.02),line('Высота 24 см',.5,.03,.02)]))
        self.assertFalse(advertising_reason([line('СКИДКА',.15,.03,.004),line('5 900 ₽',.2,.03,.004)]))

    def test_pending_source_is_cached_locally_without_creating_offer(self):
        with patch.object(review_media.tg,'album',return_value=[self.blob]) as fetched:
            self.assertTrue(review_media.process(self.path,'telegram'))
            fetched.assert_called_once_with(self.source,42,expected_fingerprint=self.fingerprint)
            self.assertFalse(review_media.process(self.path,'telegram'))
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],0)
            paths,shared,_=category_media(c,self.review,self.path.parent)
            self.assertEqual(len(paths),1);self.assertTrue(shared)
            changed=dict(self.offer,source_fingerprint=digest('edited'))
            self.assertEqual(review_media.cached_files(c,changed),[])

    def test_unrelated_album_skipped_before_download(self):
        with s.db(self.path) as c:
            for i,character in enumerate(('A','B','C')):
                item=dict(self.offer,character=character,name='Figure '+character,photo_scope='shared',price=1200,
                          franchise='Work '+character,maker='Studio '+character,
                          image='https://img.example/'+character,source_photo_count=3)
                s.save(c,nsfw_policy.REVIEW_KIND,dict(id=self.review['id'] if not i else 0,
                    key=nsfw_policy.identity(item),state='pending',item=item,items=[item]))
            self.assertIsNone(review_media.next_offer(c,self.path.parent,'telegram'))

    def test_cached_original_album_reused_only_for_exact_source(self):
        with s.db(self.path) as c:
            other=Item(**{**self.offer,'name':'Another figure','character':'B','nsfw_status':''}).normalized()
            s.store_item(c,other)
            name=albums.cache(self.path.parent,self.blob);albums.attach(c,other['lot'],[name])
            paths,shared,_=category_media(c,self.review,self.path.parent)
            self.assertEqual(paths,['media/'+name]);self.assertTrue(shared)
            changed=dict(self.offer,source_fingerprint=digest('new revision'))
            review=dict(self.review,item=changed,items=[changed])
            self.assertEqual(category_media(c,review,self.path.parent)[0],[])
        with patch.object(review_media.tg,'album') as fetched:
            self.assertFalse(review_media.process(self.path,'telegram'));fetched.assert_not_called()

    def test_accepted_vk_gallery_retries_without_creating_another_listing(self):
        source='https://vk.ru/example_shop';url='https://vk.ru/wall-123_42';photo='https://sun1.userapi.com/image.jpg'
        with s.db(self.path) as c:
            s.save(c,'shops',dict(name='VK shop',sources=[dict(url=source,role='Все товары')]))
            offer=Item(**{**self.offer,'url':url,'source_url':source,'gallery_urls':[photo],'nsfw_status':''}).normalized()
            s.store_item(c,offer)
            c.execute('UPDATE editions SET manual=1 WHERE key=?',(offer['key'],))
        with patch.object(review_media.vk_bridge,'album',return_value=[self.blob]) as fetched:
            self.assertTrue(review_media.process_listing_vk(self.path));fetched.assert_called_once_with({'images':[photo]})
            self.assertFalse(review_media.process_listing_vk(self.path))
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
        self.assertEqual(len(albums.for_delivery(self.path,offer['lot'])),1)
        with s.db(self.path) as c:
            name=json.loads(c.execute('SELECT files FROM albums WHERE lot=?',(offer['lot'],)).fetchone()[0])[0]
        (self.path.parent/'media'/name).write_bytes(b'corrupted')
        self.assertFalse(albums.usable(self.path.parent,name))
        with s.db(self.path) as c:s.remember(c,review_media.key(offer),dict(files=[name],retry=0))
        with patch.object(review_media.vk_bridge,'album',return_value=[self.blob]):self.assertTrue(review_media.process_listing_vk(self.path))
        self.assertTrue(albums.usable(self.path.parent,name))
