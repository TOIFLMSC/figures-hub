from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path
import os
import budget,storage as s,worker,stores,discovery
from domain import accepts,Settings
from app import create_app
from fastapi.testclient import TestClient
from sample import fixtures


def photo(color):
    from io import BytesIO
    from PIL import Image
    out=BytesIO()
    Image.new('RGB',(30,30),color).save(out,'PNG')
    return out.getvalue()



class ReleaseTests(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,FIGURES_HUB_HOME=str(self.root/'local'),FIGURES_HUB_CALL_CAP="2",TIRAZH_CALLS_PER_DAY="3"))
        self.path=self.root/'personal.sqlite'
        self.client=self.enterContext(TestClient(create_app(self.root,False)))
        self.client.headers.update({'X-Tirazh':'1'})

    def test_scope(self):
        q=Settings(query="Пример",markets=['ozon']).model_dump()
        self.assertFalse(accepts(q,dict(url='https://www.avito.ru/1')))
        self.assertFalse(accepts(q,dict(url='https://ozon.ru.example.org/1')))
        self.assertTrue(accepts(q,dict(url='https://www.ozon.ru/test')))

    def queue_album(self, count=1):
        self.enterContext(patch.dict(os.environ,FIGURES_HUB_ALERTS='1'))
        self.enterContext(patch.object(worker.tg,'bot_enabled',return_value=True))
        self.enterContext(patch.object(worker.tg,'reader_enabled',return_value=True))
        send=self.enterContext(patch.object(worker.tg,'send'))
        url='https://t.me/test_shop/100'
        with s.db(self.path) as c:
            s.remember(c,'notifications:settings',dict(delivery_interval=0))
            s.save(c,'shops',dict(name='Shop',sources=[dict(url=url,role='Товары')]))
            for _ in range(count):
                q=dict(Settings(query='Каэдэ',notify=True).model_dump(),revision='test')
                q['id']=s.save(c,'interests',q)
                s.transfer(c,'interests',q,[dict(next(fixtures()),url=url,nsfw=True)],live=True)
        return send

    def test_shared_album_once_and_scoped(self):
        send=self.queue_album(2)
        photos=[photo('red'),photo('blue')]
        with patch.object(worker.tg,'album',return_value=photos) as read:
            worker.deliver(self.path)
            worker.deliver(self.path)
            read.assert_called_once_with('https://t.me/test_shop/100',100)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1],photos)

    def test_notification_hold_preserves_pending_notices(self):
        send=self.queue_album()
        with s.db(self.path) as c:
            s.remember(c,'notifications:hold',True)
        with patch.object(worker.tg,'album',return_value=[photo('red'),photo('blue')]) as read:
            worker.deliver(self.path)
            send.assert_not_called()
            read.assert_not_called()
            with s.db(self.path) as c:
                self.assertEqual(c.execute('SELECT status FROM notices').fetchone()[0],'Ожидает')
                s.remember(c,'notifications:hold',False)
            worker.deliver(self.path)
            send.assert_called_once()

    def test_download_delay_before_sending(self):
        send=self.queue_album()
        with patch.object(worker.tg,'album',side_effect=worker.tg.TelegramError('pause',retry_after=200)) as read:
            worker.deliver(self.path)
            worker.deliver(self.path)
            send.assert_not_called()
            read.assert_called_once()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT status FROM notices').fetchone()[0],'Ожидает')
        with patch.object(worker.tg,'album',return_value=[photo('red')]),patch.object(worker.time,'time',return_value=10**11):
            worker.deliver(self.path)
        send.assert_called_once()

    def test_cancel_during_album_read(self):
        send=self.queue_album()
        def disable(*args):
            with s.db(self.path) as c:
                s.save(c,'interests',dict(s.rows(c,'interests')[0],paused=True))
            return [photo('red')]
        with patch.object(worker.tg,'album',side_effect=disable):
            worker.deliver(self.path)
        send.assert_not_called()

    def test_schedule_cannot_raise_server_ceiling_or_run_with_zero(self):
        for invalid in [dict(daily_limit=4),dict(daily_limit=2,interval=1),dict(daily_limit=2,hour=24)]:
            self.assertEqual(self.client.post('/api/schedule',json=invalid).status_code,422)
        self.assertTrue(self.client.post('/api/schedule',json=dict(daily_limit=0,hour=0)).is_success)
        with patch.object(worker.ai,'enabled',return_value=True),patch.object(worker.ai,'run') as run:
            with self.assertRaisesRegex(RuntimeError,'дневной лимит'):
                budget.invoke(self.path,{'label':'A'},'shop',{})
            worker.daily(self.path)
            run.assert_not_called()
        self.assertEqual(self.client.get('/api/state').json()['config']['limit'],0)
        self.assertEqual(self.client.get('/api/state?demo=true').json()['config']['limit'],3)

    def test_no_discovery_or_web_expansion(self):
        self.client.post('/api/interests',json=dict(query='Пример',web=False))
        with patch.object(worker.ai,'enabled',return_value=True),patch.object(worker.ai,'run') as run:
            worker.run_job(self.path)
            run.assert_not_called()

    def test_budget_includes_failures(self):
        with patch.object(worker.ai,'run',side_effect=[{'usage':{'input_tokens':500,'cached_input_tokens':400}},RuntimeError('timeout')]) as run:
            budget.invoke(self.path,{'label':'A'},'shop',{})
            with self.assertRaises(RuntimeError):
                budget.invoke(self.path,{'label':'B'},'shop',{})
            with self.assertRaisesRegex(RuntimeError,'общий лимит'):
                budget.invoke(self.path,{'label':'C'},'shop',{})
            self.assertEqual(run.call_count,2)
        with s.db(self.path) as c:
            report=budget.report(c)
            self.assertEqual((report['count'],report['withoutUsage'],report['usage']['input_tokens']),(2,1,500))

    def test_confirmation_cannot_follow_price_change(self):
        with s.db(self.path) as c:
            q=Settings(query='Каэдэ').model_dump()
            rows,_=s.transfer(c,'interests',dict(q,id=1),[next(fixtures())])
        offer=self.client.get('/api/state').json()['library'][0]['offers'][0]
        body={'lot':offer['lot'],'verified':True,'version':offer['version']}
        with s.db(self.path) as c:
            s.store_item(c,dict(rows[0],price=2000,total=40000))
        self.assertEqual(self.client.post('/api/verify',json=body).status_code,409)

    def test_bot_once_and_secrets(self):
        post=self.client.post
        payload={'token':'123456:'+'x'*32,'chat':'12345'}
        self.assertEqual(post('/api/bot/save?demo=true',json=payload).status_code,403)
        with patch('connections.tg.send') as send:
            self.assertTrue(post('/api/bot/save',json=payload).is_success)
            self.assertNotIn(payload['token'],self.client.get('/api/state').text)
            self.assertTrue(post('/api/bot/test',json={}).is_success)
            post('/api/bot/save',json=dict(payload,chat='54321'))
            self.assertEqual(post('/api/bot/test',json={}).status_code,409)
            self.assertNotIn('Доставлено',self.client.get('/api/state').json()['config']['botTest']['state'])
            send.assert_called_once()

    def test_feed_replay_sends_one_notice_without_external_calls(self):
        url='https://t.me/test_shop'
        with s.db(self.path) as c:
            s.save(c,'shops',dict(name='Shop',sources=[dict(url=url,role='Товары')]))
            q=dict(Settings(query='Каэдэ',notify=True).model_dump(),revision='test')
            s.save(c,'interests',q)
        item=dict(next(fixtures()),url=url+'/100')
        posts=[dict(text='Каэдэ',url=item['url'])]
        with (patch.dict(os.environ,FIGURES_HUB_ALERTS='1'),
              patch.object(worker.tg,'bot_enabled',return_value=True),
              patch.object(worker.tg,'reader_enabled',return_value=True),
              patch.object(worker.tg,'poll',return_value=(posts,100)),
              patch.object(worker.tg,'recheck',return_value=(posts,[])) as recheck,
              patch.object(worker.tg,'album',return_value=[photo('red'),photo('green')]),
              patch.object(worker.ai,'enabled',return_value=True),
              patch.object(worker.ai,'run',return_value=dict(items=[item])) as run,
              patch.object(worker.tg,'send') as send):
            for _ in range(2):
                worker.receive(self.path)
                worker.deliver(self.path)
            run.assert_called_once()
            send.assert_called_once()
            recheck.assert_called_once_with(url, [100])
            self.assertIn(item['url'],send.call_args.args[0])
            self.assertEqual(send.call_args.args[1],[photo('red'),photo('green')])
        with s.db(self.path) as c:
            self.assertEqual(s.meta(c,'cursor:'+url),100)

    def test_stores_import_and_tariffs(self):
        shop=stores.parse_list('Shop\n@my_test\nhttps://vk.ru/topic-12_3?offset=0')[0]
        key=self.client.post('/api/shops',json=shop.model_dump()).json()['id']
        with s.db(self.path) as c:
            row=dict(next(fixtures()),url='https://t.me/my_test/1',rate=None)
            s.transfer(c,'interests',dict(Settings(query="Каэдэ").model_dump(),id=2),[row])
        for rate in [12,14,None]:
            tariffs=[dict(source="https://t.me/my_test",currency="CNY",rate=rate,evidence="тест")] if rate else []
            res=self.client.post('/api/tariffs',json=dict(id=key,tariffs=tariffs))
            self.assertTrue(res.is_success,res.text)
            d=self.client.get('/api/state').json()['library'][0]['offers'][0]
            self.assertEqual(d['rate'],rate)
