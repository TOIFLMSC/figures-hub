from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from domain import Item, Settings, now
import local_extract
import nsfw_policy
import sale_policy
import storage


class SalePolicyTests(TestCase):
    def test_rebuild_skips_extraction_but_preserves_protected_sale(self):
        import worker,feed_queue
        from domain import digest
        from unittest.mock import patch
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
        storage.setup(path)
        source='https://t.me/example'
        with storage.db(path) as c:
            shop=dict(name='Shop',sources=[dict(url=source,role='Все товары')])
            shop['id']=storage.save(c,'shops',shop)
            q=dict(Settings(query='Anna',kind='Персонаж').model_dump(),revision='one',paused=False)
            q['id']=storage.save(c,'interests',q)
            post=dict(id=100,url=source+'/100',source=source,date=now()[:10],targets={str(q['id']):'one'},
                      text='Пост свободных фигурок:\n1. Anna - 500р\n2. Mary - 600р\n3. Rose - 700р')
            feed_queue.observe_rebuild(c,post,'test')
            d=Item.model_validate(self.item(price=500,status='stock',source_fingerprint=digest(post['text']))).normalized()
            storage.store_item(c,d)
            storage.remember(c,'owner-photo-scope:'+d['lot'],dict(scope='individual',url=d['url']))
            c.execute('insert into matches values (?,?,1)',(q['id'],d['lot']))
            job=dict(posts=[post],rebuild_generation='test',mode='feed',state='В работе')
            job['id']=storage.save(c,'jobs',job)
        with patch.object(worker.local_extract,'extract') as extract,patch.object(worker,'config',return_value={'codex':False}):
            worker.run_shared_feed(path,job,[shop])
            extract.assert_not_called()
        with storage.db(path,read_only=True) as c:
            self.assertEqual(storage.get(c,'jobs',job['id'])['state'],'Готово')
            self.assertEqual(c.execute('select count(*) from matches').fetchone()[0],1)
            self.assertFalse(sale_policy.bulk_excluded_item(c,d))

    def test_roundup_does_not_rewrite_closed_decisions(self):
        from domain import digest
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
        storage.setup(path)
        post=dict(url='https://t.me/example/100',text='Пост свободных фигурок:\n1. Anna - 500р\n2. Mary - 600р\n3. Rose - 700р')
        old=self.item(price=500,status='stock',source_fingerprint=digest(post['text']))
        other=dict(old,url='https://t.me/example/101',source_fingerprint='other')
        with storage.db(path) as c:
            rid=storage.save(c,'nsfw_reviews',dict(item=other,items=[other,old],key=nsfw_policy.identity(old),
                             state='excluded',decision_origin='owner'))
            self.assertFalse(sale_policy.exclude_bulk_source(c,post))
            row=storage.get(c,'nsfw_reviews',rid)
            storage.save(c,'nsfw_reviews',dict(row,decision_origin='model-rule'))
            before=storage.get(c,'nsfw_reviews',rid)
            self.assertTrue(sale_policy.exclude_bulk_source(c,post))
            self.assertEqual(storage.get(c,'nsfw_reviews',rid),before)

    def test_mixed_caption_before_extraction_and_partial_album(self):
        examples = [
            'Предзаказ по спеццене!\nAnna от North\nАрт: 101\nMary от South\nАрт: 102\nRose от North\nАрт: 103',
            'Пост свободных фигурок, уже едут в РФ:\n1. Anna - 7500р\n2. Mary - 12.400р\n3. Пара Alice и Bob - 9900р',
            '#открытпредзаказ на новые прайзы:\n1. Echo от FuRyu.\n2. Lily от Sega.\n3-4. June и Mae от Taito.',
            'Лот №1\nAlice (Studio A): текст (арт 712)\nBob (Studio B): текст (арт 713)\nRose (Studio A): текст (арт 714)\nЦена за 1 шт - 4500 ₽',
        ]
        for text in examples:
            for url in ('https://t.me/example/100','https://vk.ru/wall-12_45'):
                post=dict(url=url,text=text,images=list(range(10)))
                with self.subTest(text=text,url=url):
                    self.assertTrue(sale_policy.bulk_publication(post))
                    self.assertTrue(sale_policy.bulk_publication(post,[self.item(url=url)]))
                    self.assertFalse(sale_policy.supported(self.item(url=url,price=500),post))
                    self.assertFalse(sale_policy.bulk_publication(dict(post,text='Серия фигурок Dragon. Набор из трёх фигурок.\n'+text)))

    def test_sale_preserves_one_line_and_single_product(self):
        for text in [
            'Распродажа Evangelion\n1. Rei - 500р\n2. Asuka - 600р\n3. Mari - 700р',
            'Распродажа склада\n1. Rei - 500р\n2. Asuka - 600р\n3. Mari - 700р\nПродаются только вместе. Цена за набор 1800р',
            'Спеццена только до 12.02! Anna\nСтандарт Арт: 101\nБонус Арт: 102\nDeluxe Арт: 103',
            'Пост свободных фигурок:\n1. Anna - Standard - 1000р\n2. Anna - Bonus - 2000р\n3. Anna - Deluxe - 3000р',
            'Спеццена!\nAnna от Alpha\nАрт: 101\nMary от Alpha\nАрт: 102\nRose от Alpha\nАрт: 103',
            'Линейка фигурок TENITOL\nAlice (Studio A): (арт 101)\nBob (Studio B): (арт 102)\nC (Studio C): (арт 103)\nЦена за 1 шт - 5000 ₽',
            'Пост свободных фигурок:\n1. Asuka - 1000р\n2. Rei - 1000р\n3. Комплект A+B - 1800р',
        ]:
            self.assertFalse(sale_policy.bulk_publication(dict(url='https://t.me/example/100',text=text)),text)
        self.assertTrue(sale_policy.bulk_publication(dict(url='https://t.me/example/100',
            text='Распродажа склада\n1. Anna 500 руб\n2. Mary 600 руб\n3. Rose 700 руб\n4. Комплект A+B 800 руб')))

    def test_mixed_ad_with_extra_frames_and_missing_maker(self):
        post=dict(url='https://t.me/example/100',text='Распродажа склада',images=list(range(7)))
        offers=[self.item(character=x,franchise=x,maker='',name=x,price=300+i,photo_scope='shared')
                for i,x in enumerate(('Hero','Dragon','Captain'))]
        self.assertTrue(sale_policy.bulk_publication(post,offers))
        self.assertFalse(sale_policy.bulk_publication(post,[dict(i,franchise='One story') for i in offers]))

    def test_caption_exclusion_is_revision_bound_and_does_not_reopen(self):
        from domain import digest
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
        storage.setup(path)
        post=dict(url='https://t.me/example/100',text='Пост свободных фигурок:\n1. Anna - 500р\n2. Mary - 600р\n3. Rose - 700р')
        item=self.item(price=500,status='stock',source_fingerprint=digest(post['text']))
        with storage.db(path) as c:
            nsfw_policy.remember_review(c,item)
            stored=Item.model_validate(item).normalized()
            storage.store_item(c,stored)
            self.assertTrue(sale_policy.exclude_bulk_source(c,post))
            self.assertFalse(storage.meta(c,'bulk-source:'+digest(post['url'])).get('one_frame_per_offer'))
            self.assertEqual(sale_policy.reopen_unverified_roundups(c,set()),[])
            self.assertEqual(storage.rows(c,'nsfw_reviews')[0]['state'],'bulk_excluded')
            with self.assertRaises(ValueError):storage.store_item(c,stored)
            storage.store_item(c,dict(stored,source_fingerprint='edited'))

    def test_archived_missing_media_is_scoped_to_one_offer_and_post_version(self):
        import discovery,feed_queue
        with TemporaryDirectory() as folder:
            path=Path(folder)/'personal.sqlite'
            storage.setup(path)
            with storage.db(path) as c:
                post=dict(url='https://t.me/example/100',text='Order Hero',photo_ids=[],edited=None)
                version=discovery.fingerprint(post)
                storage.remember(c,feed_queue.latest_key(post),version)
                item=self.item(status='preorder',price=1500,source_fingerprint=storage.digest(post['text']))
                nsfw_policy.remember_review(c,item,post)
                row,=storage.rows(c,'nsfw_reviews')
                sale_policy.archive_unpictured(c,row['id'],version,'Нет фото товара')
                nsfw_policy.remember_review(c,item,post)
                self.assertEqual(nsfw_policy.pending(c)['total'],0)
                self.assertFalse(sale_policy.bulk_excluded_item(c,item))
                self.assertTrue(sale_policy.media_archived(c,item))
                self.assertFalse(sale_policy.bulk_excluded_item(c,post,post))
                for patch in (dict(name='Second'),dict(price=1800),dict(url='https://t.me/example/200'),
                              dict(shop_id=2),dict(vendor='Shop B'),dict(variant='A+'),dict(condition='used'),
                              dict(jan='123'),dict(height_cm=25),dict(shipping=50),dict(deadline='2027-01-01'),
                              dict(source_photo_count=1),dict(tags=['Доставка из Китая']),dict(image='https://example.org/new.jpg')):
                    self.assertFalse(sale_policy.media_archived(c,dict(item,**patch)),patch)
                self.assertFalse(sale_policy.media_archived(c,item,dict(post,text='Changed')))
                self.assertFalse(sale_policy.media_archived(c,item,dict(post,images=['https://example.org/new.jpg'])))
                from unittest.mock import patch
                photo='a'*64+'.jpg'
                (path.parent/'media').mkdir(exist_ok=True)
                (path.parent/'media'/photo).touch()
                for source in ('cached_files','original_files'):
                    with patch('review_media.'+source,return_value=[photo]):
                        self.assertFalse(sale_policy.media_archived(c,item))
                edited=dict(post,photo_ids=[100])
                self.assertFalse(sale_policy.media_archived(c,item,edited))
                storage.remember(c,feed_queue.latest_key(post),discovery.fingerprint(edited))
                self.assertFalse(sale_policy.media_archived(c,item))
                nsfw_policy.remember_review(c,item,edited)
                self.assertEqual(nsfw_policy.pending(c)['total'],1)
                self.assertEqual(storage.get(c,'nsfw_reviews',row['id'])['item']['source_photo_count'],1)

    def item(self,**fields):
        return dict(dict(name='Hero',character='Hero',franchise='Story',maker='Studio',vendor='Shop',
                         url='https://t.me/example/100',status='archive',price=None,evidence='',
                         nsfw_status='review',nsfw_reason='Needs review'),**fields)

    def test_retired_website_keeps_social_offers_and_shared_review(self):
        import source_retirement
        with TemporaryDirectory() as folder:
            path=Path(folder)/'personal.sqlite'
            storage.setup(path)
            with storage.db(path) as c:
                site=self.item(url='https://yumegram.ru/catalog/hero-12345/',price=1000)
                tg=self.item(url='https://t.me/yumegram/10',price=1100)
                vk=self.item(url='https://vk.ru/wall-123_11',price=1200)
                storage.save(c,'shops',dict(name='YUMEGRAM',sources=[dict(url=d['url'],role='Все данные') for d in (site,tg,vk)]))
                for d in (site,tg,vk):storage.store_item(c,Item.model_validate(d).normalized())
                nsfw_policy.remember_review(c,site)
                nsfw_policy.remember_review(c,dict(tg,nsfw_status='excluded'))
                source_retirement.disable_yumegram_website(c)
                self.assertEqual(len(storage.rows(c,'shops')[0]['sources']),2)
                row=storage.rows(c,nsfw_policy.REVIEW_KIND)[0]
                self.assertEqual([i['url'] for i in row['items']],[tg['url']])
                self.assertFalse(sale_policy.active_result(c,site))
                self.assertTrue(sale_policy.active_result(c,tg))
                self.assertTrue(sale_policy.active_result(c,vk))
                self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0],3)
                with self.assertRaises(ValueError):storage.store_item(c,Item.model_validate(site).normalized())

    def test_age_reason_distinguishes_explicit_negation_from_conflict(self):
        phrase='В публикации нет указаний на несовершеннолетнее изображение.'
        self.assertFalse(nsfw_policy.explicit_age_conflict(dict(nsfw_reason=phrase)))
        self.assertTrue(nsfw_policy.explicit_age_conflict(dict(nsfw_reason=phrase+' Персонажу 16 лет.')))

    def test_disabled_alias_is_replaced_by_active_social_source(self):
        import families
        import source_retirement
        with TemporaryDirectory() as folder:
            path=Path(folder)/'personal.sqlite'
            storage.setup(path)
            with storage.db(path) as c:
                def offer(version,url):
                    data=self.item(name='Hero Version '+version,variant='Version '+version,
                                   scale='1/6',url=url,price=1000)
                    return Item.model_validate(data).normalized()
                old=offer('A','https://yumegram.ru/catalog/hero-12345/')
                storage.store_item(c,old)
                source_retirement.disable_yumegram_website(c)
                new=offer('B','https://t.me/yumegram/10')
                storage.store_item(c,new)
                more=offer('C','https://vk.ru/wall-123_11')
                families.annotate_search(c,[more])
                self.assertNotEqual(more['family_id'],old['key'])
                self.assertEqual(more['family_id'],families.membership(c,new['key'])['family'])

    def test_bulk_roundup_counts_independent_article_roots_and_preserves_option_set(self):
        post=dict(url='https://t.me/example/100',text='\n'.join('Артикул '+str(12000+i) for i in range(6)))
        self.assertFalse(sale_policy.bulk_publication(post))
        options=dict(post,text='\n'.join('Артикул 12000-'+str(i).zfill(2) for i in range(1,7)))
        self.assertFalse(sale_policy.bulk_publication(options))
        self.assertFalse(sale_policy.bulk_publication(dict(post,text='Набор: все 6 персонажей, продаются вместе или отдельно.\n'+post['text'])))
        collection=[self.item(name='Hero вариант '+str(i),maker='One Studio',variant='Версия '+str(i)) for i in range(6)]
        self.assertFalse(sale_policy.bulk_publication(dict(post,text=''),collection))
        roundup=[self.item(name='Hero '+str(i),maker='Studio '+str(i)) for i in range(6)]
        self.assertFalse(sale_policy.bulk_publication(dict(post,text=''),roundup))

    def test_per_unit_promotion_with_short_articles_is_not_a_set(self):
        post=dict(url='https://t.me/example/100',text='(арт 1483) (арт 1993) (арт 1420)\nПо акции цена за 1 шт: 1600 ₽')
        self.assertFalse(sale_policy.bulk_publication(post))
        self.assertFalse(sale_policy.bulk_publication(dict(post,text='Набор из трёх фигурок. '+post['text'])))
        self.assertFalse(sale_policy.bulk_publication(dict(post,text=post['text'].replace('1993','1483'))))

    def test_shared_photo_does_not_turn_independent_products_into_a_set(self):
        first=self.item(photo_scope='shared',source_fingerprint='post',price=1000)
        second=dict(first,name='Other',character='Other')
        post=dict(url=first['url'],text='Цена за одну фигурку — 1000 рублей')
        self.assertFalse(sale_policy.bulk_publication(post,[first,second]))
        self.assertFalse(sale_policy.bulk_publication(post,[first,dict(second,maker='Other',franchise='Different')]))
        series=[dict(first,name='Hero '+str(i),character='Hero '+str(i),evidence='Артикул '+str(14321+i)) for i in range(9)]
        self.assertFalse(sale_policy.bulk_publication(post,series))
        unrelated=[dict(d,franchise='Story '+str(i),maker='Maker '+str(i),
                        image='https://img.example/'+str(i),source_photo_count=9) for i,d in enumerate(series)]
        self.assertTrue(sale_policy.bulk_publication(post,unrelated))
        self.assertFalse(sale_policy.bulk_publication(post,[dict(d,image='https://img.example/common') for d in unrelated]))
        self.assertFalse(sale_policy.bulk_publication(post,[dict(d,source_photo_count=10) for d in unrelated]))
        self.assertFalse(sale_policy.bulk_publication(post,[dict(d,gallery_urls=[d['image'],'https://img.example/extra']) for d in unrelated]))
        self.assertFalse(sale_policy.bulk_publication(post,[dict(d,franchise='Story',maker='Studio') for d in unrelated]))
        self.assertFalse(sale_policy.bulk_publication(dict(post,images=[d['image'] for d in unrelated]+['https://img.example/extra']),unrelated))
        self.assertFalse(sale_policy.bulk_publication(dict(post,text='Серия фигурок'),unrelated))
        self.assertFalse(sale_policy.bulk_publication(post,[first]))
        self.assertFalse(sale_policy.bulk_publication(post,[first,dict(first,variant='Deluxe')]))
        self.assertFalse(sale_policy.bulk_publication(post,[first,second,dict(first,name='Hero & Other',
            character='Hero & Other',variant='Комплект из двух статуй',price=1900)]))
        self.assertFalse(sale_policy.bulk_publication(dict(post,text='Набор с общей ценой 1900 ₽'),[first,second]))
        self.assertFalse(sale_policy.bulk_publication(post,[first,dict(second,source_fingerprint='other')]))

    def test_bulk_without_attribution_archives_only_roundup_and_is_not_reimported(self):
        from domain import digest
        import json
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';storage.setup(path)
        post=dict(url='https://t.me/example/100',text='\n'.join('Артикул '+str(12000+i) for i in range(6)))
        items=[self.item(name='Hero '+str(i),maker='Studio '+str(i),status='stock',price=1000,date=now()[:10],
                         image='https://img.example/'+str(i),source_photo_count=6,
                         nsfw_status='',photo_scope='shared',source_fingerprint=digest(post['text']),evidence='Артикул '+str(12000+i)) for i in range(6)]
        individual=dict(items[0],url='https://t.me/example/101',source_fingerprint='separate',photo_scope='')
        with storage.db(path) as c:
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test');q['id']=storage.save(c,'interests',q)
            for item in [*items,individual]:
                stored=Item.model_validate(item).normalized();storage.store_item(c,stored)
                c.execute('INSERT INTO matches VALUES(?,?,?)',(q['id'],stored['lot'],1))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],7)
            self.assertTrue(sale_policy.exclude_bulk_source(c,post,items))
            stored=[json.loads(r[0]) for r in c.execute('SELECT value FROM listings')]
            self.assertEqual(sum(bool(d.get('source_bulk_unattributed')) for d in stored),6)
            self.assertEqual(sum(sale_policy.supported(d) for d in stored),1)
            self.assertEqual(storage.transfer(c,'interests',q,items)[0],[])
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],1)
            newer=Item.model_validate(dict(items[0],source_fingerprint='new-single-post',photo_scope='')).normalized()
            storage.store_item(c,newer)
            self.assertTrue(sale_policy.exclude_bulk_source(c,post,items))
            stored=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(newer['lot'],)).fetchone()[0])
            self.assertTrue(sale_policy.supported(stored));self.assertFalse(stored.get('source_superseded'))

    def test_numbered_caption_can_cover_more_positions_than_extraction(self):
        offers=[self.item(name=f'Figure {i}',character=f'Hero {i}',maker=f'Studio {i}',
                          price=1000,photo_scope='shared',source_photo_count=7) for i in range(5)]
        text='1. A\n2. B\n3. C\n4. D\n5. E 6. F\n7. G'
        post=dict(url=offers[0]['url'],text=text,photo_ids=list(range(7)))
        self.assertTrue(sale_policy.bulk_publication(post,offers))
        for separator in ('-','–','—'):
            caption='1. A\n2. B\n3. C\n4. D\n5. E\n6'+separator+'7. F и G из одного тайтла.'
            self.assertTrue(sale_policy.bulk_publication(dict(post,text=caption),offers))
            self.assertFalse(sale_policy.bulk_publication(dict(post,text=caption.replace('F и G','F')),offers))
        self.assertFalse(sale_policy.bulk_publication(dict(post,text=text.replace('6. F','')),offers))
        self.assertFalse(sale_policy.bulk_publication(dict(post,photo_ids=list(range(8))),offers))
        self.assertFalse(sale_policy.bulk_publication(dict(post,text='Серия фигурок\n'+text),offers))
        self.assertFalse(sale_policy.bulk_publication(post,[dict(d,franchise='Story',maker='Studio') for d in offers]))

    def test_pending_roundups_skip_reserved_and_keep_independent_sources(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';storage.setup(path)
        items=[self.item(name=f'Hero {i}',character=f'Hero {i}',maker=f'Studio {i}',status='stock',
                         price=1000,source_fingerprint='post',photo_scope='shared',
                         image='https://img.example/'+str(i),source_photo_count=6) for i in range(6)]
        individual=dict(items[0],url='https://t.me/example/101',source_fingerprint='single',photo_scope='')
        with storage.db(path) as c:
            ids=[storage.save(c,'nsfw_reviews',dict(item=d,items=[d],key=nsfw_policy.identity(d),state='pending'))
                 for d in items]
            row=storage.get(c,'nsfw_reviews',ids[0])
            storage.save(c,'nsfw_reviews',dict(row,items=[items[0],individual]))
            self.assertFalse(sale_policy.reconcile_pending_roundups(c,{ids[2]}))
            storage.remember(c,'nsfw:feedback:'+row['key'],dict(decision='excluded'))
            self.assertFalse(sale_policy.reconcile_pending_roundups(c,set()))
            c.execute('DELETE FROM metadata WHERE key=?',('nsfw:feedback:'+row['key'],))
            self.assertEqual(sale_policy.reconcile_pending_roundups(c,set()),[items[0]['url']])
            self.assertEqual(storage.get(c,'nsfw_reviews',ids[0])['items'],[individual])
            self.assertTrue(all(storage.get(c,'nsfw_reviews',rid)['state']=='bulk_excluded' for rid in ids[1:]))
            self.assertFalse(sale_policy.reconcile_pending_roundups(c,set()))

    def test_retroactive_roundup_preserves_set_named_in_evidence(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';storage.setup(path)
        with storage.db(path) as c:
            for i in range(6):
                item=self.item(name=f'Hero {i}',character=f'Hero {i}',status='stock',price=1000,
                               source_fingerprint='post',photo_scope='shared',
                               evidence='Набор из 6 фигурок. В продаже вместе или отдельно.')
                storage.save(c,'nsfw_reviews',dict(item=item,key=nsfw_policy.identity(item),state='pending'))
            self.assertFalse(sale_policy.reconcile_pending_roundups(c,set()))
            self.assertTrue(all(row['state']=='pending' for row in storage.rows(c,'nsfw_reviews')))

    def test_roundup_reimport_preserves_owner_decision_without_listing(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';storage.setup(path)
        offers=[self.item(name='Figure '+str(i),character='Hero '+str(i),maker='Studio '+str(i),
                          status='stock',price=1000,source_fingerprint='post',photo_scope='shared',
                          image='https://img.example/'+str(i),source_photo_count=5) for i in range(5)]
        with storage.db(path) as c:
            item=offers[0]
            rid=storage.save(c,'nsfw_reviews',dict(item=item,items=[item],key=nsfw_policy.identity(item),
                             state='excluded',decision_origin='owner'))
            self.assertFalse(sale_policy.exclude_bulk_source(c,dict(url=item['url'],source_fingerprint='post'),offers))
            self.assertEqual(storage.get(c,'nsfw_reviews',rid)['state'],'excluded')
            self.assertFalse(sale_policy.bulk_excluded_item(c,item))

    def test_reopen_legacy_album_only_once_and_keep_other_sources(self):
        from domain import digest
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';storage.setup(path)
        old=self.item(status='stock',price=1000,source_fingerprint='post',photo_scope='shared')
        other=dict(old,url='https://t.me/example/101',source_fingerprint='second')
        with storage.db(path) as c:
            rid=storage.save(c,'nsfw_reviews',dict(item=old,items=[],key=nsfw_policy.identity(old),
                             bulk_excluded_items=[old,other],state='bulk_excluded'))
            storage.remember(c,'nsfw:review:'+nsfw_policy.identity(old),rid)
            for item in (old,other):
                storage.remember(c,'bulk-source:'+digest(item['url']),dict(url=item['url'],fingerprint=item['source_fingerprint']))
            self.assertEqual(sale_policy.reopen_unverified_roundups(c,{rid}),[])
            self.assertEqual(len(sale_policy.reopen_unverified_roundups(c,set())),2)
            self.assertEqual(storage.get(c,'nsfw_reviews',rid)['items'],[old,other])
            self.assertEqual(sale_policy.reopen_unverified_roundups(c,set()),[])

    def test_bulk_filter_preserves_existing_interest_when_used_for_search_and_owner_gallery(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';storage.setup(path)
        post=dict(url='https://t.me/example/100',text='\n'.join('Артикул '+str(12000+i) for i in range(6)))
        items=[self.item(name='Hero '+str(i),maker='Studio '+str(i),status='stock',price=1000,date=now()[:10],
                         image='https://img.example/'+str(i),source_photo_count=6,
                         nsfw_status='',evidence='Артикул '+str(12000+i)) for i in range(6)]
        with storage.db(path) as c:
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test');q['id']=storage.save(c,'interests',q)
            stored=Item.model_validate(items[0]).normalized();storage.store_item(c,stored)
            c.execute('INSERT INTO matches VALUES(?,?,?)',(q['id'],stored['lot'],1))
            self.assertEqual(storage.transfer(c,'searches',dict(q,results=[]),items)[0],[])
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],1)
            storage.remember(c,'owner-photo-scope:'+stored['lot'],dict(scope='individual',url=post['url']))
            self.assertFalse(sale_policy.exclude_bulk_source(c,post,items))
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],1)

    def test_bookari_live_photo_heading_takes_priority_over_commercial_signals(self):
        for channel in ('bookarinews','bookaristatue','bookarinsfw'):
            for heading in ('#живыефото','#Живые_фото','Живые фото'):
                post=dict(url='https://t.me/'+channel+'/123',text=heading+' Hero\nПредзаказ закрыт, цена 1000 ₽')
                self.assertTrue(sale_policy.preview_post(post))
                self.assertFalse(sale_policy.supported(self.item(url=post['url'],price=1000,status='stock'),post))
        self.assertFalse(sale_policy.preview_post(dict(url='https://t.me/other/123',text='#живыефото Цена 1000 ₽')))
        self.assertFalse(sale_policy.preview_post(dict(url='https://t.me/bookarinews/123',text='Предзаказ открыт, живые фото позже')))
        self.assertFalse(sale_policy.preview_post(dict(url='https://t.me/bookarinews/123',text='Живые фото позже. Предзаказ открыт.')))
        self.assertTrue(sale_policy.preview_post(dict(url='https://t.me/bookarinews/123',text='📸 Живые фото Hero. Цена 1000 ₽')))

    def test_replaced_heading_is_scoped_to_revision_and_preserves_explicit_options(self):
        from unittest.mock import patch
        import albums
        import json
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
        storage.setup(path)
        common=self.item(status='preorder',price=1500,deposit=500,height_cm=24,shop_id=1,date=now()[:10],
                         source_fingerprint='first',nsfw_status='',nsfw_reason='')
        header=dict(common,name='Предзаказ открыт Studio Hero',evidence='Данные публикации. Доставка позже.')
        with storage.db(path) as c:
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test')
            q['id']=storage.save(c,'interests',q)
            old=Item.model_validate(header).normalized()
            storage.store_item(c,old)
            c.execute('INSERT INTO matches VALUES(?,?,?)',(q['id'],old['lot'],1))
            for variant in ('Стандартная версия','Deluxe'):
                d=Item.model_validate(dict(common,variant=variant,name='Hero '+variant,source_photo_count=1)).normalized()
                storage.store_item(c,d)
                albums.attach(c,d['lot'],['a'*64+'.jpg'])
                c.execute('INSERT INTO matches VALUES(?,?,?)',(q['id'],d['lot'],1))
            with patch('albums.usable',return_value=True):
                self.assertEqual(sale_policy.reconcile_headings(c),[old['lot']])
                self.assertEqual(sale_policy.reconcile_headings(c),[])
            hidden=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(old['lot'],)).fetchone()[0])
            self.assertFalse(sale_policy.supported(hidden))
            self.assertEqual(len(hidden['replacement_lots']),2)
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],2)
            self.assertTrue(sale_policy.replaced_heading(c,header))
            for tag in ('Доставка из Китая','Доставка из Тайваня','Бонус за предзаказ: сумка'):
                self.assertFalse(sale_policy.replaced_heading(c,dict(header,tags=[tag])),tag)
            self.assertFalse(sale_policy.replaced_heading(c,dict(header,source_fingerprint='updated')))
            self.assertEqual(storage.transfer(c,'interests',q,[header]),([],0))
            with_photos=dict(header,source_photo_count=1)
            self.assertEqual(storage.transfer(c,'interests',q,[with_photos]),([],0))
            self.assertTrue(sale_policy.replaced_heading(c,with_photos))
            self.assertFalse(sale_policy.replaced_heading(c,dict(with_photos,jan='4901234567894')))
            self.assertEqual(c.execute('SELECT count(*) FROM price_events WHERE lot=?',(old['lot'],)).fetchone()[0],1)

    def test_heading_with_concrete_version_or_conflicting_article_is_not_removed(self):
        from unittest.mock import patch
        import albums
        for suffix,jan in ((' версия A',''),('','4901234567894')):
            with self.subTest(suffix=suffix,jan=jan):
                path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
                storage.setup(path)
                common=self.item(status='preorder',price=1500,deposit=500,height_cm=24,shop_id=1,date=now()[:10],
                                 source_fingerprint='first',nsfw_status='',nsfw_reason='')
                header=dict(common,name='Предзаказ открыт Studio Hero'+suffix,jan=jan,evidence='Данные публикации.')
                option=dict(common,name='Hero версия B',variant='Версия B',source_photo_count=1,jan='4901234567887')
                with storage.db(path) as c, patch('albums.usable',return_value=True):
                    for item in (header,option):
                        entry=Item.model_validate(item).normalized()
                        storage.store_item(c,entry)
                    albums.attach(c,entry['lot'],['a'*64+'.jpg'])
                    self.assertEqual(sale_policy.reconcile_headings(c),[])

    def test_live_photo_cleanup_is_revision_scoped_and_preserves_seller_offers(self):
        from domain import digest
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite'
        storage.setup(path)
        url='https://t.me/bookarinews/123'
        item=self.item(url=url,source_fingerprint=digest('#живыефото'),price=1000,status='stock',date=now()[:10])
        other=dict(item,url='https://t.me/bookarinews/124')
        with storage.db(path) as c:
            storage.store_item(c,Item.model_validate(item).normalized())
            nsfw_policy.remember_review(c,item)
            nsfw_policy.remember_review(c,other)
            self.assertEqual(sale_policy.reconcile_existing(c,live_photos={url:'different'})['listings'],0)
            result=sale_policy.reconcile_existing(c,live_photos={url:item['source_fingerprint']})
            self.assertEqual((result['listings'],result['review_sources']),(1,1))
            row=storage.rows(c,'nsfw_reviews')[0]
            self.assertEqual(row['item']['url'],other['url'])
            self.assertFalse(sale_policy.supported(row['non_sale_items'][0]))
            self.assertTrue(sale_policy.bulk_excluded_item(c,item))
            self.assertFalse(sale_policy.bulk_excluded_item(c,dict(item,source_fingerprint='new sale')))
            with self.assertRaises(ValueError):storage.store_item(c,Item.model_validate(item).normalized())
            self.assertEqual(sale_policy.reconcile_existing(c,live_photos={url:item['source_fingerprint']})['review_sources'],0)

    def test_announcement_and_prototype_do_not_qualify_as_sale(self):
        for evidence in ('Показан прототип. Условия продажи отсутствуют.', 'Фотографии производства.', 'Розыгрыш, отдельное предложение о продаже отсутствует.'):
            self.assertFalse(sale_policy.supported(self.item(evidence=evidence)))
        self.assertFalse(sale_policy.supported(self.item(status='preorder',price=1000,evidence='Скоро откроются предзаказы. Ориентировочная цена.')))

    def test_current_and_historical_commercial_offers_are_kept(self):
        self.assertTrue(sale_policy.supported(self.item(status='preorder',evidence='Предзаказ открыт. Цена пока не указана.')))
        self.assertTrue(sale_policy.supported(self.item(evidence='Предзаказ закрыт.')))
        self.assertTrue(sale_policy.supported(self.item(price=1000,evidence='Анонс и цена продажи. Условия продажи сегодня не подтверждены.')))
        self.assertTrue(sale_policy.supported(self.item(url='https://yumegram.ru/catalog/hero-1234/')))
        self.assertFalse(sale_policy.supported(self.item(url='https://telegram.me/bookarinsfw/100',price=None,status='unknown',evidence='Прототип будущей модели')))

    def test_future_preorder_is_not_extracted_as_already_open(self):
        post=dict(url='https://t.me/example/100',date=now(),text='Фигурка Hero\nПредзаказ будет открыт позднее.\nПерсонаж: Hero\nТайтл: Story\nСтудия: Studio\nПолная стоимость: 1000 руб')
        self.assertIsNone(local_extract.extract(post,{'id':1,'name':'Shop'})[0])
        self.assertFalse(sale_policy.supported(self.item(price=1000,status='preorder'),post))

    def test_cleanup_preserves_real_sale_sources_and_prior_owner_reason(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';storage.setup(path)
        preview=self.item(evidence='Анонс, условия продажи отсутствуют')
        sale=self.item(url='https://vk.ru/wall-10_1',price=1000,status='preorder',evidence='Предзаказ открыт')
        with storage.db(path) as c:
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test');q['id']=storage.save(c,'interests',q)
            old=Item.model_validate(preview).normalized();storage.store_item(c,old)
            c.execute('INSERT INTO matches VALUES(?,?,?)',(q['id'],old['lot'],1))
            self.assertEqual(storage.transfer(c,'interests',q,[preview])[0],[])
            nsfw_policy.remember_review(c,preview)
            self.assertEqual(nsfw_policy.pending(c)['total'],0)
            key=nsfw_policy.identity(preview);rid=storage.save(c,nsfw_policy.REVIEW_KIND,dict(key=key,state='excluded',reason='Owner reason',item=preview,items=[preview],updated=now()))
            storage.remember(c,'nsfw:feedback:'+key,dict(decision='excluded',reason='Owner reason',at=now()));storage.remember(c,'nsfw:review:'+key,rid)
            mixed=storage.save(c,nsfw_policy.REVIEW_KIND,dict(key='mixed',state='pending',item=preview,items=[preview,sale],updated=now()))
            result=sale_policy.reconcile_existing(c)
            self.assertEqual(result['listings'],1);self.assertEqual(result['review_rows'],1)
            self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,rid)['state'],'non_sale')
            self.assertEqual(storage.get(c,nsfw_policy.REVIEW_KIND,mixed)['items'],[sale])
            self.assertEqual(storage.library(c),[])
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],0)
            self.assertEqual(nsfw_policy.apply_feedback(c,sale)['nsfw_status'],'review')
            with self.assertRaises(ValueError):nsfw_policy.decide(c,rid,'adult','stale')
