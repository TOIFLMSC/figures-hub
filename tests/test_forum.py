"""Forum acceptance tests, no live Telegram or model calls."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

import forum
import forum_inbox
import forum_transport as transport
import storage as s
from domain import Settings,now


class ForumTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(self.path)
        self.enterContext(patch.dict(os.environ,FIGURES_HUB_ALERTS='1'))
        self.topic=self.enterContext(patch.object(transport,'ensure_topic',side_effect=lambda chat,key,title,known=None,reserved=():known or (100+self.topic.call_count if key!=forum.FAVORITES else 99)))
        self.real_send=transport.send
        self.sent=self.enterContext(patch.object(transport,'send',side_effect=lambda *a,**k:[1000+self.sent.call_count*10,1001+self.sent.call_count*10]))
        self.closed=self.enterContext(patch.object(transport,'close_topic'))
        self.deleted=self.enterContext(patch.object(transport,'delete_posts'))
        self.enterContext(patch.object(forum,'_cached_media',return_value=[b'one',b'two']))
        with s.db(self.path) as c:
            s.remember(c,'forum:config',dict(chat='-100123456',inbox='-100654321',cursor=900,bot_id=42))
            s.remember(c,'notifications:settings',dict(delivery_interval=0))
            self.q=self.add(c,'Aragorn','Персонаж','Lord of the Rings')

    def add(self,c,name,kind,franchise=''):
        q=dict(Settings(query=name,kind=kind,notify=True).model_dump(),revision='test',canonical=name,franchise=franchise)
        q['id']=s.save(c,'interests',q)
        return q

    def item(self,version='A',**kw):
        d=dict(name='Aragorn Forest Studio Version '+version,maker='Forest Studio',character='Aragorn',franchise='Lord of the Rings',variant='Version '+version,
            scale='1/6',height_cm=32,vendor='Store',url='https://shop.example/'+version,status='preorder',price=21000,currency='RUB',fee=0,shipping=0,condition='new',date=now()[:10])
        d.update(kw)
        return d

    def ingest(self,*items):
        with s.db(self.path) as c:
            return s.transfer(c,'interests',self.q,items,live=True)[0]

    def drain(self,n=30):
        for _ in range(n):
            if not forum.tick(self.path):break

    def test_held_receipts_do_not_send_or_reuse_ids(self):
        self.ingest(self.item())
        self.drain()
        with s.db(self.path) as c:
            row=c.execute('SELECT * FROM forum_posts').fetchone()
            key=(row['route'],row['family'])
            pending=dict(text='Публикация',started=now(),snapshot=dict(test=True))
            c.execute("UPDATE forum_posts SET state='unknown',pending=?",(s.dump(pending),))
            s.remember(c,'notifications:hold',True)
        with patch.object(transport,'recover_held',return_value=({key:json.loads(row['ids'])},0)):
            self.assertEqual(forum.reconcile_held(self.path)['recovered'],0)
        with patch.object(transport,'recover_held',return_value=({key:[700,701]},90)):
            self.assertEqual(forum.reconcile_held(self.path),dict(recovered=1,retry_after=90))
        with s.db(self.path) as c:
            saved=c.execute('SELECT * FROM forum_posts').fetchone()
            self.assertEqual(saved['state'],'sent')
            self.assertEqual(json.loads(saved['ids']),json.loads(row['ids'])+[700,701])
            self.assertTrue(s.meta(c,'notifications:hold'))
        self.assertEqual(self.sent.call_count,1)
        self.deleted.assert_not_called()

    def test_character_topic_and_title_relocation(self):
        self.ingest(self.item(),self.item('B'))
        self.drain()
        self.assertEqual(self.sent.call_count,1)
        first=self.sent.call_args.args[1]
        self.assertIn('Version A',self.sent.call_args.args[2]);self.assertIn('Version B',self.sent.call_args.args[2])
        with s.db(self.path) as c:
            title=self.add(c,'Lord of the Rings','Тайтл')
            s.refresh_links(c,title)
        self.drain()
        self.assertEqual(self.sent.call_count,2)
        self.assertNotEqual(first,self.sent.call_args.args[1])
        self.closed.assert_called_once_with('-100123456',first)
        s.setup(self.path);self.drain();self.assertEqual(self.sent.call_count,2)

    def test_removed_topic_closes_before_unrelated_backfill(self):
        self.ingest(self.item())
        self.drain()
        first=self.sent.call_args.args[1]
        with s.db(self.path) as c:
            other=self.add(c,'Other Hero','Персонаж','Other Story')
            s.transfer(c,'interests',other,[self.item('X',name='Other Hero Model',character='Other Hero',franchise='Other Story')],live=True)
            c.execute('DELETE FROM matches WHERE interest=?',(self.q['id'],))
            c.execute("DELETE FROM records WHERE kind='interests' AND id=?",(self.q['id'],))
        self.assertTrue(forum.tick(self.path))  # create the new active topic
        self.assertTrue(forum.tick(self.path))  # close the retired topic before publishing
        self.closed.assert_called_once_with('-100123456',first)
        self.assertEqual(self.sent.call_count,1)
        self.drain()
        self.assertEqual(self.sent.call_count,2)

    def test_relocation_precedes_backfill_and_keeps_old_topic_until_delivered(self):
        self.ingest(self.item())
        self.drain()
        first=self.sent.call_args.args[1]
        with s.db(self.path) as c:
            other=self.add(c,'Other Hero','Персонаж','Other Story')
            s.transfer(c,'interests',other,[self.item('X',name='Other Hero Model',character='Other Hero',franchise='Other Story')],live=True)
            title=self.add(c,'Lord of the Rings','Тайтл')
            s.refresh_links(c,title)
        forum.tick(self.path);forum.tick(self.path)  # create topics
        self.closed.assert_not_called()
        forum.tick(self.path)
        self.assertIn('Aragorn',self.sent.call_args.args[2])
        self.closed.assert_not_called()
        forum.tick(self.path)
        self.closed.assert_called_once_with('-100123456',first)

    def test_confirmed_root_migrates_even_with_uncertain_update_and_new_disabled(self):
        self.ingest(self.item())
        self.drain()
        with s.db(self.path) as c:
            c.execute("UPDATE forum_posts SET state='unknown',retry=? WHERE route=?",(10**12,'character:'+str(self.q['id'])))
            s.remember(c,'notifications:settings',dict(delivery_interval=0,new=False))
            title=self.add(c,'Lord of the Rings','Тайтл')
            s.refresh_links(c,title)
        forum.tick(self.path)
        self.assertEqual(self.sent.call_count,1)
        forum.tick(self.path)
        self.assertEqual(self.sent.call_count,2)
        self.closed.assert_not_called()
        forum.tick(self.path)
        self.closed.assert_called_once()

    def test_relocation_not_blocked_by_older_available_offer(self):
        self.ingest(self.item(date='2026-12-01'))
        self.drain()
        self.ingest(self.item(url='https://shop.example/archive',date='2026-12-20',status='archive'))
        with s.db(self.path) as c:
            title=self.add(c,'Lord of the Rings','Тайтл')
            s.refresh_links(c,title)
        self.drain()
        self.assertEqual(self.sent.call_count,1)
        self.closed.assert_called_once()

    def test_unconfirmed_forward_caption_link_never_imported(self):
        with patch.object(transport,'inbox_page',return_value=([dict(id=901,group='hidden',url='',caption='https://t.me/shop/1')],901)):
            self.assertTrue(forum_inbox.poll(self.path))
        with s.db(self.path) as c:
            row=c.execute('SELECT url,state FROM forum_inbox').fetchone()
            self.assertEqual(tuple(row),('','Нужна проверка'))

    def test_report_handles_reserved_send_without_root(self):
        data=self.ingest(self.item())[0]
        with s.db(self.path) as c:
            family=c.execute('SELECT family FROM family_members WHERE edition=?',(data['key'],)).fetchone()[0]
            route='character:'+str(self.q['id'])
            c.execute("INSERT INTO forum_topics(route,title,thread,state) VALUES(?,?,?,'ready')",(route,'Aragorn',123))
            c.execute("INSERT INTO forum_posts(route,family,state,updated) VALUES(?,?,'sending',?)",(route,family,now()))
            report=forum.report(c)
            self.assertEqual(report['topics'][0]['sent'],0)
            self.assertEqual(report['pending'],1)

    def test_worker_survives_sqlite_busy(self):
        import sqlite3
        import worker
        w=worker.Worker(self.path,True)
        def stop_worker(*args):
            w.stop.set();return False
        with patch.object(worker,'run_job',side_effect=[sqlite3.OperationalError('database is locked'),False]) as call,patch.object(w.stop,'wait',side_effect=lambda delay:w.stop.set() if call.call_count==2 else None):
            w.loop()
        self.assertEqual(call.call_count,2)

    def test_explicit_subscriber_initialization_keeps_new_group(self):
        with s.db(self.path) as c:
            s.remember(c,'forum:config',dict(chat='-100123456',legacy_chat='-100654321',bot_id=42))
            s.remember(c,'forum:setup',dict(inbox='-100654321',chat='-100123456'))
            forum._record(c,forum.FAVORITES,'f','Figure','Публикация','Отправлено',[1])
        with self.assertRaises(ValueError):
            forum.connect_subscriber_inbox(self.path)
        auth=dict(chat='-100654321',title='Аниме Фигурки',account_id=42)
        with patch.object(transport,'authorize_subscriber_inbox',return_value=(auth,901)) as authorize:
            result=forum.connect_subscriber_inbox(self.path,approved=True)
            self.assertEqual(result['inbox'],'-100654321')
            self.assertEqual(result['chat'],'-100123456')
            self.assertEqual(result['inbox_authorization'],auth)
            self.assertIsNotNone(authorize.call_args.args[1])
        with s.db(self.path) as c:
            self.assertEqual(s.meta(c,'forum:inbox-cursor'),901)
            self.assertFalse(s.meta(c,'notifications:hold',False))

    def test_subscriber_scope_denies_other_channel_or_account(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from telethon import types
        from datetime import datetime,timezone
        target=SimpleNamespace(title='Аниме Фигурки',creator=False,username=None,broadcast=True,left=False)
        client=AsyncMock()
        client.get_me.return_value=SimpleNamespace(id=42)
        client.return_value=SimpleNamespace(participant=types.ChannelParticipantSelf(42,1,datetime.now(timezone.utc)))
        auth=dict(chat='-100654321',title='Аниме Фигурки',account_id=42)
        with patch.object(transport,'peer',new=AsyncMock(return_value=target)):
            self.assertIs(asyncio.run(transport._inbox_peer(client,'-100654321',auth)),target)
            with self.assertRaises(transport.tg.TelegramError):
                asyncio.run(transport._inbox_peer(client,'-100654322',auth))
            with self.assertRaises(transport.tg.TelegramError):
                asyncio.run(transport._inbox_peer(client,'-100654321',dict(auth,account_id=43)))
            with self.assertRaises(transport.tg.TelegramError):
                asyncio.run(transport._inbox_peer(client,'-100654321',None))

    def test_availability_favorite_sync_and_exact_ids(self):
        d=self.ingest(self.item(status='archive'),self.item('B',deadline='2020-01-01'))
        self.drain();self.assertEqual(self.sent.call_count,0)
        with s.db(self.path) as c:
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(d[0]['key'],))
        self.drain();self.assertEqual(self.sent.call_count,1);self.assertEqual(self.sent.call_args.args[1],99)
        self.ingest(self.item(status='stock',price=19000))
        self.drain();self.assertEqual(self.sent.call_count,3)
        with s.db(self.path) as c:
            c.execute('UPDATE editions SET favorite=0')
        self.drain()
        self.deleted.assert_called_once()
        self.assertEqual(self.deleted.call_args.args[:3],('-100123456',99,42))
        self.assertEqual(set(self.deleted.call_args.args[3]),{1010,1011,1020,1021})
        with s.db(self.path) as c:
            row=c.execute("SELECT state FROM forum_posts WHERE route='favorites'").fetchone();self.assertEqual(row[0],'deleted')
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(d[0]['key'],))
        self.drain();self.assertEqual(self.sent.call_count,4)

    def test_uncertain_send_reconciles_without_retry(self):
        self.ingest(self.item())
        self.sent.side_effect=__import__('telegram_bridge').TelegramError('uncertain',uncertain=True)
        self.drain();self.assertEqual(self.sent.call_count,1)
        with s.db(self.path) as c:
            c.execute("UPDATE forum_posts SET retry=0 WHERE state='unknown'")
        with patch.object(transport,'recover',return_value=[700,701]):self.drain()
        self.assertEqual(self.sent.call_count,1)
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT root FROM forum_posts').fetchone()[0],700)

    def test_inbox_idempotence_and_franchise_identity(self):
        item=self.item(character='Aragorn / Арагорн')
        with s.db(self.path) as c:
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(901,'901',?,'В работе')",(item['url'],))
            forum_inbox.commit(c,dict(id=901),[item],[])
            forum_inbox.commit(c,dict(id=901),[item],[])
            self.assertEqual(len(s.rows(c,'interests')),1)
            self.assertEqual(c.execute('SELECT count(*) FROM editions WHERE favorite=1').fetchone()[0],1)
            other=self.item(character='Aragorn',franchise='Unrelated Show')
            q=forum_inbox._interest(c,other)
            self.assertNotEqual(q['id'],self.q['id'])
            self.assertEqual(len(s.rows(c,'interests')),2)

    def test_manual_old_offer_outside_interest_filters_is_favorite(self):
        item=self.item(date='2020-01-01')
        with s.db(self.path) as c:
            self.q['budget']=1
            s.save(c,'interests',self.q)
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(901,'901',?,'В работе')",(item['url'],))
            forum_inbox.commit(c,dict(id=901),[item],[])
            self.assertEqual(c.execute('SELECT count(*) FROM editions WHERE favorite=1').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],0)

    def test_uncertain_favorite_removed_then_readded(self):
        d=self.ingest(self.item(status='archive'))[0]
        with s.db(self.path) as c:
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(d['key'],))
        self.drain();self.assertEqual(self.sent.call_count,1)
        self.sent.side_effect=__import__('telegram_bridge').TelegramError('uncertain',uncertain=True)
        self.ingest(self.item(status='archive',price=19000));self.drain()
        with s.db(self.path) as c:
            c.execute('UPDATE editions SET favorite=0')
            c.execute("UPDATE forum_posts SET retry=0 WHERE state='unknown'")
        self.drain();self.deleted.assert_called_once()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM forum_orphans').fetchone()[0],1)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(d['key'],))
            s.remember(c,'forum:next',0)
        self.sent.side_effect=None;self.sent.return_value=[900,901]
        self.drain();self.assertEqual(self.sent.call_count,3)
        with s.db(self.path) as c:
            self.assertEqual(c.execute("SELECT root FROM forum_posts WHERE route='favorites'").fetchone()[0],900)

    def test_private_poll_checkpoint(self):
        with patch.object(transport,'inbox_page',return_value=([dict(id=901,group='one',url='https://t.me/shop/1',caption=''),dict(id=902,group='one',url='https://t.me/shop/2',caption='caption')],902)):
            self.assertTrue(forum_inbox.poll(self.path))
        with s.db(self.path) as c:
            self.assertEqual(s.meta(c,'forum:inbox-cursor'),902)
            self.assertEqual(c.execute('SELECT url FROM forum_inbox').fetchone()[0],'https://t.me/shop/2')

    def test_transport_topic_silent_and_all_album_ids(self):
        with patch.object(transport.tg,'_bot',return_value=('test','-100123456')),patch.object(transport.tg,'_request',return_value=[5,6]) as request:
            ids=self.real_send('-100123456',99,'caption',[b'a',b'b'],quiet=True,reply_to=321)
            self.assertEqual(ids,[5,6]);body=request.call_args.args[2]
            self.assertIn(b'message_thread_id',body);self.assertIn(b'disable_notification',body);self.assertIn(b'321',body)
            self.assertTrue(request.call_args.kwargs['return_ids'])
