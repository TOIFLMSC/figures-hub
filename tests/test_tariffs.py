"""Manual tariff boundaries. No source, rate or quote is fetched here."""
from unittest import TestCase
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from domain import Item, Shop
import stores
import storage as s
from tariffs import Tariff, Parcel, apply_tariffs, describe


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
    def test_split_shipping_and_local_unknown(self):
        row=card(weight_kg=1, dimensions_cm=[30,20,20])
        split=rule(shipping_mode='split',volume_divisor=5000,per_kg=300)
        partial=describe(row,[shop(split)])
        self.assertEqual(partial['linehaul'],[1320,1320])
        self.assertIsNone(partial['local'])
        self.assertIsNone(apply_tariffs(row,[shop(split)])['shipping'])
        self.assertIn('по Москве',' '.join(partial['missing']))
        split.update(local_shipping=250)
        updated=apply_tariffs(row,[shop(split)])
        self.assertEqual(updated['shipping'],1570)
        self.assertEqual(Item(**updated).normalized()['total'],12620)
        self.assertEqual(apply_tariffs(dict(row,shipping=0),[shop(split)])['shipping'],0)

    def test_quote_range_is_not_a_fixed_cost(self):
        split=rule(shipping_mode='split',shipping_fixed=0,surcharge=0,per_kg=1100,
                   per_kg_max=1200,local_shipping=300)
        row=card(weight_kg=1.5,volume_weight_kg=2)
        estimate=describe(row,[shop(split)])
        self.assertEqual(estimate['linehaul'],[2200,2400])
        self.assertEqual(estimate['total'],[13550,13750])
        self.assertIsNone(apply_tariffs(row,[shop(split)])['shipping'])
        self.assertIsNone(describe(card(),[shop(split)])['total'])
        self.assertEqual(describe(dict(row,shipping=0),[shop(split)])['total'],[11050]*2)

    def test_diagnosis_and_manual_scenario(self):
        for rules,status in [([], 'missing'),([rule(currency='JPY')], 'currency'),
                             ([rule(source=VK)],'source'),([rule(valid_until='2026-11-30')],'date'),
                             ([rule(),rule()], 'conflict'),([rule()], 'matched')]:
            self.assertEqual(describe(card(),[shop(*rules)])['state'],status)
        original=card()
        parcel=Parcel(lot='example',rate=13,fee=0,linehaul=500,local_shipping=150)
        self.assertEqual(describe(original,[],parcel)['total'],[11050]*2)
        self.assertEqual(original,card())
        self.assertIsNone(describe(original,[],Parcel(lot='example',rate=13,fee=0,linehaul=0))['total'])
        self.assertEqual(describe(card(rate=12,fee=100,shipping=0),[],parcel)['total'],[9700]*2)

    def test_reference_tariff_is_opt_in(self):
        rule_data=rule(reference_only=True,shipping_mode='split',local_shipping=0)
        self.assertEqual(apply_tariffs(card(),[shop(rule_data)]),card())
        self.assertIsNone(describe(card(),[shop(rule_data)])['total'])
        estimate=describe(card(),[shop(rule_data)],Parcel(lot='example',use_reference=True))
        self.assertEqual(estimate['total'],[11650]*2)

    def test_per_kg_estimate_with_missing_weights_and_surcharge(self):
        data=rule(reference_only=True,currency='RUB',rate=None,fee_fixed=None,fee_percent=None,
                  per_kg=1100,per_kg_max=1200,shipping_fixed=0,surcharge=None,shipping_mode='split')
        modes=[shop(data)]
        row=card(currency='RUB',price=10000)
        inputs=dict(lot='example',use_reference=True,weight_kg=1.5,
                    dimensions_cm=[30,20,20],volume_divisor=6000,fee=0,local_shipping=200)
        self.assertIsNone(describe(row,modes,Parcel(**inputs))['total'])
        estimate=describe(row,modes,Parcel(**inputs,surcharge=100))
        self.assertEqual(estimate['weight'],2)
        self.assertEqual(estimate['linehaul'],[2300,2500])
        self.assertEqual(estimate['total'],[12500,12700])
        for bad in [[1,-1,1],[1,1],[0,0,0]]:
            with self.assertRaises(ValidationError):
                Parcel(lot='example',dimensions_cm=bad)

    def test_editing_shop_does_not_leave_stale_tariff_amounts(self):
        with TemporaryDirectory() as td:
            path=Path(td)/'test.sqlite'
            s.setup(path)
            with s.db(path) as c:
                channel=stores.parse_list('Shop\n'+CHANNEL)[0]
                key=stores.upsert(c,channel,enqueue=False)
                stores.change_rules(c,s.get(c,'shops',key),[Tariff(**rule())])
                row=Item(**stores.prepare(card(),s.rows(c,'shops'))).normalized()
                s.store_item(c,row)
                p=Parcel(lot=row['lot'])
                self.assertEqual(stores.estimate(c,p)['total'],[11650]*2)
                with self.assertRaises(LookupError):
                    stores.estimate(c,Parcel(lot='other'))
                other=stores.parse_list('Shop\n'+VK)[0]
                stores.upsert(c,Shop(**dict(other.model_dump(),id=key)),enqueue=False)
                library=stores.describe_costs(s.library(c),s.rows(c,'shops'))
                offer=library[0]['offers'][0]
                self.assertIsNone(offer['total'])
                self.assertEqual(offer['costs']['state'],'missing')
                self.assertIsNone(offer['shop_id'])

    def test_api_range_preview_is_private_and_does_not_mutate_listing(self):
        from app import create_app
        from fastapi.testclient import TestClient
        with TemporaryDirectory() as td, TestClient(create_app(Path(td),False)) as client:
            with s.db(Path(td)/'practice.sqlite') as c:
                key=stores.upsert(c,stores.parse_list('Shop\n'+CHANNEL)[0],enqueue=False)
                row=Item(**stores.prepare(card(),s.rows(c,'shops'))).normalized()
                s.store_item(c,row)
            tariff=rule(reference_only=True,per_kg=100,per_kg_max=150,shipping_mode='split')
            headers={'X-Tirazh':'1'}
            response=client.post('/api/tariffs?demo=true',headers=headers,json=dict(id=key,tariffs=[tariff]))
            self.assertEqual(response.status_code,200,response.text)
            def offer():
                return client.get('/api/state?demo=true').json()['library'][0]['offers'][0]
            before=offer()
            self.assertEqual(before['costs']['state'],'reference')
            payload=dict(lot=row['lot'],use_reference=True,weight_kg=2,volume_weight_kg=1,local_shipping=350)
            url='/api/estimate?demo=true'
            result=client.post(url,headers=headers,json=payload)
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()['total'],[12200,12300])
            self.assertEqual(offer(),before)
            self.assertEqual(client.post('/api/estimate',headers=headers,json=payload).status_code,404)
            self.assertEqual(client.post(url,json=payload).status_code,403)
            self.assertEqual(client.post(url,headers=headers,json=dict(payload,fee=-1)).status_code,422)
            self.assertEqual(client.post(url,headers=headers,json=dict(payload,price=1)).status_code,422)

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
                        {'valid_from':'2025-02-29'}, {'extra':123}, {'volume_divisor':0},
                        {'per_kg':100,'per_kg_max':99}, {'per_kg_max':125,'per_kg':None},
                        {'local_shipping':100}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValidationError):
                    Tariff(**rule(**changes))
