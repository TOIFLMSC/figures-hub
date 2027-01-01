from itertools import combinations
import json
import unittest
from unittest.mock import patch

import albums
import duplicate_review_live
import duplicate_review_queue
import families
import forum
import identity_merge
import identity_text_learning
from fh_web.hub import project
import photo_clarification as photos
import same_post_quotes
import same_post_review as review
import storage
from domain import Item, digest
from tests.test_same_post_identity import BASE, URL, offers


class Reconciliation(unittest.TestCase):
    def setUp(self):
        from tests.test_same_post_identity import SamePostTests
        fixture = SamePostTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.path = fixture.folder/'personal.sqlite'
        self.items = fixture.items
        self.files = fixture.files
        self.keys = [i['key'] for i in self.items]
        fixture.c.commit()
        # Keep the original file closed for Windows and use an independent database.
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as target:
            fixture.c.backup(target)
        self.manifest = dict(cases=[dict(id=str(n), keys=list(pair), kind='review')
                                    for n, pair in enumerate(combinations(self.keys, 2))])
        self.report = fixture.folder/'duplicate-review-current.json'
        self.report.write_text(json.dumps(self.manifest))
        duplicate_review_live.Review(self.path, self.manifest)

    def sweep(self):
        return review.sweep(self.path, self.manifest)

    def test_real_merge_preserves_votes_photos_and_second_channel(self):
        with storage.db(self.path) as c:
            extra = Item(**(BASE | offers()[1] | dict(url='https://vk.ru/wall-100_1',
                         source_fingerprint='second-channel'))).normalized()
            storage.store_item(c, extra)
            albums.attach(c, extra['lot'], self.files[:2])
            current = photos.Projection(c, self.keys).by_lot[self.items[-1]['lot']]
            storage.remember(c, current.journal_key, dict(lot=current.lot, source=URL,
                labels=dict.fromkeys(self.files, 'character'), ownership=photos.pilot_signature(current.ownership)))
            original = list(c.execute('SELECT * FROM listings ORDER BY lot'))
            self.assertNotIn('1', duplicate_review_queue.archived_cases(c, self.manifest['cases']))
            star = self.items[0]
            c.execute("""INSERT INTO forum_posts(route,family,state,root,snapshot)
                         VALUES(?,?,'sent',32,?)""", (forum.FAVORITES, star['key'],
                         json.dumps({star['key']+'|shop:9:unknown': star})))
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.sweep(), 0)
        with storage.db(self.path) as c:
            for item in self.items:
                families.assign(c, item)
            self.assertEqual(list(c.execute('SELECT * FROM listings ORDER BY lot')), original)
            self.assertEqual(c.execute('SELECT count(*) FROM editions WHERE favorite=1').fetchone()[0], 1)
            self.assertEqual(c.execute('SELECT count(DISTINCT variant) FROM family_members').fetchone()[0], 1)
            self.assertEqual(duplicate_review_queue.archived_cases(c, self.manifest['cases']), {'0','1','2'})
            self.assertFalse(c.execute('SELECT * FROM duplicate_feedback').fetchall())
            self.assertFalse(c.execute('SELECT * FROM duplicate_review_answers').fetchall())
            groups = storage.library(c)
            self.assertEqual(len({g['family_id'] for g in groups}), 1)
            visible = {i['lot']: i for g in groups for i in g['offers'] if not i.get('repeated_offer_of')}
            self.assertEqual(set(visible), {current.lot, extra['lot']})
            self.assertEqual(len(visible[current.lot]['photos']), 6)
            self.assertEqual(len(visible[extra['lot']]['photos']), 2)
            self.assertEqual(len(photos.Projection(c, self.keys).by_lot[current.lot].assigned), 6)
            family = groups[0]['family_id']
            self.assertEqual(family, extra['key'])
            post = forum._post_index(c)[forum.FAVORITES, family]
            self.assertTrue(forum._existing_favorite(c, family, post, current.item))
            self.assertFalse(forum._existing_favorite(c, family, post, dict(current.item, price=999)))
            self.assertFalse(forum._existing_favorite(c, family, dict(post, root=47), current.item))
            c.execute("UPDATE listings SET value=json_set(value,'$.price',999) WHERE lot=?", (current.lot,))
            self.assertFalse(same_post_quotes.archived(c, self.manifest['cases']))
            self.assertFalse(any(d.get('repeated_offer_of') for g in storage.library(c) for d in g['offers']))
        catalogue, owner, feedback = identity_text_learning.load_catalogue(self.path.parent)
        self.assertFalse(owner)
        self.assertFalse([1 for a,b in combinations(self.keys,2) if tuple(sorted((a,b))) not in feedback])

    def test_favorite_does_not_replay_siblings_after_a_real_price_update(self):
        star = self.items[2]
        with storage.db(self.path) as c:
            c.execute('UPDATE editions SET favorite=(key=?)', (star['key'],))
            extra = Item(**(BASE | offers()[1] | dict(url='https://vk.ru/wall-100_1', shop_id=10,
                         source_fingerprint='second-channel'))).normalized()
            storage.store_item(c, extra)
            albums.attach(c, extra['lot'], self.files[:2])
            topics, desired = forum.inventory(c)
            for k, title in topics.items():
                c.execute("INSERT INTO forum_topics(route,title,thread,state) VALUES(?,?,7,'ready')", (k, title))
            snapshot = {k: e['d'] for k, e in forum._snapshot(desired[forum.FAVORITES, star['key']]).items()}
            c.execute("""INSERT INTO forum_posts(route,family,state,root,snapshot)
                         VALUES(?,?,'sent',32,?)""", (forum.FAVORITES, star['key'], json.dumps(snapshot)))
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            self.assertIsNone(forum._plan(c))
            for item, price in [(star, 22222), (extra, 23333), (star, star['price']), (extra, extra['price'])]:
                c.execute("UPDATE listings SET value=json_set(value,'$.price',?) WHERE lot=?", (price, item['lot']))
                kind, route, _, _, _, changed, previous, root = forum._plan(c)
                self.assertEqual((kind, route, root), ('send', forum.FAVORITES, 32))
                self.assertEqual([(e['d']['lot'],e['d']['price']) for e in changed.values()], [(item['lot'],price)])
                previous.update({k: e['d'] for k,e in changed.items()})
                c.execute("UPDATE forum_posts SET snapshot=? WHERE root=32", (json.dumps(previous),))
                self.assertIsNone(forum._plan(c))

    def test_veto_revision_reservation_and_rollback(self):
        with patch('publication_review.reserved', return_value={self.keys[0]}):
            self.assertEqual(self.sweep(), 0)
        with patch('choice_review.carry', side_effect=ValueError):
            self.assertEqual(self.sweep(), 0)
        with storage.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0], 3)
            self.assertFalse(c.execute('SELECT * FROM duplicate_identity').fetchall())
            self.assertFalse(list(same_post_quotes.records(c)))
            plan = next(review.proposals(c, self.manifest))[1]
            c.execute("UPDATE listings SET value=json_set(value,'$.deposit',1) WHERE lot=?", (self.items[0]['lot'],))
            with self.assertRaises(ValueError):
                review.apply(c, self.manifest, URL, plan)
            c.rollback()
        self.report.write_text('{"cases":[]}')
        self.assertEqual(self.sweep(), 0)

    def test_purchased_options_are_not_one_quote_even_with_the_same_gallery(self):
        for field, left, right in (('evidence', 'С подсветкой', 'Без подсветки'),
                                   ('evidence', 'С открытыми глазами', 'С закрытыми глазами'),
                                   ('evidence', 'Сидя', 'Стоя'),
                                   ('tags', ['с подсветкой'], ['без подсветки'])):
            with self.subTest(field=field, left=left):
                with storage.db(self.path) as c:
                    for item, value in zip(self.items, (left, right)):
                        c.execute('UPDATE listings SET value=? WHERE lot=?',
                                  (storage.dump(item | {field: value}), item['lot']))
                self.assertEqual(self.sweep(), 0)
                with storage.db(self.path, read_only=True) as c:
                    self.assertEqual(c.execute('SELECT count(DISTINCT variant) FROM family_members').fetchone()[0], 3)
                    self.assertFalse(list(same_post_quotes.current(c)))

    def test_original_gallery_evidence_is_required(self):
        for scenario in ('unknown', 'legacy', 'short', 'warning'):
            with self.subTest(scenario=scenario):
                with storage.db(self.path) as c:
                    for i, item in enumerate(self.items):
                        count = (0 if scenario == 'unknown' else 6 if scenario == 'legacy' and i == 0
                                 else 0 if scenario == 'legacy' else item.get('source_photo_count'))
                        c.execute('UPDATE listings SET value=? WHERE lot=?',
                                  (storage.dump(dict(item, source_photo_count=count)), item['lot']))
                        albums.attach(c, item['lot'], self.files[:2] if scenario == 'unknown' else self.files)
                    c.execute("DELETE FROM metadata WHERE key GLOB 'review-original-album:*'")
                    if scenario == 'short':
                        storage.remember(c, 'review-original-album:'+digest(URL), dict(
                            fingerprint='fingerprint', version='', files=self.files[:3]))
                    if scenario == 'warning':
                        storage.remember(c, 'photo-history-warning:'+digest(URL, ''), True)
                self.assertEqual(self.sweep(), 0)

    def test_group_does_not_promote_shared_frames_and_restriction_revokes_album(self):
        def trusted():
            editions, _ = identity_merge.read_snapshot(self.path)
            return sum(len(e.trusted) for e in editions.values())
        self.assertEqual(trusted(), 0)
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(trusted(), 0)
        with storage.db(self.path) as c:
            grants = {}
            project(storage.library(c), grants)
            self.assertEqual(len(grants), 6)
            self.assertEqual(len(same_post_quotes.archived(c, self.manifest['cases'])), 3)
            storage.remember(c, 'feed-composition:case', dict(url=URL, fingerprint='post',
                source_fingerprint='fingerprint', complete=False, separate_products=True, category_restriction=True))
            self.assertFalse(photos.allowed_frames(c, self.files))
            self.assertFalse(same_post_quotes.archived(c, self.manifest['cases']))
            grants = {}
            project(storage.library(c), grants)
            self.assertFalse(grants)
        self.assertEqual(trusted(), 0)

    def test_vk_recheck_uses_the_actual_community_not_the_post_prefix(self):
        import feed_queue
        url, source = 'https://vk.ru/wall-100_1', 'https://vk.ru/club100'
        latest = feed_queue.latest_key(dict(url=url, source=source))
        with storage.db(self.path) as c:
            c.execute("UPDATE listings SET value=json_set(value,'$.url',?,'$.source_url',?)", (url, source))
            storage.remember(c, latest, 'first')
        self.assertEqual(self.sweep(), 1)
        with storage.db(self.path) as c:
            self.assertEqual(len(same_post_quotes.archived(c, self.manifest['cases'])), 3)
            storage.remember(c, latest, 'second')
            self.assertFalse(same_post_quotes.archived(c, self.manifest['cases']))

    def test_options_in_raw_post_survive_normalization(self):
        import feed_composition
        import feed_queue
        source = URL.rsplit('/', 1)[0]
        text = ('Предзаказ открыт. Mira 1/4 от Maple Dream Studio. '
                'Можно выбрать фигурку с подсветкой или без неё. Цена 17 740 ₽.')
        post = dict(url=source+'/88', source=source, text=text, photo_ids=list(range(6)), date=BASE['date'])
        with storage.db(self.path) as c:
            shop = storage.save(c, 'shops', dict(name='Example', sources=[dict(url=source, role='Товары')]))
            items = [Item(**(BASE | row | dict(url=post['url'], source_text=text, source_fingerprint=digest(text),
                                              shop_id=shop))).normalized() for row in offers()]
            report = feed_composition.stage(c, post, items[-1:], [])
            storage.remember(c, feed_queue.latest_key(post), report['fingerprint'])
            for item in items:
                self.assertFalse(item.get('source_text'))
                storage.store_item(c, item)
                albums.attach(c, item['lot'], self.files)
            feed_composition.finish(c, post, report)
            self.assertIs(storage.meta(c, feed_composition._key(post))['possible_options'], True)
            self.assertNotIn(post['url'], dict(review.proposals(c, self.manifest)))

    def test_partial_assignment_cannot_merge_the_post(self):
        with storage.db(self.path) as c:
            a = photos.Projection(c, self.keys).by_lot[self.items[-1]['lot']]
            storage.remember(c, a.journal_key, dict(lot=a.lot, source=URL,
                labels={self.files[0]: 'character', self.files[1]: 'other'},
                ownership=photos.pilot_signature(a.ownership)))
        self.assertEqual(self.sweep(), 0)
