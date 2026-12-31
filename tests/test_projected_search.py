"""Read-time release categories on isolated search and library snapshots."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException

from app import Add, create_app, NSFWDecision, NSFWListingDecision
from domain import Item, Settings, now
import families
from library_state import Projection
import nsfw_policy
import storage as s


class ProjectedSearchTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = folder / 'practice.sqlite'
        s.setup(self.path)
        self.enterContext(patch('app.config', return_value={}))
        routes = create_app(folder, background=False).routes
        self.api = {r.path: r.endpoint for r in routes if hasattr(r, 'endpoint')}
        with s.db(self.path) as c:
            self.standard = self.offer(c, 'Standard', 21600, 'https://vk.ru/wall-100_1')
            self.dlc = self.offer(c, 'DLC', 32900, 'https://t.me/example/1',
                                  nsfw=True, nsfw_status='adult', nsfw_reason='Подтверждённый вариант')
            self.family = families.membership(c, self.standard['key'])['family']
            self.assertEqual(self.family, families.membership(c, self.dlc['key'])['family'])
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (self.standard['key'],))

    def offer(self, c, variant, price, url, **fields):
        d = Item(name='Hero ' + variant, character='Hero', maker='Studio', franchise='Story',
                 model_family=fields.pop('model_family', 'Hero'), variant=variant, scale='1/6', price=price, fee=0,
                 shipping=0, date=now()[:10], status='stock', url=url, **fields).normalized()
        s.store_item(c, d)
        return d

    def search(self, **fields):
        q = Settings(query='NSFW', kind='NSFW', **fields)
        return self.api['/api/searches'](q, demo=True)['id']

    def state(self):
        return self.api['/api/state'](demo=True)

    def test_search_and_favorite_use_the_same_release_without_writing_labels(self):
        self.search()
        snapshot = self.state()
        rows = snapshot['searches'][0]['results']
        self.assertEqual({d['lot'] for d in rows}, {self.standard['lot'], self.dlc['lot']})
        self.assertEqual({d['family_nsfw_status'] for d in rows}, {'adult'})
        self.assertEqual({d['family_id'] for d in rows}, {self.family})
        self.assertEqual(len({d['variant_id'] for d in rows}), 2)
        self.assertEqual({d['price'] for d in rows}, {21600, 32900})
        self.assertEqual([d['family_nsfw_status'] for g in snapshot['library'] if g['favorite']
                          for d in g['offers']], ['adult'])
        with s.db(self.path) as c:
            saved = s.rows(c, 'searches')[0]['results']
            self.assertFalse(any('family_nsfw_status' in d for d in saved))
            self.assertFalse(next(d for d in saved if d['lot'] == self.standard['lot'])['nsfw'])
            self.assertFalse(any('family_nsfw_status' in r[0] for r in c.execute('SELECT value FROM listings')))

    def test_filters_apply_to_the_standard_even_when_the_anchor_is_too_expensive(self):
        self.search(budget=25000)
        rows = self.state()['searches'][0]['results']
        self.assertEqual([d['lot'] for d in rows], [self.standard['lot']])
        self.assertEqual(rows[0]['family_nsfw_status'], 'adult')

    def test_ordinary_search_projects_current_category_without_relabeling_its_snapshot(self):
        q = Settings(query='Hero', kind='Персонаж')
        number = self.api['/api/searches'](q, demo=True)['id']
        rows = self.state()['searches'][0]['results']
        self.assertEqual({d['family_nsfw_status'] for d in rows}, {'adult'})
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:conflict:' + nsfw_policy.identity(self.standard), True)
        rows = self.state()['searches'][0]['results']
        self.assertEqual({d['family_nsfw_status'] for d in rows}, {'review'})
        with s.db(self.path) as c:
            saved = s.get(c, 'searches', number)['results']
            self.assertFalse(any('family_nsfw_status' in d for d in saved))

    def test_active_search_rechecks_current_price_and_availability(self):
        number = self.search(budget=25000, available=True)
        for change in (dict(price=26000, total=26000), dict(status='archive')):
            with self.subTest(change=change):
                with s.db(self.path) as c:
                    c.execute('UPDATE listings SET value=? WHERE lot=?',
                              (s.dump(dict(self.standard, **change)), self.standard['lot']))
                self.assertEqual(self.state()['searches'][0]['results'], [])
                with self.assertRaises(LookupError):
                    self.api['/api/save'](Add(id=number, key=self.standard['key']), demo=True)

    def test_confirmed_standalone_ordinary_offer_can_be_pinned_without_projected_label(self):
        item = Item(name='Other', character='Other', maker='Studio', franchise='Story',
                    nsfw_status='excluded', price=12000, status='stock',
                    url='https://t.me/example/20').normalized()
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:feedback:' + nsfw_policy.identity(item), dict(decision='excluded'))
            q = dict(Settings(query='Other').model_dump(), sfw_only=True)
            number = s.save(c, 'searches', dict(q, results=[dict(item, rank=100, family_nsfw_status='adult')]))
        rows = self.state()['searches'][0]['results']
        self.assertEqual([d['family_nsfw_status'] for d in rows], ['excluded'])
        self.api['/api/save'](Add(id=number, key=item['key']), demo=True)
        with s.db(self.path) as c:
            value = c.execute('SELECT value FROM listings WHERE lot=?', (item['lot'],)).fetchone()[0]
            self.assertNotIn('family_nsfw_status', value)

    def test_standalone_adult_hit_with_new_veto_is_unavailable(self):
        item = Item(name='Another', character='Another', maker='Studio', franchise='Story',
                    nsfw=True, nsfw_status='adult', price=15000, status='stock',
                    url='https://t.me/example/21').normalized()
        key = nsfw_policy.identity(item)
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:feedback:' + key, dict(decision='adult'))
            q = Settings(query='NSFW', kind='NSFW').model_dump()
            number = s.save(c, 'searches', dict(q, results=[dict(item, rank=100)]))
        self.assertEqual([d['family_nsfw_status'] for d in self.state()['searches'][0]['results']], ['adult'])
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:veto:' + key, True)
        self.assertEqual(self.state()['searches'][0]['results'], [])
        with self.assertRaises(LookupError):
            self.api['/api/save'](Add(id=number, key=item['key']), demo=True)

    def test_pinning_cannot_import_an_ordinary_offer_into_an_adult_release(self):
        item = Item(name='Hero Alternate', character='Hero', maker='Studio', franchise='Story',
                    model_family='Hero', variant='Alternate', scale='1/6', nsfw_status='excluded',
                    price=12000, status='stock', url='https://t.me/example/22').normalized()
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:feedback:' + nsfw_policy.identity(item), dict(decision='excluded'))
            q = dict(Settings(query='Hero').model_dump(), sfw_only=True)
            number = s.save(c, 'searches', dict(q, results=[dict(item, rank=100)]))
        with self.assertRaises(HTTPException) as error:
            self.api['/api/save'](Add(id=number, key=item['key']), demo=True)
        self.assertEqual(error.exception.status_code, 409)
        with s.db(self.path) as c:
            self.assertIsNone(c.execute('SELECT value FROM listings WHERE lot=?', (item['lot'],)).fetchone())
            self.assertIsNone(c.execute('SELECT key FROM editions WHERE key=?', (item['key'],)).fetchone())

    def test_conflict_invalidates_history_and_pin(self):
        number = self.search()
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:veto:' + nsfw_policy.identity(self.standard), True)
        self.assertEqual(self.state()['searches'][0]['results'], [])
        with self.assertRaises(LookupError):
            self.api['/api/save'](Add(id=number, key=self.dlc['key']), demo=True)
        with s.db(self.path) as c:
            self.assertFalse(c.execute('SELECT manual FROM editions WHERE key=?', (self.dlc['key'],)).fetchone()[0])

    def test_old_ordinary_search_cannot_leak_an_adult_or_unverified_offer(self):
        with s.db(self.path) as c:
            ordinary = dict(Settings(query='Hero').model_dump(), sfw_only=True)
            detached = dict(self.standard, lot='detached', nsfw_status='excluded', family_nsfw_status='excluded')
            number = s.save(c, 'searches', dict(ordinary, results=[self.standard, detached]))
        self.assertEqual(self.state()['searches'][0]['results'], [])
        with self.assertRaises(LookupError):
            self.api['/api/save'](Add(id=number, key=self.standard['key']), demo=True)

    def test_unbound_search_result_cannot_borrow_category_from_an_alias(self):
        with s.db(self.path) as c:
            detached = dict(self.standard, lot='detached', family_nsfw_status='adult')
            families.annotate_search(c, [detached])
            self.assertEqual(detached['family_nsfw_status'], 'review')
            self.assertEqual(detached['family_id'], self.family)

    def review_release(self):
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(Settings(query='NSFW').model_dump(), revision='test', paused=False))
            for d in (self.standard, self.dlc):
                item = dict(d, nsfw=False, nsfw_status='review', nsfw_reason='Проверить')
                c.execute('UPDATE listings SET value=? WHERE lot=?', (s.dump(item), d['lot']))
                nsfw_policy.remember_review(c, item)
            q = dict(Settings(query='Hero').model_dump(), sfw_only=True)
            s.save(c, 'searches', dict(q, results=[self.standard, dict(self.dlc, nsfw=False)]))
        return self.state()['categoryVersions'][self.standard['lot']]

    def decide_release(self, version, decision='excluded'):
        data = NSFWListingDecision(lot=self.standard['lot'], version=version, scope='family', decision=decision)
        return self.api['/api/nsfw/listing'](data, demo=True)

    def test_exclusion_covers_the_release_without_relabeling_the_offers(self):
        version = self.review_release()
        self.decide_release(version)
        view = self.state()
        self.assertEqual({d['family_nsfw_status'] for g in view['library'] for d in g['offers']}, {'excluded'})
        self.assertEqual({d['lot'] for d in view['searches'][0]['results']}, {self.standard['lot'], self.dlc['lot']})
        with s.db(self.path) as c:
            feedback = s.meta(c, 'nsfw:feedback:' + nsfw_policy.identity(self.standard))
            self.assertEqual(feedback['scope'], 'family')
            self.assertEqual(len(feedback['catalog_snapshot']), 2)
            for row in c.execute('SELECT value FROM listings'):
                item = json.loads(row[0])
                self.assertEqual(item['nsfw_status'], 'review')
                self.assertEqual(nsfw_policy.apply_feedback(c, item)['nsfw_status'], 'review')
        with self.assertRaises(HTTPException) as stale:
            self.decide_release(version, 'adult')
        self.assertEqual(stale.exception.status_code, 409)

    def test_later_variant_cannot_overwrite_the_family_answer(self):
        version = self.review_release()
        self.decide_release(version)
        view = self.state()
        self.assertFalse(self.api['/api/nsfw/reviews'](demo=True)['items'])
        decision = NSFWListingDecision(lot=self.dlc['lot'], version=view['categoryVersions'][self.dlc['lot']],
                                       decision='adult')
        with self.assertRaises(HTTPException):
            self.api['/api/nsfw/listing'](decision, demo=True)
        self.assertEqual({d['family_nsfw_status'] for g in self.state()['library'] for d in g['offers']}, {'excluded'})

    def test_new_album_invalidates_the_answer(self):
        version = self.review_release()
        with s.db(self.path) as c:
            c.execute('INSERT OR REPLACE INTO albums(lot,files) VALUES(?,?)',
                      (self.dlc['lot'], s.dump(['image.jpg'])))
        with self.assertRaises(HTTPException) as stale:
            self.decide_release(version)
        self.assertEqual(stale.exception.status_code, 409)

    def test_unrelated_change_does_not_invalidate_the_answer(self):
        version = self.review_release()
        with s.db(self.path) as c:
            self.offer(c, 'Other', 1000, 'https://t.me/example/33', model_family='Separate release')
        self.assertEqual(version, self.state()['categoryVersions'][self.standard['lot']])
        self.decide_release(version)

    def test_versions_reuse_visible_projection_and_rebuild_for_batch_metadata(self):
        self.review_release()
        projection = Projection(self.path, False, category_actions=True)
        with s.db(self.path) as c, patch.object(nsfw_policy, 'decision_versions',
                                               wraps=nsfw_policy.decision_versions) as versions:
            first = projection.read(c, [], {}, [])[0]
            self.assertEqual(set(first.category_versions), {d['lot'] for group in first for d in group['offers']})
            self.assertIs(projection.read(c, [], {}, [])[0], first)
            self.assertEqual(versions.call_count, 1)
            for prefix in ('review-batch-plan:', 'review-batch-result:', 'review-batch-revalidation:',
                           'nsfw:model-batch-approved:', 'pending-family-batch-result:', 'pending-family-application:'):
                s.remember(c, prefix + 'test', {'value': 'changed'})
                newer = projection.read(c, [], {}, [])[0]
                self.assertIsNot(first, newer, prefix)
                first = newer
            self.assertEqual(versions.call_count, 7)
            readonly = Projection(self.path, True).read(c, [], {}, [])[0]
            self.assertEqual(readonly.category_versions, {})
            self.assertEqual(versions.call_count, 7)

    def test_single_review_does_not_exclude_the_release(self):
        self.review_release()
        row = self.api['/api/nsfw/reviews'](demo=True)['items'][0]
        self.api['/api/nsfw/review'](NSFWDecision(id=row['id'], decision='excluded', version=row['version']), demo=True)
        view = self.state()
        self.assertEqual(view['searches'][0]['results'], [])
        with s.db(self.path) as c:
            key = s.get(c, nsfw_policy.REVIEW_KIND, row['id'])['key']
            answer = s.meta(c, 'nsfw:feedback:' + key)
            self.assertEqual(answer['scope'], 'variant')
            self.assertEqual(len(answer['catalog_snapshot']), 1)

    def test_release_version_rejects_new_photos_assignment_and_membership(self):
        version = self.review_release()
        with s.db(self.path) as c:
            s.remember(c, 'photo-assignment:' + self.dlc['lot'], ['image.jpg'])
        with self.assertRaises(HTTPException) as stale:
            self.decide_release(version)
        self.assertEqual(stale.exception.status_code, 409)
        version = self.state()['categoryVersions'][self.standard['lot']]
        with s.db(self.path) as c:
            c.execute('UPDATE family_members SET family=? WHERE edition=?', ('other', self.dlc['key']))
        with self.assertRaises(HTTPException) as stale:
            self.decide_release(version)
        self.assertEqual(stale.exception.status_code, 409)
        with s.db(self.path) as c:
            self.assertIsNone(s.meta(c, 'nsfw:feedback:' + nsfw_policy.identity(self.standard)))

    def test_review_blocks_age_in_previous_reason_and_evidence(self):
        self.review_release()
        with s.db(self.path) as c:
            row = s.rows(c, nsfw_policy.REVIEW_KIND)[0]
            for field in ('reason', 'evidence'):
                with self.subTest(field=field):
                    changed = dict(row)
                    if field == 'reason':
                        changed['reason'] = 'underage'
                    else:
                        changed['item'] = dict(row['item'], evidence='Персонажу 16 лет')
                    s.save(c, nsfw_policy.REVIEW_KIND, changed)
                    for decision in ('adult', 'excluded'):
                        with self.assertRaises(ValueError):
                            nsfw_policy.decide(c, row['id'], decision, '')
                    self.assertEqual(s.get(c, nsfw_policy.REVIEW_KIND, row['id']), changed)

    def test_review_version_is_stale_after_changed_reason(self):
        self.review_release()
        row = self.api['/api/nsfw/reviews'](demo=True)['items'][0]
        with s.db(self.path) as c:
            previous = s.get(c, nsfw_policy.REVIEW_KIND, row['id'])
            s.save(c, nsfw_policy.REVIEW_KIND, dict(previous, reason='Изменилась причина'))
        with self.assertRaises(HTTPException) as stale:
            self.api['/api/nsfw/review'](NSFWDecision(id=row['id'], decision='adult', version=row['version']), demo=True)
        self.assertEqual(stale.exception.status_code, 409)
