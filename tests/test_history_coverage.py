"""Synthetic snapshots only. No app initialization, network, model, or media access."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import discovery
import families
import feed_composition
import feed_queue
import history_coverage
import nsfw_policy
import storage
from domain import digest


SOURCE = 'https://t.me/test_seller'
URL = SOURCE + '/1'
STANDARD = 'Стандартная версия\nПолная стоимость: 21 600 ₽\nДепозит: 8 100 ₽'
DLC = 'Версия с DLC\nПолная стоимость: 32 900 ₽\nДепозит: 13 200 ₽'
TEXT = f'Предзаказ открыт\n{STANDARD}\n\n{DLC}'
POST = dict(url=URL, text=TEXT, source=SOURCE, edited=None, photo_ids=[1, 2, 3], date='2026-01-01')


class HistoryCoverageTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / 'snapshot.sqlite'
        self.texts = root / 'captions.json'
        with storage.db(self.path) as c:
            c.executescript(storage.SCHEMA + families.SCHEMA)
            c.execute('CREATE TABLE forum_inbox (id INTEGER, url TEXT, history_url TEXT, '
                      'dismissed INTEGER, state TEXT, variants TEXT)')
            self.shop = storage.save(c, 'shops', dict(name='Seller', sources=[dict(url=SOURCE, role='Все данные')]))

    def audit(self, texts=None):
        if texts is not None:
            self.texts.write_text(json.dumps(texts, ensure_ascii=False), encoding='utf-8')
        before = self.path.read_bytes()
        result = history_coverage.audit(self.path, self.texts if texts is not None else None)
        self.assertEqual(before, self.path.read_bytes())
        json.dumps(result, allow_nan=False)
        return result

    def listing(self, c, post=POST, **updates):
        item = dict(url=post['url'], source_url=post['source'], source_fingerprint=digest(post['text']),
                    shop_id=self.shop, name='Synthetic', variant='DLC', price=32900, deposit=13200,
                    currency='RUB', status='preorder', source_photo_count=3, photo_scope='shared',
                    evidence='private-evidence')
        item.update(updates)
        lot = digest('lot', item['url'], item['variant'], item['price'], item['source_fingerprint'])
        edition = digest('edition', lot)
        c.execute('INSERT INTO listings VALUES(?,?,?,?)', (lot, edition, storage.dump(item), None))
        return item

    def composition(self, c, post=POST, offers=()):
        storage.remember(c, feed_queue.latest_key(post), discovery.fingerprint(post))
        storage.remember(c, feed_composition._key(post), dict(url=post['url'], source=post['source'],
                          fingerprint=discovery.fingerprint(post), source_fingerprint=digest(post['text']),
                          revision=feed_composition._revision(post), offers=list(offers)))

    def test_registry_sources_and_unlinked_latest(self):
        vk = 'https://vk.ru/wall-101_8'
        with storage.db(self.path) as c:
            storage.save(c, 'jobs', dict(posts=[POST], decisions=[dict(
                url=SOURCE + '/2', state='Пропущено по фильтрам или нет подтверждённого лота')]))
            storage.save(c, 'searches', dict(results=[dict(url=SOURCE + '/3', price=100)]))
            storage.save(c, 'nsfw_reviews', dict(bulk_excluded_items=[dict(url=SOURCE + '/4')]))
            storage.remember(c, 'rebuild:tg-observed:x', [SOURCE + '/5'])
            storage.remember(c, 'vk:history-seen:run:https://vk.ru/test', [vk])
            storage.remember(c, 'retired-web-search:4', [dict(url=SOURCE + '/6', price=9)])
            storage.remember(c, 'watchpilot', dict(events=[dict(url=SOURCE + '/7', version=digest(TEXT))]))
            c.execute("INSERT INTO forum_inbox VALUES(1,'',?,1,'Отменено','')", (SOURCE + '/8',))
            c.execute("INSERT INTO forum_inbox VALUES(2,?,'',0,'Нужна проверка',?)",
                      (SOURCE + '/9', storage.dump(dict(post=dict(POST, url=SOURCE + '/9')))))
            storage.remember(c, feed_queue.latest_key(POST), discovery.fingerprint(POST))
            storage.remember(c, feed_queue.latest_key(dict(POST, url=SOURCE + '/90')), digest('orphan'))
            storage.remember(c, 'tg:history-plan', dict(sources={SOURCE: dict(upper=55, pages=1, state='boundary')}))
        report = self.audit({SOURCE + '/10': TEXT})
        pubs = {pub['url']: pub for pub in report['publications']}
        self.assertEqual(set(pubs), {SOURCE + '/' + str(i) for i in range(1, 11)} | {vk})
        self.assertEqual(report['summary']['zero_rows'], 11)
        self.assertEqual(report['summary']['zero_extracted'], 0)
        self.assertEqual(report['summary']['skip_or_no_match'], 1)
        self.assertEqual(pubs[URL]['status'], 'verified')
        self.assertEqual(pubs[SOURCE + '/2']['text_status'], 'text_missing')
        self.assertEqual(pubs[SOURCE + '/10']['text_status'], 'unknown_revision')
        self.assertEqual(pubs[SOURCE + '/8']['exclusions'], ['dismissed_repost'])
        self.assertEqual(pubs[vk]['source'], 'https://vk.ru/test')
        self.assertEqual(report['orphan_feed_latest'][0]['fingerprint'], digest('orphan'))
        self.assertEqual(len(report['orphan_feed_latest']), 1)
        source = next(row for row in report['by_source'] if row['source'] == SOURCE)
        self.assertEqual(source['bounds'][0]['upper'], 55)
        self.assertEqual(source['summary']['publications'], 10)

    def test_two_revisions_current_zero_and_historical_price(self):
        prior = dict(POST, text=STANDARD, edited='old')
        with storage.db(self.path) as c:
            self.composition(c, prior)
            self.composition(c, POST)
            self.listing(c, prior, variant='Стандартная версия', price=21600, deposit=8100,
                         status='archive', source_superseded=True)
        report = self.audit({URL: [TEXT, STANDARD, DLC]})
        pub = report['publications'][0]
        by_fp = {row['source_fingerprint']: row for row in pub['revisions']}
        self.assertEqual(by_fp[digest(STANDARD)]['revision_status'], 'historical')
        self.assertEqual(by_fp[digest(DLC)]['text_status'], 'unverified')
        current = by_fp[digest(TEXT)]
        self.assertEqual(current['revision_status'], 'current')
        self.assertEqual([block['status'] for block in current['blocks']], ['unknown_match', 'missing'])
        self.assertEqual(report['summary']['missing_variants'], 1)
        self.assertEqual(report['summary']['zero_extracted'], 1)
        self.assertEqual(report['summary']['zero_rows'], 0)

    def test_only_dlc_is_stored_and_extra_price_is_not_a_match(self):
        with storage.db(self.path) as c:
            dlc = self.listing(c)
            standard = dict(dlc, variant='Стандартная версия', price=21600, deposit=8100)
            self.composition(c, offers=[standard, dlc])
        report = self.audit({URL: TEXT})
        pub = report['publications'][0]
        standard, dlc = pub['revisions'][0]['blocks']
        self.assertEqual((standard['label'], standard['price']), ('standard', 21600))
        self.assertEqual(standard['first_difference'], 'materialization_or_filter')
        self.assertEqual(dlc['status'], 'matched')
        self.assertEqual(dlc['lots'], [pub['offers'][0]['lot']])
        self.assertTrue(pub['offers'][0]['photos']['shortfall'])
        self.assertEqual(report['summary']['missing_variants'], 1)
        with storage.db(self.path) as c:
            self.listing(c, variant='Стандартная версия', price=32900, deposit=8100)
        report = self.audit({URL: TEXT})
        self.assertEqual(report['summary']['quote_conflicts'], 1)
        self.assertEqual(report['summary']['missing_variants'], 0)

    def test_equal_quote_with_incomplete_deposit_or_alias_is_not_a_confirmed_gap(self):
        with storage.db(self.path) as c:
            self.composition(c)
            self.listing(c, deposit=None)
            self.listing(c, variant='Regular', price=21600, deposit=8100)
        report = self.audit({URL: TEXT})
        blocks = report['publications'][0]['revisions'][0]['blocks']
        self.assertEqual([block['status'] for block in blocks], ['unknown_match', 'unknown_match'])
        self.assertEqual(report['summary']['unknown_matches'], 2)
        self.assertEqual(report['summary']['missing_offers'], 0)
        self.assertEqual(report['summary']['missing_variants'], 0)

    def test_caption_digest_alone_cannot_prove_latest_or_recover_changed_post(self):
        with storage.db(self.path) as c:
            self.listing(c)
            storage.remember(c, feed_queue.latest_key(POST), discovery.fingerprint(POST))
        report = self.audit({URL: TEXT})
        self.assertEqual(report['publications'][0]['status'], 'unknown_revision')
        self.assertEqual(report['summary']['missing_variants'], 0)
        self.assertEqual(report['summary']['snapshot_missing_variants'], 1)
        self.assertEqual(report['summary']['snapshot_publications_with_gaps'], 1)
        self.assertTrue(report['publications'][0]['revisions'][0]['blocks'][0]['snapshot_gap'])
        with storage.db(self.path) as c:
            self.composition(c)
        report = self.audit({URL: TEXT + ' '})
        self.assertEqual(report['publications'][0]['status'], 'current_text_missing')
        self.assertEqual(report['summary']['missing_offers'], 0)
        self.assertFalse(any(row['blocks'] for row in report['publications'][0]['revisions']))

    def test_snapshot_gap_is_suppressed_if_same_quote_exists_in_another_revision(self):
        with storage.db(self.path) as c:
            self.listing(c)
            self.listing(c, dict(POST, text=STANDARD), variant='Стандартная версия', price=21600,
                         deposit=8100, source_superseded=True, status='archive')
        report = self.audit({URL: TEXT})
        self.assertEqual(report['summary']['snapshot_missing_offers'], 0)
        self.assertEqual(report['summary']['snapshot_verified_revisions'], 1)

    def test_observation_requires_explicit_edited_and_photo_ids_and_exact_fingerprint(self):
        with storage.db(self.path) as c:
            storage.remember(c, feed_queue.latest_key(POST), discovery.fingerprint(POST))
        for item in (dict(text=TEXT, photo_ids=POST['photo_ids']), dict(text=TEXT, edited=None),
                     dict(text=TEXT, edited=None, photo_ids=[3, 2, 1])):
            report = self.audit({URL: [item]})
            self.assertEqual(report['publications'][0]['status'], 'unknown_revision')
            self.assertEqual(report['summary']['snapshot_verified_revisions'], 0)
        report = self.audit({URL: [dict(text=TEXT, edited=None, photo_ids=POST['photo_ids'])]})
        self.assertEqual(report['publications'][0]['status'], 'verified')
        self.assertEqual(report['summary']['missing_variants'], 2)
        self.assertEqual(report['summary']['snapshot_missing_variants'], 0)
        with storage.db(self.path) as c:
            bare = dict(POST, photo_ids=None)
            storage.remember(c, feed_queue.latest_key(POST), discovery.fingerprint(bare))
        report = self.audit({URL: [dict(text=TEXT)]})
        self.assertEqual(report['publications'][0]['status'], 'unknown_revision')

    def test_owner_veto_is_not_a_gap_in_current_or_historical_composition(self):
        with storage.db(self.path) as c:
            dlc = self.listing(c)
            standard = dict(dlc, variant='Стандартная версия', price=21600, deposit=8100)
            storage.remember(c, feed_queue.latest_key(POST), discovery.fingerprint(POST))
            storage.remember(c, 'nsfw:veto:' + nsfw_policy.identity(standard), 'Запрет владельца')
            staged = feed_composition.stage(c, POST, [standard, dlc], [])
            self.assertEqual([item['price'] for item in staged['offers']], [32900])
        report = self.audit({URL: TEXT})
        self.assertEqual(report['summary']['missing_variants'], 0)
        self.assertIn('category_restriction', report['publications'][0]['revisions'][0]['exclusions'])
        self.assertTrue(staged['category_restriction'])
        with storage.db(self.path) as c:
            key = feed_composition._key(POST)
            saved = storage.meta(c, key)
            saved.pop('category_restriction')
            storage.remember(c, key, saved)
        report = self.audit({URL: TEXT})
        self.assertEqual(report['summary']['missing_offers'], 0)
        self.assertIn('category_restriction', report['publications'][0]['revisions'][0]['exclusions'])
        with storage.db(self.path) as c:
            storage.remember(c, key, dict(saved, category_restriction=True, reason=''))
            storage.remember(c, feed_queue.latest_key(POST), digest('newer'))
        report = self.audit({URL: TEXT})
        self.assertEqual(report['summary']['snapshot_missing_offers'], 0)
        self.assertIn('category_restriction', report['publications'][0]['revisions'][0]['exclusions'])

    def test_veto_in_last_attempt_is_visible_even_when_prior_composition_survives(self):
        with storage.db(self.path) as c:
            dlc = self.listing(c)
            standard = dict(dlc, variant='Стандартная версия', price=21600, deposit=8100)
            storage.remember(c, feed_queue.latest_key(POST), discovery.fingerprint(POST))
            first = feed_composition.stage(c, POST, [standard, dlc], [])
            self.assertTrue(first['complete'])
            alternate = dict(standard, name='Alternate')
            storage.remember(c, 'nsfw:veto:' + nsfw_policy.identity(alternate), 'Запрет владельца')
            staged = feed_composition.stage(c, POST, [alternate, dlc], [])
            self.assertTrue(staged['complete'])
        report = self.audit({URL: TEXT})
        self.assertEqual(report['summary']['missing_offers'], 0)
        self.assertIn('category_restriction', report['publications'][0]['revisions'][0]['exclusions'])
        self.assertTrue(staged['last_attempt']['category_restriction'])

    def test_protected_and_ambiguous_cases_never_count_as_missing(self):
        with storage.db(self.path) as c:
            self.composition(c)
            storage.remember(c, 'sources:collection', dict(sources={}, walls={}))
            storage.remember(c, 'shared-gallery-owner:' + digest(URL), dict(outside_interest=True))
            self.listing(c, source_fingerprint='')
        report = self.audit({URL: TEXT})
        self.assertEqual(report['summary']['missing_offers'], 0)
        self.assertEqual(report['publications'][0]['status'], 'excluded')
        self.assertIn('owner_restriction', report['publications'][0]['exclusions'])
        self.assertIn('outside_collection', report['publications'][0]['exclusions'])

    def test_pending_new_photos_and_unavailable_listing_are_separate_evidence(self):
        changed = dict(POST, photo_ids=[4, 5, 6])
        with storage.db(self.path) as c:
            self.composition(c)
            storage.remember(c, feed_queue.latest_key(changed), discovery.fingerprint(changed))
            self.listing(c, status='archive', evidence='Публикация больше недоступна при повторной проверке. old')
        report = self.audit({URL: TEXT})
        pub = report['publications'][0]
        self.assertEqual(pub['text_status'], 'unknown_revision')
        self.assertIn('unavailable', pub['exclusions'])
        self.assertEqual(pub['revisions'][0]['revision_status'], 'historical')
        self.assertEqual(report['summary']['snapshot_missing_variants'], 0)
        report = self.audit({URL: [changed]})
        pub = report['publications'][0]
        self.assertEqual(pub['text_status'], 'verified')
        self.assertEqual(pub['revisions'][0]['extracted_count'], None)
        self.assertEqual(len(pub['revisions'][0]['feeds']), 2)
        self.assertEqual(report['summary']['missing_offers'], 0)

    def test_bulk_exclusion_is_scoped_to_its_revision(self):
        with storage.db(self.path) as c:
            self.composition(c)
            storage.remember(c, 'bulk-source:' + digest(URL), dict(url=URL, fingerprint=digest(TEXT)))
        report = self.audit({URL: TEXT})
        self.assertIn('bulk_or_live_photo', report['publications'][0]['revisions'][0]['exclusions'])
        self.assertEqual(report['summary']['missing_offers'], 0)
        with storage.db(self.path) as c:
            self.composition(c, dict(POST, text=STANDARD))
        report = self.audit({URL: [TEXT, STANDARD]})
        self.assertEqual(report['summary']['missing_offers'], 1)

    def test_route_conditions_incomplete_and_unknown_blocks(self):
        text = ('Отправка из Китая\nЦена: 5 000 ₽\n\nОтправка из Тайваня\nЦена: 6 000 ₽\n\n'
                'Бонус за предзаказ\n\nДополнительная голова\nЦена: 2 000 ₽\n\n'
                'Версия A\nЦена: 7 000 ₽\nЦена: 8 000 ₽')
        post = dict(POST, text=text)
        with storage.db(self.path) as c:
            self.composition(c, post)
            self.listing(c, post, variant='Отправка из Китая', price=5000, deposit=None)
        report = self.audit({URL: text})
        blocks = report['publications'][0]['revisions'][0]['blocks']
        self.assertEqual([b['status'] for b in blocks],
                         ['matched', 'route_missing', 'ignored', 'missing', 'incomplete'])
        self.assertEqual(report['summary']['missing_accessories'], 1)
        self.assertEqual(report['summary']['missing_variants'], 0)

    def test_no_raw_text_secrets_or_private_links_and_no_writes(self):
        secret = 'token-value-hidden'
        private = 'https://t.me/c/1234/5'
        with storage.db(self.path) as c:
            storage.save(c, 'jobs', dict(posts=[dict(POST, text=TEXT + '\n' + secret),
                                               dict(POST, url=URL + '?token=' + secret),
                                               dict(POST, url=private)]))
            self.listing(c)
        with patch.object(storage, 'db', wraps=storage.db) as db:
            report = self.audit()
            db.assert_called_once_with(self.path, read_only=True)
        output = json.dumps(report, ensure_ascii=False)
        for value in (secret, private, 'private-evidence', 'Полная стоимость', 'Synthetic', 'photo_ids'):
            self.assertNotIn(value, output)
        self.assertEqual(report['summary']['publications'], 3)
        with self.assertRaises(storage.sqlite3.OperationalError):
            history_coverage.audit(self.path.with_name('missing.sqlite'))
        self.assertFalse(self.path.with_name('missing.sqlite').exists())
