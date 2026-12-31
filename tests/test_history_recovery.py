"""Exercise recovery exclusively on synthetic SQLite backups and local PNG originals."""
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import albums
import discovery
import feed_composition
import feed_queue
import history_recovery as recovery
import local_extract
import nsfw_policy
import review_media
import storage as s
from domain import Item, digest


SOURCE = 'https://t.me/yumegram'
POST = dict(source=SOURCE, url=SOURCE + '/1', date='2026-01-01', edited=None, photo_ids=[101, 102],
            text="""Фигурка Hero. Предзаказ открыт
Масштаб: 1/6
Персонаж: Hero
Производитель: Studio
Источник: Story

Стандартная версия
Депозит: 8 100 ₽
Полная стоимость: 21 600 ₽

Версия с DLC
Депозит: 13 200 ₽
Полная стоимость: 32 900 ₽

Депозит входит в полную стоимость
Доставка оплачивается отдельно
Артикул: 12345""")


class RecoveryTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = folder / 'snapshot' / 'old.sqlite'
        self.path.parent.mkdir()
        self.media = folder / 'originals' / 'media'
        self.media.mkdir(parents=True)
        self.files = []
        for color in ('red', 'blue', 'green'):
            data = BytesIO()
            Image.new('RGB', (32, 32), color).save(data, 'PNG')
            name = sha256(data.getvalue()).hexdigest() + '.png'
            (self.media / name).write_bytes(data.getvalue())
            self.files.append(name)
        s.setup(self.path)
        self.post = dict(POST)
        with s.db(self.path) as c:
            shop = s.save(c, 'shops', dict(name='Shop', sources=[dict(url=SOURCE, role='Все данные')]))
            self.anchor = Item(url=POST['url'], source_url=SOURCE, source_fingerprint=digest(POST['text']),
                               source_photo_count=2, photo_scope='shared', shop_id=shop, vendor='Shop',
                               name='Hero — DLC', model_family='Hero', character='Hero', franchise='Story',
                               maker='Studio', scale='1/6', variant='DLC', status='preorder', price=32900,
                               deposit=13200, currency='RUB', date=POST['date'], nsfw=True,
                               nsfw_status='adult', nsfw_reason='Подтверждена версия DLC').normalized()
            s.remember(c, feed_queue.latest_key(POST), discovery.fingerprint(POST))
            s.store_item(c, self.anchor)
            albums.attach(c, self.anchor['lot'], self.files[:2])
            s.remember(c, review_media.key(self.anchor), dict(feed_version=discovery.fingerprint(POST),
                                                              files=self.files[:2]))
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (self.anchor['key'],))
            c.execute('INSERT INTO matches VALUES(?,?,?)', (100, self.anchor['lot'], 1))
        self.candidate = local_extract.versioned_preorder(POST, self.anchor)[1]

    def plan(self, post=None):
        return recovery.prepare(self.path, post or self.post, media_dir=self.media)

    def copy(self):
        return recovery.copy_snapshot(self.path, media_dir=self.media)

    def test_dry_run_and_prepare_preserve_source(self):
        before = self.path.read_bytes()
        files = {p.name: p.read_bytes() for p in self.media.iterdir()}
        plan = self.plan()
        self.assertEqual(plan.status, 'ready', plan.reason)
        self.assertEqual(plan.additions[0][1:], (21600, 8100, 'RUB'))
        self.assertNotIn(POST['text'], repr(plan))
        with patch('reposts.on_store', side_effect=AssertionError('unexpected repost')):
            result = recovery.dry_run(self.path, self.post, media_dir=self.media)
        self.assertEqual(result['plan'], plan.summary())
        self.assertEqual((result['added'], result['replay_added'], result['rolled_back']), (1, 0, True))
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(files, {p.name: p.read_bytes() for p in self.media.iterdir()})

    def test_isolated_application_and_rollback_include_composition_preimage(self):
        with s.db(self.path) as c:
            feed_composition.stage(c, self.post, [self.anchor], [])
        plan = self.plan()
        self.assertEqual(plan.status, 'ready', plan.reason)
        with self.copy() as copy:
            result = copy.apply(plan)
            self.assertEqual(result['added'], 1)
            self.assertEqual(copy.apply(plan)['added'], 0)
            self.assertEqual({f.name for f in (copy.path.parent / 'media').iterdir()}, set(self.files[:2]))
            with s.db(copy.path, read_only=True) as c:
                offers = [json.loads(row[0]) for row in c.execute('SELECT value FROM listings')]
                self.assertEqual({d['price'] for d in offers}, {32900, 21600})
                self.assertEqual([row[0] for row in c.execute('SELECT lot FROM matches')], [self.anchor['lot']])
                self.assertEqual(c.execute('SELECT sum(favorite) FROM editions').fetchone()[0], 1)
                self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0], 2)
                self.assertEqual(c.execute('SELECT count(DISTINCT family),count(DISTINCT variant) '
                                           'FROM family_members').fetchone()[:], (1, 2))
                self.assertEqual([json.loads(r[0]) for r in c.execute('SELECT files FROM albums')],
                                 [self.files[:2], self.files[:2]])
                self.assertFalse(c.execute('SELECT 1 FROM notices').fetchone())
                self.assertFalse(s.rows(c, 'jobs'))
                self.assertFalse(s.rows(c, 'nsfw_reviews'))
            self.assertEqual(copy.apply(copy.prepare(self.post))['added'], 0)
            self.assertEqual(copy.rollback(result['change_id'])['removed'], 1)
            self.assertEqual(copy.rollback(result['change_id'])['removed'], 0)
            self.assertEqual(copy.prepare(self.post), plan)
        self.assertFalse(copy.path.exists())

    def test_prices_alone_do_not_certify_a_complete_family_or_album(self):
        with self.copy() as copy:
            copy.apply(copy.prepare(self.post))
            with s.db(copy.path) as c:
                c.execute("UPDATE albums SET files='[]'")
            summary = copy.prepare(self.post).summary()
            self.assertEqual(summary['status'], 'unchanged')
            self.assertEqual(summary['reason'], 'commercial_coverage_only')
            self.assertEqual(summary['photos'], 0)

    def test_changed_snapshot_and_newer_edits_block_apply_and_rollback(self):
        plan = self.plan()
        with self.copy() as copy:
            with s.db(copy.path) as c:
                s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.candidate), 'Запрет')
            with self.assertRaisesRegex(recovery.RecoveryConflict, 'changed_snapshot'):
                copy.apply(plan)
            self.assertEqual(copy.prepare(self.post).status, 'skipped')
        with self.copy() as copy:
            result = copy.apply(plan)
            with s.db(copy.path) as c:
                c.execute('UPDATE editions SET favorite=1 WHERE key=?', (plan.additions[0][0],))
            with self.assertRaisesRegex(recovery.RecoveryConflict, 'changed_since_application'):
                copy.rollback(result['change_id'])
            with s.db(copy.path, read_only=True) as c:
                self.assertEqual(c.execute('SELECT sum(favorite) FROM editions').fetchone()[0], 2)
                self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)

    def test_tampered_plan_and_partial_failure_leave_no_rows_or_journal(self):
        plan = self.plan()
        with self.copy() as copy:
            with self.assertRaisesRegex(recovery.RecoveryConflict, 'changed_plan'):
                copy.apply(replace(plan, family='another'))
            with patch.object(feed_composition, 'finish', side_effect=RuntimeError('interrupted')):
                with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                    copy.apply(plan)
            with s.db(copy.path, read_only=True) as c:
                self.assertEqual(c.execute('SELECT count(*) FROM history_recovery_journal').fetchone()[0], 0)
            self.assertEqual(copy.prepare(self.post), plan)

    def test_missing_and_changed_evidence_is_not_recovered(self):
        for post in (dict(POST, edited='new'), dict(POST, text=POST['text'] + ' '),
                     dict(POST, photo_ids=[102, 101]), dict(POST, date='2025-12-01'),
                     {k: v for k, v in POST.items() if k != 'edited'}):
            with self.subTest(post=post):
                self.assertEqual(self.plan(post).status, 'skipped')
        with s.db(self.path) as c:
            s.remember(c, review_media.key(self.anchor), dict(files=self.files[:2]))
        self.assertEqual(self.plan().reason, 'unbound_album')

    def test_protected_side_effect_aborts_entire_transaction(self):
        plan = self.plan()
        real_finish = feed_composition.finish

        def unexpected(c, post, report):
            c.execute('DELETE FROM matches')
            return real_finish(c, post, report)

        with self.copy() as copy, patch.object(feed_composition, 'finish', side_effect=unexpected):
            with self.assertRaisesRegex(recovery.RecoveryConflict, 'unexpected_protected_change'):
                copy.apply(plan)
            self.assertEqual(copy.prepare(POST), plan)
            with s.db(copy.path, read_only=True) as c:
                self.assertEqual(c.execute('SELECT count(*) FROM matches').fetchone()[0], 1)
                self.assertEqual(c.execute('SELECT count(*) FROM history_recovery_journal').fetchone()[0], 0)

    def test_previously_pruned_offer_cannot_be_restored(self):
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.candidate), 'Запрет владельца')
            report = feed_composition.stage(c, POST, [self.anchor, self.candidate], [])
            self.assertTrue(report['category_restriction'])
            c.execute('DELETE FROM metadata WHERE key=?', ('nsfw:veto:' + nsfw_policy.identity(self.candidate),))
        self.assertEqual(self.plan().reason, 'restricted_or_stale_composition')

    def test_historical_quote_cannot_replace_a_different_price(self):
        with s.db(self.path) as c:
            c.execute('UPDATE listings SET value=? WHERE lot=?',
                      (s.dump(dict(self.anchor, price=43000)), self.anchor['lot']))
        plan = self.plan()
        self.assertEqual(plan.status, 'skipped')
        self.assertFalse(plan.additions)
        with self.copy() as copy:
            self.assertEqual(copy.apply(plan)['added'], 0)
            with s.db(copy.path, read_only=True) as c:
                self.assertEqual(c.execute("SELECT json_extract(value,'$.price') FROM listings").fetchone()[0], 43000)

    def test_price_history_cannot_be_rewritten_on_insert(self):
        plan = self.plan()
        original = feed_composition.finish

        def unexpected(c, post, report):
            c.execute("UPDATE price_events SET value=json_set(value,'$.price',1) WHERE lot<>?",
                      (self.anchor['lot'],))
            return original(c, post, report)

        with self.copy() as copy, patch.object(feed_composition, 'finish', side_effect=unexpected):
            with self.assertRaisesRegex(recovery.RecoveryConflict, 'changed_price'):
                copy.apply(plan)
            self.assertEqual(copy.prepare(POST), plan)

    def test_source_and_owner_restrictions(self):
        with self.copy() as copy:
            with s.db(copy.path) as c:
                s.remember(c, 'sources:collection', dict(sources={}, walls={}))
            self.assertEqual(copy.prepare(POST).reason, 'source_restricted')
        with self.copy() as copy:
            with s.db(copy.path) as c:
                s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.candidate), 'Запрет владельца')
            self.assertEqual(copy.prepare(POST).reason, 'protected_or_ambiguous_candidate')
        with self.copy() as copy:
            with s.db(copy.path) as c:
                c.execute("INSERT INTO forum_inbox(id,album,url,state,history_url,dismissed) "
                          "VALUES(1,'1','','Отменено',?,1)", (POST['url'],))
            self.assertEqual(copy.prepare(POST).reason, 'dismissed_repost')

    def test_bad_media_hash_untrusted_name_and_symbolic_link(self):
        path = self.media / self.files[0]
        original = path.read_bytes()
        path.write_bytes(b'changed')
        self.assertEqual(self.plan().reason, 'invalid_photo')
        path.write_bytes(original)
        with patch.object(Path, 'is_symlink', lambda p: p == path):
            self.assertEqual(self.plan().reason, 'unsafe_or_promotional_photo')
        with s.db(self.path) as c:
            names = ['../other.png', self.files[1]]
            c.execute('UPDATE albums SET files=?', (json.dumps(names),))
            s.remember(c, review_media.key(self.anchor), dict(feed_version=discovery.fingerprint(POST),
                                                              files=names))
        self.assertEqual(self.plan().reason, 'unsafe_photo_name')
