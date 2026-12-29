from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from datetime import datetime,date,timedelta

from domain import Settings,now,since
import storage as s
import nsfw_policy
import tg_history
import telegram_bridge as tg
import vk_dataset
import forum


class NSFWHistoryTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'db'
        s.setup(self.path)
        self.tg='https://t.me/example_shop'
        self.vk='https://vk.ru/example_shop'
        with s.db(self.path) as c:
            self.shop=s.save(c,'shops',dict(name='Example',sources=[dict(url=u,role='Все товары') for u in (self.tg,self.vk)]))
            self.hero=dict(Settings(query='Adult Hero',kind='Персонаж',notify=True).model_dump(),revision='hero',franchise='Example',paused=False)
            self.hero['id']=s.save(c,'interests',self.hero)
            self.q=dict(Settings(query='NSFW',kind='NSFW',notify=True,months=12).model_dump(),revision='adult',paused=False,nsfw_confirmed_only=True,nsfw_vk_until_release=True)
            self.q['id']=s.save(c,'interests',self.q)

    def item(self,**fields):
        return dict(dict(name='Adult Hero Model',character='Adult Hero',franchise='Example',maker='Studio',variant='A',scale='1/6',
                         url=self.tg+'/100',vendor='Example',shop_id=self.shop,status='stock',price=1000,nsfw=True,date=now()[:10]),**fields)

    def test_feedback_preserves_offer_and_current_price(self):
        with s.db(self.path) as c:
            initial=s.transfer(c,'interests',self.hero,[self.item()])[0][0]
            s.refresh_links(c,self.q)
            self.assertEqual(c.execute('SELECT count(*) FROM matches WHERE interest=?',(self.q['id'],)).fetchone()[0],0)
            nsfw_policy.seed_existing(c)
            review=nsfw_policy.pending(c)['items'][0]
            s.transfer(c,'interests',self.hero,[self.item(price=2500)])
            nsfw_policy.decide(c,review['id'],'adult','Взрослый персонаж подтверждён')
            row=s.library(c)[0]['offers'][0]
            self.assertEqual(row['lot'],initial['lot']);self.assertEqual(row['price'],2500)
            self.assertEqual(row['nsfw_status'],'adult')
            self.assertEqual(nsfw_policy.examples(c)[0]['decision'],'adult')
            topics,desired=forum.inventory(c)
            self.assertIn('NSFW',topics.values())
            self.assertTrue(any(k[0]=='general:'+str(self.q['id']) for k in desired))
            self.assertTrue(any(k[0]=='character:'+str(self.hero['id']) for k in desired))
            nsfw_policy.decide_listing(c,row['lot'],'excluded','Нет оснований для категории')
            self.assertFalse(any(k[0]=='general:'+str(self.q['id']) for k in forum.inventory(c)[1]))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)

    def test_adult_family_route_includes_ordinary_configuration(self):
        import identity_merge
        with s.db(self.path) as c:
            ordinary=s.transfer(c,'interests',self.hero,[self.item(name='Adult Hero Standard',variant='Standard',nsfw=False,nsfw_status='excluded')])[0][0]
            adult=s.transfer(c,'interests',self.hero,[self.item(name='Adult Hero Deluxe',variant='Deluxe',nsfw=True,nsfw_status='adult',nsfw_reason='Confirmed')])[0][0]
            family=identity_merge.merge(c,{ordinary['key'],adult['key']},preserve_variants=True,owner_confirmed=True)
            s.refresh_links(c,self.q)
            _,desired=forum.inventory(c)
            offers=desired[('general:'+str(self.q['id']),family)]
            self.assertEqual({e['d']['lot'] for e in offers},{ordinary['lot'],adult['lot']})
            self.assertEqual({e['d']['nsfw_status'] for e in offers},{'excluded','adult'})

    def test_owner_gallery_category_projects_without_individual_positive_labels(self):
        import albums
        import family_category
        import identity_merge
        from io import BytesIO
        from PIL import Image
        from domain import Item,digest
        def photo(color):
            buffer=BytesIO();Image.new('RGB',(40,60),color).save(buffer,format='PNG')
            return albums.cache(self.path.parent,buffer.getvalue())
        first,second=photo('blue'),photo('red')
        with s.db(self.path) as c:
            standard=Item.model_validate(self.item(name='Adult Hero Standard',variant='Standard',nsfw=False,nsfw_status='excluded',fee=0,shipping=0,
                                                   source_fingerprint='caption',photo_scope='shared')).normalized()
            deluxe=Item.model_validate(self.item(name='Adult Hero Deluxe',variant='Deluxe',nsfw=False,nsfw_status='review',price=2000,fee=0,shipping=0,
                                                 status='preorder',deadline=(date.today()-timedelta(days=1)).isoformat(),
                                                 source_fingerprint='caption',photo_scope='shared')).normalized()
            for offer in (standard,deluxe):
                s.store_item(c,offer)
                albums.attach(c,offer['lot'],[first])
            family=identity_merge.merge(c,{standard['key'],deluxe['key']},preserve_variants=True,owner_confirmed=True)
            frozen=family_category.snapshot(c,family)
            key='family-category-owner:'+family
            s.remember(c,key,dict(category='adult',source='family-review',**family_category.catalog_evidence(c,family)))
            self.assertTrue(all(group['archived'] for group in s.library(c)))
            route=('general:'+str(self.q['id']),family)
            self.assertNotIn(route,forum.inventory(c)[1])
            family_category.attach_confirmed_snapshot(c,family,frozen)
            s.refresh_links(c,self.q)
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],0)
            groups=s.library(c)
            self.assertTrue(all(self.q['id'] in group['matches'] and not group['archived'] for group in groups))
            offers=forum.inventory(c)[1][route]
            self.assertEqual({entry['d']['lot'] for entry in offers},{standard['lot'],deluxe['lot']})
            self.assertEqual({entry['d']['nsfw_status'] for entry in offers},{'excluded','review'})
            self.assertTrue(all(not entry['d']['nsfw'] for entry in offers))
            s.save(c,'interests',dict(self.q,budget=1500))
            self.assertEqual([entry['d']['lot'] for entry in forum.inventory(c)[1][route]],[standard['lot']])
            s.save(c,'interests',dict(self.q,available=True))
            self.assertEqual([entry['d']['lot'] for entry in forum.inventory(c)[1][route]],[standard['lot']])
            self.assertTrue(all(group['archived'] for group in s.library(c) if group['key']==deluxe['key']))
            s.save(c,'interests',self.q)
            albums.attach(c,deluxe['lot'],[second])
            self.assertNotIn(route,forum.inventory(c)[1])
            self.assertTrue(all(group['archived'] for group in s.library(c)))
            albums.attach(c,deluxe['lot'],[first])
            self.assertIn(route,forum.inventory(c)[1])
            owner=s.meta(c,key)
            s.remember(c,key,dict(owner,text_input='stale'))
            self.assertNotIn(route,forum.inventory(c)[1])
            s.remember(c,key,owner)
            source_key='shared-gallery-owner:'+digest(standard['url'])
            s.remember(c,source_key,dict(grouping='distinct'))
            self.assertNotIn(route,forum.inventory(c)[1])
            s.remember(c,source_key,{})
            image=self.path.parent/'media'/first;backup=image.with_suffix('.backup')
            image.rename(backup)
            self.assertNotIn(route,forum.inventory(c)[1])
            backup.rename(image)
            self.assertIn(route,forum.inventory(c)[1])
            s.remember(c,'nsfw:veto:'+nsfw_policy.identity(deluxe),'Source conflict')
            self.assertNotIn(route,forum.inventory(c)[1])
            with self.assertRaises(ValueError):family_category.attach_confirmed_snapshot(c,family,frozen)

    def test_new_exclusion_prevents_stale_positive_feedback(self):
        with s.db(self.path) as c:
            nsfw_policy.remember_review(c,self.item(nsfw=False,nsfw_status='review',nsfw_reason='Нужна сверка'))
            n=nsfw_policy.pending(c)['items'][0]['id']
            nsfw_policy.decide(c,n,'adult','Проверено')
            rejected=self.item(nsfw=False,nsfw_status='excluded',nsfw_reason='Не соответствует возрастному условию')
            nsfw_policy.remember_review(c,rejected)
            self.assertFalse(nsfw_policy.confirmed(nsfw_policy.apply_feedback(c,rejected)))
            with self.assertRaises(ValueError):nsfw_policy.decide(c,n,'adult','Старое решение')

    def test_blank_owner_comment_confirms_category_only(self):
        with s.db(self.path) as c:
            nsfw_policy.remember_review(c,self.item(nsfw=False,nsfw_status='review'))
            review=nsfw_policy.pending(c)['items'][0]
            nsfw_policy.decide(c,review['id'],'adult','')
            saved=s.get(c,nsfw_policy.REVIEW_KIND,review['id'])
            self.assertEqual(saved['reason'],nsfw_policy.OWNER_CATEGORY_REASON)

    def test_specialist_channel_defaults_to_review_without_overriding_owner_or_sale(self):
        item=self.item(url='https://t.me/sugoitoysuncensored/100',nsfw=False,nsfw_status='')
        with s.db(self.path) as c:
            self.assertTrue(nsfw_policy.source_default(item))
            self.assertTrue(nsfw_policy.source_default(dict(item,url='https://t.me/bookarinsfw/20')))
            self.assertFalse(nsfw_policy.source_default(dict(item,url='https://t.me/bookarinsfw_copy/20')))
            self.assertFalse(nsfw_policy.source_default(item,dict(source='https://t.me/other')))
            self.assertEqual(nsfw_policy.apply_source_prior(c,item)['nsfw_status'],'review')
            self.assertEqual(nsfw_policy.apply_source_prior(c,dict(item,nsfw_status='excluded'))['nsfw_status'],'excluded')
            self.assertEqual(nsfw_policy.apply_source_prior(c,dict(item,price=None),dict(source='https://t.me/sugoitoysuncensored',text='Прототип будущей модели'))['nsfw_status'],'')
            s.transfer(c,'interests',self.q,[item])
            rid=nsfw_policy.pending(c)['items'][0]['id']
            nsfw_policy.decide(c,rid,'excluded','Owner exclusion')
            self.assertEqual(nsfw_policy.apply_feedback(c,nsfw_policy.apply_source_prior(c,item))['nsfw_status'],'excluded')

    def test_approved_specialist_rule_preserves_human_labels(self):
        item=self.item(url='https://t.me/sugoitoysuncensored/100',nsfw=False,nsfw_status='')
        with s.db(self.path) as c:
            s.transfer(c,'interests',self.q,[item]);rid=nsfw_policy.pending(c)['items'][0]['id']
            with self.assertRaises(ValueError):nsfw_policy.decide(c,rid,'adult','',source_rule=True)
            s.remember(c,nsfw_policy.SOURCE_RULE_KEY,dict(approved=True))
            self.assertEqual(nsfw_policy.apply_source_prior(c,item)['nsfw_status'],'adult')
            self.assertEqual(nsfw_policy.apply_source_prior(c,dict(item,price=None),dict(source='https://t.me/sugoitoysuncensored',text='Прототип будущей модели'))['nsfw_status'],'')
            nsfw_policy.decide(c,rid,'adult','',source_rule=True)
            key=nsfw_policy.identity(item);row=s.get(c,nsfw_policy.REVIEW_KIND,rid)
            self.assertEqual(row['decision_origin'],'source-rule');self.assertFalse(s.meta(c,'nsfw:feedback:'+key))
            self.assertTrue(s.meta(c,'nsfw:source-rule:'+key));self.assertEqual(nsfw_policy.examples(c),[])
            nsfw_policy.decide(c,rid,'excluded','Ручное исключение')
            self.assertEqual(nsfw_policy.apply_feedback(c,nsfw_policy.apply_source_prior(c,item))['nsfw_status'],'excluded')
            self.assertEqual(s.get(c,nsfw_policy.REVIEW_KIND,rid)['decision_origin'],'owner')

    def test_shared_gallery_for_accessory_only_versions(self):
        base=self.item(variant='Обычная версия',evidence='Артикул 21039. Предзаказ открыт.')
        bonus=dict(base,variant='Бонусная версия с иллюстрированной открыткой')
        self.assertTrue(nsfw_policy.shared_base_gallery([base,bonus]))
        self.assertFalse(nsfw_policy.shared_base_gallery([base,dict(bonus,variant='Версия без одежды')]))
        self.assertFalse(nsfw_policy.shared_base_gallery([base,dict(bonus,evidence='Артикул 21040')]))
        self.assertFalse(nsfw_policy.shared_base_gallery([base,dict(bonus,character='Another figure')]))

    def test_approved_channel_does_not_resolve_other_seller_review(self):
        source=self.item(url='https://t.me/bookarinsfw/20',nsfw=False,nsfw_status='review')
        ordinary=dict(source,url=self.tg+'/51',nsfw_status='review')
        with s.db(self.path) as c:
            nsfw_policy.remember_review(c,ordinary);rid=nsfw_policy.pending(c)['items'][0]['id']
            s.remember(c,nsfw_policy.SOURCE_RULE_KEY,dict(approved=True))
            nsfw_policy.remember_review(c,source)
            row=s.get(c,nsfw_policy.REVIEW_KIND,rid)
            self.assertEqual(row['state'],'pending');self.assertEqual(row['item']['url'],ordinary['url'])
            self.assertFalse(nsfw_policy.source_review_eligible(c,row))

    def test_model_batch_does_not_create_owner_label_or_veto(self):
        item=self.item(nsfw=False,nsfw_status='review',source_fingerprint='current')
        with s.db(self.path) as c:
            nsfw_policy.remember_review(c,item);rid=nsfw_policy.pending(c)['items'][0]['id'];key=nsfw_policy.identity(item)
            with self.assertRaises(ValueError):nsfw_policy.decide(c,rid,'excluded','',model_batch='unapproved')
            s.remember(c,'nsfw:model-batch-approved:batch',dict(decisions={str(rid):'excluded'}))
            nsfw_policy.decide(c,rid,'excluded','',model_batch='batch')
            self.assertEqual(s.get(c,nsfw_policy.REVIEW_KIND,rid)['decision_origin'],'model-rule')
            self.assertFalse(s.meta(c,'nsfw:feedback:'+key));self.assertFalse(s.meta(c,'nsfw:veto:'+key))
            self.assertEqual(nsfw_policy.apply_feedback(c,item)['nsfw_status'],'excluded')
            nsfw_policy.remember_review(c,item)
            self.assertFalse(s.meta(c,'nsfw:veto:'+key))
            changed=dict(item,source_fingerprint='changed',nsfw_status='')
            nsfw_policy.remember_review(c,changed)
            self.assertEqual(s.get(c,nsfw_policy.REVIEW_KIND,rid)['state'],'pending')

    def test_model_batch_reopens_same_text_when_post_photos_change(self):
        import discovery,feed_queue
        from domain import digest
        post=dict(url=self.tg+'/87',source=self.tg,text='Commercial figure',photo_ids=[1,2])
        item=self.item(url=post['url'],source_url=self.tg,source_fingerprint=digest(post['text']),source_photo_count=2,nsfw=False,nsfw_status='review')
        with s.db(self.path) as c:
            s.remember(c,feed_queue.latest_key(post),discovery.fingerprint(post))
            nsfw_policy.remember_review(c,item,post);rid=nsfw_policy.pending(c)['items'][0]['id'];key=nsfw_policy.identity(item)
            s.remember(c,'nsfw:model-batch-approved:batch',dict(decisions={str(rid):'excluded'}))
            nsfw_policy.decide(c,rid,'excluded','',model_batch='batch')
            self.assertEqual(nsfw_policy.apply_feedback(c,item,post)['nsfw_status'],'excluded')
            changed=dict(post,photo_ids=[3,4]);s.remember(c,feed_queue.latest_key(changed),discovery.fingerprint(changed))
            nsfw_policy.remember_review(c,dict(item,nsfw=True,nsfw_status='adult',nsfw_reason='New classifier output'),changed)
            self.assertEqual(s.get(c,nsfw_policy.REVIEW_KIND,rid)['state'],'pending');self.assertFalse(s.meta(c,'nsfw:veto:'+key))

    def test_first_specialist_exclusion_survives_reimport(self):
        item=self.item(url='https://t.me/bookarinsfw/200',nsfw=False,nsfw_status='excluded',nsfw_reason='Explicit exclusion')
        with s.db(self.path) as c:
            s.transfer(c,'interests',self.q,[item])
            key=nsfw_policy.identity(item)
            self.assertTrue(s.meta(c,'nsfw:veto:'+key))
            fresh=dict(item,nsfw_status='',nsfw_reason='')
            self.assertEqual(nsfw_policy.apply_feedback(c,nsfw_policy.apply_source_prior(c,fresh))['nsfw_status'],'excluded')
            self.assertEqual(nsfw_policy.pending(c)['total'],0)

    def test_promotional_collage_is_linked_to_exact_standalone_article(self):
        promo=self.item(url=self.tg+'/100',source_url=self.tg,scale='',photo_scope='shared',price=None,status='preorder',
                        nsfw=False,nsfw_status='review',evidence='Артикул 21746. Предзаказ открыт.')
        standalone=dict(promo,url=self.tg+'/101',scale='1/8',photo_scope='',price=7000)
        with s.db(self.path) as c:
            for item in (promo,standalone):nsfw_policy.remember_review(c,item)
            old=s.meta(c,'nsfw:review:'+nsfw_policy.identity(promo));new=s.meta(c,'nsfw:review:'+nsfw_policy.identity(standalone))
            self.assertEqual(nsfw_policy.link_promotional_review(c,old,new,'21746'),new)
            self.assertEqual(s.get(c,nsfw_policy.REVIEW_KIND,old)['state'],'duplicate')
            self.assertEqual(nsfw_policy.pending(c)['total'],1)
            nsfw_policy.remember_review(c,promo)
            self.assertEqual(nsfw_policy.pending(c)['total'],1)
            self.assertFalse(nsfw_policy.duplicate_promotion(c,dict(promo,price=6500)))
            self.assertFalse(nsfw_policy.duplicate_promotion(c,dict(promo,evidence='Артикул 21747.')))

    def test_tg_history_checkpoint_and_live_cursor(self):
        with s.db(self.path) as c:
            plan=tg_history.start(c,self.q,'tg-run');self.assertEqual(plan['cutoff'],since(12))
            s.remember(c,'cursor:'+self.tg,100)
        def post(i):return dict(id=i,url=self.tg+'/'+str(i),text='Adult Hero',date=now(),photo_ids=[],edited=None)
        pages=[dict(posts=[post(101),post(99)],cursor=99,done=False,messages=2,oldest=now()[:10]),
               dict(posts=[post(98)],cursor=None,done=True,messages=1,oldest=since(12))]
        with patch.object(tg,'reader_enabled',return_value=True),patch.object(tg,'history_page',side_effect=pages) as fetch:
            self.assertTrue(tg_history.tick(self.path));self.assertTrue(tg_history.tick(self.path))
            self.assertEqual(fetch.call_args_list[1].args[2],99)
        with s.db(self.path) as c:
            self.assertFalse(s.meta(c,tg_history.KEY)['active'])
            ids={p['id'] for j in s.rows(c,'jobs') for p in j['posts']}
            self.assertEqual(ids,{98,99})
            self.assertEqual(s.meta(c,'cursor:'+self.tg),100)

    def test_vk_replay_queues_unchanged_records_and_expired_streak(self):
        with s.db(self.path) as c:
            s.remember(c,'vk:browser-cursor:'+self.vk,dict(owner='-99',id=500,checked=now(),started=now()))
            self.assertEqual(vk_dataset.history_verified(c,[self.vk],'r')['run'],'r')
            post=dict(url='https://vk.ru/wall-99_10',ownerId=-99,ownerScreenName='example_shop',text='Adult Hero',date=now(),origin='browser-visible')
            scroll=dict(position=0,extent=5000,viewport=1000,target='document',rendered=1)
            cover=dict(version=2,position=0,viewport=1000,target='document',coreIds=[post['url']],blocked=[],waitMs=400)
            vk_dataset.history_batch(c,self.vk,'r',[post],'scanning',0,scroll=scroll,generation='r',coverage=cover)
            new=vk_dataset.history_nsfw_replay(c,[self.vk],'g',self.q['id'])
            self.assertIsNone(new['sources'][self.vk]['cutoff'])
            self.assertEqual(new['sources'][self.vk]['posts'],1)
            r=vk_dataset.history_batch(c,self.vk,'r',[post],'scanning',0,scroll=scroll,generation='g',coverage=cover)
            self.assertEqual(r['progress']['replay_checked'],1)
            self.assertEqual(sum(len(j['posts']) for j in s.rows(c,'jobs')),1)
            entry={};policy=dict(early_release_stop=True,stop_on_past_estimate=True)
            old=since(4)
            rows=[dict(url=str(i),text='Предзаказ открыт\nПримерная дата релиза: '+old) for i in range(30)]
            self.assertTrue(vk_dataset.history_release_progress(c,'test',self.vk,entry,rows,{'position':0},None,policy))
            self.assertEqual(entry['early_release']['past'],30)
