"""A single product with two seller delivery terms survives import and review."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

import albums
import discovery
import dispatch_routes
import duplicate_review_live
import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import feed_queue
import nsfw_policy
import review_media
import storage as s
from domain import Item, Settings, digest, dispatch_origin, now


class RouteTests(TestCase):
    def setUp(self):
        self.folder=Path(self.enterContext(TemporaryDirectory()))
        self.database=self.folder/'personal.sqlite'
        s.setup(self.database)
        self.source='https://t.me/sugoitoysuncensored'
        self.url=self.source+'/100'
        self.files=['a'*64+'.jpg','b'*64+'.jpg']
        with s.db(self.database) as c:
            shop=s.save(c,'shops',dict(name='SUGOi TOYS',sources=[dict(url=self.source,role='Все данные')]))
            self.interest=Settings(query='Hero',kind='Персонаж',notify=False).model_dump()
            self.interest['id']=s.save(c,'interests',self.interest)
        common=dict(name='Hero 1/6',character='Hero',maker='Studio',franchise='Story',height_cm=25,
                    scale='1/6',vendor='Sugoi Toys',url=self.url,source_url=self.source,shop_id=shop,
                    status='preorder',source_fingerprint='original',source_photo_count=2,nsfw_status='adult',
                    nsfw=True,nsfw_reason='Подтверждено владельцем')
        self.a=Item(**common,price=100,deposit=30,evidence='Поставка из Китая с возможной цензурой').model_dump()
        self.b=Item(**common,price=150,evidence='Поставка из Тайваня').model_dump()

    def save(self,c,items):
        hits,bad=s.transfer(c,'interests',self.interest,items)
        self.assertFalse(bad)
        for item in hits:albums.attach(c,item['lot'],self.files)
        return hits

    def route_pair(self,c,*,vk=False,**overrides):
        source='https://vk.ru/sugoitoys' if vk else self.source
        url='https://vk.ru/wall-213494634_100' if vk else self.url
        if vk:
            shop=s.get(c,'shops',self.a['shop_id'])
            shop['sources'].append(dict(url=source,role='Все данные'))
            s.save(c,'shops',shop)
        title='Hero in Moonlight' if vk else 'Hero in Sunlight'
        common=dict(source_url=source,url=url,franchise='',name=title+' 1/6',model_family=title)
        common.update(overrides)
        return [dict(self.a,**common,variant='Поставка из Китая, возможна цензура'),
                dict(self.b,**common,variant='Поставка из Тайваня, 18+')]

    def test_named_release_without_franchise_keeps_both_quotes(self):
        for vk in (False,True):
            with self.subTest(vk=vk), s.db(self.database) as c, patch('albums.usable',return_value=True):
                pair=self.save(c,self.route_pair(c,vk=vk))
                url=pair[0]['url']
                self.assertEqual(dispatch_routes.reconcile(c,self.folder,urls={url}),[url])
                self.assertEqual(dispatch_routes.reconcile(c,self.folder,urls={url}),[])
                offers=[json.loads(r[0]) for r in c.execute('SELECT value FROM listings') if json.loads(r[0])['url']==url]
                self.assertEqual({dispatch_origin(d):(d['price'],d['deposit']) for d in offers},
                                 {'Китай':(100,30),'Тайвань':(150,None)})
                self.assertEqual(c.execute('SELECT count(distinct variant) FROM family_members WHERE edition IN (?,?)',
                                           [d['key'] for d in pair]).fetchone()[0],1)
                html=queue.card(offers[0],offers,[],'A',key=pair[0]['key'])
                self.assertIn('Китай · возможна цензура</a> · 100 RUB',html)
                self.assertIn('Тайвань</a> · 150 RUB',html)
                albums.attach(c,pair[0]['lot'],self.files[:1])
                self.assertFalse(s.meta(c,'verified-dispatch:'+digest(url)))
                self.assertFalse(dispatch_routes.reconcile(c,self.folder,urls={url}))

    def test_only_canonical_shop_post_can_supply_dispatch_prices(self):
        with s.db(self.database) as c:
            a,b=self.route_pair(c,vk=True)
            shops=s.rows(c,'shops')
            self.assertTrue(dispatch_routes._source(c,[a,b],shops))
            for changes in (dict(url='https://vk.ru/wall-123_100'),dict(url=a['url']+'?reply=3'),
                            dict(source_url='https://vk.ru/another'),dict(source_url=''),
                            dict(vendor='Another shop'),dict(shop_id=99)):
                with self.subTest(changes=changes):
                    self.assertFalse(dispatch_routes._source(c,[dict(a,**changes),dict(b,**changes)],shops))
            s.remember(c,'vk:browser-owner:'+a['source_url'],'-123')
            self.assertFalse(dispatch_routes._source(c,[a,b],shops))
            self.assertFalse(dispatch_routes.trusted_post(self.source+'.example/1'))
            self.assertFalse(dispatch_routes.trusted_post('https://vk.com/wall-213494634_100'))

    def test_missing_franchise_requires_specific_title_and_exact_dimensions(self):
        with s.db(self.database) as c:
            shops=s.rows(c,'shops')
            for changes in (dict(height_cm=None),dict(scale=''),dict(name='Фигурка',model_family=''),
                            dict(name='Hero in Moonlight 1/4',model_family=''),dict(model_family='Other Product')):
                with self.subTest(changes=changes):
                    self.assertFalse(dispatch_routes._commercial_pair(c,*self.route_pair(c,**changes),shops))
            a,b=self.route_pair(c)
            for changes in (dict(height_cm=25.1),dict(scale='1/4'),dict(character='Another'),
                            dict(maker='Other Studio'),dict(evidence='Из Тайваня, сменная голова'),
                            dict(variant='Поставка из Тайваня, без подставки'),dict(source_fingerprint='new'),
                            dict(evidence='Из Тайваня с цензурой'),dict(price=None),
                            dict(variant='Поставка из Тайваня, с элементами 18+')):
                with self.subTest(changes=changes):
                    self.assertFalse(dispatch_routes._commercial_pair(c,a,dict(b,**changes),shops))

    def test_route_labels_do_not_hide_distinct_products(self):
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            a,b=self.route_pair(c,vk=True)
            a['evidence']='Поставка из Китая, стандартная версия'
            b['evidence']='Поставка из Тайваня, DLC'
            pair=self.save(c,[a,b])
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            self.assertFalse(s.meta(c,'verified-dispatch:'+digest(a['url'])))
            self.assertEqual(c.execute('SELECT count(distinct variant) FROM family_members').fetchone()[0],2)
            self.assertFalse(pilot.dispatch_pair(pair[:1],pair[1:]))

    def test_product_details_in_evidence_or_tags_block_dispatch(self):
        with s.db(self.database) as c:
            a,b=self.route_pair(c,vk=True)
            for one,two in (('Версия А','Версия B'),('A+','A'),('обычная','эксклюзивная'),
                            ('Standard','DLC'),('соло','комплект'),('с мечом','без меча'),
                            ('с крыльями','с плащом'),('2 фигурки','1 фигурка'),('A+B','A/B')):
                with self.subTest(one=one,two=two):
                    for field in ('evidence','tags'):
                        def details(offer,label):
                            value=offer['evidence']+', '+label if field=='evidence' else [label]
                            return dict(offer,**{field:value})
                        self.assertFalse(pilot.dispatch_pair([details(a,one)],[details(b,two)]),field)
            self.assertFalse(pilot.dispatch_pair([a],[dict(b,tags=['DLC'])]))
            self.assertFalse(pilot.dispatch_pair([dict(a,tags=['DLC'])],[dict(b,tags=['DLC'])]))

    def test_route_words_do_not_erase_symbols_in_product_codes(self):
        with s.db(self.database) as c:
            a,b=self.route_pair(c,vk=True)
            for field in ('name','variant'):
                for one,two in (('A+','A'),('A+B','A/B'),('A-B','A B'),('A&B','A B')):
                    with self.subTest(field=field,one=one,two=two):
                        prefix='Hero 1/6 — ' if field=='name' else ''
                        left=dict(a,**{field:prefix+'Поставка из Китая, '+one})
                        right=dict(b,**{field:prefix+'Поставка из Тайваня, '+two})
                        self.assertFalse(pilot.dispatch_pair([left],[right]))
                        right[field]=prefix+'Поставка из Тайваня, '+one
                        self.assertTrue(pilot.dispatch_pair([left],[right]))

    def test_route_wording_and_confirmed_prices_are_commercial_terms(self):
        with s.db(self.database) as c:
            a,b=self.route_pair(c,vk=True)
            a.update(evidence='Поставка из Китая — 100 ₽, депозит 30 руб.',tags=['Китай','Hero'])
            b.update(evidence='Доставка из Тайваня — 150 RUB',tags=['Hero','Тайвань'])
            self.assertTrue(pilot.dispatch_pair([a],[b]))
            self.assertFalse(pilot.dispatch_pair([a],[dict(b,evidence='Доставка из Тайваня — 150 RUB + плащ')]))
            self.assertFalse(pilot.dispatch_pair([a],[dict(b,evidence='Доставка из Тайваня — 150 RUB, 2 шт.')]))
            self.assertFalse(pilot.dispatch_pair([a],[dict(b,evidence='Доставка из Тайваня — 100 RUB')]))

    def test_payment_and_delivery_notes_keep_verified_route_on_reimport(self):
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            a,b=self.route_pair(c,vk=True,maker='Test Studio')
            common=('Открыт предзаказ. Доставка в РФ и по РФ оплачивается отдельно. '
                    'В поле производителя указана Test Studio.')
            a['evidence']=('Цена и депозит указаны для поставки из Китая. Депозит включён в стоимость. '
                           'Доплата по курсу на момент релиза. '+common)
            b['evidence']=('Для поставки из Тайваня указана полная стоимость 150 рублей. '+common+
                           ' Ниже в посте повторно указана доставка из Китая.')
            pair=self.save(c,[a,b])
            url=a['url']
            self.assertEqual(dispatch_routes.reconcile(c,self.folder),[url])
            for d in pair:
                s.store_item(c,d)
                self.assertTrue(s.meta(c,'verified-dispatch:'+digest(url)))
            self.assertEqual(c.execute('SELECT count(distinct variant) FROM family_members').fetchone()[0],1)
            for old,new in (('150 рублей','100 рублей'),('из Тайваня','из Китая'),
                            ('Test Studio','Different Studio'),('из Китая.','из Китая, с плащом.'),
                            ('полная стоимость','полная стоимость версии A+')):
                with self.subTest(old=old,new=new):
                    changed=dict(b,evidence=b['evidence'].replace(old,new))
                    self.assertFalse(pilot.dispatch_pair([a],[changed]))
            s.store_item(c,dict(pair[1],evidence=b['evidence']+' DLC.'))
            self.assertFalse(s.meta(c,'verified-dispatch:'+digest(url)))
            self.assertEqual(c.execute('SELECT count(distinct variant) FROM family_members').fetchone()[0],2)

    def test_new_version_reopens_only_automatic_dispatch(self):
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            pair=self.save(c,self.route_pair(c,vk=True))
            url=pair[0]['url']
            for changes in (dict(evidence='Поставка из Китая, версия A'),dict(tags=['Эксклюзивная версия'])):
                with self.subTest(changes=changes):
                    self.assertEqual(dispatch_routes.reconcile(c,self.folder),[url])
                    s.store_item(c,dict(pair[0],**changes))
                    self.assertFalse(s.meta(c,'verified-dispatch:'+digest(url)))
                    self.assertEqual(c.execute('SELECT count(distinct variant) FROM family_members').fetchone()[0],2)
                    self.assertFalse(dispatch_routes.reconcile(c,self.folder))
                    s.store_item(c,pair[0])

    def test_old_vk_album_requires_complete_file_binding(self):
        urls=['https://a.vkuserphoto.ru/'+name for name in ('one.jpg','two.jpg')]
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            pair=self.save(c,self.route_pair(c,vk=True,gallery_urls=urls))
            for d in pair:
                c.execute('DELETE FROM metadata WHERE key=?',('dispatch-album:'+d['lot'],))
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            for d in pair:
                d['gallery_cache']={urls[0]:self.files[0]}
                c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(d),d['lot']))
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            for d in pair:
                d['gallery_cache'][urls[1]]=self.files[1]
                c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(d),d['lot']))
            pair[0]['gallery_cache']=dict(zip(urls,reversed(self.files)))
            c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(pair[0]),pair[0]['lot']))
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            pair[0]['gallery_cache']=pair[1]['gallery_cache']
            c.execute('UPDATE listings SET value=? WHERE lot=?',(s.dump(pair[0]),pair[0]['lot']))
            self.assertTrue(dispatch_routes._album_current(c,pair[0],self.files))
            post=dict(url=pair[0]['url'],source=pair[0]['source_url'],text='Новая публикация')
            s.remember(c,feed_queue.latest_key(post),discovery.fingerprint(post))
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            for d in pair:albums.attach(c,d['lot'],self.files)
            self.assertEqual(dispatch_routes.reconcile(c,self.folder),[pair[0]['url']])

    def test_feed_revision_requires_current_album_or_versioned_review_media(self):
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            pair=self.save(c,self.route_pair(c))
            post=dict(url=pair[0]['url'],source=pair[0]['source_url'],text='Hero',photo_ids=[1,2])
            latest=feed_queue.latest_key(post)
            initial=discovery.fingerprint(post)
            s.remember(c,latest,initial)
            for d in pair:albums.attach(c,d['lot'],self.files)
            changed=discovery.fingerprint(dict(post,photo_ids=[3,4]))
            s.remember(c,latest,changed)
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            for d in pair:
                c.execute('DELETE FROM metadata WHERE key=?',('dispatch-album:'+d['lot'],))
            for version in (initial,''):
                s.remember(c,review_media.key(pair[0]),dict(files=self.files,feed_version=version))
                self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            s.remember(c,review_media.key(pair[0]),dict(files=self.files,feed_version=changed))
            self.assertEqual(dispatch_routes.reconcile(c,self.folder),[post['url']])
            s.store_item(c,dict(pair[0],price=102))
            self.assertTrue(s.meta(c,'verified-dispatch:'+digest(post['url'])))
            s.remember(c,latest,discovery.fingerprint(dict(post,edited='2026-12-01')))
            s.store_item(c,dict(pair[0],price=103))
            self.assertFalse(s.meta(c,'verified-dispatch:'+digest(post['url'])))
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))

    def test_reserved_and_superseded_owner_answer_block_automatic_link(self):
        duplicate_review_live.Review(self.database,{'cases':[]})
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            pair=self.save(c,self.route_pair(c,vk=True))
            keys=sorted(d['key'] for d in pair)
            with patch('nightly_review.reserved',return_value=({'D-test'},set(),{tuple(keys)})):
                self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                      ('D-old',json.dumps(keys),'uncertain','Проверить','review','',now()))
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            self.assertEqual(c.execute('SELECT count(distinct variant) FROM family_members').fetchone()[0],2)

    def test_two_quotes_survive_reimport_and_single_price_edit(self):
        with s.db(self.database) as c:
            first=self.save(c,[self.a,self.b])
            self.assertEqual(len(first),2)
            again=self.save(c,[dict(self.b,price=155),self.a])
            self.assertEqual({dispatch_origin(d):d['lot'] for d in first},{dispatch_origin(d):d['lot'] for d in again})
            self.assertEqual(len({d['key'] for d in again}),1)
            import shared_gallery_resolution as gallery
            _,related,_,by_source=gallery.inventory(c)
            self.assertIn(gallery.source_scope(c,self.url,by_source[self.url],related[self.url],{})[0],('individual','family-gallery'))
            from pending_family_resolution import offer_evidence
            _,proof=offer_evidence(c,again,{self.url:self.files})
            self.assertEqual(len(proof['offer_terms']),2)
            key=first[0]['key']
            html=queue.card(first[0],first,[],'A',key=key)
            refreshed=queue.live_offer_rows(c,[dict(id='D-test',keys=[key],html=html)])[0]['html']
            self.assertIn('Тайвань</a> · 155 RUB',refreshed)
            self.assertIn('Китай · возможна цензура</a> · 100 RUB',refreshed)
            self.assertEqual(len(s.history(c,first[0]['lot'])),1)
            self.assertEqual(len(s.history(c,first[1]['lot'])),2)
            s.remember(c,'source-quote:'+digest(self.url,'original',''),dict(price=40,currency='RUB'))
            self.assertEqual(s.source_quote(c,self.b)['price'],150)
            s.remember(c,'source-quote:'+digest(self.url,'original','','Тайвань'),dict(price=160,currency='RUB'))
            self.assertEqual(s.source_quote(c,self.b)['price'],160)
            self.assertEqual(s.source_quote(c,self.a)['price'],100)

    def test_one_review_preserves_both_deliveries(self):
        with s.db(self.database) as c:
            q=Settings(query='NSFW',kind='NSFW',notify=False).model_dump()
            s.save(c,'interests',q)
            for d in (self.b,self.a):nsfw_policy.remember_review(c,dict(d,nsfw=False,nsfw_status='review'))
            rows=s.rows(c,nsfw_policy.REVIEW_KIND)
            self.assertEqual(len(rows),1)
            self.assertEqual(len(rows[0]['items']),2)
            nsfw_policy.decide(c,rows[0]['id'],'adult','Решение владельца')
            offers=[json.loads(r[0]) for r in c.execute('SELECT value FROM listings')]
            self.assertEqual({dispatch_origin(o):o['price'] for o in offers},{'Китай':100,'Тайвань':150})
            self.assertEqual(len({o['key'] for o in offers}),1)

    def test_review_revision_changes_with_route_but_not_an_edited_price(self):
        with s.db(self.database) as c:
            def add(d):
                nsfw_policy.remember_review(c,dict(d,nsfw=False,nsfw_status='review'))
                return s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            first=queue.nsfw_evidence(add(self.a))
            both=queue.nsfw_evidence(add(self.b))
            self.assertNotEqual(first,both)
            self.assertEqual(both,queue.nsfw_evidence(add(dict(self.b,price=161))))
            self.assertEqual(len(add(dict(self.a,source_fingerprint='next'))['items']),1)

    def test_reject_different_sku_or_accessories(self):
        from duplicate_review_pilot import dispatch_pair
        for a,b in [('SKU HERO-A','SKU HERO-B'),('с подставкой','без подставки'),('красное платье','синее платье')]:
            self.assertFalse(dispatch_pair([dict(self.a,evidence=self.a['evidence']+' '+a)],
                                           [dict(self.b,evidence=self.b['evidence']+' '+b)]))

    def test_complete_route_pair_is_automatic_and_idempotent(self):
        with s.db(self.database) as c:
            pair=self.save(c,[dict(self.a,name='Hero 1/6 — поставка из Китая',variant='Возможна цензура'),
                              dict(self.b,name='Hero 1/6 — версия 18+',variant='Версия 18+ из Тайваня')])
            self.assertEqual(len({d['key'] for d in pair}),2)
            manifest={'cases':[dict(id='D-test',kind='review',keys=[x['key'] for x in pair])]}
        duplicate_review_live.Review(self.database,manifest)
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            self.assertEqual(dispatch_routes.reconcile(c,self.folder,manifest=manifest),[self.url])
            self.assertEqual(dispatch_routes.reconcile(c,self.folder,manifest=manifest),[])
            self.assertEqual(c.execute('select count(distinct variant) from family_members').fetchone()[0],1)
            self.assertEqual(c.execute('select count(*) from listings').fetchone()[0],2)
            self.assertEqual(c.execute('select kind from duplicate_review_derived').fetchone()[0],'verified-dispatch')
            s.store_item(c,dict(pair[0],price=103))
            self.assertEqual(c.execute('select count(distinct variant) from family_members').fetchone()[0],1)
            s.store_item(c,dict(pair[0],evidence='Поставка из Китая. Сменное тело'))
            self.assertEqual(c.execute('select count(distinct variant) from family_members').fetchone()[0],2)
            self.assertEqual(c.execute('select count(*) from duplicate_review_answers').fetchone()[0],0)
            self.assertFalse(dispatch_routes.reconcile(c,self.folder,manifest=manifest))

    def test_distinct_contents_incomplete_gallery_and_owner_veto_remain_separate(self):
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            pair=self.save(c,[dict(self.a,name='Hero — поставка из Китая'),
                              dict(self.b,name='Hero — версия 18+',variant='Сменное тело')])
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            second=dict(pair[1],variant='Версия 18+ из Тайваня')
            c.execute('update listings set value=? where lot=?',(s.dump(second),second['lot']))
            albums.attach(c,second['lot'],self.files[:1])
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            albums.attach(c,second['lot'],self.files)
            keys=sorted(d['key'] for d in pair)
            c.execute('INSERT INTO duplicate_feedback VALUES(?,?,?,?,?)',(*keys,'variants','Решение владельца',now()))
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
            self.assertEqual(c.execute('select count(distinct variant) from family_members').fetchone()[0],2)

    def test_answer_about_another_pair_does_not_lock_dispatch(self):
        with s.db(self.database) as c:
            pair=self.save(c,self.route_pair(c))
        manifest={'cases':[dict(id='D-route',kind='review',keys=[x['key'] for x in pair])]}
        duplicate_review_live.Review(self.database,manifest)
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            self.assertEqual(dispatch_routes.reconcile(c,self.folder,manifest=manifest),[self.url])
            c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                      ('D-other',json.dumps([pair[0]['key'],'C']),'distinct','','applied','',now()))
            albums.attach(c,pair[0]['lot'],self.files[:1])
            self.assertEqual(c.execute('select count(distinct variant) from family_members').fetchone()[0],2)
            self.assertEqual([tuple(r) for r in c.execute('select case_id,decision from duplicate_review_answers')],
                             [('D-other','distinct')])

    def test_new_gallery_reopens_pair_without_prior_review_service(self):
        import identity_merge
        with s.db(self.database) as c, patch('albums.usable',return_value=True):
            pair=self.save(c,[dict(self.a,name='Hero — поставка из Китая'),
                              dict(self.b,name='Hero — поставка из Тайваня')])
            self.assertEqual(dispatch_routes.reconcile(c,self.folder),[self.url])
            albums.attach(c,pair[1]['lot'],['c'*64+'.jpg',self.files[1]])
            self.assertEqual(c.execute('select count(distinct variant) from family_members').fetchone()[0],2)
            self.assertFalse(dispatch_routes.reconcile(c,self.folder))
        groups,_=identity_merge.read_snapshot(self.database)
        cases=queue.current_sections(self.database,{'cases':[]},groups)
        self.assertEqual([case['keys'] for case in cases],[sorted(d['key'] for d in pair)])
