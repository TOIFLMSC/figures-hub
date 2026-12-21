import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace
from fastapi.testclient import TestClient
from app import create_app
from domain import Item
import albums
import storage as s
import telegram_bridge as tg

class AlbumTests(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,FIGURES_HUB_HOME=str(self.root/'config')))
        self.client=self.enterContext(TestClient(create_app(self.root,False)))
        self.path=self.root/'personal.sqlite'
        self.offer=Item(name='Example',url='https://t.me/test_shop/12',nsfw=True).normalized()
        with s.db(self.path) as c:
            s.store_item(c,self.offer)
            s.save(c,'shops',dict(sources=[dict(url='https://t.me/test_shop',role='Все товары')]))
        self.jpg=b'\xff\xd8\xff\xe0image\xff\xd9'

    def test_order_dedup_and_refresh(self):
        with patch.object(tg,'album',return_value=[self.jpg,self.jpg,self.jpg+b'2']) as fetch:
            albums.process(self.path)
            with s.db(self.path) as c:
                s.store_item(c,dict(self.offer,price=100))
            albums.process(self.path)
            fetch.assert_called_once_with('https://t.me/test_shop',12)
        data=self.client.get('/api/state').json()['library'][0]['offers'][0]
        self.assertEqual(albums.for_delivery(self.path,self.offer['lot']),[self.jpg,self.jpg+b'2'])
        self.assertEqual(albums.for_delivery(self.path,'other'),[])
        self.assertEqual(len(data['photos']),2)
        for index,path in enumerate(data['photos']):
            self.assertEqual(self.client.get(path).content,self.jpg+(b'2' if index else b''))
            self.assertEqual(self.client.get(path,headers={'Sec-Fetch-Site':'cross-site'}).status_code,403)
        self.assertEqual(self.client.get('/api/media/personal.sqlite').status_code,404)
        self.assertFalse(self.client.get('/api/state?demo=true').json()['library'])

    def test_existing_database_mixed_case_and_retry(self):
        with s.db(self.path) as c:
            c.execute('DELETE FROM albums')
            s.remember(c,'photo-queue-v1',False)
            shop=s.rows(c,'shops')[0]
            shop['sources'][0]['url']='https://t.me/Test_Shop'
            s.save(c,'shops',shop)
        s.setup(self.path)
        with patch.object(tg,'album',return_value=[]) as fetch:
            albums.process(self.path)
            fetch.assert_called_once()
        with s.db(self.path) as c:
            self.assertGreater(c.execute('SELECT retry FROM albums').fetchone()[0],0)

    def test_scope_retry_and_invalid_file(self):
        with s.db(self.path) as c:
            s.store_item(c,Item(name='Other',url='https://t.me/not_in_list/9').normalized())
        with patch.object(tg,'album',side_effect=tg.TelegramError('pause',retry_after=500)) as fetch:
            albums.process(self.path)
            albums.process(self.path)
            fetch.assert_called_once()
        with self.assertRaises(ValueError):
            albums.cache(self.root,b'<svg>')

    def test_album_ignores_unrelated_and_protected_messages(self):
        import asyncio
        def msg(n,group,blocked=False):
            return SimpleNamespace(id=n,grouped_id=group,photo=n,noforwards=blocked)
        client=SimpleNamespace(get_messages=AsyncMock(side_effect=[msg(12,7),[msg(13,8),msg(14,7,True),msg(11,7)]]),
                               download_media=AsyncMock(side_effect=lambda image,file: self.jpg+bytes([image])))
        def call(name,operation):
            return asyncio.run(operation(client,SimpleNamespace(noforwards=False)))
        with patch.object(tg,'_read',side_effect=call),patch('asyncio.sleep',new_callable=AsyncMock):
            self.assertEqual(tg.album('https://t.me/test_shop',12),[self.jpg+bytes([11]),self.jpg+bytes([12])])
            with self.assertRaises(tg.TelegramError):
                tg.album('https://t.me/test_shop/12',13)
