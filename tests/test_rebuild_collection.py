from pathlib import Path
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from PIL import Image

from domain import Item,Settings,now,since
from duplicate_review_live import Review
import discovery
import albums
import feed_queue
import duplicate_review_queue as queue
import nsfw_policy
import review_media
import rebuild_collection as rebuild
import storage as s
import tg_history
import vk_dataset


class RebuildCollectionTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'db.sqlite';s.setup(self.path)
        self.document={'cases':[]};Review(self.path,self.document)
        self.tg_a='https://t.me/shop_a';self.tg_b='https://t.me/shop_b'
        self.vk_a='https://vk.ru/shop_a';self.vk_b='https://vk.ru/shop_b'
        with s.db(self.path) as c:
            self.shop_a=s.save(c,'shops',dict(name='A',sources=[dict(url=u,role='Все товары') for u in (self.tg_a,self.vk_a)]))
            self.shop_b=s.save(c,'shops',dict(name='B',sources=[dict(url=u,role='Все товары') for u in (self.tg_b,self.vk_b)]))
            for label,kind,months,shops,extra in [('First','Тема',12,[self.shop_a],{}),('Second','Тема',6,[self.shop_b],{}),('NSFW','NSFW',12,[],{'nsfw_vk_until_release':True})]:
                q=dict(Settings(query=label,kind=kind,months=months,shop_ids=shops).model_dump(),revision=label,paused=False,**extra)
                s.save(c,'interests',q)

    def test_rebuild_refreshes_revisions_one_time_and_combines_vk_boundaries(self):
        with s.db(self.path) as c:
            plan=rebuild.start_collection(c,self.document,[self.vk_a,self.vk_b],'generation')
            self.assertEqual(set(plan['tg_sources']),{self.tg_a,self.tg_b});self.assertTrue(s.meta(c,'notifications:hold'))
            tg=s.meta(c,tg_history.KEY);vk=s.meta(c,vk_dataset.HISTORY)
            self.assertEqual(tg['sources'][self.tg_b]['cutoff'],since(12))
            self.assertEqual(vk['sources'][self.vk_b]['cutoff'],since(6))
            self.assertTrue(vk['sources'][self.vk_b]['require_release']);self.assertTrue(vk['sources'][self.vk_b]['require_date'])
            self.assertEqual(rebuild.start_collection(c,self.document,[self.vk_a,self.vk_b],'other'),plan)
            self.assertFalse(rebuild.status(c,self.document)['ready_to_reset'])
            entry=vk['sources'][self.vk_a]
            self.assertEqual(vk_dataset.combined_boundary(entry,False,True),'')
            self.assertEqual(vk_dataset.combined_boundary(entry,True,False),'cutoff_and_release')
            self.assertNotIn('First',plan['revisions'].values())

    def test_replay_queues_even_previous_seen_and_preserves_live_checkpoint(self):
        post=dict(id=10,url=self.tg_a+'/10',text='Example post',date=now(),historical=True)
        with s.db(self.path) as c:
            q=next(q for q in s.rows(c,'interests') if q['query']=='First')
            s.remember(c,discovery.seen_key(q,dict(post,source=self.tg_a)),True)
            s.remember(c,'cursor:'+self.tg_a,15)
            old=Item(name='First',maker='Studio',character='First',franchise='Story',vendor='Shop',url=self.tg_a+'/14',source_url=self.tg_a,status='stock',price=100,date=now()[:10]).normalized()
            s.store_item(c,old)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(old['key'],))
            rebuild.start_collection(c,self.document,[self.vk_a,self.vk_b],'g')
        page=dict(posts=[post,dict(post,id=16,url=self.tg_a+'/16')],cursor=None,done=True,messages=2,oldest=now()[:10])
        with patch.object(tg_history.tg,'reader_enabled',return_value=True),patch.object(tg_history.tg,'history_page',return_value=page):
            tg_history.tick(self.path)
            tg_history.tick(self.path)
        with s.db(self.path) as c:
            jobs=[j for j in s.rows(c,'jobs') if j.get('rebuild_generation')=='g']
            self.assertTrue(jobs)
            self.assertTrue(any(p['id']==10 for j in jobs for p in j['posts']))
            source_a=[p for j in jobs for p in j['posts'] if p['source']==self.tg_a]
            self.assertTrue(source_a);self.assertEqual({p['id'] for p in source_a},{10,16})
            self.assertEqual(s.meta(c,'cursor:'+self.tg_a),15)
            self.assertTrue(s.meta(c,tg_history.KEY)['sources'][self.tg_a]['source_reconciled'])
            self.assertEqual(s.library(c)[0]['offers'][0]['status'],'archive')
            self.assertFalse(rebuild.status(c,self.document)['ready_to_reset'])

    def test_pending_review_refuses_start_without_mutating_revisions(self):
        with s.db(self.path) as c:
            s.save(c,'nsfw_reviews',dict(key='pending',state='pending',item={}))
            before={q['id']:q['revision'] for q in s.rows(c,'interests')}
            with self.assertRaisesRegex(ValueError,'Сверка ещё не завершена'):
                rebuild.start_collection(c,self.document,[self.vk_a],'g')
            self.assertEqual({q['id']:q['revision'] for q in s.rows(c,'interests')},before)
            self.assertFalse(s.meta(c,rebuild.KEY))

    def test_media_deferred_review_does_not_block_replay_but_new_photos_do(self):
        item=Item(name='Photo pending',character='Hero',franchise='Story',maker='Studio',vendor='A',
                  url=self.tg_a+'/100',source_url=self.tg_a,source_fingerprint='post-version',
                  source_photo_count=1,nsfw_status='review',status='preorder',price=100,date=now()[:10]).model_dump()
        with s.db(self.path) as c:
            nsfw_policy.remember_review(c,item)
        document={'cases':queue.current_sections(self.path,{'cases':[]},{})}
        self.assertEqual(len(document['cases']),1)
        with s.db(self.path) as c:
            gate=rebuild.review_gate(c,document)
            self.assertEqual((gate['nsfw_pending'],gate['media_deferred']),(0,1))
            self.assertTrue(gate['ready'])
            data=BytesIO();Image.new('RGB',(32,32),'red').save(data,'PNG')
            name=albums.cache(self.path.parent,data.getvalue())
            s.remember(c,review_media.key(item),dict(files=[name]))
            gate=rebuild.review_gate(c,document)
            self.assertEqual((gate['nsfw_pending'],gate['media_deferred']),(1,0))
            self.assertFalse(gate['ready'])

    def test_old_empty_manifest_cannot_hide_new_candidate_pair(self):
        frames=[]
        for color in ('red','blue'):
            data=BytesIO();Image.new('RGB',(32,32),color).save(data,'PNG');frames.append(albums.cache(self.path.parent,data.getvalue()))
        with s.db(self.path) as c:
            q=next(q for q in s.rows(c,'interests') if q['query']=='First')
            for i,name in enumerate(('First in robe','First seated')):
                item=Item(name=name,maker='Studio',character='First',franchise='Story',scale='1/6',height_cm=20,
                          url=self.tg_a+'/'+str(i+1),vendor='A',price=100,status='stock',date=now()[:10]).normalized()
                s.store_item(c,item);albums.attach(c,item['lot'],frames)
                c.execute('INSERT INTO matches VALUES(?,?,?)',(q['id'],item['lot'],1))
        with s.db(self.path) as c:
            gate=rebuild.review_gate(c,self.document)
            self.assertEqual(gate['unanswered'],0);self.assertEqual(gate['uncovered'],1);self.assertFalse(gate['ready'])

    def test_library_preflight_requires_product_photo_not_excluded_advertising(self):
        frames=[]
        for color in ('red','blue'):
            data=BytesIO();Image.new('RGB',(32,32),color).save(data,'PNG');frames.append(albums.cache(self.path.parent,data.getvalue()))
        albums.mark_promotional(self.path.parent,frames[0],'Confirmed advertisement')
        with s.db(self.path) as c:
            q=dict(Settings(query='First Hero',kind='Персонаж',notify=True).model_dump(),revision='photo-preflight',canonical='First Hero')
            q['id']=s.save(c,'interests',q)
            items,_=s.transfer(c,'interests',q,[dict(name='First Hero',maker='Studio',character='First Hero',franchise='Story',vendor='A',url=self.tg_a+'/100',price=100,status='preorder',date=now()[:10])],live=True)
            item=items[0]
            albums.attach(c,item['lot'],[frames[0]])
            self.assertEqual(rebuild.library_progress(c)['with_photos'],0)
            self.assertFalse(rebuild.library_progress(c)['ready'])
            albums.attach(c,item['lot'],frames)
            self.assertEqual(rebuild.library_progress(c)['with_photos'],1)
            self.assertTrue(rebuild.library_progress(c)['ready'])
            s.remember(c,'photo-assignment:'+item['lot'],['/api/media/'+frames[0]])
            self.assertFalse(rebuild.library_progress(c)['ready'])
            s.remember(c,'photo-assignment:'+item['lot'],['/api/media/'+frames[1]])
            self.assertTrue(rebuild.library_progress(c)['ready'])
