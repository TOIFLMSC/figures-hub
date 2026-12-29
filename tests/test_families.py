"""Family identities and grouped notification acceptance scenarios. No external I/O."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from datetime import timedelta
import os
import families
import notifications
import storage as s
import worker
from domain import Settings, now, MOSCOW
from datetime import datetime


class FamilyTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
        s.setup(self.path)
        self.enterContext(patch.dict(os.environ,FIGURES_HUB_ALERTS='1'))
        self.enterContext(patch.object(worker.tg,'_bot',return_value=('test','-10012345')))
        self.send=self.enterContext(patch.object(worker.tg,'send',side_effect=[101,102,103,104,105,106]))
        self.real_media=notifications._media
        self.media=self.enterContext(patch.object(notifications,'_media',side_effect=lambda path,d,source:[b'photo-'+str(d['price']).encode()]))
        with s.db(self.path) as c:
            s.remember(c,'notifications:settings',dict(delivery_interval=0,coalesce_seconds=0))
            q=dict(Settings(query='Aragorn',kind='Персонаж',notify=True).model_dump(),revision='q')
            self.qid=s.save(c,'interests',q)
            self.shops=[]
            for i in range(1,4):
                self.shops.append(s.save(c,'shops',dict(name=f'Shop {i}',sources=[dict(url=f'https://shop{i}.example',role='Все товары')])))

    def item(self,version,shop=1,price=20000,*,number=None,name=None,**kw):
        obj=dict(name=name or f'Aragorn от Forest Studio Версия {version}',maker='Forest Studio',character='Aragorn',franchise='Lord of the Rings',
                 variant='Версия '+version,scale='1/6',height_cm=32,shop_id=self.shops[shop-1],vendor=f'Shop {shop}',source_url=f'https://shop{shop}.example',
                 url=f'https://shop{shop}.example/{number or version.replace("+","plus")}',price=price,currency='RUB',fee=0,shipping=1200,
                 status='preorder',condition='new',date=now()[:10])
        obj.update(kw)
        return obj

    def ingest(self,*items,**kwargs):
        with s.db(self.path) as c:
            q=s.get(c,'interests',self.qid)
            return s.transfer(c,'interests',q,items,live=True,**kwargs)[0]

    def test_verified_separation_survives_redirect_and_reassignment(self):
        first,second=self.ingest(self.item('A'),self.item('B',maker='Other Studio'))
        with s.db(self.path) as c:
            left=families.membership(c,first['key'])['family']
            right=families.membership(c,second['key'])['family']
            self.assertNotEqual(left,right)
            s.remember(c,'verified-separated-families:test',dict(families=[left,right]))
            with self.assertRaises(ValueError):
                families.move(c,first['key'],right)
            target=families.move(c,first['key'])
            with self.assertRaises(ValueError):
                families.move(c,second['key'],target)
            signature=families.descriptor(first)[0]
            c.execute('UPDATE family_aliases SET family=? WHERE signature=?',(right,signature))
            c.execute('UPDATE family_members SET manual=0 WHERE edition=?',(first['key'],))
            self.assertEqual(families.assign(c,first)['family'],target)

    def test_separation_refuses_partial_offer_move_before_writing(self):
        first,second=self.ingest(self.item('A'),self.item('B',maker='Other Studio'))
        with s.db(self.path) as c:
            left=families.membership(c,first['key'])['family']
            right=families.membership(c,second['key'])['family']
            s.remember(c,'verified-separated-families:test',dict(families=[left,right]))
            s.store_item(c,dict(first,lot='second-offer',url='https://shop.example/other'))
            with self.assertRaises(ValueError):
                s.move_listing(c,first['lot'],second['key'])
            self.assertEqual(c.execute('SELECT count(*) FROM listings WHERE edition=?',(first['key'],)).fetchone()[0],2)

    def test_six_separate_urls_two_sellers_same_variant(self):
        items=[self.item(v,price=20000+i*1000) for i,v in enumerate(('А','А+','В','В+','С','С+'))]
        items.append(self.item('A+',shop=2,price=19000,name='Aragorn — Forest Studio Version A+',variant='Version A+'))
        self.ingest(*items)
        with s.db(self.path) as c:
            rows=s.library(c)
            self.assertEqual(len({g['family_id'] for g in rows}),1)
            self.assertEqual(len({g['variant_id'] for g in rows}),6)
            self.assertEqual(len([d for g in rows for d in g['offers']]),7)
            self.assertEqual(sum(1 for g in rows for d in g['offers'] if families.option(d)=='code::a+'),2)
            self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0],7)
        s.setup(self.path)
        worker.deliver(self.path)
        worker.deliver(self.path)
        self.assertEqual(len([call for call in self.send.call_args_list if not call.kwargs.get('reply_to')]),1)
        self.assertIn('Карточка Figures Hub',self.send.call_args_list[0].args[0])
        self.assertIn('19 000',self.send.call_args_list[0].args[0])
        self.assertEqual(len(self.send.call_args_list[0].args[1]),7)
        self.send.assert_called_once()
        self.assertLessEqual(len(self.send.call_args.args[0].encode('utf-16-le')),2048)

    def test_named_options_merge_and_keep_existing_roots(self):
        versions=['Обычная версия','Версия 18+','Набор из двух версий']
        items=[self.item(str(i),name='Aragorn от Forest Studio '+label,variant=label,price=20000+i*500)
               for i,label in enumerate(versions)]
        # Simulate the old implementation and three already delivered roots.
        with patch.object(families,'_NAMED_SUFFIX',__import__('re').compile(r'(?!)')):
            self.ingest(*items)
            for _ in items:
                worker.deliver(self.path)
        self.assertEqual(self.send.call_count,3)
        with s.db(self.path) as c:
            c.execute("DELETE FROM metadata WHERE key='family-schema-v3'")
            old={g['family_id'] for g in s.library(c)}
        self.assertEqual(len(old),3)
        s.setup(self.path)
        with s.db(self.path) as c:
            groups=s.library(c)
            family=groups[0]['family_id']
            self.assertEqual({g['family_id'] for g in groups},{family})
            self.assertEqual(len({g['variant_id'] for g in groups}),3)
            self.assertTrue(all(families.resolve(c,k)==family for k in old))
            dest=notifications.destination_key(worker.tg._bot())
            self.assertEqual(notifications.current_root(c,dest,family)['message_id'],101)
            self.assertEqual(len(notifications.sent_rows(c,dest,family)),3)
        self.ingest(self.item('0',shop=2,name='Aragorn Forest Studio Standard Version',variant='Standard Version',price=18000))
        worker.deliver(self.path)
        self.assertEqual(self.send.call_args.kwargs['reply_to'],101)
        with s.db(self.path) as c:
            self.assertEqual(len({g['variant_id'] for g in s.library(c)}),3)

    def test_one_album_with_distinct_photos_and_site_link(self):
        import albums
        from io import BytesIO
        from PIL import Image,ImageDraw
        def picture(index,size,quality):
            canvas=Image.new('RGB',(200,200),'white')
            draw=ImageDraw.Draw(canvas)
            draw.rectangle((index*14,20,index*14+12,180),fill='black')
            canvas=canvas.resize((size,size))
            out=BytesIO()
            canvas.save(out,'JPEG',quality=quality)
            return out.getvalue()
        originals=[picture(i,200,95) for i in range(12)]
        duplicate=picture(0,320,80)
        data=[originals[0],duplicate,*originals[1:],originals[0]]
        self.assertEqual(len(albums.unique_photos(data)),12)
        self.media.side_effect=None
        self.media.return_value=data
        self.ingest(self.item('A'))
        worker.deliver(self.path)
        self.send.assert_called_once()
        caption,photos=self.send.call_args.args
        self.assertEqual(len(photos),10)
        self.assertIn('Больше фото на сайте · 12',caption)
        self.assertIn('https://shop1.example/A',caption)
        self.assertIn('Карточка Figures Hub',caption)
        self.assertLessEqual(len(caption.encode('utf-16-le')),2048)

    def test_seller_reply_replay_new_variant_hold(self):
        self.ingest(self.item('A'))
        worker.deliver(self.path)
        self.ingest(self.item('A',2,price=17000))
        with s.db(self.path) as c:
            s.remember(c,'notifications:hold',True)
        worker.deliver(self.path)
        self.assertEqual(self.send.call_count,1)
        s.setup(self.path)
        with s.db(self.path) as c:
            s.remember(c,'notifications:hold',False)
        worker.deliver(self.path)
        self.assertEqual(self.send.call_args.kwargs['reply_to'],101)
        self.assertIn('Новый лучший итог',self.send.call_args.args[0])
        self.ingest(self.item('A',2,price=17000,number='duplicate'))
        worker.deliver(self.path)
        self.assertEqual(self.send.call_count,2)
        self.ingest(self.item('B',1,price=25000))
        worker.deliver(self.path)
        self.assertEqual(self.send.call_count,3)
        self.assertEqual(self.send.call_args.kwargs['reply_to'],101)
        self.assertTrue(self.send.call_args.args[1])

    def test_unknown_root_blocks_next_send(self):
        self.send.side_effect=worker.tg.TelegramError('uncertain',uncertain=True)
        self.ingest(self.item('A'))
        worker.deliver(self.path)
        s.setup(self.path)
        self.ingest(self.item('A',2,price=18000))
        worker.deliver(self.path)
        self.send.assert_called_once()
        with s.db(self.path) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE status='Нужна привязка'").fetchone()[0],1)

    def test_legacy_mapping_before_reply(self):
        self.ingest(self.item('A'))
        with s.db(self.path) as c:
            c.execute("UPDATE notices SET status='Отправлено'")
        self.ingest(self.item('A',2,price=18000))
        worker.deliver(self.path)
        self.send.assert_not_called()
        with patch.object(worker.tg,'notification_history',return_value=[dict(id=44,date=now(),urls=[self.item('A')['url']])]):
            self.assertEqual(notifications.reconcile(self.path)['families'],1)
        worker.deliver(self.path)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.kwargs['reply_to'],44)

    def test_distinct_sculpture_and_manual_split(self):
        self.ingest(self.item('A'),self.item('B'),self.item('A',shop=2,name='Aragorn on throne Forest Studio Version A',price=30000))
        with s.db(self.path) as c:
            groups=s.library(c)
            self.assertEqual(len({g['family_id'] for g in groups}),2)
            first=next(g for g in groups if g['offers'][0]['price']==20000 and g['offers'][0]['vendor']=='Shop 1')
            old=first['family_id']
            lot=first['offers'][0]['lot']
            s.remember(c,'test:lot',lot)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(first['key'],))
            new=families.move(c,first['key'])
            self.assertNotEqual(old,new)
            self.assertEqual(c.execute('SELECT count(*) FROM price_events WHERE lot=?',(lot,)).fetchone()[0],1)
            self.assertEqual(c.execute('SELECT favorite FROM editions WHERE key=?',(first['key'],)).fetchone()[0],1)
        self.ingest(self.item('A',price=21000))
        with s.db(self.path) as c:
            self.assertEqual(families.membership(c,first['key'])['family'],new)

    def test_daily_history_no_initial_spam(self):
        older=(datetime.now(MOSCOW)-timedelta(days=10)).date().isoformat()
        self.ingest(self.item('A',date=older),fresh_only=True)
        worker.deliver(self.path)
        self.send.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE status='Ожидает'").fetchone()[0],0)


    def test_token_rotation_and_interrupted_reply(self):
        self.ingest(self.item('A'))
        worker.deliver(self.path)
        with patch.object(worker.tg,'_bot',return_value=('rotated','-10012345')):
            self.ingest(self.item('B',2,price=19000))
            with patch.object(worker.tg,'send',side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    worker.deliver(self.path)
            s.setup(self.path)
            with s.db(self.path) as c:
                q=dict(Settings(query='Aragorn',kind='Тема',notify=True).model_dump(),revision='q2')
                q['id']=s.save(c,'interests',q)
                s.transfer(c,'interests',q,[self.item('B',2,price=19000)],live=True)
            worker.deliver(self.path)
        self.send.assert_called_once()

    def test_baseline_catalog_two_interests(self):
        old=self.item('A',_catalog=True)
        self.ingest(old,fresh_only=True)
        with s.db(self.path) as c:
            q=dict(Settings(query='Aragorn',kind='Тема',notify=True).model_dump(),revision='q2')
            q['id']=s.save(c,'interests',q)
            s.transfer(c,'interests',q,[old],live=True,fresh_only=True)
        worker.deliver(self.path)
        self.send.assert_not_called()

    def test_conflicting_qualifiers_same_letter(self):
        self.ingest(self.item('A',name='Aragorn Version A (red)',variant='Version A (red)',model_family='Aragorn'),
                    self.item('A',name='Aragorn Version A (blue)',variant='Version A (blue)',model_family='Aragorn',number='blue'))
        with s.db(self.path) as c:
            rows=s.library(c)
            self.assertEqual(len({r['family_id'] for r in rows}),1)
            self.assertEqual(len({r['variant_id'] for r in rows}),2)

    def test_gallery_uses_originals_and_ignores_related_products(self):
        from catalog_bridge import gallery_urls
        html='<div data-slider="product-with-thumbs" data-gallery><a href="/upload/iblock/aaa/a.jpg"><img src="/upload/resize_cache/iblock/aaa/64/a.jpg"></a><a href="/upload/iblock/bbb/b.webp"></a><div data-slider="product-thumbs"><a href="/upload/iblock/ccc/other.jpg"><img itemprop="image" src="/upload/iblock/ccc/other.jpg">'
        self.assertEqual(gallery_urls(html,{'image':'https://yumegram.ru/upload/resize_cache/iblock/aaa/64/a.jpg'}),
                         ['https://yumegram.ru/upload/iblock/aaa/a.jpg','https://yumegram.ru/upload/iblock/bbb/b.webp'])


    def test_single_catalog_slider_with_placeholder_cover(self):
        from catalog_bridge import gallery_urls
        html='<div class="product__aside-picture product-picture"><div data-slider="product" data-gallery><div class="swiper-wrapper"><div class="swiper-slide"><a href="/local/no_image.svg"></a></div><div class="swiper-slide"><a href="/upload/iblock/aa/a.webp"></a></div></div></div></div><a href="/upload/iblock/bb/recommended.webp"></a>'
        self.assertEqual(gallery_urls(html,{'image':'/local/no_image.svg'}),['https://yumegram.ru/upload/iblock/aa/a.webp'])

    def test_duplicate_urls_do_not_block_album_completeness(self):
        import albums
        from io import BytesIO
        from PIL import Image
        out=BytesIO()
        Image.new('RGB',(100,100),'blue').save(out,'PNG')
        raw=out.getvalue()
        name=albums.cache(self.path.parent,raw)
        urls=['https://shop1.example/a.png','https://shop1.example/b.png']
        item=self.ingest(self.item('A',gallery_urls=urls,source_photo_count=2,gallery_cache={u:name for u in urls}))[0]
        with s.db(self.path) as c:
            albums.attach(c,item['lot'],[name])
        data=self.real_media(self.path,item,'https://shop1.example')
        self.assertEqual(len(data),2)
        self.assertEqual(len(albums.unique_photos(data)),1)

    def test_caption_fits_even_with_very_long_seller_url(self):
        self.ingest(self.item('A'))
        with s.db(self.path) as c:
            g=s.library(c)[0]
            d=g['offers'][0]
            d['url']='https://shop1.example/'+('a'*1500)
            m=families.membership(c,d['key'])
            text=notifications._message(m['family'],[(None,d,m,None,None)],None,{},12)
        self.assertLessEqual(len(text.encode('utf-16-le')),2048)
        self.assertIn('Больше фото на сайте',text)
        self.assertIn('Карточка Figures Hub',text)

    def test_source_album_remote_assignment_and_preserved_cover(self):
        row=self.ingest(self.item('A',image='https://shop1.example/cover.jpg',gallery_urls=['https://shop1.example/one.jpg','https://shop1.example/two.jpg'],photo_scope='shared'))[0]
        self.ingest(self.item('A',photo_scope='shared'))
        with s.db(self.path) as c:
            d=s.library(c)[0]['offers'][0]
            self.assertEqual(d['image'],'https://shop1.example/cover.jpg')
            self.assertIn('album_version',d)
            s.assign_photos(c,row['lot'],d['album_version'],[2])
            assigned=s.library(c)[0]['offers'][0]
            self.assertEqual(assigned['photo_scope'],'assigned')
            self.assertEqual(assigned['photos'],['https://shop1.example/two.jpg'])
            self.assertEqual(len(assigned['shared_photos']),2)

    def test_catalog_transport_cache_and_photo_format(self):
        import io
        from PIL import Image
        import albums,catalog_bridge,public_media
        out=io.BytesIO()
        Image.new('RGBA',(60,100),'white').save(out,'WEBP')
        raw=out.getvalue()
        urls=['https://yumegram.ru/upload/one.webp','https://yumegram.ru/upload/two.webp']
        with patch.object(public_media,'fetch',return_value=raw) as fetch:
            first,originals=catalog_bridge.delivery_photos(self.path,urls)
            second,_=catalog_bridge.delivery_photos(self.path,urls)
            self.assertEqual(fetch.call_count,2)
            self.assertEqual(first,second)
            self.assertEqual(len(first),2)
            self.assertEqual(len(originals),2)
            self.assertTrue(all(x.startswith(b'\xff\xd8\xff') for x in first))
            self.assertTrue(all(albums.cached(self.path.parent,n)==raw for n in originals))
        long=io.BytesIO()
        Image.new('RGB',(100,2500),'blue').save(long,'PNG')
        encoded=albums.telegram_photo(long.getvalue())
        with Image.open(io.BytesIO(encoded)) as photo:
            self.assertLessEqual(max(photo.size)/min(photo.size),20)
            self.assertLessEqual(sum(photo.size),10000)

    def test_public_media_does_not_use_recommended_products(self):
        import public_media
        html='<meta property="og:image" content="https://static.mercdn.net/item/detail/orig/photos/m123_1.jpg?1"><img src="https://static.mercdn.net/item/detail/orig/photos/m456_1.jpg">'
        self.assertEqual(public_media.product_images('https://jp.mercari.com/item/m123',html),['https://static.mercdn.net/item/detail/orig/photos/m123_1.jpg?1'])
