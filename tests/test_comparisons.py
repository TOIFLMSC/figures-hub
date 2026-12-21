from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import comparisons as check
import edition_checks as ec
from domain import Item, Settings
import storage as s


def sample(**extra):
    return dict(dict(name='Mira',maker='Studio East',character='Мира / Mira',franchise='Islands',scale='1/6',
                     height_cm=27,price=6900,status='preorder',url='https://t.me/other_src/4'),**extra)


class ComparisonTest(TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(TemporaryDirectory()))/'db'
        s.setup(self.path)
        self.q=dict(Settings(query='Mira',months=None).model_dump(),id=1)

    def test_search_splits_before_saving(self):
        with s.db(self.path) as c:
            for change in (dict(height_cm=40),dict(jan='4006381333931'),dict(variant='Pair')):
                values=[sample(jan='12345670',variant='Single'),
                        sample(**dict({'jan':'12345670','variant':'Single'},**change))]
                result,_=s.transfer(c,'searches',self.q,values)
                self.assertEqual(len({v['key'] for v in result}),2)
            self.assertEqual(s.library(c),[])

    def test_identifiers_and_dimensions(self):
        self.assertEqual(ec.jan('4006381333931'),'4006381333931')
        self.assertEqual(ec.jan('4006381333932'),'')
        with s.db(self.path) as c:
            def key(**fields):
                return s.transfer(c,'interests',self.q,[sample(**fields)])[0][0]['key']
            first=key(jan='12345670')
            self.assertEqual(first,key(name='Мира',jan='12345670',url='https://example.org/a'))
            self.assertEqual(first,key(name='Мира',url='https://example.org/b'))
            self.assertNotEqual(first,key(jan='12345670',height_cm=40))
            self.assertNotEqual(first,key(name='Mira Deluxe',url='https://example.org/c'))

    def test_explanation(self):
        today=date(2026,6,5)
        resale=sample(status='stock',condition='used',evidence='Buy Pre Owned. Новый экземпляр распродан.')
        self.assertEqual(ec.availability(resale,today)['code'],'stock')
        self.assertEqual(ec.availability(sample(status='stock',evidence='Предзаказ закрыт. В наличии.'),today)['code'],'stock')
        for keyword,code in [(dict(tags=['Анонс'],status='archive',price=None),'preview'),
                  (dict(status='archive'),'check'),(dict(evidence='Нет в наличии'),'sold'),
                  (dict(deadline='2026-06-04'),'ended'),(dict(expected_by='2025-12-04'),'check'),
                  (dict(expected_by='2025-12-05'),'preorder'),(dict(released_on='2026-06-05'),'ended')]:
            outcome=ec.availability(sample(**keyword),today)
            self.assertEqual(outcome['code'],code)
            self.assertTrue(outcome['reason'])

    def test_match_boundaries(self):
        d=sample()
        t='Mira от Studio East 1:6\nВысота: 27 см'
        self.assertTrue(check.assess(d,t))
        self.assertFalse(check.assess(d,t.replace('27','40')))
        self.assertFalse(check.assess(d,t.replace('1:6','1:4')))
        self.assertEqual(check.assess(d,t+' DX'),'Сверить версию')
        self.assertEqual(check.assess(sample(name='Mira Summer'),t.replace('Mira','Mira Winter')),'Сверить версию')
        self.assertEqual(check.assess(d,t.replace('Mira','Mira Winter')),'Сверить версию')

    def setup_favorite(self):
        with s.db(self.path) as c:
            s.save(c,'shops',dict(name='Store',sources=[dict(url='https://t.me/test_shop',role='Все данные')]))
            d=Item(**sample(jan='12345670')).normalized()
            s.store_item(c,d)
            c.execute('UPDATE editions SET favorite=1')
            check.enqueue(c,d['key'])
            return d['key']

    def test_worker_invalid_price(self):
        self.setup_favorite()
        with patch.object(check.tg,'reader_enabled',return_value=True),patch.object(
                check.tg,'search',return_value=[dict(text='JAN 12345670\nВ наличии\nЦена: 0 ₽',
                    url='https://t.me/test_shop/1',date='2026-05-13')]):
            check.process(self.path)
        with s.db(self.path) as c:
            groups=s.library(c)
            check.describe(c,groups)
            self.assertEqual(len(groups[0]['offers']),1)
            self.assertEqual(groups[0]['coverage'][0]['state'],'review')

    def test_single_post_cancellation_and_coverage(self):
        key=self.setup_favorite()
        with s.db(self.path) as c:
            check.cancel(c,key)
        with patch.object(check.tg,'search') as search:
            check.process(self.path)
            search.assert_not_called()
        with s.db(self.path) as c:
            check.enqueue(c,key)
        with patch.object(check.tg,'reader_enabled',return_value=True),patch.object(
                check.tg,'search',return_value=[dict(text='JAN 12345670\nВ наличии\nЦена: 7 500 ₽',
                    url='https://t.me/test_shop/1',date='2026-05-13')]):
            check.process(self.path)
        with s.db(self.path) as c:
            groups=s.library(c)
            check.describe(c,groups)
            self.assertEqual(len(groups[0]['offers']),2)
            self.assertEqual(groups[0]['coverage'][0]['state'],'found')
            self.assertEqual(c.execute('select count(*) from notices').fetchone()[0],0)

    def test_same_listing_updated_and_retry(self):
        key=self.setup_favorite()
        with s.db(self.path) as c:
            shop=s.rows(c,'shops')[0]
            shop['sources'][0]['url']='https://t.me/other_src'
            s.save(c,'shops',shop)
            check.enqueue(c,key)
        with patch.object(check.tg,'reader_enabled',return_value=True),patch.object(
                check.tg,'recheck',side_effect=check.tg.TelegramError('Подождите',retry_after=500)):
            check.process(self.path)
        with s.db(self.path) as c:
            job=s.meta(c,check.PREFIX+key)
            self.assertEqual(len(job['pending']),1)
            self.assertGreater(job['retry'],0)
            check.enqueue(c,key)
        p=dict(url='https://t.me/other_src/4',text='Предзаказ завершён')
        with patch.object(check.tg,'reader_enabled',return_value=True),patch.object(
                check.tg,'search',return_value=[]),patch.object(check.tg,'recheck',return_value=([p],[])):
            check.process(self.path)
        with s.db(self.path) as c:
            offer=s.library(c)[0]['offers'][0]
            self.assertEqual(offer['availability']['code'],'ended')
            self.assertEqual(offer['status'],'archive')

    def test_favorite_keeps_comparison_outside_interest_scope(self):
        key=self.setup_favorite()
        with s.db(self.path) as c:
            g=s.library(c)[0]
            shop=s.rows(c,'shops')[0]
            q=dict(self.q,id=0,shop_ids=[888],notify=True)
            q['id']=s.save(c,'interests',q)
            c.execute("INSERT INTO matches VALUES(?,?,100)",(q['id'],g['offers'][0]['lot']))
            check.add(c,s.library(c)[0],sample(url='https://t.me/test_shop/17'),[shop],'JAN')
            g=s.library(c)[0]
            self.assertEqual(len(g['offers']),2)
            self.assertEqual(sum(len(d['matches']) for d in g['offers']),1)

    def test_baseline_never_creates_duplicate_alert(self):
        self.setup_favorite()
        with s.db(self.path) as c:
            q=dict(self.q,id=0,notify=True)
            q['id']=s.save(c,'interests',q)
            c.execute("INSERT INTO matches VALUES(?,?,100)",(q['id'],s.library(c)[0]['offers'][0]['lot']))
            d=check.add(c,s.library(c)[0],sample(url='https://t.me/test_shop/17'),s.rows(c,'shops'),'JAN')
            s.transfer(c,'interests',q,[d],live=True)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM notices WHERE status='Ожидает'").fetchone()[0],0)
