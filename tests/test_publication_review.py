"""Presentation grouping must not become an owner vote or portrait."""
from io import BytesIO
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import json

from PIL import Image

import albums
import duplicate_review_live
import duplicate_review_queue
import families
import feed_queue
import identity_text_learning
import nightly_review
import photo_advice
import photo_clarification
import photo_quality
import publication_review
import sfw_media
import storage
from domain import Item
from fh_web.hub import project
from tests.test_publication_family import BASE, URL, pair


class PublicationReviewTests(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.data / 'personal.sqlite'
        storage.setup(self.path)
        self.files = []
        for color in ('red', 'blue', 'green'):
            data = BytesIO()
            Image.new('RGB', (80, 80), color).save(data, 'PNG')
            self.files.append(albums.cache(self.data, data.getvalue()))
        self.items = [Item(**(BASE | row | dict(source_photo_count=3))).normalized() for row in pair()]
        self.keys = [i['key'] for i in self.items]
        self.manifest = dict(cases=[dict(kind='review', keys=list(keys), id='case'+str(n))
                                    for n, keys in enumerate(combinations(self.keys, 2))])
        self.report = self.data/'duplicate-review-current.json'
        self.report.write_text(json.dumps(self.manifest))
        duplicate_review_live.Review(self.path, self.manifest)
        with storage.db(self.path) as c:
            for item in self.items:
                storage.store_item(c, item)
                albums.attach(c, item['lot'], self.files)
                c.execute('UPDATE editions SET favorite=1 WHERE key=?', (item['key'],))
            bundle = photo_clarification.Projection(c, self.keys).by_lot[self.items[-1]['lot']]
            storage.remember(c, photo_advice._key(bundle), {self.files[2]: 'character'})
            self.assertFalse(self.archived(c))

    def archived(self, c):
        return duplicate_review_queue.archived_cases(c, self.manifest['cases'])

    def sweep(self):
        return publication_review.sweep(self.path, self.manifest)

    def test_reconcile_and_reload(self):
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.sweep(), 0)
        with storage.db(self.path) as c:
            self.assertEqual(len(self.archived(c)), 3)
            self.assertFalse(c.execute('SELECT * FROM duplicate_review_answers').fetchall())
            self.assertFalse(c.execute('SELECT * FROM duplicate_feedback').fetchall())
            self.assertEqual(photo_quality.summary(c)['albums'], 0)
            for item in self.items:
                families.assign(c, item)
            self.assertEqual(len(self.archived(c)), 3)
            groups = storage.library(c)
            self.assertEqual(len({g['family_id'] for g in groups}), 1)
            self.assertEqual(len({g['variant_id'] for g in groups}), 3)
            self.assertEqual({g['family_name'] for g in groups}, {'Lina & Nora 1/6'})
            self.assertEqual({g['variant_label'] for g in groups}, {'Lina', 'Nora', 'Набор из двух фигурок'})
            grants = {}
            for group in project(groups, grants):
                offer, = group['offers']
                self.assertEqual(offer['publication_photos'][0], '/api/media/'+self.files[2])
                self.assertFalse(offer['photos'])
                self.assertIsNone(offer['price'])
                self.assertEqual(offer['publication_price'], 1200 if offer['variant'] else 643)
                sfw_media.restrict(offer, [])
                self.assertNotIn('publication_photos', offer)
            self.assertEqual(set(grants), {'/api/media/'+name for name in self.files})
        self.assertFalse(identity_text_learning.pair_examples(*identity_text_learning.load_catalogue(self.data)))

    def test_reserved_or_changed_manifest(self):
        self.report.write_text(json.dumps(dict(cases=[])))
        self.assertEqual(self.sweep(), 0)
        self.report.write_text(json.dumps(self.manifest))
        case = self.manifest['cases'][0]
        prop = dict(case_id=case['id'], keys=case['keys'], kind='identity')
        plan = dict(groups=[dict(id='g', proposals=[prop])])
        with storage.db(self.path) as c:
            storage.remember(c, nightly_review.REGISTRY, dict(plans=['sample']))
            storage.remember(c, 'review-batch-plan:sample', dict(authorized=True, plan=plan,
                signature=publication_review.pilot.pilot_signature(plan)))
        self.assertEqual(self.sweep(), 0)
        with storage.db(self.path) as c:
            self.assertFalse(self.archived(c))

    def test_group_does_not_restore_unidentified_frames(self):
        with storage.db(self.path) as c:
            for a in photo_clarification.Projection(c, self.keys).by_lot.values():
                storage.remember(c, a.journal_key, dict(source=URL, lot=a.lot,
                    ownership=photo_clarification.pilot_signature(a.ownership),
                    labels={n:'unsure' for n in a.shown}))
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            grants = {}
            project(storage.library(c), grants)
            self.assertFalse(grants)

    def test_restricted_copy_blocks_just_that_frame(self):
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            item = Item(**(BASE | dict(url=URL+'1', name='Other figure', character='Other'))).normalized()
            storage.store_item(c, item)
            albums.attach(c, item['lot'], [self.files[0]])
            c.execute("UPDATE listings SET value=json_set(value,'$.restricted',1) WHERE lot=?", (item['lot'],))
            self.assertFalse(photo_clarification.media_allowed(c, self.files[0]))
            grants = {}
            project(storage.library(c, family_ids={families.membership(c, self.keys[0])['family']}), grants)
            self.assertEqual(set(grants), {'/api/media/'+name for name in self.files[1:]})
            all_grants = {}
            project(storage.library(c), all_grants)
            self.assertEqual(set(all_grants), set(grants))

    def test_revoke_and_split(self):
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            item = self.items[0]
            c.execute("UPDATE listings SET value=json_set(value,'$.restricted',1) WHERE lot=?", (item['lot'],))
            grants = {}
            project(storage.library(c), grants)
            self.assertEqual(grants, {})
            c.execute("UPDATE listings SET value=json_set(value,'$.source_fingerprint','new') WHERE lot=?",
                      (item['lot'],))
            self.assertFalse(self.archived(c))
            self.assertFalse(any(d.get('publication_photos') for g in storage.library(c) for d in g['offers']))
            c.execute("UPDATE listings SET value=? WHERE lot=?", (storage.dump(item), item['lot']))
            families.move(c, item['key'], single_edition=True)
            self.assertFalse(self.archived(c))
        self.assertEqual(self.sweep(), 0)

    def test_reparsed_price_invalidates_the_old_publication(self):
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            storage.store_item(c, dict(self.items[0], evidence='Цена за одну фигурку 799 CNY'))
            self.assertFalse(self.archived(c))
            for group in storage.library(c):
                for d in group['offers']:
                    self.assertNotIn('publication_price', d)
                    self.assertNotIn('publication_photos', d)

    def test_terminal_punctuation_is_not_a_new_price_or_composition(self):
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            for d in self.items:
                storage.store_item(c, dict(d, evidence=d['evidence']+'.'))
            self.assertEqual(len(self.archived(c)), 3)
            self.assertTrue(all(d.get('publication_photos') for g in storage.library(c) for d in g['offers']))
        self.assertEqual(self.sweep(), 0)

    def test_failed_reparse_revokes_even_an_unchanged_source(self):
        report = dict(url=URL, source=BASE['source_url'], fingerprint='post',
                      source_fingerprint='first', complete=True, offers=self.items)
        with storage.db(self.path) as c:
            storage.remember(c, feed_queue.latest_key(report), 'post')
            storage.remember(c, 'feed-composition:active', report)
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            self.assertEqual(len(self.archived(c)), 3)
            for flag in (True, None, 0):
                storage.remember(c, 'feed-composition:active', dict(report, possible_options=flag))
                self.assertFalse(self.archived(c))
            report['possible_options'] = False
            storage.remember(c, 'feed-composition:active', report)
            self.assertEqual(len(self.archived(c)), 3)
            self.assertTrue(all(len(d['publication_photos']) == 3
                                for g in storage.library(c) for d in g['offers']))
            report['last_attempt'] = dict(category_restriction=True, complete=False)
            storage.remember(c, 'feed-composition:active', report)
            self.assertFalse(self.archived(c))
            grants = {}
            project(storage.library(c), grants)
            self.assertFalse(grants)
