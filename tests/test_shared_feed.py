"""Regression tests for shared feed processing and unlimited usage tracking."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, call, patch
import os
from telethon import types
from telethon.errors import ChannelPrivateError
import budget
import discovery
import feed_queue
import rebuild_collection
import storage as s
import tg_history
import worker
from domain import Settings,now


class SharedFeedTests(TestCase):
    def setUp(self):
        root=Path(self.enterContext(TemporaryDirectory()))
        self.path=root/'db.sqlite'
        s.setup(self.path)
        self.enterContext(patch.dict(os.environ,TIRAZH_CODEX='1',TIRAZH_CALLS_PER_DAY='unlimited',
                                    FIGURES_HUB_CALL_CAP='unlimited',FIGURES_HUB_ALERTS='0'))
        self.source='https://t.me/test_shop'
        self.url=self.source+'/100'
        self.post=dict(url=self.url,text='Mira from Test',date=now(),id=100)
        self.item=dict(name='Mira',character='Mira',franchise='Test',maker='Studio',url=self.url,
                       date=now()[:10],status='stock',price=12000,currency='RUB')
        with s.db(self.path) as c:
            s.remember(c,'schedule',dict(active=True,monitor=True,daily_limit=None))
            self.shop=dict(name='Shop',sources=[dict(url=self.source,role='Все данные')])
            self.shop['id']=s.save(c,'shops',self.shop)
            self.ids=[]
            for query,kind in [('Mira','Персонаж'),('Test','Тайтл'),('Unrelated','Тема')]:
                self.ids.append(s.save(c,'interests',dict(Settings(query=query,kind=kind,notify=True).model_dump(),revision=query)))

    def enqueue(self):
        with s.db(self.path) as c:
            return feed_queue.enqueue(c,self.source,self.shop,[self.post])

    def two_channels(self, failure):
        second='https://t.me/other_shop'
        self.shop['sources'].append(dict(url=second,role='Все данные'))
        with s.db(self.path) as c:
            s.save(c,'shops',self.shop)
            s.remember(c,'cursor:'+self.source,100)
            s.remember(c,'cursor:'+second,99)
        original=self.enqueue()[0]
        self.enterContext(patch.object(worker.vk_bridge,'enabled',return_value=False))
        self.enterContext(patch.object(worker.tg,'_reader',return_value=('fake',)))
        self.enterContext(patch.object(worker.tg,'_blocked_until',0.0))
        client=AsyncMock()
        self.enterContext(patch('telethon.TelegramClient',return_value=client))
        public=types.Channel(2,'Other',None,None,username='other_shop',broadcast=True)
        client.get_entity.side_effect=[failure,public,public]

        async def messages(peer, **options):
            if options.get('min_id',0)<100:
                yield SimpleNamespace(id=100,raw_text=self.post['text'],date=datetime.fromisoformat(self.post['date']),
                                      grouped_id=None,photo=None)
        client.iter_messages=messages
        return second,original,client.get_entity

    def assert_queued_once(self, original, second):
        with s.db(self.path) as c:
            jobs=s.rows(c,'jobs')
            self.assertEqual(len(jobs),2)
            self.assertEqual(s.get(c,'jobs',original['id']),original)
            self.assertEqual([p['url'] for j in jobs if j['state']=='В очереди' for p in j['posts'] if p['source']==second],
                             [second+'/100'])

    def test_live_skips_forbidden_channel_without_losing_queued_posts(self):
        second,original,resolve=self.two_channels(types.ChannelForbidden(1,1,'Unavailable',broadcast=True))
        for _ in range(2):
            worker.receive(self.path,drain=False)
            with s.db(self.path) as c:
                self.assertEqual(s.meta(c,'cursor:'+self.source),100)
                self.assertEqual(s.meta(c,'cursor:'+second),100)
                self.assertGreater(s.meta(c,'retry:'+self.source),0)
                self.assertTrue(s.meta(c,worker.watchpilot.KEY)['channels'][self.source]['error'])
            self.assert_queued_once(original,second)
        self.assertEqual(resolve.await_args_list,[call('@test_shop'),call('@other_shop'),call('@other_shop')])

    def test_history_skips_private_channel_and_keeps_its_checkpoint(self):
        second,original,resolve=self.two_channels(ChannelPrivateError(None))
        with s.db(self.path) as c:
            plan=tg_history.start_all(c,'test')
            plan['sources'][self.source].update(state='scanning',cursor=90)
            s.remember(c,tg_history.KEY,plan)
        self.assertFalse(tg_history.tick(self.path))
        self.assertTrue(tg_history.tick(self.path))
        self.assertFalse(tg_history.tick(self.path))
        self.assertEqual(resolve.await_args_list,[call('@test_shop'),call('@other_shop')])
        with s.db(self.path) as c:
            plan=s.meta(c,tg_history.KEY)
            self.assertTrue(plan['active'])
            failed=plan['sources'][self.source]
            self.assertEqual((failed['state'],failed['cursor'],failed['pages']),('scanning',90,0))
            self.assertTrue(failed['error'])
            self.assertGreater(failed['retry'],0)
            self.assertEqual(plan['sources'][second]['state'],'boundary')
            self.assertEqual(s.meta(c,'cursor:'+second),99)
        self.assert_queued_once(original,second)

    def test_repost_selects_later_feed_and_moves_post_ahead_of_siblings(self):
        posts=[dict(self.post,id=i,url=f'{self.source}/{i}',text=f'Mira {i}') for i in range(100,118)]
        with s.db(self.path) as c:
            jobs=feed_queue.enqueue(c,self.source,self.shop,posts)
            self.assertEqual(len(jobs),2)
            url=jobs[1]['posts'][-1]['url']
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(1,'1',?,'Ожидает')",(url,))
        with patch.object(worker.local_extract,'extract',return_value=(None,'')), \
             patch.object(worker.budget,'invoke',return_value=dict(items=[])) as extract:
            self.assertTrue(worker.run_job(self.path))
        self.assertEqual(extract.call_args.args[3]['posts'][0]['url'],url)
        with s.db(self.path) as c:
            self.assertEqual(s.get(c,'jobs',jobs[0]['id'])['state'],'В очереди')

    def begin_rebuild(self):
        with s.db(self.path) as c:
            s.remember(c,'rebuild:collection',dict(phase='collecting',generation='generation',revisions={str(q['id']):q['revision'] for q in s.rows(c,'interests')}))

    def test_scoped_collection_filters_all_ingress_and_retains_old_library(self):
        import app, comparisons, vk_dataset, watchpilot, collection_sources
        vk='https://vk.ru/allowed'
        removed='https://vk.ru/removed'
        website='https://shop.example'
        with s.db(self.path) as c:
            shop=dict(self.shop,sources=self.shop['sources']+[dict(url=url,role='Все данные') for url in (vk,removed,website)])
            s.save(c,'shops',shop)
            q=s.get(c,'interests',self.ids[0])
            old=dict(self.item,url=website+'/123')
            s.transfer(c,'interests',q,[old])
            s.remember(c,collection_sources.KEY,dict(sources={self.source:shop['id'],vk:shop['id']},walls={vk:-99}))
            self.assertEqual(app.vk_wall_sources(c),[vk])
            self.assertEqual(set(comparisons.sources(c)),{vk,self.source})
            self.assertEqual({v['url'] for v in watchpilot.report(c)['channels']},{vk,self.source})
            self.assertEqual(set(tg_history.start_all(c,'test')['sources']),{self.source})
            self.assertEqual(set(vk_dataset.history_plan(c,[vk,removed])),{vk})
            s.remember(c,vk_dataset.HISTORY,dict(active=False,sources={vk:dict(state='scanning'),removed:dict(state='waiting')}))
            stopped=vk_dataset.history_status(c,[vk])
            self.assertFalse(stopped['active'])
            self.assertEqual(list(stopped['sources']),[vk])
            s.remember(c,'vk:browser-cursor:'+vk,dict(owner='-12'))
            self.assertIsNone(vk_dataset.history_owner(c,vk))
            stale=dict(active=True,verified=True,mode='visible',parallel=3,run='old',
                       sources={vk:dict(state='boundary'),removed:dict(state='scanning')})
            for start in (vk_dataset.history_start,vk_dataset.history_visible,vk_dataset.history_verified):
                s.remember(c,vk_dataset.HISTORY,stale)
                fresh=start(c,[vk],'new')
                self.assertEqual(fresh['run'],'new')
                self.assertEqual(list(fresh['sources']),[vk])
            with patch.object(worker.vk_bridge,'resolve',return_value=-12),patch.object(worker.vk_bridge,'_call') as request:
                with self.assertRaises(worker.vk_bridge.VKError):
                    worker.vk_bridge.poll(vk,None,expected_owner=-99)
                request.assert_not_called()
            with self.assertRaises(ValueError):vk_dataset.enqueue(c,removed,[])
            self.assertEqual(feed_queue.enqueue(c,removed,shop,[self.post]),[])
            self.assertEqual(feed_queue.enqueue(c,self.source,shop,[dict(self.post,url='https://t.me/other/123')]),[])
            wrong=dict(self.item,url='https://vk.ru/wall-12_4',source_url=vk)
            self.assertEqual(s.transfer(c,'interests',q,[wrong,dict(old,url=website+'/456')]),([],0))
            self.assertEqual([d['url'] for g in s.library(c) for d in g['offers']],[old['url']])
            s.enqueue(c,'interests',q['id'])
        with patch.object(worker,'config',return_value=dict(codex=True,telegram=True)), \
             patch.object(worker.vk_bridge,'enabled',return_value=False), \
             patch.object(discovery,'collect',return_value=([dict(self.post,source=self.source)],{},[])), \
             patch.object(worker.budget,'invoke') as invoke:
            invoke.side_effect=[dict(canonical='Mira',aliases=[],franchise='Test'),
                                dict(items=[self.item,dict(self.item,url=website+'/456')])]
            worker.run_job(self.path)
            self.assertEqual([call.args[2] for call in invoke.call_args_list],['expand','extract'])
        with s.db(self.path) as c:
            self.assertEqual({d['url'] for g in s.library(c) for d in g['offers']},{old['url'],self.url})

    def test_busy_feed_keeps_only_committed_checkpoint(self):
        import sqlite3
        job=self.enqueue()[0]
        with patch.object(worker,'run_shared_feed',side_effect=sqlite3.OperationalError('database is locked')):
            self.assertTrue(worker.run_job(self.path))
        with s.db(self.path) as c:
            current=s.get(c,'jobs',job['id'])
            self.assertEqual(current['state'],'В очереди')
            self.assertEqual([p['url'] for p in current['posts']],[self.url])
            s.save(c,'jobs',dict(current,retry=0))
        original=s.save
        def fail_commit(c,kind,obj):
            result=original(c,kind,obj)
            if kind=='jobs' and obj.get('state')=='Готово':
                raise sqlite3.OperationalError('database is locked')
            return result
        answer=dict(items=[dict(self.item,interest_ids=self.ids[:2])],gaps=[])
        with patch.object(worker.ai,'run',return_value=answer),patch.object(s,'save',side_effect=fail_commit):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            current=s.get(c,'jobs',job['id'])
            self.assertEqual(current['state'],'В очереди')
            self.assertEqual(len(current['posts']),1)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],0)
            s.save(c,'jobs',dict(current,retry=0))
        with patch.object(worker.ai,'run',return_value=answer):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertEqual(s.get(c,'jobs',job['id'])['state'],'Готово')
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)

    def test_full_replay_retries_unconfirmed_post_and_accepts_source_gaps(self):
        self.begin_rebuild();job=self.enqueue()[0]
        with patch.object(worker.ai,'run',return_value=dict(items=[dict(self.item,interest_ids=self.ids[:2])],gaps=['Срок доставки неизвестен.'])):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            current=s.get(c,'jobs',job['id'])
            self.assertEqual(current['state'],'В очереди');self.assertFalse(rebuild_collection.job_covered(c,current))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],0)
            self.assertFalse(s.meta(c,discovery.seen_key(s.get(c,'interests',self.ids[0]),self.post)))
            s.save(c,'jobs',dict(current,retry=0))
        result=dict(items=[dict(self.item,interest_ids=self.ids[:2])],gaps=['Срок доставки неизвестен.'],checks=[dict(url=self.url,status='parsed',reason='')])
        with patch.object(worker.ai,'run',return_value=result) as run:
            worker.run_job(self.path)
            self.assertTrue(run.call_args.args[1]['verify_coverage'])
        with s.db(self.path) as c:
            current=s.get(c,'jobs',job['id'])
            self.assertEqual(current['state'],'Частично');self.assertTrue(rebuild_collection.job_covered(c,current))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)

    def test_full_replay_no_match_removes_old_source_link_without_deleting_listing(self):
        self.begin_rebuild()
        with s.db(self.path) as c:
            q=s.get(c,'interests',self.ids[0]);items,_=s.transfer(c,'interests',q,[dict(self.item,source_fingerprint=s.digest(self.post['text']))])
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(items[0]['key'],))
        job=self.enqueue()[0]
        self.post=dict(self.post,text='An unrelated updated announcement')
        self.assertTrue(self.enqueue())
        with patch.object(worker.ai,'run',return_value=dict(items=[],checks=[dict(url=self.url,status='no_match',reason='Объявление больше не соответствует интересу.')])):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertTrue(rebuild_collection.job_covered(c,s.get(c,'jobs',job['id'])))
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],0)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
            offer=s.library(c)[0]['offers'][0]
            self.assertEqual(offer['status'],'archive');self.assertTrue(offer['source_superseded'])
            s.refresh_links(c,s.get(c,'interests',self.ids[0]))
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],0)

    def test_rebuild_version_return_is_processed_again_and_old_job_is_covered(self):
        self.begin_rebuild()
        with s.db(self.path) as c:
            s.remember(c,discovery.seen_key(s.get(c,'interests',self.ids[0]),self.post),True)
        first=self.enqueue()[0];original=dict(self.post)
        def edited_during_model(*args):
            self.post=dict(original,text='Mira from Test — second version');self.assertTrue(self.enqueue())
            self.post=original;self.assertTrue(self.enqueue())
            return dict(items=[dict(self.item,interest_ids=self.ids[:2])],checks=[dict(url=self.url,status='parsed',reason='')])
        with patch.object(worker.ai,'run',side_effect=edited_during_model):worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertFalse(rebuild_collection.job_covered(c,s.get(c,'jobs',first['id'])))
        with patch.object(worker.ai,'run',return_value=dict(items=[dict(self.item,price=13000,interest_ids=self.ids[:2])],checks=[dict(url=self.url,status='parsed',reason='')])) as run:
            worker.run_job(self.path);run.assert_called_once()
        with s.db(self.path) as c:
            self.assertTrue(all(rebuild_collection.job_covered(c,j) for j in s.rows(c,'jobs')))
            self.assertEqual(s.library(c)[0]['offers'][0]['price'],13000)

    def test_invalid_category_review_cannot_count_as_covered(self):
        self.begin_rebuild()
        with s.db(self.path) as c:
            q=s.get(c,'interests',self.ids[2]);s.save(c,'interests',dict(q,kind='NSFW',nsfw_confirmed_only=True))
        job=self.enqueue()[0]
        with patch.object(worker.ai,'run',return_value=dict(items=[dict(self.item,interest_ids=[self.ids[2]],nsfw_status='review',height_cm=3500)],checks=[dict(url=self.url,status='parsed',reason='')])):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertFalse(rebuild_collection.job_covered(c,s.get(c,'jobs',job['id'])))
            self.assertEqual(c.execute("SELECT count(*) FROM records WHERE kind='nsfw_reviews'").fetchone()[0],0)

    def test_noncommercial_post_is_covered_without_model_or_category_review(self):
        self.begin_rebuild()
        with s.db(self.path) as c:
            q=s.get(c,'interests',self.ids[2]);s.save(c,'interests',dict(q,kind='NSFW',nsfw_confirmed_only=True))
        self.post=dict(self.post,text='Анонс фигурки Mira. Фото прототипа. Предзаказ откроется позднее.')
        job=self.enqueue()[0]
        with patch.object(worker.ai,'run') as run:
            worker.run_job(self.path);run.assert_not_called()
        with s.db(self.path) as c:
            self.assertTrue(rebuild_collection.job_covered(c,s.get(c,'jobs',job['id'])))
            self.assertFalse(s.library(c));self.assertEqual(c.execute("SELECT count(*) FROM records WHERE kind='nsfw_reviews'").fetchone()[0],0)

    def test_model_returning_noncommercial_item_does_not_create_nsfw_review(self):
        self.begin_rebuild()
        with s.db(self.path) as c:
            q=s.get(c,'interests',self.ids[2]);s.save(c,'interests',dict(q,kind='NSFW',nsfw_confirmed_only=True))
        job=self.enqueue()[0]
        item=dict(self.item,status='archive',price=None,evidence='Показан прототип, условия продажи отсутствуют.',nsfw_status='review',interest_ids=[self.ids[2]])
        with patch.object(worker.ai,'run',return_value=dict(items=[item],checks=[dict(url=self.url,status='parsed',reason='')])):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertTrue(rebuild_collection.job_covered(c,s.get(c,'jobs',job['id'])))
            self.assertFalse(s.library(c));self.assertEqual(c.execute("SELECT count(*) FROM records WHERE kind='nsfw_reviews'").fetchone()[0],0)

    def test_invalid_feed_reply_isolates_bad_post_and_keeps_valid_result(self):
        second=dict(self.post,id=101,url=self.source+'/101',text='Mira from another post')
        with s.db(self.path) as c:
            job=feed_queue.enqueue(c,self.source,self.shop,[self.post,second])[0]
        def respond(task,payload,*args):
            if any(p['url']==self.url for p in payload['posts']):
                raise worker.ai.InvalidFeedResponse('Непроверенный ответ')
            return dict(items=[dict(self.item,url=second['url'],interest_ids=self.ids[:2])])
        with patch.object(worker.ai,'run',side_effect=respond) as run:
            self.assertTrue(worker.run_job(self.path))
        with s.db(self.path) as c:
            saved=s.get(c,'jobs',job['id'])
            self.assertEqual(saved['state'],'В очереди')
            self.assertEqual([p['url'] for p in saved['posts']],[self.url])
            self.assertEqual(saved['count'],1)
            self.assertEqual(len(s.library(c)),1)
        self.assertEqual(run.call_count,3)

    def test_one_model_call_fans_out_and_replay_is_empty(self):
        self.assertEqual(len(self.enqueue()),1)
        self.assertEqual(self.enqueue(),[])
        with patch.object(worker.ai,'run',return_value=dict(items=[dict(self.item,interest_ids=self.ids[:2])],
                   usage=dict(input_tokens=300,cached_input_tokens=100,output_tokens=50))) as run:
            self.assertTrue(worker.run_job(self.path))
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0],'extract_feed')
            self.assertEqual(len(run.call_args.args[1]['posts']),1)
            self.assertEqual(len(run.call_args.args[1]['interests']),3)
        with s.db(self.path) as c:
            self.assertEqual({r['interest'] for r in c.execute('SELECT interest FROM matches')},set(self.ids[:2]))
            self.assertEqual(len(s.library(c)),1)
            self.assertEqual(budget.report(c)['days'][0]['usage']['cached_input_tokens'],100)
            self.assertIsNone(budget.report(c)['cap'])
        self.assertEqual(self.enqueue(),[])

    def test_pause_during_model_call_does_not_schedule_notifications(self):
        self.enqueue()
        def reply(*args):
            with s.db(self.path) as c:
                s.remember(c,'schedule',dict(active=True,monitor=False,daily_limit=None))
                q=s.get(c,'interests',self.ids[0])
                s.save(c,'interests',dict(q,paused=True))
            return dict(items=[dict(self.item,interest_ids=self.ids[:2])])
        with patch.object(worker.ai,'run',side_effect=reply):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            self.assertEqual({r['interest'] for r in c.execute('SELECT interest FROM matches')},{self.ids[1]})
            self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE status='Ожидает'").fetchone()[0],0)

    def test_old_queue_combines_same_post(self):
        with s.db(self.path) as c:
            for id in self.ids[:2]:
                q=s.get(c,'interests',id)
                s.save(c,'jobs',dict(kind='interests',target=id,label=q['query'],revision=q['revision'],
                  mode='feed',state='В очереди',created=now(),posts=[self.post]))
            feed_queue.migrate_and_prune(c)
            pending=[j for j in s.rows(c,'jobs') if j['state']=='В очереди']
            self.assertEqual(len(pending),1)
            self.assertEqual(len(pending[0]['posts']),1)
            self.assertEqual(pending[0]['interest_count'],2)

    def test_unbounded_calls_and_optional_cap(self):
        with patch.object(worker.ai,'run',return_value={'usage':{'input_tokens':10,'output_tokens':2}}):
            for _ in range(28):
                budget.invoke(self.path,{'label':'example'},'shop',{})
        with s.db(self.path) as c:
            stats=budget.report(c)
            self.assertEqual(stats['count'],28)
            self.assertEqual(stats['days'][0]['usage']['input_tokens'],280)
            s.remember(c,'schedule',dict(daily_limit=28))
        with self.assertRaisesRegex(RuntimeError,'дневной лимит'):
            budget.invoke(self.path,{'label':'example'},'shop',{})

    def test_incoming_post_during_model_is_not_lost(self):
        first=dict(self.post,text='Mira\nПерсонаж: Mira\nИсточник: Test\nПроизводитель: Studio\nПолная стоимость: 12 000 руб',url=self.source+'/99',id=99)
        with s.db(self.path) as c:
            feed_queue.enqueue(c,self.source,self.shop,[first,self.post])
        def reply(*args):
            with s.db(self.path) as c:
                third=dict(self.post,url=self.source+'/101',id=101)
                feed_queue.enqueue(c,self.source,self.shop,[third])
            return dict(items=[dict(self.item,interest_ids=self.ids[:2])])
        with patch.object(worker.ai,'run',side_effect=reply):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            pending=[j for j in s.rows(c,'jobs') if j['state']=='В очереди']
            self.assertEqual(len(pending),1)
            self.assertEqual(pending[0]['posts'][0]['id'],101)

    def test_retry_cannot_overwrite_edited_post(self):
        self.enqueue()
        with patch.object(worker.ai,'run',side_effect=RuntimeError('retry')):
            worker.run_job(self.path)
        self.post=dict(self.post,text='Mira from Test — updated')
        self.enqueue()
        with patch.object(worker.ai,'run',return_value=dict(items=[dict(self.item,price=20000,interest_ids=self.ids[:2])])) as run:
            worker.run_job(self.path)
            run.assert_called_once()
            self.assertFalse(worker.run_job(self.path))
        with s.db(self.path) as c:
            self.assertEqual(s.library(c)[0]['offers'][0]['price'],20000)

    def test_history_snapshot_preserves_pending_live_edit(self):
        with s.db(self.path) as c:
            for id in self.ids:
                q=s.get(c,'interests',id)
                s.save(c,'interests',dict(q,months=0))
        self.enqueue()
        self.post=dict(self.post,text='Mira from Test — newer',historical=True)
        self.assertTrue(self.enqueue())
        with s.db(self.path) as c:
            feed_queue.migrate_and_prune(c)
            pending=[j for j in s.rows(c,'jobs') if j['state']=='В очереди']
            self.assertEqual(len(pending),1)
            self.assertFalse(pending[0]['historical'])

    def test_usage_tracks_model_and_reasoning(self):
        with patch.object(worker.ai,'run',return_value={'usage':{'input_tokens':120,'cached_input_tokens':20,'output_tokens':5}}) as run:
            budget.invoke(self.path,{'label':'benchmark'},'extract_feed',{},model='gpt-6.2-sol',effort='high')
            self.assertEqual(run.call_args.kwargs,dict(model='gpt-6.2-sol',effort='high'))
        with s.db(self.path) as c:
            report=budget.report(c)
            self.assertEqual(report['calls'][0]['effort'],'high')
            self.assertEqual(report['models'][0]['model'],'gpt-6.2-sol')
            self.assertEqual(report['days'][0]['models'][0]['usage']['input_tokens'],120)
