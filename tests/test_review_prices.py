from types import SimpleNamespace
from unittest import TestCase

from domain import digest
import discovery
import feed_composition as feed
import feed_queue
import review_prices as prices
import storage
from tests import test_variant_recovery as fixtures
from tests.test_variant_prices import POST, URL


class SellerLabels(TestCase):
    def setUp(self):
        t = fixtures.PriceLine()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.t = t
        self.c = t.c
        self.c_op = t.store(name='Mira 1/6 (В одежде + дополнительное тело)', price=31900,
                            variant='В одежде + дополнительное тело', source_photo_count=3)
        self.sides = [[SimpleNamespace(item=d)] for d in [t.b,t.a]]

    def labels(self):
        return prices.labels(self.c, self.sides)

    def test_exact_price_survives_independent_merge_veto_and_expires(self):
        c, t = self.c, self.t
        c.execute('UPDATE family_members SET manual=1 WHERE edition=?',(t.b['key'],))
        self.assertIsNone(t.plan())
        before = c.execute('SELECT * FROM listings').fetchall()
        self.assertEqual(self.labels(), {})
        self.assertTrue(prices.capture(c, t.post))
        self.assertEqual(self.labels(), {t.a['lot']:'В одежде'})
        self.assertEqual(prices.labels(c,self.sides[::-1]),self.labels())
        self.assertEqual(before,c.execute('SELECT * FROM listings').fetchall())
        storage.remember(c,feed_queue.latest_key(t.post),'another edition')
        self.assertEqual(self.labels(), {})
        self.assertFalse(prices.capture(c,t.post))
        storage.remember(c,feed_queue.latest_key(t.post),discovery.fingerprint(t.post))
        self.assertTrue(self.labels())
        c.execute("UPDATE listings SET value=json_set(value,'$.price',24500) WHERE lot=?", (self.c_op['lot'],))
        self.assertEqual(self.labels(), {})
        self.assertFalse(prices.capture(c,t.post))

    def test_finish_records_caption_and_rejects_revoked_report(self):
        c, t = self.c, self.t
        report = feed.stage(c,t.post,[t.b,self.c_op],[])
        feed.finish(c,t.post,report)
        self.assertEqual(self.labels(), {t.a['lot']:'В одежде'})
        report['last_attempt'] = dict(category_restriction=True)
        storage.remember(c,feed._key(t.post),report)
        self.assertEqual(self.labels(), {})
        self.assertFalse(prices.capture(c,t.post))

    def test_channel_reassigned_to_another_shop(self):
        self.assertTrue(prices.capture(self.c,self.t.post))
        storage.save(self.c,'shops',dict(self.t.shop,id=1,sources=[]))
        storage.save(self.c,'shops',dict(self.t.shop,name='Other'))
        self.assertEqual(self.labels(), {})
        self.assertFalse(prices.capture(self.c,self.t.post))

    def test_ambiguous_price_and_contradictions(self):
        for text in (POST.replace('31900','24500'),POST.replace('В одежде\n','Без одежды\n'),
                     POST.replace('Полная стоимость: 24500','Депозит: 24500'),
                     POST.replace('24500 рублей','24500 рублей или 26000 рублей'),
                     POST.replace('1:6','1:4'), POST.replace('Mira','Miranda'),
                     POST.replace('В одежде\n','В одежде\nДепозит: 8000 ₽\n')):
            with self.subTest(text=text):
                rows = prices._rows(self.c, URL)
                for d in rows:
                    if d.get('variant'):
                        d['source_fingerprint'] = digest(text)
                self.assertIsNone(prices._match(dict(self.t.post,text=text),rows))
        for change in (dict(evidence='Без одежды. Другая комплектация — 31900 ₽.'),
                       dict(shop_id=2), dict(currency='USD'),dict(name='Mira DX'),
                       dict(price=31900),dict(maker='Other'),dict(status='sold')):
            with self.subTest(change=change):
                rows = prices._rows(self.c, URL)
                next(d for d in rows if not d.get('variant')).update(change)
                self.assertIsNone(prices._match(self.t.post,rows))

    def test_route_heading_and_deposit(self):
        text = POST.replace('В одежде\n','Доставка из Китая (в одежде)\nДепозит: 8 000 ₽\n')
        rows = prices._rows(self.c,URL)
        for d in rows:
            if d.get('variant'):
                d['source_fingerprint'] = digest(text)
            if d['price'] == 24500:
                d['deposit'] = 8000
        self.assertEqual(prices._match(dict(self.t.post,text=text),rows)[1],'В одежде')
        for d in rows:
            if d.get('variant'):
                d['source_fingerprint'] = digest(text.replace('28 см','45 см'))
        self.assertIsNone(prices._match(dict(self.t.post,text=text.replace('28 см','45 см')),rows))

    def test_conflicting_source_sizes_invalidate_price_table(self):
        for line in ('Размер: 45 см', 'Масштаб: 45 см'):
            self.assertIsNone(prices._quotes(POST.replace('Высота: 28 см','Высота: 28 см\n'+line)))

    def test_legacy_note_cannot_override_seller_or_other_named_line(self):
        for conflict in ('Депозит 24500 ₽. Полная стоимость 31900 ₽.', 'Полная стоимость 15000 ₽.',
                         'Высота: 45 см.', 'Комплектация B.', 'Стоимость 50000 RUB.'):
            for field in ('tags','evidence'):
                with self.subTest(conflict=conflict,field=field):
                    rows = prices._rows(self.c, URL)
                    old = next(d for d in rows if not d.get('variant'))
                    old['height_cm'] = None
                    old[field] = [conflict] if field == 'tags' else conflict+' '+old[field]
                    self.assertIsNone(prices._match(self.t.post,rows))
        rows = prices._rows(self.c,URL)
        next(d for d in rows if d['price']==31900)['variant'] = 'Без одежды'
        self.assertIsNone(prices._match(self.t.post,rows))

    def test_single_bundle_heading(self):
        text = POST.replace('Mira\n','Mira Figure and Art Frame\n',1).replace(
            'В одежде\n','').replace('В одежде + голое тело\nПолная стоимость: 31900 рублей','')
        rows = [d for d in prices._rows(self.c, URL) if d['price']==24500]
        old = next(d for d in rows if not d.get('variant'))
        old.update(evidence='Предзаказ.', name='Мира · Figure & Art Frame', status='archive')
        label = 'Комплект фигурки и Art Frame'
        next(d for d in rows if d.get('variant')).update(variant=label,source_fingerprint=digest(text))
        self.assertEqual(prices._match(dict(self.t.post,text=text),rows)[1],label)
        self.assertIsNone(prices._match(self.t.post,rows))
