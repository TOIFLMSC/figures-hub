"""Edition identity, immutable quote changes and budget boundaries, all offline."""
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from domain import Item, Settings, digest, norm, now
import storage as s


def offer(**fields):
    base = dict(name="Mira — Winter Uniform Ver.", character="Mira", maker="Good Smile Company",
                scale="1/7", franchise="Example", vendor="Store", url="https://example.org/1",
                status="stock", price=8000, shipping=400, fee=0, evidence="Seller quote")
    return {**base, **fields}


def normalized(**fields):
    return Item(**offer(**fields)).normalized()


class IdentityTests(TestCase):
    def test_known_aliases_and_scale(self):
        original = normalized()
        other = normalized(name="Ｍira (Winter Uniform Version)", maker="GSC",
                           scale="1 : 7", vendor="Other", url="https://other.example/2")
        self.assertEqual(original['key'], other['key'])
        self.assertNotEqual(original['lot'], other['lot'])
        self.assertEqual(other['scale'], '1/7')
        self.assertTrue(s.accepts({'scales': ['1:7']}, original))

    def test_different_versions_do_not_merge(self):
        for changes in [
            {'name': 'Mira — Winter Uniform Ver. DX'}, {'name': 'Mira — Winter Uniform Ver. +'},
            {'name': 'Mira — Winter Uniform Ver. (full set)'}, {'maker': 'Good Smile Arts Shanghai'},
            {'scale': '1/6'}, {'nsfw': True}, {'franchise': 'Elsewhere'}, {'character': 'Rin'},
            {'name': 'Mira — Summer Uniform Ver.'},
        ]:
            with self.subTest(changes=changes):
                self.assertNotEqual(normalized()['key'], normalized(**changes)['key'])
        self.assertNotEqual(normalized(maker='')['key'],
                            normalized(maker='',url='https://example.org/2')['key'])

    def test_partial_and_complete(self):
        partial = normalized(currency='JPY', shipping=None)
        self.assertEqual(partial['price_confidence'], 'incomplete')
        self.assertEqual(partial['missing_costs'], ['rate', 'shipping'])
        self.assertIsNone(partial['total'])
        self.assertEqual(normalized()['price_confidence'], 'estimate')
        self.assertEqual(normalized()['missing_costs'], [])


class HistoryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.sqlite"
        s.setup(self.path)
        self.q = dict(Settings(query="Mira", notify=True, budget=9000).model_dump(), id=1)
        self.lot = normalized()['lot']

    def test_history_repeats_and_movement(self):
        with s.db(self.path) as c:
            for fields in [{}, {}, {'price':8100}, {'price':8100,'shipping':300},
                           {'status':'archive'}, {}, {}]:
                s.transfer(c, 'interests', self.q, [offer(**fields)], live=True)
            h = s.history(c, self.lot)
            self.assertEqual([v['total'] for v in h], [8400,8400,8400,8500,8400])
            self.assertEqual(h[1]['status'], 'archive')
            self.assertEqual(s.history(c, self.lot, limit=2), h[:2])
            item = s.library(c)[0]['offers'][0]
            self.assertEqual(item['history'], h)
            self.assertEqual(item['history_count'], len(h))
            self.assertFalse(s.history(c, 'unknown'))

    def test_return_to_budget_and_dedup(self):
        with s.db(self.path) as c:
            s.transfer(c, 'interests', self.q, [offer()])
            for p in [9001,9500]:
                s.transfer(c, 'interests', self.q, [offer(price=p)], live=True)
                self.assertTrue(s.library(c)[0]['archived'])
            for _ in range(2):
                s.transfer(c, 'interests', self.q, [offer()], live=True)
            self.assertFalse(s.library(c)[0]['archived'])
            self.assertEqual(c.execute("SELECT count(*) FROM notices WHERE status='Ожидает'").fetchone()[0],1)
            self.assertEqual([v['price'] for v in s.history(c,self.lot)], [8000,9500,9001,8000])

    def test_shared_offer_respects_each_budget(self):
        with s.db(self.path) as c:
            strict = dict(self.q,id=0)
            strict['id'] = s.save(c,'interests',strict)
            broad = dict(strict,id=0,budget=None)
            broad['id'] = s.save(c,'interests',broad)
            for q in (strict,broad):
                s.transfer(c,'interests',q,[offer()])
            s.transfer(c,'interests',broad,[offer(price=9000)],live=True)
            self.assertEqual(s.library(c)[0]['matches'],[broad['id']])
            for q in (broad,strict):
                s.transfer(c,'interests',q,[offer()],live=True)
            self.assertEqual(s.library(c)[0]['matches'],[strict['id'],broad['id']])
            self.assertEqual(len(s.history(c,self.lot)),3)
            pending = c.execute("SELECT interest FROM notices WHERE status='Ожидает'").fetchall()
            self.assertEqual(sorted(row[0] for row in pending),[strict['id'],broad['id']])

    def test_local_match_never_counts_as_external_check(self):
        with s.db(self.path) as c:
            with patch.object(s,'now',return_value='2026-01-02T00:00:00+03:00'):
                s.store_item(c,normalized())
            with patch.object(s,'now',return_value='2026-01-03T00:00:00+03:00'):
                s.refresh_links(c,self.q)
            self.assertEqual(s.library(c)[0]['offers'][0]['checked'],'2026-01-02T00:00:00+03:00')

    def test_limit_keeps_full_count_and_latest_event(self):
        with s.db(self.path) as c:
            for position in range(12):
                s.store_item(c,normalized(price=7900+position))
            item = s.library(c)[0]['offers'][0]
            self.assertEqual(item['history_count'],12)
            self.assertEqual(len(item['history']),10)
            self.assertEqual(item['history'][0]['price'],7911)

    def test_confirmed_snapshot_invalidated_if_evidence_disappears(self):
        with s.db(self.path) as c:
            s.store_item(c, normalized())
            s.set_price_verified(c,self.lot)
            s.store_item(c, normalized(evidence=""))
            item = s.library(c)[0]['offers'][0]
            self.assertEqual(item['price_confidence'],'estimate')
            self.assertEqual(item['history'][0]['price_confidence'],'estimate')
            self.assertEqual(item['history_count'],1)

    def test_search_and_new_rejected_lot_leave_no_history(self):
        with s.db(self.path) as c:
            s.transfer(c, 'searches', self.q, [offer()])
            s.transfer(c, 'interests', self.q, [offer(price=9999)], live=True)
            self.assertEqual(c.execute("SELECT count(*) FROM listings").fetchone()[0],0)
            self.assertEqual(s.history(c, self.lot), [])

    def test_verified_only_by_explicit_action_and_reset_on_change(self):
        with s.db(self.path) as c:
            s.store_item(c, normalized())
            s.set_price_verified(c,self.lot)
            s.store_item(c, normalized())
            self.assertEqual(s.history(c,self.lot)[0]['price_confidence'],'confirmed')
            self.assertEqual(s.library(c)[0]['offers'][0]['price_confidence'],'confirmed')
            s.store_item(c, normalized(price=8050))
            self.assertEqual(s.library(c)[0]['offers'][0]['price_confidence'],'estimate')
            s.store_item(c, normalized(shipping=None))
            with self.assertRaises(ValueError):
                s.set_price_verified(c,self.lot)

    def test_upgrade_preserves_id_and_favorites(self):
        d = normalized()
        old_key = digest(*(norm(d[k]) for k in ('name','maker','scale','franchise')))
        old_lot = digest(old_key,d['url'],norm(d['vendor']))
        d.update(key=old_key,lot=old_lot)
        with s.db(self.path) as c:
            c.execute("INSERT INTO editions VALUES (?,1,0,'old',?)",(old_key,now()))
            c.execute("INSERT INTO listings VALUES (?,?,?,?)",(old_lot,old_key,s.dump(d),now()))
        s.setup(self.path)
        s.setup(self.path)
        with s.db(self.path) as c:
            s.transfer(c,'interests',self.q,[offer(maker='GSC', price=8100)],live=True)
            rows = s.library(c)
            self.assertEqual(len(rows),1)
            self.assertTrue(rows[0]['favorite'])
            self.assertEqual(rows[0]['key'],old_key)
            self.assertEqual(rows[0]['offers'][0]['lot'],old_lot)
            self.assertEqual([v['price'] for v in s.history(c,old_lot)], [8100,8000])

    def test_legacy_multilingual_franchise_version(self):
        variant=normalized(franchise="Пример / Example / Rei")
        self.assertEqual(variant['key'],normalized()['key'])
        self.assertNotEqual(normalized(franchise="Example / Other")['key'],normalized()['key'])
