import json
from datetime import date, datetime, timedelta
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
            self.assertEqual(vk_dataset.history_batch(c,source,'existing',[post],'visibility',0,generation='generation')['jobs'],0)
            self.assertTrue(s.meta(c,vk_dataset.HISTORY)['active'])
            vk_dataset.history_window(c,'existing','generation','closed')
            self.assertFalse(s.meta(c,vk_dataset.HISTORY)['active'])
            restarted=vk_dataset.history_visible(c,[source],'second-generation')
            self.assertEqual(restarted['run'],'existing')
            self.assertEqual(restarted['sources'][source]['posts'],1)
            self.assertEqual(restarted['generation'],'second-generation')
            with self.assertRaises(ValueError):
                vk_dataset.history_batch(c,source,'existing',[],'boundary',0)
            with self.assertRaises(ValueError):
                vk_dataset.history_batch(c,source,'existing',[],'boundary',0,generation='generation')
            self.assertTrue(s.meta(c,vk_dataset.HISTORY)['active'])


    def test_verified_coverage_rejects_unread_gap_and_does_not_truncate(self):
        source=self.source
        with s.db(self.path) as c:
            baseline=datetime.fromisoformat(now())-timedelta(days=1)
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=500,started=baseline.isoformat(),checked=baseline.isoformat()))
            plan=vk_dataset.history_verified(c,[source],'verified')
            def post(i,date=baseline.isoformat()):
                return dict(url='https://vk.ru/wall-99_'+str(i),ownerId=-99,ownerScreenName='collectibles',text='Mira',date=date,origin='browser-visible')
            def batch(position,rows,core,*,state='scanning',blocked=()):
                scroll=dict(position=position,extent=8000,viewport=1000,target='document',rendered=len(core))
                cover=dict(version=2,position=position,viewport=1000,coreIds=[post(i)['url'] for i in core],blocked=list(blocked),waitMs=400)
                return vk_dataset.history_batch(c,source,'verified',rows,state,len(blocked),scroll=scroll,generation='verified',coverage=cover)
            with self.assertRaises(ValueError):batch(900,[post(10)],[10])
            result=batch(0,[post(10),post(9)],[10,9]);self.assertEqual(result['progress']['posts'],2)
            with self.assertRaises(ValueError):batch(900,[post(10),post(8)],[10,8])
            with self.assertRaises(ValueError):batch(550,[post(8),post(7)],[8,7])
            with self.assertRaises(ValueError):batch(550,[post(9)],[9,8])
            result=batch(550,[post(9),post(8)],[9,8]);self.assertEqual(result['progress']['posts'],3)
            result=batch(1100,[post(8)],[8,7],state='stalled',blocked=[{'reason':'pending_media'}])
            self.assertEqual(result['progress']['coverage_last']['position'],550)
            self.assertEqual(result['progress']['coverage_blocked'][0]['reason'],'pending_media')
            new_plan=vk_dataset.history_verified(c,[source],'restarted',3,restart=True)
            self.assertEqual(new_plan['run'],'restarted')
            self.assertEqual(new_plan['parallel'],3)
            self.assertEqual(new_plan['sources'][source]['posts'],0)
            self.assertEqual(s.meta(c,'vk:history-previous:verified')['sources'][source]['coverage_last']['position'],550)
            self.assertEqual(len(s.meta(c,'vk:history-seen:verified:'+source)),3)


    def test_verified_media_only_saved_and_boundary_checks_dates(self):
        source=self.source
        with s.db(self.path) as c:
            baseline=datetime.fromisoformat(now())-timedelta(days=1)
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=500,started=baseline.isoformat(),checked=baseline.isoformat()))
            vk_dataset.history_verified(c,[source],'verified')
            one=dict(url='https://vk.ru/wall-99_9',ownerId=-99,ownerScreenName='collectibles',text='',origin='browser-visible',text_state='media-only',photoUrls=['https://a.userapi.com/image.jpg'])
            two=dict(one,url='https://vk.ru/wall-99_8',text='Mira',date=(baseline-timedelta(days=90)).isoformat(),text_state='caption')
            scroll=dict(position=0,extent=8000,viewport=1000,target='document',rendered=2)
            cover=dict(version=2,position=0,viewport=1000,coreIds=[one['url'],two['url']],blocked=[],waitMs=400)
            with self.assertRaises(ValueError):vk_dataset.history_batch(c,source,'verified',[one,two],'boundary',0,scroll=scroll,generation='verified',coverage=cover)
            result=vk_dataset.history_batch(c,source,'verified',[one,two],'scanning',0,scroll=scroll,generation='verified',coverage=cover)
            self.assertEqual(result['progress']['media_only'],1)
            self.assertEqual(result['progress']['posts'],2)
            self.assertIn(one['url'],s.meta(c,'vk:history-media-only:verified:'+source))


    def test_date_only_history_queues_only_posts_in_period(self):
        source=self.source
        with s.db(self.path) as c:
            s.save(c,'interests',dict(self.q,months=12))
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=500,checked=now()))
            plan=vk_dataset.history_verified(c,[source],'verified')
            plan['policy']=dict(date_only=True)
            plan['sources'][source]['cutoff']=since(6)
            s.remember(c,vk_dataset.HISTORY,plan)
            def post(i,day):
                return dict(url=f'https://vk.ru/wall-99_{i}',ownerId=-99,ownerScreenName='collectibles',
                            text='Mira',date=day+'T12:00:00+03:00',origin='browser-visible')
            cutoff=date.fromisoformat(since(6))
            def batch(position,records):
                scroll=dict(position=position,extent=5000,viewport=1000,target='document',rendered=len(records))
                coverage=dict(version=2,position=position,viewport=1000,coreIds=[v['url'] for v in records],blocked=[],waitMs=500)
                return vk_dataset.history_batch(c,source,'verified',records,'scanning',0,scroll=scroll,generation='verified',coverage=coverage)
            inside=post(10,cutoff.isoformat())
            first=post(9,(cutoff-timedelta(days=1)).isoformat())
            second=post(8,(cutoff-timedelta(days=2)).isoformat())
            third=post(7,(cutoff-timedelta(days=3)).isoformat())
            self.assertTrue(batch(0,[inside,first])['active'])
            self.assertTrue(batch(500,[first,second])['active'])
            result=batch(1000,[second,third])
            self.assertFalse(result['active'])
            self.assertEqual(result['progress']['boundary_reason'],'cutoff')
            self.assertEqual([v['url'] for job in s.rows(c,'jobs') for v in job['posts']],[inside['url']])

    def test_verified_metadata_enrichment_and_retry_blocker(self):
        source=self.source
        with s.db(self.path) as c:
            baseline=datetime.fromisoformat(now())-timedelta(days=1)
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=500,started=baseline.isoformat(),checked=baseline.isoformat()))
            vk_dataset.history_verified(c,[source],'verified')
            def post(i,**kw):
                return dict(dict(url='https://vk.ru/wall-99_'+str(i),ownerId=-99,ownerScreenName='collectibles',text='Mira',origin='browser-visible'),**kw)
            def batch(pos,rows,ids,state='scanning',blocked=()):
                scroll=dict(position=pos,extent=5000,viewport=1000,target='document',rendered=len(ids));cover=dict(version=2,position=pos,viewport=1000,coreIds=[post(i)['url'] for i in ids],blocked=list(blocked),waitMs=500)
                return vk_dataset.history_batch(c,source,'verified',rows,state,len(blocked),scroll=scroll,generation='verified',coverage=cover)
            batch(0,[post(10)],[10])
            later=post(10,date=baseline.isoformat(),photoUrls=['https://a.userapi.com/photo.jpg'])
            batch(0,[later],[10]);job=s.rows(c,'jobs')[0];self.assertTrue(job['posts'][0]['date']);self.assertEqual(job['posts'][0]['images'],later['photoUrls'])
            batch(0,[post(10,text='',text_state='media-only')],[10]);self.assertEqual(s.rows(c,'jobs')[0]['posts'][0]['text'],'Mira')
            batch(550,[later],[10,9],state='stalled',blocked=[{'url':post(9)['url'],'reason':'pending_media'}])
            vk_dataset.history_retry(c,[source],'unused')
            with self.assertRaises(ValueError):batch(550,[later,post(8)],[10,8])
            result=batch(550,[later,post(9)],[10,9]);self.assertEqual(result['progress']['coverage_blocked'],[])


    def test_release_cutoff_signal_is_conservative(self):
        today=date(2026,12,22)
        signal=lambda caption:vk_dataset.release_signal({'text':caption},today)
        self.assertEqual(signal('Предзаказ\nПримерная дата релиза: первый - второй квартал 2026'),'past_estimate')
        self.assertEqual(signal('Предзаказ закрыт\nРелиз состоялся: 10.06.2026'),'released')
        self.assertEqual(signal('Предзаказ\nРелиз: 3 квартал 2026'),'unknown')
        self.assertEqual(signal('Предзаказ\nРелиз: 2027'),'unknown')
        self.assertEqual(signal('Предзаказ\n✅ В наличии\nРелиз состоялся: 10.06.2026'),'unknown')
        self.assertEqual(signal('Предзаказ\nРелиз состоялся: 10.06.2026\nОжидаемая дата релиза: январь 2027'),'unknown')
        self.assertEqual(signal('Предзаказ\nРелиз состоялся: 10.06.2026\nРелиз: 2027'),'unknown')
        with s.db(self.path) as c:
            entry={};policy={'early_release_stop':True}
            old=since(4)
            def post(i,caption=None):
                return {'url':str(i),'text':caption or 'Предзаказ закрыт\nРелиз состоялся: '+old}
            def update(rows,pos,prev=None):
                return vk_dataset.history_release_progress(c,'run',self.source,entry,rows,{'position':pos},prev,policy)
            self.assertFalse(update([post(i) for i in range(29)],0))
            self.assertFalse(update([post(i) for i in range(29)],50,{'position':0}))
            self.assertEqual(entry['early_release']['confirmed'],29)
            self.assertFalse(update([post(29,'Предзаказ\nРелиз: '+old)],50))
            self.assertEqual(entry['early_release']['confirmed'],0)
            self.assertTrue(entry['early_release']['advisory'])
            self.assertFalse(update([post(30,'В наличии')],70))
            self.assertEqual(entry['early_release']['past'],0)
            self.assertFalse(update([post(i) for i in range(31,60)],100))
            self.assertFalse(update([post(60)],90,{'position':100}))
            self.assertTrue(update([post(60)],110,{'position':100}))

    def test_date_recheck_keeps_ingest_and_supports_single_card_boundary(self):
        source=self.source
        with s.db(self.path) as c:
            baseline=datetime.fromisoformat(now())-timedelta(days=1)
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=500,started=baseline.isoformat(),checked=baseline.isoformat()))
            vk_dataset.history_verified(c,[source],'verified')
            def post(i,**kw):
                return dict(dict(url='https://vk.ru/wall-99_'+str(i),ownerId=-99,ownerScreenName='collectibles',text='Mira',origin='browser-visible'),**kw)
            def batch(pos,rows,ids):
                scroll=dict(position=pos,extent=5000,viewport=1000,target='document',rendered=len(ids))
                cover=dict(version=2,position=pos,viewport=1000,coreIds=[post(i)['url'] for i in ids],blocked=[],waitMs=500)
                return vk_dataset.history_batch(c,source,'verified',rows,'scanning',0,scroll=scroll,generation=s.meta(c,vk_dataset.HISTORY)['generation'],coverage=cover)
            result=batch(0,[post(10,dateLabels=['20 дек · 13:00'])],[10])
            self.assertEqual(result['progress']['date_hints'],['20 дек · 13:00'])
            repaired=vk_dataset.history_recheck_dates(c,'repaired')
            self.assertEqual(repaired['sources'][source]['posts'],1)
            self.assertNotIn('coverage_last',repaired['sources'][source])
            self.assertEqual(s.meta(c,'vk:history-before-dates:verified')['sources'][source]['coverage_last']['position'],0)
            old=(baseline-timedelta(days=90)).isoformat()
            result=batch(0,[post(10,date=old)],[10])
            self.assertEqual(result['progress']['dated'],1)
            self.assertEqual(result['progress']['date_hints'],[])
            self.assertEqual(result['progress']['state'],'scanning')
            result=batch(500,[post(10,date=old),post(9,date=old)],[10,9])
            self.assertEqual(result['progress']['state'],'boundary')
            self.assertEqual(result['progress']['boundary_reason'],'cutoff')


    def test_known_promo_bridges_verified_wall_areas(self):
        source=self.source
        with s.db(self.path) as c:
            baseline=datetime.fromisoformat(now())-timedelta(days=1)
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=500,started=baseline.isoformat(),checked=baseline.isoformat()))
            vk_dataset.history_verified(c,[source],'verified')
            def post(i):
                return dict(url='https://vk.ru/wall-99_'+str(i),ownerId=-99,ownerScreenName='collectibles',text='Mira',origin='browser-visible')
            def batch(pos,rows,top,bottom,key='promo'):
                scroll=dict(position=pos,extent=5000,viewport=700,target='document',rendered=len(rows))
                cover=dict(version=2,position=pos,viewport=700,target='document',coreIds=[p['url'] for p in rows],
                           blocked=[],waitMs=400,excluded=[dict(reason='business_video_promo',key=key,top=top,bottom=bottom)])
                return vk_dataset.history_batch(c,source,'verified',rows,'scanning',0,scroll=scroll,generation='verified',coverage=cover)
            batch(0,[post(10)],400,1300)
            with self.assertRaises(ValueError):batch(450,[],-50,850,key='wrong')
            result=batch(450,[],-50,850)
            self.assertEqual(result['progress']['posts'],1)
            result=batch(900,[post(9)],-500,400)
            self.assertEqual(result['progress']['posts'],2)
