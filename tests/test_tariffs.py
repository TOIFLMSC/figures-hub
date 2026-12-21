"""Manual tariff boundaries. No source, rate or quote is fetched here."""
from unittest import TestCase

from pydantic import ValidationError

from domain import Item
from tariffs import Tariff, apply_tariffs


CHANNEL = 'https://t.me/hub_shop'
VK = 'https://vk.ru/club123'


def rule(**changes):
    return dict(dict(source=CHANNEL, currency='CNY', rate=12.5, fee_percent=10, fee_fixed=50,
                     shipping_fixed=500, per_kg=0, surcharge=100,
                     evidence='https://t.me/hub_shop/11'), **changes)


def card(**changes):
    return dict(dict(name='Example', vendor='Shop', price=800, currency='CNY',
                     rate=None, fee=None, shipping=None, date='2026-12-01',
                     url=CHANNEL+'/42', evidence='Продавец'), **changes)


def shop(*rules):
    return dict(sources=[dict(url=CHANNEL, role='Все данные'),dict(url=VK, role='Предзаказы')],
                tariffs=list(rules))


class TariffTests(TestCase):
    def test_manual_amounts_feed_the_existing_total_once(self):
        original=card(deposit=3000)
        shops=[shop(rule())]
        updated=apply_tariffs(original,shops)
        self.assertIsNone(original['rate'])
        self.assertEqual((updated['rate'],updated['fee'],updated['shipping']), (12.5,1050,600))
        self.assertEqual(Item(**updated).normalized()['total'],11650)
        self.assertIn('Продавец',updated['evidence'])
        self.assertIn(rule()['evidence'],updated['evidence'])
        self.assertEqual(apply_tariffs(updated,shops),updated)

    def test_quote_components_take_precedence_including_zero(self):
        updated=apply_tariffs(card(rate=13,shipping=0), [shop(rule())])
        self.assertEqual((updated['rate'],updated['shipping'],updated['fee']), (13,0,1090))
        complete=card(rate=12, fee=0, shipping=200)
        self.assertEqual(apply_tariffs(complete,[shop(rule())]), complete)

    def test_volume_and_chargeable_weight(self):
        shops=[shop(rule(per_kg=300,volume_divisor=5000))]
        for physical,expected in ((1,1320),(3,1500)):
            with self.subTest(physical=physical):
                d=apply_tariffs(card(weight_kg=physical,dimensions_cm=[30,20,20]),shops)
                self.assertEqual(d['shipping'],expected)
                self.assertIn('кг', d['evidence'])
        d=apply_tariffs(card(weight_kg=1,volume_weight_kg=2.4),[shop(rule(per_kg=300))])
        self.assertEqual(d['shipping'],1320)

    def test_unknown_inputs_are_not_free(self):
        for missing in ('per_kg','shipping_fixed','surcharge'):
            r=rule(**{missing:None})
            self.assertIsNone(apply_tariffs(card(),[shop(r)])['shipping'])
        for missing in ('rate','fee_fixed','fee_percent'):
            r=rule(**{missing:None})
            self.assertIsNone(apply_tariffs(card(),[shop(r)])['fee'])
        for extra in ({},{'weight_kg':1},{'volume_weight_kg':1},
                      {'weight_kg':1, 'dimensions_cm':[1,-2,3]},
                      {'weight_kg':False,'volume_weight_kg':2}):
            d=apply_tariffs(card(**extra),[shop(rule(per_kg=500,volume_divisor=5000))])
            self.assertIsNone(d['shipping'])

    def test_scope_is_exact_and_approved(self):
        for url in (CHANNEL+'2/42','https://t.me.evil.example/hub_shop/42',
                    'https://example.org/?next='+CHANNEL+'/42','https://t.me@evil.example/hub_shop/42',
                    'https://t.me/hub_shop/42/9',VK, 'https://vk.ru/wall-123_8'):
            with self.subTest(url=url):
                item=card(url=url)
                self.assertEqual(apply_tariffs(item,[shop(rule())]),item)
        unlinked=shop(rule())
        unlinked['sources']=[]
        self.assertEqual(apply_tariffs(card(),[unlinked]),card())
        info=shop(rule())
        info['sources'][0]['role']='Отзывы'
        self.assertEqual(apply_tariffs(card(),[info]),card())
        self.assertEqual(apply_tariffs(card(currency='USD'),[shop(rule())]),card(currency='USD'))

    def test_vk_numeric_community_and_tg_channel_never_share_prices(self):
        shops=[shop(rule(rate=11),rule(source=VK,rate=13))]
        for url in ('https://vk.ru/wall-123_42','https://vk.com/product-123_999', VK):
            self.assertEqual(apply_tariffs(card(url=url),shops)['rate'],13)
        for url in ('https://vk.ru/wall-1234_42',VK+'?w=wall-456_2'):
            self.assertIsNone(apply_tariffs(card(url=url),shops)['rate'])
        self.assertEqual(apply_tariffs(card(url='https://t.me/s/HUB_SHOP/222'),shops)['rate'],11)

    def test_conflicting_periods_are_not_resolved_by_order(self):
        periods=shop(rule(rate=11),rule(rate=13,valid_from='2026-12-01'))
        self.assertEqual(apply_tariffs(card(),[periods]),card())

    def test_period_is_inclusive_and_needs_an_offer_date(self):
        shops=[shop(rule(valid_from='2026-12-01',valid_until='2026-12-15'))]
        for day in ['2026-12-01','2026-12-15']:
            self.assertEqual(apply_tariffs(card(date=day),shops)['rate'],12.5)
        for day in ['',None,'invalid','2026-11-30','2026-12-16']:
            self.assertIsNone(apply_tariffs(card(date=day),shops)['rate'])

    def test_rubles_and_rounding(self):
        r=Tariff(**rule(currency='RUB',rate=None,fee_fixed=0,fee_percent=5))
        d=apply_tariffs(card(currency='RUB',price=100.10),[shop(r)])
        self.assertEqual(d['fee'],5.01)
        self.assertEqual(Item(**d).normalized()['total'],705.11)

    def test_invalid_tariff_is_rejected(self):
        for changes in ({'currency':'RUB'}, {'fee_percent':-1}, {'shipping_fixed':False},
                        {'rate':0}, {'rate':'float(99)'}, {'rate':float('nan')},
                        {'evidence':' '}, {'source':'https://t.me/shop?x=1'},
                        {'valid_from':'2026-03-10','valid_until':'2026-02-01'},
                        {'valid_from':'2025-02-29'}, {'extra':123}, {'volume_divisor':0}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValidationError):
                    Tariff(**rule(**changes))
