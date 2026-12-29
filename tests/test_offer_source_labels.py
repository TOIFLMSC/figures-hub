import re
from unittest import TestCase

from duplicate_review_queue import card, label_saved_offer_sources, offer_source_label


class OfferSourceLabelTests(TestCase):
    def test_shared_option_requires_the_entire_reviewed_quote_set(self):
        import sqlite3
        from contextlib import closing
        from offer_groups import annotate_repeats,remember_shared_offer
        quote=dict(family_id='f',family_nsfw_status='excluded',shop_id=1,price=100,
                   currency='RUB',photos=['frame'],url='https://vk.ru/wall-1_1')
        first=dict(quote,lot='first',variant_id='a',variant_label='Первая')
        second=dict(quote,lot='second',variant_id='b',variant_label='Вторая')
        shared=dict(first,lot='choice',shop_id=2,url='https://vk.ru/wall-2_2')
        with closing(sqlite3.connect(':memory:')) as c:
            c.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
            remember_shared_offer(c,[dict(offers=[first,second,shared])],'choice',['case'],'На выбор')
            for options,expected in (([first,second],['a','b']),([first],None),
                    ([first,dict(second,price=120)],None),([first,dict(second,photos=['other'])],None),
                    ([first,dict(second,variant_id='c')],None),([first,second,dict(second,lot='extra')],None)):
                item=dict(shared)
                annotate_repeats(c,[dict(offers=[*map(dict,options),item])])
                self.assertEqual(item.get('shared_variant_ids'),expected)

    def test_repeated_import_requires_same_reviewed_option_and_complete_gallery(self):
        import sqlite3
        from contextlib import closing
        from offer_groups import annotate_repeats
        item=dict(family_id='f',variant_id='a',variant_label='Обычная',family_nsfw_status='adult',
                  shop_id=2,price=100,currency='RUB',status='preorder',condition='new',
                  photos=['a','b'],source_photo_count=2,source_fingerprint='rev',
                  url='https://t.me/shop/1',lot='first')
        with closing(sqlite3.connect(':memory:')) as c:
            c.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)')
            for change,expected in (({},1),({'variant_id':'b'},0),({'source_fingerprint':'rev2'},0),
                    ({'source_photo_count':3},0),({'shipping':45},0),({'days':5},0),({'evidence':'Доставка из Китая'},0),
                    ({'family_nsfw_status':'review'},0),({'url':'https://t.me/shop/2'},0)):
                offers=[dict(item),dict(item,lot='second',**change)]
                annotate_repeats(c,[dict(offers=offers)])
                self.assertEqual(sum(bool(d.get('repeated_offer_of')) for d in offers),expected)
                if 'shipping' in change or 'source_fingerprint' in change:
                    self.assertTrue(all(d.get('confirmed_quote_member') for d in offers))

    def test_repeated_offers_reopen_after_a_change(self):
        import sqlite3
        from contextlib import closing
        from offer_groups import remember_repeats,annotate_repeats
        item=dict(family_id='f',variant_id='v',shop_id=2,price=100,currency='RUB',
                  status='preorder',condition='new',photos=['a','b'],url='https://t.me/shop/1',
                  lot='first',evidence='Доставка из Китая')
        second=dict(item,url='https://t.me/shop/2',lot='second')
        with closing(sqlite3.connect(':memory:')) as c:
            c.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)')
            remember_repeats(c,[dict(offers=[item,second])],'first',['second'])
            with self.assertRaises(ValueError):
                remember_repeats(c,[dict(offers=[item,second])],'second',['first'])
            with self.assertRaises(ValueError):
                remember_repeats(c,[dict(offers=[dict(item,lot='a',shipping=10),dict(second,lot='b',shipping=20)])],'a',['b'])
            annotate_repeats(c,[dict(offers=[item,second])])
            self.assertEqual(second['repeated_offer_of'],'first')
            self.assertEqual(item['repeated_sources'][0]['url'],second['url'])
            for change in (dict(price=120),dict(photos=['a','b','c']),dict(variant_id='other'),
                           dict(evidence='Доставка из Тайваня'),dict(preorder_bonus='Badge')):
                updated=dict(second,**change)
                updated.pop('repeated_offer_of')
                annotate_repeats(c,[dict(offers=[item,updated])])
                self.assertNotIn('repeated_offer_of',updated)

    def test_seller_channels_follow_the_exact_source(self):
        label=offer_source_label
        for raw in ('bookarinsfw','Bookari NSFW','Bookari NSFW 18+'):
            self.assertEqual(label(raw,'https://t.me/bookarinsfw/1'),'Bookari NSFW 18+ · Telegram')
        self.assertEqual(label('Bookari','https://telegram.me/BookariNews/2'),'Bookari News · Telegram')
        self.assertEqual(label('Bookari','https://t.me/bookaristatue/123'),'Bookari Statue · Telegram')
        self.assertEqual(label('Other','https://t.me/bookarinsfw_copy/1'),'Other · Telegram')
        self.assertEqual(label('Sugoi Toys','https://t.me/sugoitoysuncensored/1'),'Sugoi Toys Uncensored · Telegram')
        self.assertEqual(label('SugoiToys','https://t.me/sugoitoys/1'),'Sugoi Toys · Telegram')
        self.assertEqual(label('Сообщество VK 191235505','https://vk.ru/wall-191235505_1'),'Bookari · VK')
        self.assertEqual(label('Other','https://vk.ru/wall-1912355050_1'),'Other · VK')
        self.assertEqual(label('Other','https://vk.ru.example.com/wall-191235505_1'),'Other · сайт')

    def test_web_offer_uses_known_market_or_hostname_instead_of_generic_site(self):
        url='https://www.goodsmile.com/en/product/123'
        for label in ('','Сайт','Сайт · сайт','Good Smile Company · сайт'):
            self.assertEqual(offer_source_label(label,url),'Good Smile Company · сайт')
        self.assertEqual(offer_source_label('Сайт','https://shop.example/hero'),'shop.example · сайт')
        html=f'<li><a href="{url}">Сайт · сайт</a> · Цена производителя · 22 000 JPY</li>'
        self.assertEqual(label_saved_offer_sources(html),html.replace('Сайт · сайт','Good Smile Company · сайт'))

    def test_saved_price_is_scoped_to_edition_and_source(self):
        from duplicate_review_queue import refresh_offer_rows
        url='https://t.me/bookarinsfw/2'
        html=f'<article data-edition="a"><ul><li><a href="{url}">Telegram · Telegram</a> · Цена неизвестна</li></ul></article>'
        html+=html.replace('edition="a"','edition="b"')
        quotes={('a',url):'12 300 JPY'}
        updated=refresh_offer_rows(html,quotes)
        self.assertEqual(updated.count('Bookari NSFW 18+ · Telegram'),2)
        self.assertEqual(updated.count('12 300 JPY'),1)
        self.assertEqual(updated.count('Цена неизвестна'),1)
        self.assertEqual(refresh_offer_rows(updated,quotes),updated)

    def test_same_store_and_price_remain_separate_platform_offers(self):
        item=dict(name='Figure',maker='Studio',character='Hero',franchise='Story',price=100,currency='RUB')
        offers=[dict(item,vendor='YUMEGRAM',url='https://t.me/yumegram/1',preorder_bonus='Badge'),
                dict(item,vendor='YUMEGRAM',url='https://vk.ru/wall-1_2'),
                dict(item,vendor='YUMEGRAM · сайт',url='https://yumegram.ru/catalog/figure/')]
        html=card(item,offers,[],'A')
        self.assertEqual(html.count('<li>'),3)
        for platform in ('Telegram','VK','сайт'):
            self.assertIn(f'>YUMEGRAM · {platform}</a> · 100 RUB',html)
        self.assertEqual(html.count('Бонус за предзаказ — Badge'),1)
        self.assertIn('Источник 1 · Telegram ↗',html)
        self.assertIn('Источник 2 · VK ↗',html)
        self.assertIn('Источник 3 · сайт ↗',html)
        self.assertEqual(label_saved_offer_sources(html),html)

    def test_refresh_price_and_seller_only_for_matching_route(self):
        from duplicate_review_queue import refresh_offer_rows
        url='https://t.me/yumegram/123'
        item=dict(url=url,vendor='Yumegram',price=20200,currency='RUB',evidence='Из Тайваня')
        html=card(item,[dict(item,evidence='Из Китая',price=None),dict(item,price=15000,vendor='Old shop')],[],'B',key='a')
        updated=refresh_offer_rows(html,{('a',url):item})
        self.assertIn('Китай</a> · Цена неизвестна',updated)
        self.assertIn('YUMEGRAM · Telegram · Тайвань</a> · 20 200 RUB',updated)
        self.assertEqual(updated.count('20 200 RUB'),1)

    def test_saved_card_keeps_links_and_other_content(self):
        old='<article><ul><li><a href="https://vk.com/wall-1_2" target="_blank" rel="noreferrer">Shop &amp; Studio</a> · 100 RUB <span>Gift</span></li></ul><a href="https://vk.com/wall-1_2" target="_blank" rel="noreferrer">Источник 1 ↗</a></article>'
        updated=label_saved_offer_sources(old)
        self.assertEqual(updated,old.replace('Shop &amp; Studio</a>','Shop &amp; Studio · VK</a>').replace('Источник 1 ↗','Источник 1 · VK ↗'))
        self.assertEqual(re.findall(r'href="([^"]+)"',updated),re.findall(r'href="([^"]+)"',old))
        self.assertEqual(label_saved_offer_sources(updated),updated)

    def test_label_comes_from_actual_platform(self):
        self.assertEqual(offer_source_label('Shop · сайт','https://m.vk.com/wall-1_2'),'Shop · VK')
        self.assertEqual(offer_source_label('Shop','https://telegram.me/shop/1'),'Shop · Telegram')
        self.assertEqual(offer_source_label('Shop','https://vk.ru.example.org/figure'),'Shop · сайт')
        self.assertEqual(offer_source_label('Shop',''),'Shop')
