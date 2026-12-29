"""A single product with two seller delivery terms survives import and review."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

import albums
import dispatch_routes
import duplicate_review_live
import duplicate_review_queue as queue
import nsfw_policy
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
