"""Synthetic forwards, public posts and moderation decisions. No external calls."""
import sqlite3
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from PIL import Image

import forum
import forum_inbox
import my_collection
import nsfw_policy
import reposts
import review_media
import storage as s
from domain import Item


class RepostTests(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'library.sqlite'
        self.url='https://t.me/figures/123'
        self.item=dict(name='Forest Hero',character='Hero',franchise='Forest',maker='Studio',
                       scale='1/6',variant='Standard',url=self.url,vendor='Shop',price=12000,
                       status='preorder',date='2026-05-01')
        self.text='Предзаказ открыт\nСтандартная версия\nПолная стоимость: 12 000 ₽'
        s.setup(self.path)
        with s.db(self.path) as c:
            s.remember(c,'forum:config',dict(chat='-100111',inbox='-100222',cursor=10))
            self.shop=s.save(c,'shops',dict(name='Shop',sources=[dict(url='https://t.me/figures',role='Товары')]))
        self.inbox_page=forum_inbox.transport.inbox_page
        self.page=self.enterContext(patch.object(forum_inbox.transport,'inbox_page'))
        self.recheck=self.enterContext(patch.object(forum_inbox.tg,'recheck'))
        self.album=self.enterContext(patch.object(forum_inbox.tg,'album',return_value=[]))
        self.extract=self.enterContext(patch.object(forum_inbox.local_extract,'extract',return_value=(self.item,'')))
        self.enterContext(patch.object(forum_inbox.budget,'invoke',side_effect=AssertionError('Model call')))
        self.recheck.return_value=([dict(url=self.url,text=self.text,date='2026-05-01')],[])

    def poll(self,number=11,url=None):
        self.page.return_value=([dict(id=number,group=str(number),url=self.url if url is None else url)],number)
        with s.db(self.path) as c:
            s.remember(c,'forum:inbox-next',0)
        self.assertTrue(forum_inbox.poll(self.path))

    def store(self,c,**values):
        defaults=dict(self.item,shop_id=self.shop,source_url='https://t.me/figures',
                      source_fingerprint=s.digest(self.text))
        d=Item.model_validate(dict(defaults,**values)).normalized()
        s.store_item(c,d)
        return d

    def photo(self):
        buffer=BytesIO()
        Image.new('RGB',(48,60),'blue').save(buffer,format='JPEG')
        return buffer.getvalue()

    def test_known_favorite_after_verification_and_no_resurrection(self):
        with s.db(self.path) as c:
            d=self.store(c)
        self.poll()
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertFalse(reposts.pending(c))
            self.assertEqual(reposts.priority_keys(c),{d['key']})
            self.assertEqual(reposts.priority_urls(c),{self.url})
            self.assertEqual(c.execute('SELECT favorite FROM editions').fetchone()[0],1)
            my_collection.favorite(c,d['key'],False,edition=True)
            reposts.deactivate(c,[d['key']])
            forum_inbox.commit(c,dict(id=11),[self.item],[])
            self.assertFalse(reposts.priority_urls(c))
            self.assertFalse(c.execute('SELECT favorite FROM editions').fetchone()[0])
        self.assertFalse(forum_inbox.process(self.path))
        self.poll(12)
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertEqual(reposts.priority_keys(c),{d['key']})
            self.assertEqual(c.execute('SELECT count(*) FROM forum_inbox').fetchone()[0],2)
            c.execute("CREATE UNIQUE INDEX forum_inbox_source ON forum_inbox(url) WHERE url<>''")
            self.assertEqual(tuple(c.execute("SELECT id,album,url,history_url FROM forum_inbox WHERE id=11").fetchone()),
                             (11,'11','',self.url))

    def test_existing_dismissed_rows_compatible_with_legacy_index(self):
        with s.db(self.path) as c:
            c.executemany("INSERT INTO forum_inbox(id,album,url,state,dismissed) VALUES(?,?,?,?,?)",[
                (11,'11',self.url,'В работе',1),(12,'12',self.url,'Ожидает',0)])
        s.setup(self.path)
        with s.db(self.path) as c:
            c.execute("CREATE UNIQUE INDEX forum_inbox_source ON forum_inbox(url) WHERE url<>''")
            self.assertEqual([p['id'] for p in reposts.pending(c)],[12])
            self.assertTrue(reposts.dismiss(c,12))
        self.poll(13)
        self.poll(11)
        s.setup(self.path)
        with s.db(self.path) as c:
            self.assertEqual([p['id'] for p in reposts.pending(c)],[13])
            self.assertEqual([r[0] for r in c.execute("SELECT state FROM forum_inbox WHERE dismissed=1")],
                             ['Отменено','Отменено'])
            self.assertEqual([tuple(r) for r in c.execute("SELECT id,album,url,history_url FROM forum_inbox WHERE dismissed=1 ORDER BY id")],
                             [(11,'11','',self.url),(12,'12','',self.url)])

    def test_pending_survives_restart_and_ordinary_import(self):
        self.poll()
        self.poll(12)
        s.setup(self.path)
        with s.db(self.path) as c:
            self.assertEqual(reposts.pending(c),[dict(id=11,url=self.url,state='Ожидает',error='',photo='')])
            self.assertEqual(reposts.priority_urls(c),{self.url})
            self.assertFalse(s.rows(c,'interests'))
            d=self.store(c)
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertFalse(reposts.pending(c))
            self.assertEqual(reposts.priority_keys(c),{d['key']})
            self.assertEqual(s.rows(c,'interests')[0]['query'],'Hero')
            self.assertTrue(s.rows(c,'jobs')[0]['repost'])
            self.assertEqual(c.execute('SELECT count(*) FROM forum_events').fetchone()[0],1)
        self.assertFalse(forum_inbox.process(self.path))

    def test_verified_source_reuses_saved_edition_without_rerunning_extraction(self):
        with s.db(self.path) as c:
            d=self.store(c)
        self.poll()
        self.assertTrue(forum_inbox.process(self.path))
        self.extract.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(reposts.priority_keys(c),{d['key']})
            self.assertEqual(s.rows(c,'interests')[0]['query'],'Hero')
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)

    def test_ambiguous_batch_and_manual_choice(self):
        from test_repost_composition import prepare_pair
        with s.db(self.path) as c:
            a,b=prepare_pair(c,11)
            self.url=a['url']
        with s.db(self.path) as c:
            self.assertEqual(reposts.pending(c)[0]['state'],'Нужна проверка')
            self.assertFalse(reposts.priority_keys(c))
            self.assertEqual(set(reposts.choices(c,self.url)),{a['key'],b['key']})
            self.assertFalse(reposts.bind_choice(c,11,'unrelated'))
            self.assertFalse(reposts.bind_choice(c,11,b['key']))
            key=next(k for k,v in reposts.choice_labels(c,11,self.url).items() if 'DLC' in v)
            self.assertTrue(reposts.bind_choice(c,11,key))
            self.assertFalse(reposts.bind_choice(c,11,a['key']))
            self.assertFalse(reposts.pending(c))
            self.assertEqual([r[0] for r in c.execute('SELECT key FROM editions WHERE favorite=1')],[b['key']])

    def test_stored_variants_can_be_chosen_once_after_restart(self):
        from test_repost_composition import prepare_pair
        with s.db(self.path) as c:
            self.url=prepare_pair(c,11)[0]['url']
        s.setup(self.path)
        with s.db(self.path) as c:
            choices=reposts.choice_labels(c,11,self.url)
            self.assertEqual(len(set(choices.values())),2)
            self.assertEqual(reposts.pending(c)[0]['interest']['status'],'local')
            self.assertTrue(s.rows(c,'interests')[0]['paused'])
            self.assertFalse(s.rows(c,'jobs'))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],2)
            key=next(k for k,label in choices.items() if 'DLC' in label)
            self.assertTrue(reposts.bind_choice(c,11,key))
            self.assertFalse(reposts.bind_choice(c,11,key))
            self.assertFalse(reposts.pending(c))
            self.assertEqual(s.rows(c,'interests')[0]['query'],'Hero')
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],2)
            self.assertEqual(c.execute("SELECT json_extract(value,'$.photo_scope') FROM listings").fetchone()[0],'shared')

    def test_shared_choice_revalidates_category_and_source(self):
        from test_repost_composition import prepare_pair
        with s.db(self.path) as c:
            a,b=prepare_pair(c,11)
            self.url=a['url']
            key=next(iter(reposts.choice_labels(c,11,self.url)))
            s.remember(c,'nsfw:veto:'+nsfw_policy.identity(a),'Вето')
            self.assertFalse(reposts.bind_choice(c,11,key))
            s.remember(c,'nsfw:veto:'+nsfw_policy.identity(a),'')
            s.remember(c,'sources:collection',dict(sources={},walls={}))
            self.assertFalse(reposts.bind_choice(c,11,key))
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            self.assertTrue(reposts.dismiss(c,11))
            self.assertFalse(reposts.bind_choice(c,11,key))

    def test_error_lock_lease_recovery_and_stale_claim(self):
        self.poll()
        stale=[]
        def locked(*args):
            with s.db(self.path) as c:
                stale.append(dict(c.execute('SELECT * FROM forum_inbox').fetchone()))
            raise sqlite3.OperationalError('database is locked')
        self.extract.side_effect=locked
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            c.execute("UPDATE forum_inbox SET attempt=0")
        def old_worker(*args):
            with s.db(self.path) as c:
                forum_inbox.commit(c,stale[0],[dict(self.item,character='Stale')],[])
                self.assertFalse(c.execute('SELECT 1 FROM listings').fetchone())
            return self.item,''
        self.extract.side_effect=old_worker
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertEqual(s.rows(c,'interests')[0]['query'],'Hero')
            self.assertEqual(c.execute('SELECT count(*) FROM forum_events').fetchone()[0],1)

    def test_expired_claim_recovery_if_even_retry_write_is_locked(self):
        self.poll()
        self.extract.side_effect=sqlite3.OperationalError('database is locked')
        db=s.db
        calls=0
        def locked_retry(*args,**kwargs):
            nonlocal calls
            calls+=1
            if calls==3:
                raise sqlite3.OperationalError('database is locked')
            return db(*args,**kwargs)
        with patch.object(s,'db',side_effect=locked_retry):
            with self.assertRaises(sqlite3.OperationalError):
                forum_inbox.process(self.path)
        self.assertFalse(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            c.execute("UPDATE forum_inbox SET attempt=0")
        self.extract.side_effect=None
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertFalse(reposts.pending(c))
            self.assertEqual(c.execute('SELECT count(*) FROM forum_events').fetchone()[0],1)

    def test_stale_candidate_after_a_newer_source_revision(self):
        from test_repost_composition import prepare_pair
        with s.db(self.path) as c:
            self.url=prepare_pair(c,11)[0]['url']
            key=next(iter(reposts.choice_labels(c,11,self.url)))
            self.store(c,url=self.url,name='Another listing',source_fingerprint='newer')
        with s.db(self.path) as c:
            self.assertNotIn(key,reposts.choice_labels(c,11,self.url))
            self.assertFalse(reposts.bind_choice(c,11,key))
            self.assertFalse(reposts.priority_keys(c))

    def test_conflict_with_existing_star(self):
        for manual in (False,True):
            with self.subTest(manual=manual):
                self.url='https://t.me/figures/'+str(101+manual)
                self.item['url']=self.url
                with s.db(self.path) as c:
                    old=self.store(c,source_fingerprint='before')
                    if manual:my_collection.favorite(c,old['key'],True,edition=True)
                self.poll(11+manual)
                self.recheck.return_value=([dict(url=self.url,text=self.text+'\nChanged')],[])
                self.extract.return_value=(dict(self.item,name='Changed',character='New Hero'),'')
                self.assertTrue(forum_inbox.process(self.path))
                with s.db(self.path) as c:
                    self.assertEqual(c.execute('SELECT favorite FROM editions WHERE key=?',(old['key'],)).fetchone()[0],manual)
                    choices=reposts.choice_labels(c,11+manual,self.url)
                    self.assertFalse(choices)
                    self.assertFalse(reposts.priority_keys(c))

    def test_repost_stars_a_specific_edition_in_favorite_family(self):
        import families
        with s.db(self.path) as c:
            a=self.store(c,url='https://t.me/figures/39')
            b=self.store(c,name='Forest Hero Deluxe',variant='Deluxe')
            self.recheck.return_value=([dict(url=self.url,text=self.text.replace('Стандартная версия','Deluxe'))],[])
            self.extract.return_value=(dict(self.item,name='Forest Hero Deluxe',variant='Deluxe'),'')
            c.execute('UPDATE listings SET value=json_set(value,"$.source_fingerprint",?) WHERE lot=?',
                      (s.digest(self.recheck.return_value[0][0]['text']),b['lot']))
            family=families.membership(c,a['key'])['family']
            families.move(c,b['key'],family,single_edition=True)
            my_collection.favorite(c,a['key'],True,edition=True)
        self.poll()
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT favorite FROM editions WHERE key=?',(b['key'],)).fetchone()[0],1)
            families.move(c,b['key'],single_edition=True)
            self.assertEqual(reposts.priority_keys(c),{b['key']})
            self.assertEqual(c.execute('SELECT favorite FROM editions WHERE key=?',(a['key'],)).fetchone()[0],1)

    def test_model_ordinary_decision_accepts_only_original_signature(self):
        self.poll()
        self.extract.return_value=(dict(self.item,nsfw_status='review'),'')
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            review=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            s.remember(c,'nsfw:model-batch-approved:test',dict(decisions={str(review['id']):'excluded'}))
            nsfw_policy.decide(c,review['id'],'excluded','',model_batch='test')
            self.assertFalse(reposts.pending(c))
            item=next(iter(reposts.choices(c,self.url).values()))
            self.assertFalse(reposts.eligible(c,dict(item,source_fingerprint='other')))

    def test_model_or_owner_review_must_precede_shared_selection(self):
        from test_repost_composition import prepare_pair
        with s.db(self.path) as c:
            self.url=prepare_pair(c,11,review=True)[0]['url']
            self.assertFalse(reposts.choice_labels(c,11,self.url))
            review=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.decide(c,review['id'],'adult','Подтверждено')
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            key=next(iter(reposts.choice_labels(c,11,self.url)))
            self.assertTrue(reposts.bind_choice(c,11,key))
            self.assertFalse(reposts.pending(c))

    def test_cancel_during_processing_and_replayed_message(self):
        self.poll()
        def cancel(*args):
            with s.db(self.path) as c:
                self.assertTrue(reposts.dismiss(c,11))
            return self.item,''
        self.extract.side_effect=cancel
        self.assertTrue(forum_inbox.process(self.path))
        self.poll()
        with s.db(self.path) as c:
            self.assertFalse(reposts.dismiss(c,11))
            self.assertFalse(reposts.pending(c))
            self.assertFalse(reposts.priority_urls(c))
            self.assertFalse(forum.report(c)['reviews'])
            self.assertFalse(s.rows(c,'interests'))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],0)
            self.store(c)
        with s.db(self.path) as c:
            self.assertFalse(c.execute('SELECT favorite FROM editions').fetchone()[0])

    def test_unknown_source_uses_only_private_forward_link(self):
        self.poll(url='https://example.org/?url=https://t.me/figures/123')
        with s.db(self.path) as c:
            self.assertEqual(reposts.pending(c)[0]['url'],'https://t.me/c/222/11')
            self.assertFalse(reposts.priority_urls(c))
        self.assertFalse(forum_inbox.process(self.path))

    def test_public_photo_available_while_awaiting_review(self):
        self.poll()
        self.extract.return_value=(None,'')
        self.enterContext(patch.object(forum_inbox.ai,'enabled',return_value=False))
        self.album.return_value=[self.photo()]
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            pending=reposts.pending(c)[0]
            self.assertTrue(pending['photo'].endswith('.jpg'))
            self.assertTrue((self.path.parent/'media'/pending['photo']).is_file())
            self.assertEqual(pending['state'],'Ожидает')

    def test_category_confirmation_without_active_category_interest(self):
        self.poll()
        self.extract.return_value=(dict(self.item,nsfw_status='review'), '')
        self.album.return_value=[self.photo()]
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertEqual(reposts.pending(c)[0]['state'],'Нужна проверка')
            self.assertFalse(s.rows(c,'interests'))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],0)
            review=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            photo=reposts.pending(c)[0]['photo']
            self.assertEqual(review_media.cached_files(c,review['item']),[photo])
            self.assertEqual(nsfw_policy.pending(c)['items'][0]['priority'],0)
            nsfw_policy.decide(c,review['id'],'adult','Подтверждено')
            self.assertFalse(reposts.pending(c))
            self.assertEqual(c.execute('SELECT favorite FROM editions').fetchone()[0],1)
            self.assertEqual(s.rows(c,'interests')[0]['kind'],'Персонаж')
            self.assertIn(photo,c.execute('SELECT files FROM albums').fetchone()[0])

    def test_ordinary_confirmation_without_automatic_jobs(self):
        self.poll()
        self.extract.return_value=(dict(self.item,nsfw_status='review'), '')
        self.assertTrue(forum_inbox.process(self.path))
        token=s.repost_jobs_allowed.set(False)
        self.addCleanup(s.repost_jobs_allowed.reset,token)
        with s.db(self.path) as c:
            review=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            nsfw_policy.decide(c,review['id'],'excluded','Обычная фигурка')
            self.assertFalse(reposts.pending(c))
            self.assertEqual(c.execute('SELECT favorite FROM editions').fetchone()[0],1)
            self.assertEqual(s.rows(c,'interests')[0]['kind'],'Персонаж')
            self.assertFalse(s.rows(c,'jobs'))
            self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key LIKE 'compare:%'").fetchone())

    def test_rekey_moves_priority_with_the_forwarded_offer(self):
        with s.db(self.path) as c:
            first=self.store(c)
            other=self.store(c,name='Other model',variant='Other',url='https://t.me/figures/321')
        self.poll()
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            s.move_listing(c,first['lot'],other['key'])
            self.assertEqual(reposts.priority_keys(c),{other['key']})
            self.assertEqual(reposts.priority_urls(c),{self.url})
            my_collection.favorite(c,other['key'],False,edition=True)
            self.assertFalse(reposts.priority_keys(c))
            self.assertFalse(reposts.priority_urls(c))

    def test_category_veto_blocks_binding_even_after_ordinary_confirmation(self):
        self.poll()
        self.extract.return_value=(dict(self.item,nsfw_status='review'), '')
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            review=s.rows(c,nsfw_policy.REVIEW_KIND)[0]
            s.remember(c,'nsfw:veto:'+review['key'],'Вето')
            nsfw_policy.decide(c,review['id'],'excluded','Обычная фигурка')
            self.assertEqual(reposts.pending(c)[0]['state'],'Нужна проверка')
            self.assertFalse(reposts.priority_keys(c))
            self.assertFalse(s.rows(c,'jobs'))

    def test_known_reviewed_listing_requires_decision_before_favorite(self):
        with s.db(self.path) as c:
            d=self.store(c,nsfw_status='review')
        self.poll()
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertFalse(reposts.priority_keys(c))
            review=nsfw_policy.pending(c)['items'][0]
            self.assertEqual(review['priority'],0)
            nsfw_policy.decide(c,review['id'],'adult','Подтверждено')
            self.assertEqual(reposts.priority_keys(c),{d['key']})
            self.assertFalse(reposts.pending(c))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)

    def test_album_boundary_keeps_caption_on_next_page(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from telethon import types

        messages=[SimpleNamespace(id=i,grouped_id=None,fwd_from=None) for i in range(1,99)]
        for number in (99,100,101):
            head=SimpleNamespace(from_id=types.PeerChannel(5),channel_post=number)
            origin=SimpleNamespace(id=5,username='figures')
            messages.append(SimpleNamespace(id=number,grouped_id=7,fwd_from=head,
                            forward=SimpleNamespace(chat=origin),raw_text='Caption' if number==101 else ''))

        class Client:
            async def iter_messages(self,target,*,min_id,reverse,limit):
                for msg in [m for m in messages if m.id>min_id][:limit]:
                    yield msg

        transport=forum_inbox.transport
        with patch.object(transport,'_inbox_peer',new=AsyncMock(return_value='channel')), \
             patch.object(transport,'session',side_effect=lambda run:asyncio.run(run(Client()))):
            self.assertEqual(self.inbox_page('channel',0),([],98))
            rows,head=self.inbox_page('channel',98)
            self.assertEqual(head,101)
            self.assertEqual([r['id'] for r in rows if r['has_caption']],[101])

    def test_legacy_favorite_migration_and_interrupted_forwards(self):
        with s.db(self.path) as c:
            saved=self.store(c)
            removed=self.store(c,name='Removed',url='https://t.me/figures/201')
            mixed=self.store(c,name='Mixed',url='https://t.me/figures/202')
            self.store(c,name='Second',url='https://t.me/figures/202')
            for item in (saved,mixed):
                my_collection.favorite(c,item['key'],True,enqueue=False,edition=True)
            c.execute('DROP TABLE forum_inbox')
            c.execute("CREATE TABLE forum_inbox(id INTEGER PRIMARY KEY,album TEXT,url TEXT,state TEXT,error TEXT DEFAULT '',attempt REAL DEFAULT 0)")
            c.executemany("INSERT INTO forum_inbox(id,album,url,state) VALUES(?,?,?,?)",[
                (11,'11',self.url,'Добавлено'),
                (12,'12','https://t.me/figures/124','Нужна проверка'),
                (13,'13','https://t.me/figures/125','В работе'),
                (14,'14','https://t.me/figures/126','В работе'),
                (15,'15',removed['url'],'Добавлено'),
                (16,'16',mixed['url'],'Добавлено')])
        s.setup(self.path)
        with s.db(self.path) as c:
            self.assertEqual(reposts.priority_keys(c),{saved['key']})
            self.assertEqual([(p['id'],p['state']) for p in reposts.pending(c)],
                             [(14,'Ожидает'),(13,'Ожидает'),(12,'Нужна проверка')])
            self.assertFalse(s.rows(c,'jobs'))
            self.assertFalse(s.rows(c,'interests'))
            self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key LIKE 'compare:%'").fetchone())
            self.assertFalse(c.execute("SELECT favorite FROM editions WHERE key=?",(removed['key'],)).fetchone()[0])
            self.assertEqual(tuple(c.execute("SELECT dismissed,url,history_url FROM forum_inbox WHERE id=15").fetchone()),
                             (1,'',removed['url']))
            self.assertEqual(tuple(c.execute("SELECT dismissed,edition FROM forum_inbox WHERE id=16").fetchone()),
                             (0,''))
            my_collection.favorite(c,removed['key'],True,enqueue=False,edition=True)
            my_collection.favorite(c,saved['key'],False,enqueue=False,edition=True)
        s.setup(self.path)
        with s.db(self.path) as c:
            self.assertFalse(reposts.priority_keys(c))
            self.assertFalse(c.execute("SELECT favorite FROM editions WHERE key=?",(saved['key'],)).fetchone()[0])
        for number in (125,126):
            url=f'https://t.me/figures/{number}'
            self.recheck.return_value=([dict(url=url,text=self.text)],[])
            self.extract.return_value=(dict(self.item,url=url),'')
            self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertEqual([p['id'] for p in reposts.pending(c)],[12])
        self.assertFalse(forum_inbox.process(self.path))
        self.poll(17,removed['url'])
        self.recheck.return_value=([dict(url=removed['url'],text=self.text)],[])
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertIn(removed['key'],reposts.priority_keys(c))
            c.execute("CREATE UNIQUE INDEX forum_inbox_source ON forum_inbox(url) WHERE url<>''")

    def test_new_forward_replaces_unbound_legacy_row_only_after_replay_check(self):
        with s.db(self.path) as c:
            old=self.store(c)
            self.store(c,name='Another figurine',character='Another')
            my_collection.favorite(c,old['key'],True,enqueue=False,edition=True)
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(11,'old',?,'Добавлено')",(self.url,))
        for number,album in ((11,'new'),(12,'old'),(13,'new')):
            self.page.return_value=([dict(id=number,group=album,url=self.url)],number)
            with s.db(self.path) as c:
                s.remember(c,'forum:inbox-next',0)
            self.assertTrue(forum_inbox.poll(self.path))
            with s.db(self.path) as c:
                row=c.execute("SELECT dismissed,url,history_url FROM forum_inbox WHERE id=11").fetchone()
                if number!=13:
                    self.assertEqual(tuple(row),(0,self.url,''))
                    self.assertFalse(reposts.pending(c))
                else:
                    self.assertEqual(tuple(row),(1,'',self.url))
                    self.assertEqual([(x['id'],x['state']) for x in reposts.pending(c)],[(13,'Ожидает')])
                self.assertFalse(reposts.priority_keys(c))
                self.assertEqual([r[0] for r in c.execute('SELECT key FROM editions WHERE favorite=1')],[old['key']])
                self.assertFalse(s.rows(c,'jobs'))

    def test_migration_and_legacy_readers(self):
        legacy=self.path.with_name('legacy.db')
        with closing(sqlite3.connect(legacy)) as c,c:
            c.execute("CREATE TABLE forum_inbox(id INTEGER PRIMARY KEY,album TEXT,url TEXT,state TEXT,error TEXT DEFAULT '',attempt REAL DEFAULT 0)")
            c.execute("CREATE UNIQUE INDEX forum_inbox_source ON forum_inbox(url) WHERE url<>''")
            c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(1,'1',?,'Добавлено')",(self.url,))
            self.assertFalse(reposts.pending(c))
            self.assertFalse(reposts.priority_keys(c))
            self.assertFalse(reposts.priority_urls(c))
            reposts.deactivate(c,['unknown'])
            reposts.on_store(c,self.item)
            reposts.on_decision(c,{},'adult')
        s.setup(legacy)
        s.setup(legacy)
        with s.db(legacy) as c:
            self.assertFalse(reposts.pending(c))
            self.assertEqual(c.execute("SELECT state FROM forum_inbox").fetchone()[0],'Добавлено')
            self.assertFalse(reposts.priority_urls(c))
            c.row_factory=None
            self.assertFalse(reposts.priority_keys(c))
            self.assertFalse(reposts.priority_urls(c))
