import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import storage
import forum
from domain import Item, preorder_bonus
from duplicate_review_queue import card


class OfferBonusTests(TestCase):
    def test_missing_versions_are_recovered_only_from_complete_paid_blocks(self):
        import local_extract
        post=dict(url='https://t.me/yumegram/100',text="""Статуя Hero. Предзаказ
Масштаб: 1/6
Персонаж: Hero
Производитель: Studio
Источник: Story

Обычная версия
Депозит: 7200 руб
Полная стоимость: 19100 руб

Обычная версия + DLC
Комплектация: статуя + сменная голова
Депозит: 8900 руб
Полная стоимость: 22700 руб

Депозит входит в полную стоимость
Доставка оплачивается отдельно
Артикул: 12345""")
        item=dict(url=post['url'],status='preorder',currency='RUB',scale='1/6',character='Hero',
                  maker='Studio',model_family='Hero',variant='Обычная версия + DLC',price=22700,deposit=8900)
        items=[item]
        local_extract.recover_quotes({post['url']:post},items)
        self.assertEqual([(v['price'],v['deposit']) for v in items],[(22700,8900),(19100,7200)])
        self.assertTrue(all(v['photo_scope']=='shared' for v in items))
        self.assertEqual(items[1]['nsfw_status'],'review')
        local_extract.recover_quotes({post['url']:post},items)
        self.assertEqual(len(items),2)
        for change in ('Набор аксессуаров','Версия с доставкой из Китая','Статуя другого персонажа'):
            changed=dict(post,text=post['text'].replace('Обычная версия\n',change+'\n'))
            self.assertFalse(local_extract.versioned_preorder(changed,item))
        self.assertFalse(local_extract.versioned_preorder(post,dict(item,deposit=8901)))

    def test_channel_and_published_prices(self):
        import local_extract
        from duplicate_review_queue import offer_source_label
        url='https://t.me/bookarinsfw/100'
        self.assertEqual(offer_source_label('',url),'Bookari NSFW 18+ · Telegram')
        self.assertEqual(offer_source_label('Telegram',url),'Bookari NSFW 18+ · Telegram')
        offer=dict(url=url,name='Figure',status='preorder',currency='JPY',scale='1/6')
        post=dict(url=url,text='Предзаказ открыт\nЦена: 44 000 йен')
        self.assertEqual(local_extract.published_quote(post,offer,[offer]),44000)
        self.assertIsNone(local_extract.published_quote(post,offer,[offer,dict(offer,variant='B')]))
        self.assertIsNone(local_extract.published_quote(dict(post,text=post['text']+'\nЦена: 9900 йен'),offer,[offer]))
        self.assertIsNone(local_extract.published_quote(dict(post,text=post['text']+'\nДепозит: 1500 йен'),offer,[offer]))
        other=dict(offer,scale='1/4')
        post['text']='Предзаказ открыт\nЦена 1/6: 22 000 йен\nЦена 1/4: 55 000 йен'
        self.assertEqual(local_extract.published_quote(post,other,[offer,other]),55000)

    def test_verified_quote_is_scoped_to_post_and_variant(self):
        from domain import digest, norm
        offer=Item(name='Figure',url='https://t.me/example/100',variant='Limited',price=99,
                   currency='CNY',source_fingerprint='original',status='preorder').normalized()
        path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        storage.setup(path)
        with storage.db(path) as c:
            key='source-quote:'+digest(offer['url'],'original',norm('Limited'))
            storage.remember(c,key,dict(price=None,currency='CNY',published_only=True))
            storage.store_item(c,dict(offer,total=980,total_range=[900,1000]))
            saved=json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
            self.assertIsNone(saved['price'])
            self.assertIsNone(saved['total'])
            self.assertIsNone(saved['total_range'])
            self.assertEqual(storage.source_quote(c,dict(offer,variant='Regular'))['price'],99)
            self.assertEqual(storage.source_quote(c,dict(offer,source_fingerprint='edited'))['price'],99)

    def test_bonus_keeps_identity_and_is_bound_to_source(self):
        base=dict(name='Figure',maker='Studio',character='Hero',franchise='Story',
                  url='https://shop.example/post',vendor='Shop A',price=100,date='2026-12-22',
                  status='preorder',source_fingerprint='original')
        gift=Item(**base,preorder_bonus='Badge').normalized()
        plain=Item(**{**base,'vendor':'Shop B','url':'https://other.example/post'}).normalized()
        self.assertEqual(gift['key'],plain['key'])
        self.assertNotEqual(gift['lot'],plain['lot'])
        self.assertEqual(preorder_bonus(dict(tags=['бонус за предзаказ: значок'])),'значок')
        self.assertIn('Badge',card(gift,[gift],[],'A'))
        self.assertNotIn('Badge',card(plain,[plain],[],'B'))
        path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        storage.setup(path)
        with storage.db(path) as c:
            storage.store_item(c,gift)
            storage.store_item(c,plain)
            storage.store_item(c,Item(**base).normalized())
            row=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(gift['lot'],)).fetchone()[0])
            self.assertEqual(preorder_bonus(row),'Badge')
            storage.confirm_preorder_bonus(c,gift['lot'],'Owner badge')
            storage.store_item(c,Item(**base).normalized())
            rows={row['lot']:json.loads(row['value']) for row in c.execute('SELECT * FROM listings')}
            self.assertEqual(preorder_bonus(rows[gift['lot']]),'Owner badge')
            self.assertEqual(preorder_bonus(rows[plain['lot']]),'')
            storage.store_item(c,Item(**{**base,'source_fingerprint':'changed'}).normalized())
            row=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(gift['lot'],)).fetchone()[0])
            self.assertEqual(preorder_bonus(row),'')
            storage.store_item(c,Item(**{**base,'source_fingerprint':''}).normalized())
            row=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(gift['lot'],)).fetchone()[0])
            self.assertEqual(preorder_bonus(row),'')

    def test_forum_prefers_gift_only_for_identical_seller_quote(self):
        common=dict(shop_id=5,vendor='Shop',url='https://shop.example/post',condition='new',
                    status='preorder',date='2026-12-22',price=100,currency='RUB',
                    availability={'code':'preorder'},deposit=10)
        old=dict(d={**common,'preorder_bonus':'Badge'},m={'variant':'one'},checked='2026-12-22T10:00')
        new=dict(d={**common,'url':'https://shop.example/web'},m={'variant':'one'},checked='2026-12-22T11:00')
        self.assertIs(next(iter(forum._snapshot([old,new]).values())),old)
        new['d']['deposit']=20
        self.assertIs(next(iter(forum._snapshot([old,new]).values())),new)
