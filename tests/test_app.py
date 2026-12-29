from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from fastapi.testclient import TestClient

from app import create_app
from domain import Item, Settings, since
from sample import fixtures
import storage as s
import worker


class TestApp(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'practice.sqlite'
        self.ctx=TestClient(create_app(self.root,False))
        self.client=self.ctx.__enter__()
        self.addCleanup(self.ctx.__exit__,None,None,None)

    def state(self):
        return self.client.get('/api/state?demo=true').json()

    def test_library_snapshot_can_be_read_during_a_write(self):
        with s.db(self.path) as writer:
            s.remember(writer,'notifications:hold',True)
            response=self.client.get('/api/state?demo=true')
            self.assertEqual(response.status_code,200)
            self.assertIn('library',response.json())

    def test_retry_initial_interest_when_database_is_busy(self):
        import sqlite3
        with s.db(self.path) as c:
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test')
            q['id']=s.save(c,'interests',q)
            s.enqueue(c,'interests',q['id'])
        with patch.object(worker,'sources',side_effect=sqlite3.OperationalError('database is locked')):
            worker.run_job(self.path)
        with s.db(self.path) as c:
            job=s.rows(c,'jobs')[0]
            self.assertEqual(job['state'],'В очереди')
            self.assertGreater(job['retry'],0)

    def post(self,route,**body):
        res=self.client.post('/api/'+route+'?demo=true',json=body,headers={'X-Tirazh':'1'})
        self.assertEqual(res.status_code,200,res.text)
        return res.json().get('id')

    def drain(self):
        while worker.run_job(self.path,True):
            pass

    def test_empty_shop_and_profile_isolation(self):
        self.post('shops',name="Пример",sources=[dict(url='https://t.me/storename',role='Наличие'),
                                                dict(url='https://vk.ru/topic-123_44',role='Правила')])
        self.drain()
        self.assertFalse(self.state()['library'])
        self.assertFalse(self.client.get('/api/state').json()['shops'])
        self.assertEqual(self.client.post('/api/searches',json={'query':'Мира'}).status_code,403)
        self.assertEqual(self.client.get('/api/state',headers={'Origin':'https://example.com'}).status_code,403)

    def test_history_then_manual(self):
        sid=self.post('searches',query='Каэдэ')
        self.drain()
        snap=self.state()
        self.assertFalse(snap['library'])
        self.assertEqual(len(snap['searches'][0]['results']),4)
        self.post('save',id=sid,key=snap['searches'][0]['results'][0]['key'])
        self.assertEqual(len(self.state()['library']),1)
        s.setup(self.path)
        self.assertTrue(self.state()['library'][0]['manual'])

    def test_group_price_and_filters(self):
        i=self.post('interests',query='Kaede',kind='Персонаж',months=None)
        self.drain()
        lib=self.state()['library']
        self.assertEqual(len(lib),2)
        lot=next(g for g in lib if len(g['offers'])==3)
        self.assertEqual(sorted(d['total'] for d in lot['offers']),[14600,15100,16900])
        self.post('interests',id=i,query='Kaede',height=26,budget=15000,scales=['1/7'])
        self.drain()
        active=[g for g in self.state()['library'] if not g['archived']]
        self.assertEqual(len(active),1)
        self.assertEqual(len(active[0]['offers']),1)
        self.assertIsNone(Item(**dict(next(fixtures()),shipping=None)).normalized()['total'])

    def test_shared_and_favorite(self):
        main=self.post('interests',query='Salt Observatory',kind='Тайтл',months=None)
        other=self.post('interests',query='Мира',kind='Персонаж')
        self.drain()
        rows=self.state()['library']
        self.assertEqual(len(rows),9)
        key=next(g['key'] for g in rows if other not in g['matches'])
        self.post('edition',key=key)
        self.post('interest/remove',id=main)
        self.assertEqual(sum(not g['archived'] for g in self.state()['library']),3)
        self.post('interest/remove',id=other)
        self.assertEqual(sum(not g['archived'] for g in self.state()['library']),1)

    def test_cancel_pending(self):
        i=self.post('interests',query='Каэдэ')
        self.post('interest/pause',id=i)
        self.drain()
        self.assertFalse(self.state()['library'])
        self.assertEqual(self.state()['jobs'][0]['state'],'Отменено')

    def test_nsfw_distinct_alerts(self):
        self.post('interests',query='NSFW',kind='NSFW',notify=True,months=None)
        self.drain()
        self.assertEqual(len(self.state()['library']),1)
        self.assertEqual(len(self.state()['library'][0]['offers']),2)
        self.assertFalse(self.state()['notices'])
        with s.db(self.path) as c:
            q=s.rows(c,'interests')[0]
            offers=[dict(d,price=5555) for d in fixtures() if d.get('nsfw')]
            for _ in range(2):
                s.transfer(c,'interests',q,offers,live=True)
        self.assertEqual(len(self.state()['notices']),2)
        with patch.object(worker.tg,'bot_enabled',return_value=False):
            worker.deliver(self.path)
        self.assertEqual(sum(n['status']=='В журнале' for n in self.state()['notices']),1)

    def test_typo_date_and_all(self):
        self.post('interests',query='Kaedee',months=1)
        self.drain()
        self.assertEqual(len(self.state()['library']),1)
        self.assertTrue(s.within({'months':None},{'date':since(24)}))
        self.assertFalse(s.within({'months':1},{'date':since(2),'status':'stock'}))

    def test_offline_refresh_and_live_mock(self):
        i=self.post('interests',query='Аватар',kind='Персонаж')
        with patch.object(worker.ai,'enabled',return_value=True),patch.object(worker.tg,'reader_enabled',return_value=False),patch.object(worker.ai,'run',side_effect=[
            dict(canonical='Kaede',aliases=['Каэдэ'],thread_id='t',franchise='Salt Observatory'),
            dict(items=list(fixtures()),gaps=[],thread_id='t')]) as ai:
            worker.run_job(self.path)
            self.assertEqual(ai.call_args.args[2],'t')
            self.assertEqual(len(self.state()['library']),2)
        self.post('interest/refresh',id=i)
        with patch.object(worker.ai,'enabled',return_value=False):
            worker.run_job(self.path)
        self.assertEqual(self.state()['jobs'][0]['state'],'Частично')
        self.assertEqual(len(self.state()['library']),2)



    def test_paused_edit_stays_paused_until_explicit_resume(self):
        i=self.post('interests',query='Мира')
        self.post('interest/pause',id=i)
        self.post('interests',id=i,query='Мира',budget=20000)
        self.drain()
        self.assertTrue(self.state()['interests'][0]['paused'])
        self.assertFalse(self.state()['library'])
        self.post('interest/pause',id=i)
        self.drain()
        self.assertEqual(len(self.state()['library']),1)

    def test_alerts_price_return_and_archive(self):
        self.post('interests',query='Каэдэ',notify=True)
        self.drain()
        with s.db(self.path) as c:
            q=s.rows(c,'interests')[0]
            initial=next(fixtures())
            for item in [dict(initial,price=890),initial,initial]:
                s.transfer(c,'interests',q,[item],live=True)
        active=[n for n in self.state()['notices'] if n['status']=='Ожидает']
        self.assertEqual(len(active),1)
        self.assertEqual(active[0]['item']['price'],700)
        with s.db(self.path) as c:
            s.transfer(c,'interests',q,[dict(initial,status='archive')],live=True)
        with patch.object(worker.tg,'bot_enabled',return_value=True),patch.object(worker.tg,'send') as send:
            worker.deliver(self.path)
            send.assert_not_called()

    def test_budget_blocks_external_call(self):
        self.post('interests',query='Фигура')
        with patch.dict(worker.os.environ,TIRAZH_CALLS_PER_DAY="0"),patch.object(worker.ai,'enabled',return_value=True),patch.object(worker.ai,'run') as ai:
            worker.run_job(self.path)
            ai.assert_not_called()
        self.assertIn("лимит",self.state()['jobs'][0]['gaps'][0])

