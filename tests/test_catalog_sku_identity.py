import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from domain import Item
import edition_checks
import families
import identity_merge
import storage as s
import sale_policy


class CatalogSkuIdentityTests(TestCase):
    def test_structured_reparse_reuses_complete_telegram_offer(self):
        from domain import Settings
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        base=dict(url='https://t.me/shop/12',source_fingerprint='caption',maker='Studio',
                  character='Hero / Герой',franchise='Story',shop_id=5,status='preorder',
                  date='2026-12-08',currency='RUB',price=2000,deposit=500)
        heading=dict(base,name='Предзаказ открыт Studio 1:6 Hero White Wedding Dress',
                     evidence='Данные публикации. Предзаказ.',vendor='SHOP')
        offer=dict(base,name='Hero — White Wedding Dress',scale='1/6',variant='White Wedding Dress',
                   source_photo_count=3,evidence='Доставка из Китая.',vendor='Shop')
        with s.db(path) as c:
            q=dict(Settings(query='Story',kind='Тайтл').model_dump(),revision='test')
            q['id']=s.save(c,'interests',q)
            first=s.transfer(c,'interests',q,[offer])[0][0]
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test')
            q['id']=s.save(c,'interests',q)
            for count in (0,3):
                again=s.transfer(c,'interests',q,[dict(heading,source_photo_count=count)])[0][0]
                self.assertEqual(again['lot'],first['lot'])
                self.assertEqual(again['variant'],offer['variant'])
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0],1)
            for suffix in (' DX',' Version B',' + Black Wedding Dress',' без подставки'):
                other=dict(heading,name=heading['name']+suffix,source_photo_count=3)
                self.assertNotEqual(edition_checks.resolve(c,Item.model_validate(other).normalized())['lot'],first['lot'])
            for change in (dict(source_fingerprint='new'),dict(price=999),dict(deposit=800),
                           dict(name='Hero Black Wedding Dress'),dict(scale='1/4'),dict(character='Other'),
                           dict(photo_scope='shared'),dict(source_photo_count=2),dict(shop_id=6),
                           dict(evidence='Данные публикации. Из Тайваня.')):
                self.assertFalse(edition_checks.same_post_reparse(dict(heading,**change),first))

    def test_cleanup_requires_complete_album_and_respects_separation(self):
        import albums
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        common=dict(url='https://t.me/shop/12',source_fingerprint='caption',maker='Studio',
                    character='Hero',franchise='Story',shop_id=5,status='stock',scale='1/6',
                    date='2026-12-08',currency='RUB',price=2000,vendor='Shop')
        heading=Item(**common,name='Статуи Hero, Iris от Studio',evidence='Данные публикации.').normalized()
        offer=Item(**dict(common,character='Hero, Iris'),name='Hero & Iris',variant='Набор из двух персонажей',
                   evidence='В наличии набор из двух персонажей.',source_photo_count=3).normalized()
        with s.db(path) as c:
            for d in (heading,offer):s.store_item(c,d)
            files=[x*64+'.jpg' for x in 'abc']
            albums.attach(c,heading['lot'],files)
            albums.attach(c,offer['lot'],files[:2])
            self.assertEqual(s.reconcile_post_duplicates(c),[])
            albums.attach(c,offer['lot'],files)
            keys=[families.membership(c,d['key'])['family'] for d in (heading,offer)]
            self.assertNotEqual(*keys)
            s.remember(c,'verified-separated-families:test',dict(families=keys))
            self.assertEqual(s.reconcile_post_duplicates(c),[])
            c.execute("DELETE FROM metadata WHERE key='verified-separated-families:test'")
            self.assertEqual(s.reconcile_post_duplicates(c),[heading['lot']])
            self.assertEqual(s.reconcile_post_duplicates(c),[])
            self.assertEqual(edition_checks.resolve(c,dict(heading))['lot'],offer['lot'])

    def test_stock_heading_reparse_updates_price_and_preserves_both_amounts(self):
        from domain import Settings
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        common=dict(url='https://t.me/yumegraminstock/123',source_fingerprint='caption',maker='Studio',
                    character='Hero',franchise='Story',shop_id=5,status='stock',height_cm=14,
                    date='2026-12-08',currency='RUB',vendor='Yumegram',source_photo_count=5)
        heading=dict(common,name='Фигурка Hero от Studio',evidence='Данные публикации.',price=2800)
        offer=dict(common,name='Hero',variant='Обычная версия',price=2600,
                   evidence='Две полные стоимости — 2800 и 2600 рублей. Использована меньшая указанная цена.')
        with s.db(path) as c:
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test')
            q['id']=s.save(c,'interests',q)
            first=s.transfer(c,'interests',q,[offer])[0][0]
            for _ in range(2):
                again=s.transfer(c,'interests',q,[heading])[0][0]
                self.assertEqual((again['lot'],again['price']),(first['lot'],2800))
            saved=json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
            self.assertEqual(saved['price'],2800)
            self.assertIn('2600',saved['evidence'])
            self.assertEqual([r['price'] for r in s.history(c,first['lot'])],[2800,2600])

    def test_two_prices_of_one_stock_post_keep_full_price_and_uncertain_discount(self):
        base=dict(url='https://t.me/yumegraminstock/123',source_fingerprint='caption',maker='Studio',
                  character='Hero',franchise='Story',shop_id=5,status='stock',height_cm=14,date='2026-12-08',currency='RUB')
        old=dict(base,name='Фигурка Hero от Studio',vendor='YUMEGRAM',evidence='Данные публикации.',price=2800)
        new=dict(base,name='Hero',vendor='Yumegram',price=2600,source_photo_count=5,
                 evidence='Указаны две полные цены — 2800 и 2600 ₽. Условия получения меньшей цены не раскрыты.')
        self.assertTrue(edition_checks.same_post_offer(new,old))
        self.assertFalse(edition_checks.same_post_offer(new,dict(old,price=2900)))
        self.assertFalse(edition_checks.same_post_offer(dict(new,evidence='Цены 2800 и 2600 ₽.'),old))
        self.assertFalse(edition_checks.same_post_offer(new,dict(old,variant='Deluxe')))
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        with s.db(path) as c:
            saved=Item.model_validate(old).normalized()
            s.store_item(c,saved)
            result=edition_checks.resolve(c,Item.model_validate(new).normalized())
            self.assertEqual((result['lot'],result['price']),(saved['lot'],2800))
            self.assertIn('2600',result['evidence'])

    def test_detailed_post_requires_same_source_and_no_contrary_version(self):
        old=dict(url='https://t.me/shop/12',source_fingerprint='caption',maker='Studio',
                 character='Hero',franchise='Story',shop_id=5,status='stock',height_cm=14,
                 date='2026-12-08',currency='RUB',price=2000,name='Hero Rabbit Ears',
                 evidence='Данные публикации.')
        new=dict(old,variant='Rabbit Ears',source_photo_count=3,evidence='Артикул 12345')
        self.assertTrue(edition_checks.detailed_post_offer(old,new))
        for change in (dict(name='Hero Bunny Girl'),dict(source_fingerprint='second'),dict(price=1800),
                       dict(height_cm=16),dict(variant='Deluxe'),dict(character='Other'),dict(photo_scope='shared')):
            self.assertFalse(edition_checks.detailed_post_offer(dict(old,**change),new))

    def test_post_aliases_preserve_exact_cast(self):
        same=edition_checks.same_post_characters
        self.assertTrue(same('Резе (Reze)','Reze / Резе'))
        self.assertTrue(same('Frieren, Fern','Fern / Ферн, Frieren / Фрирен'))
        self.assertTrue(same('Makima / Макима, Reze / Резе','Макима / Makima, Резе / Reze'))
        self.assertFalse(same('Frieren, Fern','Frieren / Фрирен'))
        self.assertFalse(same('Frieren, Fern','Frieren / Фрирен, Himmel'))
        self.assertFalse(same('Frieren, Fern','Frieren / Fern, Frieren / Fern'))

    def test_same_telegram_post_is_one_offer_even_when_title_was_reparsed(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        common=dict(url='https://t.me/yumegram/123',source_fingerprint='caption',maker='Studio',
                    character='Hero / Герой',franchise='Story',price=19200,deposit=7500,shop_id=5,
                    status='preorder',scale='1/6',date='2026-03-16',currency='RUB')
        older=dict(common,name='Статуя Hero от Studio',vendor='YUMEGRAM',evidence='Данные публикации. Предзаказ.')
        newer=dict(common,name='Hero 1/6',vendor='YumeGram',source_photo_count=6,
                   evidence='Предзаказ, артикул 14080.')
        with s.db(path) as c:
            original=Item.model_validate(older).normalized()
            s.store_item(c,original)
            result=edition_checks.resolve(c,Item.model_validate(newer).normalized())
            self.assertEqual((result['key'],result['lot']),(original['key'],original['lot']))
            s.store_item(c,result)
            self.assertTrue(sale_policy.replaced_heading(c,older))
            with_bonus=dict(result,preorder_bonus='Значок')
            self.assertTrue(edition_checks.same_post_offer(with_bonus,older))
            self.assertFalse(edition_checks.same_post_offer(with_bonus,dict(older,preorder_bonus='Открытка')))
            self.assertFalse(edition_checks.same_post_offer(result,dict(older,preorder_bonus='Открытка')))
            changed=Item.model_validate(dict(newer,price=22000,source_fingerprint='next')).normalized()
            edition_checks.resolve(c,changed)
            self.assertEqual((changed['key'],changed['lot']),(original['key'],original['lot']))
            s.store_item(c,changed)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
            for change in (dict(variant='Deluxe'),dict(price=999),dict(source_fingerprint='other'),
                           dict(shop_id=6),dict(evidence='Доставка из Тайваня'),dict(height_cm=27,scale='1/7')):
                self.assertFalse(edition_checks.same_post_offer(result,dict(older,**change)))
            for left,right in (('Summer Ver.','Winter Ver.'),('Red','Blue'),('Type 1','Type 2')):
                self.assertFalse(edition_checks.same_post_offer(
                    dict(result,name='Hero '+left),dict(older,name='Hero '+right)))

    def test_same_post_variant_reimport_keeps_one_price_and_other_variants(self):
        from domain import Settings
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        common=dict(url='https://t.me/yumegram/123',source_fingerprint='caption',maker='Studio',
                    character='Hero',franchise='Story',price=19200,deposit=7500,shop_id=5,
                    status='preorder',scale='1/6',date='2026-03-16',currency='RUB',
                    source_photo_count=6,variant='Версия A',name='Hero Version A',vendor='Yumegram')
        other=dict(common,name='Hero Version B',variant='Версия B')
        again=dict(common,name='Hero A',vendor='YUMEGRAM',photo_scope='shared')
        with s.db(path) as c:
            q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test')
            q['id']=s.save(c,'interests',q)
            first=s.transfer(c,'interests',q,[common,other])[0]
            second=s.transfer(c,'interests',q,[again])[0][0]
            self.assertEqual(second['lot'],first[0]['lot'])
            self.assertEqual(second['matched_by'],'Повторное предложение из того же поста')
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0],2)
            candidate=Item.model_validate(again).normalized()
            s.remember(c,'edition:'+candidate['key'],first[1]['key'])
            c.execute("INSERT INTO duplicate_feedback VALUES(?,?,?,?,?)",
                      (*sorted((first[0]['key'],first[1]['key'])),'distinct','Owner','now'))
            self.assertNotEqual(edition_checks.resolve(c,candidate)['lot'],first[0]['lot'])
            normalized=Item.model_validate(again).normalized()
            self.assertTrue(edition_checks.repeated_import(normalized,first[0]))
            for change in (dict(variant='Версия B'),dict(variant='Версия A+'),dict(price=999),dict(source_fingerprint='new'),
                           dict(evidence='Доставка из Тайваня'),dict(source_photo_count=5),dict(shop_id=6),
                           dict(name='Hero Ver. A + bonus'),dict(deposit=500),dict(days=10),
                           dict(source_url='https://t.me/other'),dict(released_on='2030-01-01'),
                           dict(name='Hero Vera'),dict(gallery_source='other'),dict(character='Hero / Iris')):
                self.assertFalse(edition_checks.repeated_import(dict(normalized,**change),first[0]))

    def test_legacy_reimport_preserves_active_quote_and_links_another_interest(self):
        from domain import Settings
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        common=dict(url='https://t.me/yumegram/123',source_fingerprint='caption',maker='Studio',
                    character='Hero',franchise='Story',price=19200,deposit=7500,shop_id=5,
                    status='preorder',scale='1/6',date='2026-03-16',currency='RUB')
        older=dict(common,name='Статуя Hero от Studio',vendor='YUMEGRAM',evidence='Данные публикации. Предзаказ.')
        newer=dict(common,name='Hero 1/6',vendor='YumeGram',source_photo_count=6,evidence='Артикул 14080.')
        with s.db(path) as c:
            interests=[]
            for query,kind in (('Hero','Персонаж'),('Story','Тайтл')):
                q=dict(Settings(query=query,kind=kind).model_dump(),revision='test')
                q['id']=s.save(c,'interests',q)
                interests.append(q)
            saved=s.transfer(c,'interests',interests[0],[newer])[0][0]
            again=s.transfer(c,'interests',interests[1],[older],update_tracked=True)[0][0]
            self.assertEqual(again['lot'],saved['lot'])
            self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0],1)

    def test_saved_post_keeps_favorite_and_history_after_gallery_deduplication(self):
        import albums
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        s.setup(path)
        base=dict(url='https://t.me/yumegram/123',source_fingerprint='caption',maker='Studio',
                  character='Hero',franchise='Story',price=19200,deposit=7500,shop_id=5,
                  status='preorder',scale='1/6',date='2026-03-16',currency='RUB')
        old=Item(**base,name='Статуя Hero от Studio',vendor='YUMEGRAM',evidence='Данные публикации. Предзаказ.').normalized()
        new=Item(**base,name='Hero 1/6',vendor='Yumegram',source_photo_count=2,evidence='Артикул 14080.').normalized()
        with s.db(path) as c:
            s.store_item(c,dict(old,status='archive'))
            old.update(nsfw=True,nsfw_status='adult',nsfw_reason='Проверенная категория')
            s.store_item(c,old)
            s.store_item(c,new)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?',(old['key'],))
            for d in (old,new):
                albums.attach(c,d['lot'],['a'*64+'.jpg','b'*64+'.jpg'])
            identity_merge.merge(c,[old['key'],new['key']],target=families.membership(c,old['key'])['family'])
            self.assertEqual(s.reconcile_post_duplicates(c,{old['url']}),[new['lot']])
            self.assertEqual(s.reconcile_post_duplicates(c,{old['url']}),[])
            self.assertEqual([v['status'] for v in s.history(c,old['lot'])],['preorder','archive'])
            saved=json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(old['lot'],)).fetchone()[0])
            self.assertEqual((saved['nsfw_status'],saved['nsfw_reason']),('adult','Проверенная категория'))
            self.assertTrue(saved['nsfw'])
            self.assertEqual(c.execute('SELECT favorite FROM editions WHERE key=?',(old['key'],)).fetchone()[0],1)
            self.assertEqual(edition_checks.resolve(c,dict(new))['lot'],old['lot'])
            self.assertEqual(edition_checks.resolve(c,dict(old))['lot'],old['lot'])

    def test_catalog_option_keeps_description_after_preposition(self):
        base=dict(name='Rei от Studio',maker='Studio',character='Rei',franchise='Story')
        anime=Item(**{**base,'name':'Rei от Studio Версия с аниме-головой'},variant='Версия с аниме-головой',url='https://yumegram.ru/catalog/rei-21868-01/').normalized()
        realistic=Item(**{**base,'name':'Rei от Studio Версия с реалистичной головой'},variant='Версия с реалистичной головой',url='https://yumegram.ru/catalog/rei-21868-02/').normalized()
        self.assertEqual(edition_checks.seller_catalog_sku(anime),'21868-01')
        self.assertEqual(edition_checks.seller_catalog_sku(realistic),'21868-02')
        self.assertNotEqual(families.option(anime),families.option(realistic))
        self.assertIn('Комплектация различается или не указана',identity_merge.conflicts(anime,realistic))
        self.assertEqual(families.option({**anime,'variant':'DX Версия','name':'Rei от Studio DX Версия'}),'named:dx')

    def test_same_generic_title_distinct_shop_sku_and_stable_reimport(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite';s.setup(path)
        base=dict(name='Marin Kitagawa от FuRyu',maker='FuRyu',character='Marin Kitagawa',franchise='My Dress-Up Darling',
                  vendor='YUMEGRAM · сайт',shop_id=5,price=2200,status='preorder')
        first=Item(**base,url='https://yumegram.ru/catalog/figures/marin-1281/').normalized()
        second=Item(**base,url='https://yumegram.ru/catalog/figures/marin-22130/').normalized()
        self.assertEqual(first['key'],second['key'])
        with s.db(path) as c:
            edition_checks.resolve(c,first);s.store_item(c,first)
            edition_checks.resolve(c,second);s.store_item(c,second)
            self.assertNotEqual(first['key'],second['key'])
            self.assertNotEqual(s.families.membership(c,first['key'])['family'],s.families.membership(c,second['key'])['family'])
            changed=Item(**{**base,'price':2900},url=second['url']).normalized();edition_checks.resolve(c,changed);s.store_item(c,changed)
            self.assertEqual((changed['key'],changed['lot']),(second['key'],second['lot']))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],2)
            self.assertIn('Разные артикулы каталога магазина',identity_merge.conflicts(first,second))

    def test_owner_split_legacy_catalogue_edition_survives_a_changed_seller_title(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite';s.setup(path)
        base=dict(name='Hero от Studio',maker='Studio',character='Hero',franchise='Story',
                  vendor='YUMEGRAM · сайт',shop_id=5,price=20000,status='preorder',scale='1/6')
        first=Item(**base,url='https://yumegram.ru/catalog/hero-14623/').normalized()
        second=Item(**base,url='https://yumegram.ru/catalog/hero-13139/').normalized()
        self.assertEqual(first['key'],second['key'])
        with s.db(path) as c:
            # The old importer stored both products with the same edition key.
            s.store_item(c,first);s.store_item(c,second)
            s.confirm_catalog_model(c,first['lot'],'Hero confirmed','Correct hero')
            target=s.split_model(c,first['key'],[second['lot']],'Hero standing','Hero reclining')
            fresh=Item(**{**base,'name':'Hero — new seller title','price':22000},url=second['url']).normalized()
            edition_checks.resolve(c,fresh)
            self.assertEqual((fresh['key'],fresh['lot'],fresh['name']),(target,second['lot'],'Hero reclining'))
            s.store_item(c,fresh)
            renamed=Item(**{**base,'name':'Hero seller changed title','variant':'Seller variant'},url=first['url']).normalized()
            edition_checks.resolve(c,renamed)
            self.assertEqual((renamed['key'],renamed['character'],renamed['variant']),(first['key'],'Correct hero',''))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],2)
            self.assertNotEqual(families.membership(c,first['key'])['family'],families.membership(c,target)['family'])
