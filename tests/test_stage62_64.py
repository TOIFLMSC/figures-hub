"""Regression checks for shipping evidence, VK and durable monitoring; no external I/O."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import os

import budget
import catalog_bridge
import exchange
import local_extract
import storage as s
import stores
import tariffs
import vk_bridge as vk
import worker
from domain import Item,Settings,accepts,now
from fastapi.testclient import TestClient
from app import create_app


class StageTests(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.path=self.root/'personal.sqlite'
        self.enterContext(patch.dict(os.environ,FIGURES_HUB_HOME=str(self.root/'secrets'),
                                    TIRAZH_CODEX='0',FIGURES_HUB_ALERTS='0'))
        self.client=self.enterContext(TestClient(create_app(self.root,False)))
        self.client.headers.update({'X-Tirazh':'1'})
        with s.db(self.path) as c:
            self.shop=s.save(c,'shops',dict(name='Example',sources=[
                dict(url='https://t.me/example_store',role='Все данные'),
                dict(url='https://vk.ru/example_store',role='Все данные'),
                dict(url='https://yumegram.ru',role='Все данные')],tariffs=[],revision='shop1'))
            self.interest=s.save(c,'interests',dict(Settings(query='Mira',kind='Персонаж',
                 web=False,notify=True).model_dump(),revision='interest1',paused=False))

    def item(self,**extra):
        return dict(dict(name='Mira',character='Mira',maker='Example Studio',franchise='Test',
                         scale='1/6',url='https://t.me/example_store/501',status='preorder',
                         date=now()[:10],price=10000,currency='RUB'),**extra)

    def test_parcel_persistence_and_range(self):
        with s.db(self.path) as c:
            r=tariffs.Tariff(source='https://t.me/example_store',currency='RUB',evidence='Тест',
                fee_fixed=0,fee_percent=0,shipping_fixed=0,surcharge=0,shipping_mode='combined',
                per_kg=1000,per_kg_max=1200,weight_mode='physical',weight_step=1,minimum_weight=2)
            stores.change_rules(c,s.get(c,'shops',self.shop),[r])
            d=Item(**stores.prepare(self.item(),s.rows(c,'shops'))).normalized()
            s.store_item(c,d)
        payload={'lot':d['lot'],'weight_kg':2.2,'evidence':'Сохранённая масса посылки'}
        self.assertEqual(self.client.post('/api/parcel',json=payload).status_code,200)
        with s.db(self.path) as c:
            row=json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
            self.assertEqual(row['total_range'],[13000,13600])
            self.assertIsNone(row['total'])
            self.assertFalse(accepts({'budget':13500},row))
            self.assertTrue(accepts({'budget':13600},row))
            refreshed=Item(**stores.prepare(self.item(price=11000),s.rows(c,'shops'))).normalized()
            s.store_item(c,refreshed)
            row=json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
            self.assertEqual(row['weight_kg'],2.2)
            self.assertEqual(row['total_range'],[14000,14600])

    def test_reference_floor_does_not_claim_full_cost(self):
        r=tariffs.Tariff(source='https://yumegram.ru',currency='RUB',reference_only=True,
                         evidence='Public price sample',order_status='preorder',scale_minimums={'1/6':4700})
        with s.db(self.path) as c:
            stores.change_rules(c,s.get(c,'shops',self.shop),[r])
            shops=s.rows(c,'shops')
            card=self.item(url='https://yumegram.ru/catalog/123/')
            result=tariffs.describe(card,shops)
            self.assertEqual(result['known_minimum'],14700)
            self.assertIsNone(result['total'])
            self.assertIsNone(tariffs.describe(dict(card,status='stock'),shops).get('known_minimum'))

    def test_vk_search_alias_ownership_and_token(self):
        raw=dict(id=12,owner_id=-99,date=1797800000,text='Mira',attachments=[])
        with patch.object(vk,'_call',side_effect=[{'groups':[{'id':99,'is_closed':0}]},
                   {'items':[raw],'count':1}]) as call:
            rows,more,bounded=vk.search('https://vk.ru/example_store',['Mira'])
            self.assertEqual(rows[0]['url'],'https://vk.ru/wall-99_12')
            self.assertFalse(more or bounded)
            self.assertEqual(call.call_args.args[1]['owner_id'],-99)
        with s.db(self.path) as c:
            d=stores.prepare(self.item(url=rows[0]['url'],source_url=rows[0]['source']),s.rows(c,'shops'))
            self.assertEqual(d['shop_id'],self.shop)
        result=[{'source':'https://vk.ru/example_store','state':'Доступно','owner_id':-99}]
        with patch.object(vk,'check',return_value=result):
            self.assertEqual(self.client.post('/api/vk/connect',json={'token':'fake-token-for-test'}).status_code,200)
            self.assertNotIn('fake-token-for-test',self.client.get('/api/state').text)
            self.assertEqual(self.client.post('/api/vk/connect?demo=true',json={'token':'fake-token-for-test'}).status_code,403)
        with patch.object(vk,'resolve',return_value=-99),patch.object(vk,'_call',return_value={'items':[dict(raw,owner_id=-100)],'count':1}):
            with self.assertRaises(vk.VKError):
                vk.search('https://vk.ru/example_store',['Mira'])

    def test_read_receipt_requires_committed_live_cursor_and_retries_without_new_posts(self):
        url='https://t.me/example_store'
        def confirm(source,cursor,peer):
            with s.db(self.path,read_only=True) as c:
                self.assertEqual(s.meta(c,'cursor:'+source),cursor)
            if ack.call_count==1:raise worker.tg.TelegramError('retry')
            return dict(through=cursor,unread=0,peer=7)
        with s.db(self.path) as c:
            s.remember(c,'schedule',dict(active=True,monitor=True))
            s.remember(c,'sources:collection',dict(sources={url:self.shop},walls={}))
            s.remember(c,'cursor:'+url,50)
        with (patch.object(worker.tg,'reader_enabled',return_value=True),
              patch.object(worker.tg,'poll',return_value=([],50)) as poll,
              patch.object(worker.tg,'acknowledge',side_effect=confirm) as ack):
            worker.receive(self.path,drain=False)
            ack.assert_not_called()
            with s.db(self.path) as c:
                s.remember(c,'tg:read-sources',{url:self.shop})
            worker.receive(self.path,drain=False)
            with s.db(self.path) as c:
                self.assertEqual(s.meta(c,'tg:read:'+url)['error'],'retry')
            worker.receive(self.path,drain=False)
            worker.receive(self.path,drain=False)
            self.assertEqual(ack.call_count,2)
            poll.return_value=([dict(url=url+'/51',id=51,text='No match',date=now())],51)
            with patch.object(worker.feed_queue,'enqueue',side_effect=RuntimeError('rollback')):
                with self.assertRaises(RuntimeError):worker.receive(self.path,drain=False)
            self.assertEqual(ack.call_count,2)
            worker.receive(self.path,drain=False)
            ack.assert_called_with(url,51,7)
            with s.db(self.path) as c:
                self.assertEqual(s.meta(c,'tg:read:'+url)['through'],51)

    def test_durable_feed_local_ingestion_without_model(self):
        post=dict(id=501,url='https://t.me/example_store/501',date=now(),text=
             'Статуя Mira\nПредзаказ\nПерсонаж: Mira\nИсточник: Test\nПроизводитель: Example Studio\nМасштаб: 1/6\nПолная стоимость: 10 000 руб')
        with s.db(self.path) as c:
            s.remember(c,'schedule',dict(active=True,monitor=True))
        with patch.object(worker.tg,'reader_enabled',return_value=True),patch.object(worker.tg,'poll',return_value=([post],501)),patch.object(vk,'enabled',return_value=False):
            worker.receive(self.path)
            worker.receive(self.path)
        with s.db(self.path) as c:
            jobs=s.rows(c,'jobs')
            self.assertEqual(len(jobs),1)
            self.assertEqual(s.meta(c,'cursor:https://t.me/example_store'),501)
            s.save(c,'jobs',dict(jobs[0],state='В работе'))
        s.setup(self.path)
        with patch.object(worker.ai,'run') as ai:
            self.assertTrue(worker.run_job(self.path))
            ai.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(len(s.library(c)),1)
            self.assertEqual(s.rows(c,'jobs')[0]['posts'],[])
            self.assertEqual(s.rows(c,'jobs')[0]['decisions'][0]['state'],'Добавлено')
            self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE status='Ожидает'").fetchone()[0],1)

    def test_cbr_nominal(self):
        xml='<ValCurs Date="21.12.2026">'+''.join(
            f'<Valute><CharCode>{code}</CharCode><Nominal>{n}</Nominal><Value>{v}</Value></Valute>'
            for code,n,v in [('CNY',1,'12,5'),('USD',1,80),('EUR',1,90),('JPY',100,'51,25')])+'</ValCurs>'
        self.assertEqual(exchange.parse(xml.encode())['values']['JPY'],0.5125)

    def test_catalog_preorder_and_identity(self):
        url='https://yumegram.ru/catalog/mira-12345/'
        data=[{'@type':'BreadcrumbList','itemListElement':[{}, {}, {},{'name':'Фигурки Test'},{'name':'Фигурки Mira'},{}]},
              {'@type':'Product','name':'Mira от Example Studio','brand':{'name':'Example Studio'},
                'description':'масштабе 1/6; высота — 27 см','offers':{'url':url,'price':10000,'priceCurrency':'RUB',
                 'availability':'https://schema.org/OutOfStock'}}]
        html=''.join('<script type="application/ld+json">'+json.dumps(v)+'</script>' for v in data)+'Предзаказ Комплектация'
        result=catalog_bridge.product(html,url,dict(name='Example',id=self.shop))
        self.assertEqual((result['status'],result['height_cm']),('preorder',27))

    def test_catalog_reads_selected_character_and_dimensions_from_option(self):
        url='https://yumegram.ru/catalog/two-figures-12345-03/'
        data=[{'@type':'BreadcrumbList','itemListElement':[{}, {}, {},{'name':'Фигурки Test'},{'name':'Фигурки Beta'},{}]},
              {'@type':'Product','name':'Beta Hero, Alpha Hero от Example Studio Alpha  1/6',
               'brand':{'name':'Example Studio'},
               'description':'Персонажи: Alpha Hero / Альфа, Beta Hero / Бета\nИсточник: Test\n\nAlpha 1/4\nРазмер: В/Ш/Г: 60,5 см/32 см/25 см\n\nAlpha 1/6\nРазмер: В/Ш/Г: 40,3 см/21 см/16 см',
               'offers':{'url':url,'price':10000,'priceCurrency':'RUB'}}]
        html=''.join('<script type="application/ld+json">'+json.dumps(v)+'</script>' for v in data)+'Под заказ Комплектация'
        result=catalog_bridge.product(html,url,dict(name='Example',id=self.shop))
        self.assertEqual((result['character'],result['scale'],result['height_cm']),('Alpha Hero','1/6',40.3))

    def test_manual_split_preserves_offer_and_photos(self):
        with s.db(self.path) as c:
            first=Item(**self.item()).normalized()
            second=Item(**self.item(url='https://t.me/example_store/502')).normalized()
            for d in (first,second):
                s.store_item(c,d)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(first['key'],))
            target=s.move_listing(c,first['lot'],'')
            self.assertNotEqual(target,first['key'])
            self.assertEqual(c.execute('SELECT edition FROM listings WHERE lot=?',(first['lot'],)).fetchone()[0],target)
            import edition_checks
            updated=Item(**self.item(price=10100)).normalized()
            edition_checks.resolve(c,updated)
            self.assertEqual((updated['key'],updated['lot']),(target,first['lot']))
            self.assertEqual(len(s.library(c)),2)

    def test_vk_pinned_and_backlog_checkpoint(self):
        raw=lambda n,pinned=False:dict(id=n,owner_id=-99,date=1797800000,text='Mira',is_pinned=pinned)
        with patch.object(vk,'resolve',return_value=-99),patch.object(vk,'_call',return_value={
                 'items':[raw(4,True),raw(3),raw(2),raw(1)],'count':4}):
            posts,head,cursor=vk.poll('https://vk.ru/example_store',1)
            self.assertEqual([p['id'] for p in posts],[2,3,4])
            self.assertEqual(head,4)
            self.assertIsNone(cursor)
        with patch.object(vk,'resolve',return_value=-99),patch.object(vk,'_call',return_value={
                  'items':[raw(n) for n in range(500,400,-1)],'count':500}):
            posts,head,resume=vk.poll('https://vk.ru/example_store',1,max_pages=1)
            self.assertEqual(len(posts),100)
            self.assertEqual(head,1)
            self.assertEqual(resume['offset'],80)

    def test_local_semantic_does_not_accept_unrelated_item(self):
        with s.db(self.path) as c:
            q=dict(Settings(query='Cyberpunk',kind='Тема').model_dump(),id=self.interest)
            hits,_=s.transfer(c,'interests',q,[dict(self.item(),_structured=True)],semantic=True)
            self.assertEqual(hits,[])

    def test_key_validation_does_not_echo_token(self):
        bad='private-key with whitespace'
        response=self.client.post('/api/vk/connect',json={'token':bad})
        self.assertEqual(response.status_code,422)
        self.assertNotIn(bad,response.text)

    def test_paused_feed_remains_pending_and_stale_work_is_pruned(self):
        with s.db(self.path) as c:
            s.remember(c,'schedule',dict(active=True,monitor=False))
            job=s.save(c,'jobs',dict(kind='interests',target=self.interest,revision='interest1',
                 mode='feed',state='В очереди',created=now(),posts=[dict(url='https://t.me/example_store/501',text='Mira')]))
        self.assertFalse(worker.run_job(self.path))
        with s.db(self.path) as c:
            self.assertEqual(s.get(c,'jobs',job)['state'],'В очереди')
            q=s.get(c,'interests',self.interest)
            s.save(c,'interests',dict(q,revision='changed'))
        self.assertFalse(worker.run_job(self.path))
        with s.db(self.path) as c:
            self.assertEqual(s.get(c,'jobs',job)['state'],'Отменено')
            self.assertEqual(s.get(c,'jobs',job)['posts'],[])

    def test_public_dataset_import_is_historical_and_scoped(self):
        source='https://vk.ru/example_store'
        post=dict(url='https://vk.com/wall-99_501',ownerId=-99,ownerScreenName='example_store',
                  text='Статуя Mira\nПредзаказ\nПерсонаж: Mira\nИсточник: Test\nПроизводитель: Example Studio\nПолная стоимость: 10 000 руб',
                  date=now())
        payload={'source':source,'records':[post,dict(post,ownerScreenName='other')]}
        result=self.client.post('/api/vk/import',json=payload)
        self.assertEqual(result.json(),{'posts':1,'rejected':1,'jobs':1})
        self.assertTrue(worker.run_job(self.path))
        with s.db(self.path) as c:
            self.assertEqual(len(s.library(c)),1)
            self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE status='Ожидает'").fetchone()[0],0)
        self.assertEqual(self.client.post('/api/vk/import',json=payload).json()['jobs'],0)

    def test_confirmed_included_fee_with_reference_shipping(self):
        r=tariffs.Tariff(source='https://yumegram.ru',currency='RUB',reference_only=True,
                         order_status='preorder',fee_included=True,evidence='Offer')
        with s.db(self.path) as c:
            stores.change_rules(c,s.get(c,'shops',self.shop),[r])
            card=self.item(url='https://yumegram.ru/catalog/123/')
            result=stores.prepare(card,s.rows(c,'shops'))
            self.assertEqual(result['fee'],0)
            self.assertIsNone(result.get('shipping'))
            self.assertIsNone(result['total_range'])

    def test_browser_pairing_and_conservative_baseline(self):
        from datetime import datetime,timedelta
        import vk_dataset
        source='https://vk.ru/example_store'
        endpoint='/api/vk/extension/import'
        origin='chrome-extension://'+'a'*32
        pair=self.client.post('/api/vk/pair',json={}).json()['token']
        headers={'Authorization':'Bearer '+pair,'Origin':origin}
        self.assertNotIn(pair,self.client.get('/api/state').text)
        with s.db(self.path):
            response=self.client.get('/api/vk/extension/sources',headers=headers)
        self.assertEqual(response.json()['sources'],[source])
        self.assertEqual(self.client.get('/api/vk/extension/sources').status_code,403)
        self.assertEqual(self.client.get('/api/vk/extension/sources',headers=dict(headers,Origin='https://example.org')).status_code,403)
        with s.db(self.path) as c:
            s.remember(c,'schedule',dict(active=True,monitor=True))
        post=dict(url='https://vk.ru/wall-99_10',ownerId=-99,ownerScreenName='example_store',
                  text='Статуя Mira\nПредзаказ\nПерсонаж: Mira\nИсточник: Test\nПроизводитель: Example Studio\nПолная стоимость: 10 000 руб',
                  origin='browser-visible',date='')
        response=self.client.post(endpoint,json=dict(source=source,records=[post],watch=True,baseline=True),headers=headers)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()['jobs'],1)
        previous=datetime.fromisoformat(now())-timedelta(days=1)
        with s.db(self.path) as c:
            s.remember(c,'vk:browser-cursor:'+source,dict(owner='-99',id=10,started=previous.isoformat(),checked=previous.isoformat()))
        undated=dict(post,url='https://vk.ru/wall-99_11')
        fresh=dict(post,url='https://vk.ru/wall-99_12',date=now())
        old=dict(post,url='https://vk.ru/wall-99_13',date=(previous-timedelta(days=1)).isoformat())
        response=self.client.post(endpoint,json=dict(source=source,records=[undated,fresh,old],watch=True),headers=headers)
        self.assertEqual(response.status_code,200)
        with s.db(self.path) as c:
            jobs=s.rows(c,'jobs')
            self.assertEqual({p['url'] for j in jobs if not j['historical'] for p in j['posts']},{fresh['url']})
            self.assertEqual(sum(len(j['posts']) for j in jobs if j['historical']),3)
        with self.assertRaises(ValueError):
            vk_dataset.normalize(dict(post,ownerScreenName='club123'),'https://vk.ru/club123')
        self.client.post('/api/vk/pair',json={})
        self.assertEqual(self.client.get('/api/vk/extension/sources',headers=headers).status_code,403)

    def test_automatic_vk_generation_pause_and_monitor_report(self):
        from datetime import datetime,timedelta
        source='https://vk.ru/example_store'
        headers={'Authorization':'Bearer '+self.client.post('/api/vk/pair',json={}).json()['token']}
        endpoint='/api/vk/extension/import'
        post=dict(url='https://vk.ru/wall-99_1',ownerId=-99,ownerScreenName='example_store',
                  text='Статуя Mira',origin='browser-visible',date=now(),
                  photoUrls=['https://sun9.userapi.com/example.jpg'])
        payload=dict(source=source,records=[post],automatic_run='run-one')
        self.assertFalse(self.client.get('/api/vk/extension/sources',headers=headers).json()['monitorAllowed'])
        self.assertEqual(self.client.post(endpoint,json=payload,headers=headers).status_code,409)
        with s.db(self.path) as c:
            s.remember(c,'schedule',dict(active=True,monitor=True))
        self.assertTrue(self.client.get('/api/vk/extension/sources',headers=headers).json()['monitorAllowed'])
        captured=self.client.post(endpoint,json=payload,headers=headers).json()
        self.assertEqual(captured['jobs'],1)
        self.assertEqual((captured['dated'],captured['with_photos'],captured['photos']),(1,1,1))
        with s.db(self.path) as c:
            baseline=s.meta(c,'vk:browser-cursor:'+source)
            past=(datetime.fromisoformat(now())-timedelta(days=1)).isoformat()
            s.remember(c,'vk:browser-cursor:'+source,dict(baseline,started=past,checked=past))
        fresh=dict(post,url='https://vk.ru/wall-99_2',date=now())
        self.assertEqual(self.client.post(endpoint,json=dict(payload,records=[fresh]),headers=headers).json()['jobs'],1)
        self.assertEqual(self.client.post(endpoint,json=dict(payload,records=[fresh]),headers=headers).json()['jobs'],0)
        newer=dict(post,url='https://vk.ru/wall-99_3')
        self.assertEqual(self.client.post(endpoint,json=dict(payload,records=[newer],automatic_run='run-two'),headers=headers).json()['jobs'],1)
        with s.db(self.path) as c:
            self.assertEqual([p['url'] for j in s.rows(c,'jobs') if not j['historical'] for p in j['posts']],[fresh['url']])
        report=dict(enabled=True,interval=120,sources=[dict(source=source,state='success',posts=3,jobs=2),
                    dict(source='https://vk.ru/other_shop',state='loading')])
        self.assertEqual(self.client.post('/api/vk/extension/report',json=report).status_code,403)
        self.assertEqual(self.client.post('/api/vk/extension/report',json=report,headers=headers).status_code,200)
        state=self.client.get('/api/state').json()['config']['vkBrowserMonitor']
        self.assertEqual(state['interval'],120)
        self.assertEqual([v['source'] for v in state['sources']],[source])
        self.assertTrue(state['heartbeat'])


    def test_verified_parallel_waits_for_compatible_extension_and_isolates_source_failure(self):
        import vk_dataset
        source='https://vk.ru/example_store'
        token=self.client.post('/api/vk/pair',json={}).json()['token']
        headers={'Authorization':'Bearer '+token}
        with s.db(self.path) as c:
            second='https://vk.ru/another_store'
            s.save(c,'shops',dict(name='Other',sources=[dict(url=second,role='Все данные')],tariffs=[],revision='s2'))
            vk_dataset.history_visible(c,[source,second],'old')
            s.remember(c,'vk:verified-pending',3)
        old=self.client.get('/api/vk/extension/sources',headers=dict(headers,**{'X-FiguresHub-VK-Reader':'1.5.0'})).json()['history']
        self.assertFalse(old.get('verified'))
        response=self.client.get('/api/vk/extension/sources',headers=dict(headers,**{'X-FiguresHub-VK-Reader':'1.5.1'})).json()['history']
        self.assertTrue(response['verified']);self.assertEqual(response['parallel'],3)
        with s.db(self.path) as c:
            vk_dataset.history_window(c,response['run'],response['generation'],'error',source,'simulated timeout')
            plan=s.meta(c,vk_dataset.HISTORY)
            self.assertTrue(plan['active']);self.assertEqual(plan['sources'][source]['state'],'stalled');self.assertEqual(plan['sources'][second]['state'],'waiting')
            self.assertEqual(plan['sources'][source]['window']['detail'],'simulated timeout')
