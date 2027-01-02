from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import albums
from domain import Item, digest
import families
import feed_composition
import forum
import discovery
import feed_queue
import nsfw_policy
import photo_clarification as photos
import review_media
import same_post_quotes
import same_post_review
import storage
import variant_prices
import variant_recovery
from tests.test_variant_prices import POST, SOURCE, URL, anchor


class PriceLine(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        db = folder/'personal.sqlite'
        storage.setup(db)
        self.c = self.enterContext(storage.db(db))
        self.enterContext(patch.object(nsfw_policy, 'ADULT_TELEGRAM_CHANNELS', {'example_store'}))
        storage.remember(self.c, nsfw_policy.SOURCE_RULE_KEY, {'approved':True})
        self.shop = dict(name='Shop', sources=[dict(url=SOURCE,role='Все данные')])
        self.assertEqual(storage.save(self.c,'shops',self.shop),1)
        self.files = []
        for color in ('green','purple','yellow'):
            buf = BytesIO()
            Image.new('RGB', (80,100), color).save(buf, format='PNG')
            self.files.append(albums.cache(folder,buf.getvalue()))
        self.a = self.store(name='Мира', character='Мира / Mira', model_family='', variant='',
                            source_url='', source_fingerprint='', photo_scope='',
                            evidence='Сохранено. Другая комплектация — 31900 ₽.')
        self.b = self.store(source_photo_count=3)
        self.c.execute('UPDATE editions SET favorite=1 WHERE key=?',(self.a['key'],))
        self.post = dict(url=URL,source=SOURCE,text=POST,photo_ids=[1,2,3],edited=None)
        storage.remember(self.c,feed_queue.latest_key(self.post),discovery.fingerprint(self.post))
        self.keys = [self.a['key'],self.b['key']]
        self.manifest = dict(cases=[dict(id='pair',kind='review',keys=self.keys)])

    def store(self, **kw):
        row = Item(**anchor(date='2026-12-01', nsfw_reason=nsfw_policy.SOURCE_RULE_REASON, **kw)).normalized()
        storage.store_item(self.c,row)
        albums.attach(self.c,row['lot'],self.files)
        return row

    def plan(self):
        return variant_recovery.plan(self.c, URL, self.post)

    def apply(self):
        plan = self.plan()
        self.assertIsNotNone(plan)
        return same_post_review.apply(self.c, self.manifest, URL, plan, observation=self.post)

    def dimension_post(self, evidence, *, cached=False, named_evidence=None, measurements='Масштаб: 36,2 см',
                       heading_height=None):
        c = self.c
        text = POST.replace('Высота: 28 см', measurements)
        self.post = dict(self.post, text=text)
        storage.remember(c, feed_queue.latest_key(self.post), discovery.fingerprint(self.post))
        self.a = dict(self.a, height_cm=heading_height, evidence=evidence+' Другая комплектация — 31900 ₽.')
        self.b = dict(self.b, height_cm=36.2, source_fingerprint=digest(text))
        if named_evidence is not None:
            self.b['evidence'] = named_evidence
        for item in (self.a, self.b):
            c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(item), item['lot']))
        if cached:
            second = self.store(name='Mira 1/6 — В одежде + голое тело', variant='В одежде + голое тело',
                                price=31900, source_photo_count=3, source_fingerprint=digest(text), height_cm=36.2)
            feed_composition.stage(c, self.post, [self.b, second], [])
            self.post = None

    def check_dimension_recovery(self, cached, measurements='Масштаб: 36,2 см'):
        self.dimension_post('Указан размер 36,2 см без уточнения оси.', cached=cached, measurements=measurements)
        c = self.c
        before = dict(c.execute('SELECT lot,value FROM listings'))
        plan = self.plan()
        self.assertIsNotNone(plan)
        self.assertEqual(plan['bound_heading'], self.a['lot'] if cached else None)
        self.assertEqual(plan['extra'] is None, cached)
        self.assertEqual(before, dict(c.execute('SELECT lot,value FROM listings')))
        family = same_post_review.apply(c, self.manifest, URL, plan, observation=self.post)
        for lot, raw in before.items():
            self.assertEqual(c.execute('SELECT value FROM listings WHERE lot=?', (lot,)).fetchone()[0], raw)
        self.assertEqual(c.execute('SELECT count(DISTINCT variant) FROM family_members WHERE family=?',
                                   (family,)).fetchone()[0], 2)
        self.assertEqual(len(list(same_post_quotes.current(c))), 1)

    def test_observation_proves_the_unlabelled_dimension_without_editing_saved_height(self):
        self.check_dimension_recovery(False)

    def test_cached_report_proves_the_unlabelled_dimension_without_editing_saved_height(self):
        self.check_dimension_recovery(True)

    def test_scalar_size_and_matching_scale_prove_one_measurement(self):
        self.check_dimension_recovery(True, 'Размер: 36,2 см\nМасштаб: 1:6')

    def test_conflicting_post_dimensions_block_both_source_paths(self):
        for measurements in ('Масштаб: 36,2 см\nРазмер: 45 см', 'Высота: 36,2 см\nМасштаб: 45 см',
                             'Высота: 36,2 см\nРазмер: В/Ш/Г: 25 / 17 / 13',
                             'Высота: 36,2 см\nТираж: 45см'):
            for cached in (False, True):
                with self.subTest(measurements=measurements, cached=cached):
                    self.c.execute('SAVEPOINT dimensions')
                    a, b, post = self.a, self.b, self.post
                    try:
                        self.dimension_post('Указан размер 36,2 см без уточнения оси.',
                                            cached=cached, measurements=measurements)
                        self.assertIsNone(self.plan())
                        self.assertEqual(variant_prices.parse(POST.replace('Высота: 28 см', measurements)), {})
                    finally:
                        self.c.execute('ROLLBACK TO dimensions')
                        self.c.execute('RELEASE dimensions')
                        self.a, self.b, self.post = a, b, post

    def test_old_report_without_verified_dimensions_cannot_prove_missing_height(self):
        self.dimension_post('Указан размер 36,2 см без уточнения оси.', cached=True)
        self.check_unverified_report()

    def test_old_report_with_equal_heights_cannot_hide_conflicting_dimensions(self):
        # The old parser used the first measurement and ignored the second.
        with patch.object(variant_prices, 'dimensions', return_value={36.2}):
            self.dimension_post('Высота 36,2 см.', cached=True, heading_height=36.2,
                                measurements='Масштаб: 36,2 см\nРазмер: 45 см')
        self.check_unverified_report()

    def check_unverified_report(self):
        self.assertIsNotNone(self.plan())
        key = self.c.execute("SELECT key FROM metadata WHERE key GLOB 'feed-composition:*'").fetchone()[0]
        report = storage.meta(self.c, key)
        report.pop('verified_dimensions')
        storage.remember(self.c, key, report)
        self.assertIsNone(self.plan())
        for marker in (False, None, 1):
            with self.subTest(marker=marker):
                storage.remember(self.c, key, dict(report, verified_dimensions=marker))
                self.assertIsNone(self.plan())

    def test_measurement_context_must_be_unambiguous_for_both_source_paths(self):
        valid = 'Указан размер 36,2 см без уточнения оси.'
        for cached in (False, True):
            for ambiguous in ('Габариты упаковки. Размер: 36,2 см.', 'Не высота 36,2 см.',
                              'Размер: 36,2 см. Речь о коробке.', 'Высота 36,2 см. Это не фигурка.',
                              'Измерена подставка. Размер: 36,2 см.', 'Неверно указан размер 36,2 см.',
                              'Примерный размер 36,2 см.', 'Размер: 36,2 см. Данные не подтверждены.'):
                for legacy in (False, True):
                    with self.subTest(cached=cached, text=ambiguous, legacy=legacy):
                        self.c.execute('SAVEPOINT context')
                        a, b, post = self.a, self.b, self.post
                        try:
                            self.dimension_post(ambiguous if legacy else valid, cached=cached,
                                                named_evidence=None if legacy else ambiguous)
                            self.assertIsNone(self.plan())
                        finally:
                            self.c.execute('ROLLBACK TO context')
                            self.c.execute('RELEASE context')
                            self.a, self.b, self.post = a, b, post

    def test_missing_height_needs_one_unambiguous_matching_measurement(self):
        self.dimension_post('Размер: 36.2 см.')
        self.assertIsNotNone(self.plan())
        for evidence in ('Высота 36,2 см.', 'Указан размер 36,2 см без уточнения оси.'):
            self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                           (storage.dump(dict(self.a, evidence=evidence+' Другая комплектация — 31900 ₽.')),
                            self.a['lot']))
            self.assertIsNotNone(self.plan())
        for evidence in ('', 'Размер: 36,1 см.', 'Размер: 36,2 мм.', 'Размер: 36,2 см или 28 см.',
                         'Размер: 36,2 см. Ширина: 36,2 см.', 'Размер: 36,2 см по ширине.',
                         'Размер: 36,2 см, глубина 20.', 'Размер: 36,2 см по оси X.',
                         'Размер: 36,2 см × 10 см.', 'Размер: 36,2 см. Высота 37 см.',
                         'Размер: 36,2 см. Размер: 36,2 см.', 'Размер: около 36,2 см.',
                         'Размер: 36,2 см. Ось — X.', 'Размер: 36,2 см. Диаметр 20 мм.',
                         'Размер: 36,2 см. Другая высота 40.', 'Размер: 36,2 см. Ш: 20.',
                         'Ширина 36,2 см.', 'Размер 36,2 см. Доставка из Китая.',
                         'Размер: 36,2 см. Полная стоимость 12345 ₽.'):
            with self.subTest(evidence=evidence):
                self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                               (storage.dump(dict(self.a, evidence=evidence+' Другая комплектация — 31900 ₽.')),
                                self.a['lot']))
                self.assertIsNone(self.plan())

    def test_ambiguous_dimensions_in_tags_or_named_offer_block_recovery(self):
        self.dimension_post('Указан размер 36,2 см без уточнения оси.')
        for item, change in ((self.a, dict(tags=['Ширина: 36,2 см'])),
                             (self.a, dict(tags=['Высота: 37 см'])),
                             (self.a, dict(dimensions_cm=[36.2, 15, 10])),
                             (self.b, dict(evidence='Ширина 36,2 см.')),
                             (self.b, dict(evidence='Высота 35 см.')),
                             (self.b, dict(tags=['Глубина 20 см']))):
            with self.subTest(change=change):
                self.c.execute('SAVEPOINT contradictory')
                try:
                    self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                                   (storage.dump(item | change), item['lot']))
                    self.assertIsNone(self.plan())
                finally:
                    self.c.execute('ROLLBACK TO contradictory')
                    self.c.execute('RELEASE contradictory')
        self.assertIsNotNone(self.plan())

    def test_one_card_observed_two_prices_no_fake_vote_or_replay(self):
        c = self.c
        a = photos.Projection(c,self.keys).by_lot[self.b['lot']]
        storage.remember(c, a.journal_key, dict(lot=a.lot, source=URL,
            labels=dict.fromkeys(self.files,'character'), ownership=photos.pilot_signature(a.ownership)))
        c.execute("""INSERT INTO forum_posts(route,family,state,root,snapshot)
                     VALUES(?,?,'sent',32,?)""", (forum.FAVORITES,self.a['key'],
                     json.dumps({self.a['key']+'|shop:1:unknown':self.a})))
        history = list(c.execute('SELECT * FROM price_events'))
        family = self.apply()
        self.assertIsNone(self.plan())
        self.assertEqual(family,self.a['key'])
        self.assertEqual(c.execute('SELECT count(*) FROM editions WHERE favorite=1').fetchone()[0],1)
        self.assertEqual(list(c.execute('SELECT * FROM price_events'))[:len(history)], history)
        self.assertEqual(same_post_quotes.archived(c,self.manifest['cases']),{'pair'})
        self.assertFalse(c.execute('SELECT * FROM duplicate_feedback').fetchall())
        visible = [d for g in storage.library(c) for d in g['offers'] if not d.get('repeated_offer_of')]
        self.assertEqual({d['family_id'] for d in visible},{family})
        self.assertEqual(len({d['variant_id'] for d in visible}),2)
        self.assertEqual(sorted((d['price'],d['variant']) for d in visible),
                         [(24500,'В одежде'),(31900,'В одежде + голое тело')])
        post = forum._post_index(c)[forum.FAVORITES,family]
        for row in visible:
            stored = json.loads(c.execute('SELECT value FROM listings WHERE lot=?',(row['lot'],)).fetchone()[0])
            self.assertTrue(forum._existing_favorite(c,family,post,stored))
            self.assertFalse(forum._existing_favorite(c,family,post,dict(stored,price=50000)))
        self.assertEqual(len(photos.Projection(c,self.keys).by_lot[a.lot].assigned),3)
        storage.remember(c,'feed-composition:changed',dict(url=URL,fingerprint=discovery.fingerprint(self.post),last_attempt=dict(category_restriction=True)))
        self.assertFalse(list(same_post_quotes.current(c)))

    def test_worker_after_historical_repair_with_derived_count(self):
        self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                       (storage.dump(dict(self.b,shared_photo_count=3)), self.b['lot']))
        self.test_worker_after_historical_repair_preserves_shared_album()

    def test_worker_after_historical_repair_preserves_shared_album(self):
        import worker
        self.apply()
        c = self.c
        query = dict(id=1,kind='NSFW',query='NSFW',months=None,notify=False,nsfw_confirmed_only=True)
        items = [anchor(date='2026-12-01', source_photo_count=3, nsfw_reason=nsfw_policy.SOURCE_RULE_REASON)]
        worker._recover_feed_quotes({URL:self.post},items)
        report, offers = worker.prepare_composition(
            c,self.post,items,[],storage.rows(c,'shops'),reviews=False)
        hits, rejected = storage.transfer(c,'interests',query,offers,semantic='feed',live=False)
        self.assertEqual((len(hits),rejected),(2,0))
        for d in hits:
            albums.attach(c,d['lot'],self.files)
        result = feed_composition.finish(c,self.post,report)
        self.assertTrue(result['stored_complete'])
        self.assertEqual(len(list(same_post_quotes.current(c))),1)
        self.assertEqual(len([d for g in storage.library(c) for d in g['offers']
                              if not d.get('repeated_offer_of')]),2)
        c.execute("UPDATE listings SET value=json_set(value,'$.shared_photo_count',2) WHERE lot=?",(self.b['lot'],))
        self.assertFalse(list(same_post_quotes.current(c)))

    def test_first_and_later_reparse_keep_exact_pair_only(self):
        self.apply()
        offers = [json.loads(v) for v, in self.c.execute('SELECT value FROM listings')
                  if json.loads(v).get('variant')]
        for targets in ([], [dict(id=1,revision='edit')]):
            report = feed_composition.stage(self.c,self.post,offers,targets)
            result = feed_composition.finish(self.c,self.post,report)
            self.assertTrue(result['stored_complete'])
            self.assertEqual(len(result['stored_lots']),2)
            self.assertEqual(len(list(same_post_quotes.current(self.c))),1)
            self.assertEqual(len([d for g in storage.library(self.c) for d in g['offers']
                                  if not d.get('repeated_offer_of')]),2)
        offers[0] = dict(offers[0],tags=['changed'])
        report = feed_composition.stage(self.c,self.post,offers,[])
        result = feed_composition.finish(self.c,self.post,report)
        self.assertFalse(result['stored_complete'])
        self.assertFalse(list(same_post_quotes.current(self.c)))

    def test_changed_observation_or_conflicting_suffix(self):
        self.assertIsNotNone(self.plan())
        for changed in (dict(text=POST.replace('31900','45500')),dict(edited='later'),dict(photo_ids=[1,2,4])):
            storage.remember(self.c,feed_queue.latest_key(self.post),discovery.fingerprint(dict(self.post,**changed)))
            self.assertIsNone(self.plan())
        storage.remember(self.c,feed_queue.latest_key(self.post),discovery.fingerprint(self.post))
        self.c.execute('UPDATE listings SET value=? WHERE lot=?',
            (storage.dump(dict(self.a,name='Mira (В одежде + голое тело)')),self.a['lot']))
        self.assertIsNone(self.plan())

    def test_old_bindings_of_missing_variant_are_protected(self):
        c = self.c
        extra = self.plan()['extra']
        for key in ['manual-edition:'+extra['lot'], 'verified-source-edition:'+extra['lot'],
                    'owner-variant-label:'+extra['key'], 'nsfw:model-feedback:'+nsfw_policy.identity(extra)]:
            c.execute('SAVEPOINT old')
            storage.remember(c,key,dict(decision='excluded'))
            self.assertIsNone(self.plan(),key)
            c.execute('ROLLBACK TO old')
            c.execute('RELEASE old')

    def test_historical_album_cannot_contradict_review_media(self):
        key = review_media.key(self.b)
        for version, files in [('old', self.files), (discovery.fingerprint(self.post), self.files[:2])]:
            storage.remember(self.c, key, dict(feed_version=version, files=files))
            self.assertIsNone(self.plan())
        storage.remember(self.c, key, dict(feed_version=discovery.fingerprint(self.post), files=self.files))
        self.assertIsNotNone(self.plan())

    def test_competing_seller_blocks_recovery(self):
        self.assertIsNotNone(self.plan())
        storage.save(self.c,'shops',dict(self.shop,name='Other'))
        self.assertIsNone(self.plan())

    def test_strict_proof_and_rollback(self):
        c = self.c
        self.assertIsNone(variant_recovery.plan(c,URL))
        self.assertIsNone(variant_recovery.plan(c,URL,dict(self.post,text=POST.replace('31900','24500'))))
        with patch('choice_review.carry',side_effect=ValueError('stale')):
            with self.assertRaisesRegex(ValueError,'stale'):
                self.apply()
        self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],2)
        self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0],2)
        plan = self.plan()
        self.manifest['cases'][0]['signed_pilot']=True
        with self.assertRaises(ValueError):
            same_post_review.apply(c,self.manifest,URL,plan,observation=self.post)
        storage.remember(c,'manual-edition:'+self.a['lot'],True)
        self.assertIsNone(self.plan())

    def test_worker_stages_ruble_price_before_storage_sets_unit_rate(self):
        import worker
        c = self.c
        c.execute('DELETE FROM listings WHERE lot=?',(self.b['lot'],))
        items = [anchor(date='2026-12-01', source_photo_count=3, nsfw_reason=nsfw_policy.SOURCE_RULE_REASON)]
        worker._recover_feed_quotes({URL:self.post}, items)
        report, offers = worker.prepare_composition(
            c,self.post,items,[],storage.rows(c,'shops'),reviews=False)
        self.assertEqual(len(offers),2)
        self.assertIsNone(report['offers'][0]['rate'])
        for offer in offers:
            row = Item.model_validate(offer).normalized()
            self.assertEqual(row['rate'],1)
            storage.store_item(c,row)
            albums.attach(c,row['lot'],self.files)
        feed_composition.finish(c,self.post,report)
        plan = variant_recovery.plan(c,URL)
        self.assertIsNotNone(plan)
        same_post_review.apply(c,self.manifest,URL,plan)
        self.assertEqual(c.execute('SELECT count(DISTINCT variant) FROM family_members').fetchone()[0],2)

    def test_reimport_binding_and_sibling_preservation(self):
        c = self.c
        post = dict(source=SOURCE,url=URL,text=POST,photo_ids=[1,2,3])
        second = self.store(name='Mira 1/6 — В одежде + голое тело',variant='В одежде + голое тело',
                            price=31900, source_photo_count=3)
        for ids in ([], [1,2], [1,2,2]):
            wrong = dict(post,photo_ids=ids)
            storage.remember(c,feed_queue.latest_key(post),discovery.fingerprint(wrong))
            feed_composition.stage(c,wrong,[self.b,second],[])
            self.assertIsNone(variant_recovery.plan(c,URL))
        storage.remember(c,feed_queue.latest_key(post),discovery.fingerprint(post))
        report = feed_composition.stage(c,post,[self.b,second],[])
        self.assertTrue(report['verified_variants'])
        self.assertTrue(report['variant_headings'])
        storage.remember(c,feed_queue.latest_key(post),report['fingerprint'])
        plan = variant_recovery.plan(c, URL)
        self.assertIsNotNone(plan)
        self.assertIsNone(plan['extra'])
        for row in (self.b, second):
            for change in (dict(evidence='Без одежды.'),dict(tags=['С двумя телами']),dict(height_cm=99)):
                c.execute('SAVEPOINT modified')
                c.execute('UPDATE listings SET value=? WHERE lot=?',(storage.dump(dict(row,**change)),row['lot']))
                self.assertIsNone(variant_recovery.plan(c,URL))
                c.execute('ROLLBACK TO modified')
                c.execute('RELEASE modified')
        same_post_review.apply(c,self.manifest,URL,plan)
        self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],3)
        a,b,d = [families.membership(c,i['key']) for i in (self.a,self.b,second)]
        self.assertEqual(a['variant'],b['variant'])
        self.assertNotEqual(a['variant'],d['variant'])
        self.assertEqual(a['family'],d['family'])
