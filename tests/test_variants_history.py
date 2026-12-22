import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from domain import Item, Settings, now, since
import albums
import storage as s
import vk_dataset


class VariantsAndHistory(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'db'
        s.setup(self.path)
        self.source='https://vk.ru/collectibles'
        with s.db(self.path) as c:
            self.shop=s.save(c,'shops',dict(name='Example',sources=[dict(url=self.source,role='Все товары')]))
            self.interest=s.save(c,'interests',dict(Settings(query='Mira',kind='Персонаж',months=1).model_dump(),
                                                  revision='test',notify=True))
            self.q=s.get(c,'interests',self.interest)

    def test_shared_photo_before_interest_filter_and_manual_assignment(self):
        base=dict(name='Statue',maker='Example Studio',franchise='Example',scale='1/6',
                  url='https://t.me/example/123',vendor='Example',price=5000,status='stock')
        with s.db(self.path) as c:
            hits,_=s.transfer(c,'interests',self.q,[dict(base,character='Mira'),dict(base,character='Alice')])
            self.assertEqual(len(hits),1)
            self.assertEqual(hits[0]['photo_scope'],'shared')
            lot=hits[0]['lot']
            files=['a'*64+'.jpg','b'*64+'.jpg']
            albums.attach(c,lot,files)
            offer=s.library(c)[0]['offers'][0]
            self.assertEqual(offer['photo_scope'],'shared')
            s.assign_photos(c,lot,offer['album_version'],[2])
            assigned=s.library(c)[0]['offers'][0]
            self.assertEqual(assigned['photo_scope'],'assigned')
            self.assertEqual(assigned['photos'],['/api/media/'+files[1]])
            albums.attach(c,lot,[files[0],'c'*64+'.jpg'])
            self.assertEqual(s.library(c)[0]['offers'][0]['photo_scope'],'shared')
            with self.assertRaises(ValueError):
                s.assign_photos(c,lot,offer['album_version'],[1])

    def test_history_dedup_live_reservation_date_and_cutoff(self):
        source=self.source
        def post(n,date):
            return dict(url=f'https://vk.ru/wall-99_{n}',ownerId=-99,ownerScreenName='collectibles',
                        text='Mira',origin='browser-visible',date=date)
        with s.db(self.path) as c:
            baseline=datetime.fromisoformat(now())-timedelta(days=1)
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=10,started=baseline.isoformat(),checked=baseline.isoformat()))
            s.remember(c,'vk:checks',[dict(source=source,owner_id=-88,state='Доступно')])
            self.assertIsNone(vk_dataset.history_owner(c,source))
            with self.assertRaises(ValueError):
                vk_dataset.enqueue(c,source,[post(9,now())])
            s.remember(c,'vk:checks',[dict(source=source,owner_id=-99,state='Доступно')])
            self.assertEqual(vk_dataset.history_owner(c,source),'-99')
            plan=vk_dataset.history_start(c,[source],'history-1')
            self.assertEqual(plan['sources'][source]['cutoff'],since(1))
            old=post(9,(baseline-timedelta(days=2)).isoformat())
            new=post(11,now())
            too_old=post(2,(baseline-timedelta(days=90)).isoformat())
            edge=post(8,(datetime.fromisoformat(since(1)+'T00:00:00+03:00')).astimezone(__import__('datetime').timezone.utc).isoformat())
            result=vk_dataset.history_batch(c,source,'history-1',[old,new,too_old,edge,dict(new,url='https://vk.ru/wall-88_12',ownerId=-88)],'scanning',0)
            self.assertEqual(result['progress']['posts'],4)
            jobs=s.rows(c,'jobs')
            self.assertEqual({p['url'] for j in jobs for p in j['posts']},{old['url'],edge['url']})
            self.assertTrue(all(j['historical'] for j in jobs))
            metrics=dict(position=1400,extent=2000,viewport=600,target='element',rendered=8)
            stalled=vk_dataset.history_batch(c,source,'history-1',[old],'stalled',0,scroll=metrics,stagnant=8)
            self.assertEqual(stalled['jobs'],0)
            self.assertEqual(stalled['progress']['scroll'],metrics)
            self.assertFalse(stalled['active'])
            resumed=vk_dataset.history_retry(c,[source])
            self.assertTrue(resumed['active'])
            self.assertEqual(resumed['sources'][source]['posts'],4)
            self.assertEqual(vk_dataset.history_batch(c,source,'history-1',[old],'scanning',0)['jobs'],0)
            self.assertEqual(s.meta(c,'vk:browser-cursor:'+source)['id'],10)
            self.assertEqual(vk_dataset.enqueue(c,source,[new],watch=True)['jobs'],1)
            self.assertTrue(any(not j['historical'] for j in s.rows(c,'jobs')))
            done=vk_dataset.history_batch(c,source,'history-1',[],'boundary',0)
            self.assertFalse(done['active'])
            self.assertEqual(done['progress']['state'],'boundary')

    def test_visible_resume_keeps_history_identity(self):
        source=self.source
        with s.db(self.path) as c:
            baseline=datetime.fromisoformat(now())-timedelta(days=1)
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=10,started=baseline.isoformat(),checked=baseline.isoformat()))
            plan=vk_dataset.history_start(c,[source],'existing')
            post=dict(url='https://vk.ru/wall-99_9',ownerId=-99,ownerScreenName='collectibles',
                      text='Mira',origin='browser-visible',date=baseline.isoformat())
            result=vk_dataset.history_batch(c,source,'existing',[post],'stalled',0)
            visible=vk_dataset.history_visible(c,[source],'generation')
            self.assertEqual(visible['run'],'existing')
            self.assertEqual(visible['sources'][source]['posts'],1)
            self.assertEqual(visible['mode'],'visible')
            self.assertEqual(vk_dataset.history_batch(c,source,'existing',[post],'visibility',0)['jobs'],0)
            self.assertTrue(s.meta(c,vk_dataset.HISTORY)['active'])
            vk_dataset.history_window(c,'existing','generation','closed')
            self.assertFalse(s.meta(c,vk_dataset.HISTORY)['active'])
            restarted=vk_dataset.history_visible(c,[source],'second-generation')
            self.assertEqual(restarted['run'],'existing')
            self.assertEqual(restarted['sources'][source]['posts'],1)
            self.assertEqual(restarted['generation'],'second-generation')
