from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import storage
import edition_checks as checks
import offer_groups
import nsfw_policy
from domain import Item, digest


class PostReplays(TestCase):
    def setUp(self):
        self.common=dict(url='https://t.me/sugoitoysuncensored/222',source_fingerprint='caption',
            maker='Maker',franchise='Series',shop_id=5,status='preorder',character='Герой / Hero',
            date='2026-12-08',currency='RUB',price=2000,deposit=500,vendor='Seller',scale='1/6')
        self.old=dict(self.common,name='Герой · Версия 2.0',evidence='Данные публикации.')
        self.new=dict(self.common,name='Hero 2.0',character='Hero',source_photo_count=2,variant='2.0',
                      evidence='Поставка из Тайваня')

    def test_numbered_translation(self):
        self.assertTrue(checks.same_post_reparse(self.old,self.new))
        for override in (dict(name='Герой Версия 3.0'),dict(name='Герой Версия 2.0 Deluxe'),
                         dict(name='Герой Версия 2.0 или 3.0'),dict(name='Герой Версия 20'),
                         dict(price=1700),dict(evidence='Данные публикации. Доставка из Китая')):
            self.assertFalse(checks.same_post_reparse(dict(self.old,**override),self.new))

    def test_translated_pair_requires_both_names_and_explicit_pair(self):
        a=dict(self.old,name='Мира и Лина · Парная композиция',character='Мира / Mira / Лина / Lina')
        b=dict(self.new,name='Mira & Lina 1/6',character='Мира и Лина',variant='',evidence='Предзаказ парного издания.')
        self.assertTrue(checks.same_post_reparse(a,b))
        for override in (dict(character='Мира'),dict(name='Mira 1/6'),dict(evidence='Соло'),
                         dict(character='Мира и Алиса'),dict(variant='Version A')):
            self.assertFalse(checks.same_post_reparse(a,dict(b,**override)))
        self.assertFalse(checks.same_post_reparse(dict(a,name='Мира · Парная композиция'),b))

    def test_unmarked_legacy_header_requires_enabled_source_policy(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        storage.setup(path)
        a=Item(**dict(self.old,name='Герой Ice Queen')).normalized()
        b=Item(**dict(self.new,name='Hero Ice Queen',variant='',evidence='Предзаказ.',nsfw=True,nsfw_status='adult',
                      nsfw_reason=nsfw_policy.SOURCE_RULE_REASON)).normalized()
        with storage.db(path) as c:
            storage.store_item(c,a)
            self.assertNotEqual(checks.resolve(c,dict(b))['lot'],a['lot'])
            storage.remember(c,nsfw_policy.SOURCE_RULE_KEY,dict(approved=True))
            self.assertEqual(checks.resolve(c,dict(b))['lot'],a['lot'])
            storage.remember(c,'nsfw:veto:'+nsfw_policy.identity(a),True)
            self.assertNotEqual(checks.resolve(c,dict(b))['lot'],a['lot'])

    def test_conflicting_numbers_even_without_variant_field(self):
        a=dict(self.old,name='Герой 1.0')
        b=dict(self.new,variant='',evidence='Предзаказ.')
        self.assertFalse(checks.same_post_reparse(a,b))
        self.assertFalse(checks.same_post_offer(a,b))

    def test_separated_family_uses_membership(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        storage.setup(path)
        a,b=Item(**self.old).normalized(),Item(**self.new).normalized()
        other=Item(**dict(self.old,name='Separate',url='https://t.me/shop/3')).normalized()
        with storage.db(path) as c:
            storage.store_item(c,a)
            storage.store_item(c,other)
            c.execute('UPDATE family_members SET family=? WHERE edition=?',(other['key'],a['key']))
            storage.remember(c,'owner-separated-families:test',dict(families=[other['key'],b['key']]))
            self.assertNotEqual(checks.resolve(c,dict(b))['lot'],a['lot'])

    def test_only_verified_owner_repeat_hidden(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'test.sqlite'
        storage.setup(path)
        photos=['/api/media/a','/api/media/b']
        a=dict(self.old,key='a',lot='one',family_id='f',variant_id='v',photos=photos,source_photo_count=0)
        b=dict(self.new,key='b',lot='two',family_id='f',variant_id='v',photos=photos)
        with storage.db(path) as c,patch('review_media.feed_version',return_value='v'):
            c.execute('CREATE TEMP TABLE duplicate_review_answers(case_id,keys_json,decision,status)')
            c.execute('CREATE TEMP TABLE duplicate_review_derived(case_id)')
            c.execute("INSERT INTO duplicate_feedback VALUES('a','b','same','','')")
            storage.remember(c,'review-original-album:'+digest(a['url']),dict(version='v',fingerprint='caption',
                            files=['a','b'],only_price=2000))
            def presented(**changes):
                rows=[dict(a,**changes),dict(b)]
                offer_groups.annotate_repeats(c,[dict(offers=rows)])
                return rows[0].get('repeated_offer_of')
            self.assertIsNone(presented())
            c.execute("INSERT INTO duplicate_review_answers VALUES('case',?,'same','applied')",(json.dumps(['b','a']),))
            self.assertEqual(presented(),'two')
            for change in (dict(price=1100),dict(photos=photos[:1]),dict(variant_id='different'),
                           dict(source_fingerprint='new'),dict(evidence='Доставка из Китая'),dict(shop_id=8)):
                self.assertIsNone(presented(**change))
            c.execute("INSERT INTO duplicate_review_derived VALUES('case')")
            self.assertIsNone(presented())
