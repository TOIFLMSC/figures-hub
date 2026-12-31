"""Exercise the shared feed and real category transaction using only local fixtures."""
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import albums
import collection_sources
import family_category
import feed_composition
import feed_queue
import forum_inbox
import nsfw_policy
import repost_composition
import review_media
import storage as s
import worker
from domain import Item, Settings, digest, now


class DeferredInterestTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'db.sqlite'
        s.setup(self.path)
        self.source = 'https://t.me/test_store'
        self.url = self.source + '/12'
        self.post = dict(url=self.url, source=self.source, date=now(), photo_ids=[101, 102],
                         text="""Фигурка Hero. Предзаказ открыт
Масштаб: 1/6
Персонаж: Hero
Производитель: Studio
Источник: Story
Депозит: 8 100 ₽
Полная стоимость: 21 600 ₽""")
        self.item = dict(url=self.url, name='Hero', model_family='Hero', maker='Studio',
                         franchise='Story', character='Hero', scale='1/6', date=now()[:10],
                         vendor='Test', status='preorder', currency='RUB', price=21600,
                         deposit=8100, nsfw=False, nsfw_status='review', nsfw_reason='Нужна проверка',
                         interest_ids=[])
        self.files = []
        for color in ['red', 'green']:
            output = BytesIO()
            Image.new('RGB', (200, 200), color).save(output, 'JPEG')
            self.files.append(albums.cache(self.path.parent, output.getvalue()))
        self.enterContext(patch.object(worker, 'config', return_value=dict(codex=True)))
        self.invoke = self.enterContext(patch.object(worker.budget, 'invoke'))
        with s.db(self.path) as c:
            self.shop = dict(name='Test', sources=[dict(url=self.source, role='Все данные')])
            self.shop['id'] = s.save(c, 'shops', self.shop)
            self.adult = self.interest(c, 'NSFW', 'NSFW', nsfw_confirmed_only=True)
            self.character = self.interest(c, 'Персонаж', 'Hero', sfw_only=True)
            self.title = self.interest(c, 'Тайтл', 'Story')

    def interest(self, c, kind, query, **filters):
        q = dict(Settings(query=query, kind=kind, notify=True).model_dump(), revision='r' + query, **filters)
        q['id'] = s.save(c, 'interests', q)
        return q

    def ingest(self, *, items=None, post=None, files=None):
        with s.db(self.path) as c:
            job = feed_queue.enqueue(c, self.source, self.shop, [post or self.post])[0]
        self.invoke.return_value = dict(items=items or [self.item],
                                        checks=[dict(url=self.url, status='parsed', reason='')])
        worker.run_shared_feed(self.path, job, [self.shop], direct=True)
        with s.db(self.path) as c:
            row, = s.rows(c, 'nsfw_reviews')
            self.assertEqual(row['state'], 'pending')
            self.assertFalse(c.execute('SELECT 1 FROM matches').fetchone())
            self.number = row['id']
            self.media = review_media.key(row['item'])
            s.remember(c, self.media, dict(feed_version=review_media.feed_version(c, row['item']),
                                           files=self.files if files is None else files))

    def decide(self, c, decision='excluded', *, model=False):
        if model:
            s.remember(c, 'nsfw:model-batch-approved:ok', dict(decisions={str(self.number): decision}))
        nsfw_policy.decide(c, self.number, decision, 'Проверено', model_batch='ok' if model else None)
        self.assertEqual(s.get(c, 'nsfw_reviews', self.number)['state'], decision)
        self.assertFalse(c.execute('SELECT 1 FROM notices').fetchone())
        self.assertEqual(len(s.rows(c, 'jobs')), 1)
        self.invoke.assert_called_once()

    def assert_matches(self, c, *interests):
        self.assertEqual({r['interest'] for r in c.execute('SELECT interest FROM matches')},
                         {q['id'] for q in interests})
        if not interests:
            self.assertFalse(c.execute('SELECT 1 FROM listings').fetchone())
            return
        row, = c.execute('SELECT value FROM listings').fetchall()
        item = json.loads(row[0])
        self.assertEqual((item['price'], item['deposit'], item['currency']), (21600, 8100, 'RUB'))
        self.assertEqual((item['source_fingerprint'], item['source_photo_count']), (digest(self.post['text']), 2))
        self.assertEqual({r[0] for r in c.execute('SELECT lot FROM matches')}, {item['lot']})
        album, = c.execute('SELECT lot,files FROM albums').fetchall()
        self.assertEqual((album['lot'], json.loads(album['files'])), (item['lot'], self.files))
        self.assertEqual(c.execute('SELECT count(*) FROM price_events').fetchone()[0], 1)

    def test_owner_ordinary_restores_both_exact_interests_once(self):
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c, self.character, self.title)
            self.decide(c)
            self.assert_matches(c, self.character, self.title)

    def test_owner_adult_keeps_adult_and_unrestricted_title_only(self):
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c, 'adult')
            self.assert_matches(c, self.adult, self.title)

    def test_approved_model_ordinary_keeps_origin_and_no_owner_label(self):
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c, model=True)
            self.assert_matches(c, self.character, self.title)
            self.assertFalse(s.meta(c, 'nsfw:feedback:' + nsfw_policy.identity(self.item)))

    def test_approved_model_adult_uses_original_targets_only(self):
        self.ingest()
        with s.db(self.path) as c:
            self.interest(c, 'NSFW', 'NSFW')
            self.decide(c, 'adult', model=True)
            self.assert_matches(c, self.adult, self.title)

    def test_only_original_active_current_goals_that_still_pass_filters(self):
        with s.db(self.path) as c:
            self.interest(c, 'Тема', 'Hero')
            self.interest(c, 'Тайтл', 'Story', budget=1)
            self.interest(c, 'Персонаж', 'Hero', franchise='Other')
            self.interest(c, 'Персонаж', 'Hero', scales=['1/7'])
        self.ingest()
        with s.db(self.path) as c:
            self.interest(c, 'Персонаж', 'Hero')
            s.save(c, 'interests', dict(self.title, revision='new'))
            self.decide(c)
            self.assert_matches(c, self.character)

    def test_paused_and_newly_restricted_goals_are_not_restored(self):
        self.ingest()
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(self.title, paused=True))
            s.save(c, 'interests', dict(self.character, scales=['1/7']))
            self.decide(c)
            self.assert_matches(c)

    def test_changed_publication_blocks_even_the_adult_path(self):
        self.ingest()
        with s.db(self.path) as c:
            feed_queue.enqueue(c, self.source, self.shop, [dict(self.post, photo_ids=[101, 103])])
            nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            self.assert_matches(c)

    def test_incomplete_gallery_cannot_be_attached(self):
        self.ingest(files=self.files[:1])
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c)

    def test_disabled_shop_cannot_return(self):
        self.ingest()
        with s.db(self.path) as c:
            s.remember(c, collection_sources.KEY, dict(sources={}, walls={}))
            self.decide(c)
            self.assert_matches(c)

    def test_changed_quote_cannot_replace_the_reviewed_price(self):
        self.ingest()
        with s.db(self.path) as c:
            s.remember(c, 'source-quote:' + digest(self.url, digest(self.post['text']), ''),
                       dict(price=22000, currency='RUB', deposit=8100))
            self.decide(c)
            self.assert_matches(c)

    def test_owner_exclusion_of_gallery_blocks_both_interests(self):
        self.ingest()
        with s.db(self.path) as c:
            s.remember(c, 'shared-gallery-owner:' + digest(self.url), dict(outside_interest=True))
            self.decide(c)
            self.assert_matches(c)

    def test_shop_reassignment_is_not_a_new_source_authorization(self):
        self.ingest()
        with s.db(self.path) as c:
            c.execute("DELETE FROM records WHERE kind='shops' AND id=?", (self.shop['id'],))
            s.save(c, 'shops', dict(name='Replacement', sources=self.shop['sources']))
            self.decide(c)
            self.assert_matches(c)

    def test_corrupted_original_is_not_a_valid_gallery(self):
        self.ingest()
        (self.path.parent / 'media' / self.files[0]).write_bytes(b'broken')
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c)

    def test_owner_media_assignment_blocks_synthetic_replacement(self):
        self.ingest()
        with s.db(self.path) as c:
            lot = Item.model_validate(self.item).normalized()['lot']
            s.remember(c, 'photo-assignment:' + lot, [self.files[0]])
            self.decide(c)
            self.assert_matches(c)

    def test_new_conflict_does_not_allow_replay_when_decision_clears_it(self):
        self.ingest()
        with s.db(self.path) as c:
            s.remember(c, 'nsfw:conflict:' + nsfw_policy.identity(self.item), True)
            self.decide(c)
            self.assert_matches(c)

    def test_ambiguous_deposit_is_not_silently_replaced(self):
        self.ingest(items=[dict(self.item, deposit=1111)])
        with s.db(self.path) as c:
            self.decide(c, 'adult')
            self.assert_matches(c)

    def test_multiple_characters_not_recovered_as_a_single_sale(self):
        post = dict(self.post, text=self.post['text'].replace('Персонаж: Hero', 'Персонаж: Hero\nПерсонаж: Other'))
        self.ingest(post=post)
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c)

    def test_pending_repost_keeps_its_own_choice_and_evidence(self):
        self.ingest()
        with s.db(self.path) as c:
            s.remember(c, 'forum:config', dict(chat='-100111', inbox='-100222', cursor=10))
            s.remember(c, 'forum:inbox-next', 0)
        with patch.object(forum_inbox.transport, 'inbox_page', return_value=(
                [dict(id=11, group='11', url=self.url)], 11)):
            forum_inbox.poll(self.path)
        with s.db(self.path) as c:
            inbox = c.execute('SELECT * FROM forum_inbox').fetchone()
            repost_composition.remember(c, inbox, self.post, [self.item], self.files,
                                         dict(complete=False), 'partial', 'Выбор не подтверждён')
            self.decide(c)
            self.assert_matches(c)
            current = c.execute('SELECT * FROM forum_inbox').fetchone()
            self.assertEqual(current['edition'], '')
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite').fetchone())

    def test_unapproved_model_cannot_restore_the_interests(self):
        self.ingest()
        with s.db(self.path) as c:
            with self.assertRaises(ValueError):
                nsfw_policy.decide(c, self.number, 'excluded', '', model_batch='unknown')
            self.assertEqual(s.get(c, 'nsfw_reviews', self.number)['state'], 'pending')
            self.assert_matches(c)

    def test_later_variant_does_not_get_absorbed_by_the_deferred_offer(self):
        self.ingest()
        with s.db(self.path) as c:
            variant = Item.model_validate(dict(self.item, variant='DLC', name='Hero — DLC', price=33000,
                                                nsfw_status='adult', nsfw=True, photo_scope='shared')).normalized()
            s.store_item(c, variant)
            self.decide(c)
            self.assertFalse(c.execute('SELECT 1 FROM matches').fetchone())
            row, = c.execute('SELECT value FROM listings').fetchall()
            self.assertEqual(json.loads(row[0])['variant'], 'DLC')
            self.assertEqual(json.loads(row[0])['price'], 33000)

    def test_later_category_reply_cannot_change_the_existing_decision(self):
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            with self.assertRaises(ValueError):
                nsfw_policy.decide(c, self.number, 'adult', 'Устаревший ответ')
            self.assert_matches(c, self.character, self.title)
            self.assertEqual(s.get(c, 'nsfw_reviews', self.number)['state'], 'excluded')

    def test_current_listing_can_be_reclassified_after_feed_review(self):
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c, 'adult')
            lot = c.execute('SELECT lot FROM listings').fetchone()[0]
            nsfw_policy.decide_listing(c, lot, 'excluded', 'Обычная фигурка')
            self.assertEqual(s.get(c, 'nsfw_reviews', self.number)['state'], 'excluded')
            self.assert_matches(c, self.title)
            item = json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
            self.assertEqual((item['nsfw_status'], item['nsfw']), ('excluded', False))

    def test_age_conflict_in_original_text_survives_the_review(self):
        self.post['text'] += '\nВозраст персонажа: 16 лет'
        self.ingest()
        with s.db(self.path) as c:
            with self.assertRaises(ValueError):
                nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            self.assertEqual(s.get(c, 'nsfw_reviews', self.number)['state'], 'pending')
            self.assert_matches(c)

    def test_distinct_publications_in_one_review_retain_their_own_targets(self):
        self.ingest()
        first = self.url
        self.url = self.source + '/13'
        self.post.update(url=self.url, photo_ids=[103, 104])
        self.item.update(url=self.url)
        self.ingest()
        with s.db(self.path) as c:
            row = s.get(c, 'nsfw_reviews', self.number)
            self.assertEqual({item['url'] for item in row['items']}, {first, self.url})
            nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            rows = [json.loads(row[0]) for row in c.execute('SELECT value FROM listings')]
            self.assertEqual({item['url'] for item in rows}, {first, self.url})
            self.assertEqual({tuple(row) for row in c.execute('SELECT interest,lot FROM matches')},
                             {(q['id'], item['lot']) for q in (self.adult, self.title) for item in rows})
            self.assertFalse(c.execute('SELECT 1 FROM notices').fetchone())
            self.assertEqual(self.invoke.call_count, 2)
            first_lot = next(item['lot'] for item in rows if item['url'] == first)
            nsfw_policy.decide_listing(c, first_lot, 'excluded', 'Уточняю')
            lots = {item['lot'] for item in rows}
            self.assertEqual(family_category.project(c, active_only=True), dict.fromkeys(lots, 'excluded'))
            self.assertEqual({tuple(row) for row in c.execute('SELECT interest,lot FROM matches')},
                             {(self.title['id'], lot) for lot in lots})
            self.assertEqual({json.loads(row[0])['nsfw_status'] for row in c.execute('SELECT value FROM listings')},
                             {'excluded'})
            self.assertFalse(c.execute('SELECT 1 FROM notices').fetchone())

    def test_listing_correction_does_not_update_a_newer_source(self):
        self.ingest()
        first = self.url
        self.url = self.source + '/13'
        self.post.update(url=self.url, photo_ids=[103, 104])
        self.item.update(url=self.url)
        self.ingest()
        with s.db(self.path) as c:
            nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            rows = {item['url']: item for item in
                    (json.loads(row[0]) for row in c.execute('SELECT value FROM listings'))}
            feed_queue.enqueue(c, self.source, self.shop, [dict(self.post, photo_ids=[103, 105])])
            nsfw_policy.decide_listing(c, rows[first]['lot'], 'excluded', 'Уточняю')
            current = c.execute('SELECT value FROM listings WHERE lot=?', (rows[self.url]['lot'],)).fetchone()
            self.assertEqual(json.loads(current[0]), rows[self.url])

    def test_stale_publication_does_not_block_the_other_seller_in_same_review(self):
        self.ingest()
        original = self.post.copy()
        self.url = self.source + '/13'
        self.post.update(url=self.url, photo_ids=[103, 104])
        self.item.update(url=self.url)
        self.ingest()
        with s.db(self.path) as c:
            feed_queue.enqueue(c, self.source, self.shop, [dict(original, photo_ids=[101, 105])])
            nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            self.assert_matches(c, self.adult, self.title)
            row, = c.execute('SELECT value FROM listings').fetchall()
            self.assertEqual(json.loads(row[0])['url'], self.url)

    def test_review_of_previously_confirmed_lot_restores_its_original_match(self):
        with s.db(self.path) as c:
            saved = Item.model_validate(dict(self.item, nsfw=True, nsfw_status='adult',
                                            nsfw_reason='Прежнее подтверждение', source_url=self.source,
                                            shop_id=self.shop['id'], source_fingerprint=digest(self.post['text']),
                                            source_photo_count=2)).normalized()
            s.remember_interest(c, self.adult, saved, 100)
        self.ingest()
        with s.db(self.path) as c:
            self.assertTrue(s.meta(c, 'nsfw:conflict:' + nsfw_policy.identity(self.item)))
            self.interest(c, 'NSFW', 'NSFW')
            nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            self.assertEqual(s.get(c, 'nsfw_reviews', self.number)['state'], 'adult')
            item = json.loads(c.execute('SELECT value FROM listings').fetchone()[0])
            self.assertEqual((item['lot'], item['nsfw_status'], item['nsfw']), (saved['lot'], 'adult', True))
            self.assertEqual([tuple(row) for row in c.execute('SELECT interest,lot FROM matches')],
                             [(self.adult['id'], saved['lot'])])
            self.assertFalse(c.execute("SELECT 1 FROM notices WHERE status='Ожидает'").fetchone())

    def test_stale_target_cannot_be_replaced_with_another_character(self):
        self.ingest()
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(self.character, query='Other'))
            s.save(c, 'interests', dict(self.title, paused=True))
            self.decide(c)
            self.assert_matches(c)

    def test_owner_confirmed_single_edition_is_restored_as_that_edition(self):
        self.post['text'] = self.post['text'].replace('Депозит:', 'Стандартная версия\nДепозит:')
        self.item.update(variant='Стандартная версия')
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c, self.character, self.title)
            self.assertEqual(json.loads(c.execute('SELECT value FROM listings').fetchone()[0])['variant'],
                             'Стандартная версия')
            self.assertTrue(feed_composition.read(c, self.post)['stored_complete'])

    def test_complete_multilingual_aliases_match_the_exact_person_and_title(self):
        person = 'Резе / Reze'
        story = 'Человек-бензопила / Chainsaw Man'
        self.item.update(character=person, name=person, franchise=story)
        self.post['text'] = self.post['text'].replace('Hero', person).replace('Story', story)
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(self.character, query='Резе', aliases=['Reze'],
                                       franchise='Человек-бензопила (Chainsaw Man / チェンソーマン / 链锯人)'))
            s.save(c, 'interests', dict(self.title, query='Человек-бензопила / Chainsaw Man / Chensō Man',
                                       aliases=['Человек-бензопила', 'Chainsaw Man']))
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c, self.character, self.title)

    def test_exact_title_and_unicode_punctuation(self):
        self.item.update(character='Чиса / Chisa', name='Чиса', franchise='Steins;Gate')
        self.post['text'] = self.post['text'].replace('Hero', 'Чиса / Chisa').replace('Story', 'Steins;Gate')
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(self.character, query='Чиса', aliases=['Chisa'],
                                       franchise='Steins;Gate (Врата Штейна)'))
            s.save(c, 'interests', dict(self.title, query='Steins;Gate (Врата Штейна)', aliases=['Steins;Gate']))
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c, self.character, self.title)

    def test_curly_apostrophe_in_title(self):
        self.item['franchise'] = 'Frieren: Beyond Journey’s End'
        self.post['text'] = self.post['text'].replace('Story', self.item['franchise'])
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(self.title, query="Frieren: Beyond Journey's End"))
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c, self.character, self.title)

    def test_seller_and_extraction_have_different_confirmed_aliases(self):
        self.post['text'] = self.post['text'].replace('Hero', 'Makise Kurisu / Макисе Курису')
        self.item.update(character='Курису Макисэ', name='Курису Макисэ')
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(self.character, query='Курису Макисэ',
                                       aliases=['Makise Kurisu', 'Макисе Курису']))
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c, self.character, self.title)

    def test_unproven_companion_is_not_a_character_alias(self):
        self.item.update(character='Hero / Other', name='Hero / Other')
        self.post['text'] = self.post['text'].replace('Hero', 'Hero / Other')
        with s.db(self.path) as c:
            s.save(c, 'interests', dict(self.character, aliases=['Other']))
        self.ingest()
        with s.db(self.path) as c:
            self.decide(c)
            self.assert_matches(c)

    def test_unsupported_format_still_allows_original_adult_target(self):
        self.post['text'] = 'Фигурка Hero из Story. Предзаказ открыт.'
        self.ingest()
        with s.db(self.path) as c:
            self.interest(c, 'NSFW', 'NSFW')
            nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            self.assertEqual([row[0] for row in c.execute('SELECT interest FROM matches')], [self.adult['id']])

    def test_existing_offer_retains_its_adult_path(self):
        with s.db(self.path) as c:
            saved = Item.model_validate(dict(self.item, nsfw_status='', nsfw_reason='',
                                            source_url=self.source, shop_id=self.shop['id'],
                                            source_fingerprint=digest(self.post['text']),
                                            source_photo_count=2)).normalized()
            s.store_item(c, saved)
        self.ingest()
        with s.db(self.path) as c:
            self.interest(c, 'NSFW', 'NSFW')
            nsfw_policy.decide(c, self.number, 'adult', 'Проверено')
            self.assertEqual([row[0] for row in c.execute('SELECT interest FROM matches')], [self.adult['id']])
            self.assertEqual(json.loads(c.execute('SELECT value FROM listings').fetchone()[0])['lot'], saved['lot'])

    def test_approved_source_rule_keeps_specialist_channel_path(self):
        self.source = 'https://t.me/bookarinsfw'
        self.url = self.source + '/12'
        self.post.update(source=self.source, url=self.url)
        self.item.update(url=self.url)
        self.shop['sources'] = [dict(url=self.source, role='Все данные')]
        with s.db(self.path) as c:
            s.save(c, 'shops', self.shop)
        self.ingest()
        with s.db(self.path) as c:
            s.remember(c, nsfw_policy.SOURCE_RULE_KEY, dict(approved=True))
            nsfw_policy.decide(c, self.number, 'adult', '', source_rule=True)
            self.assertEqual([row[0] for row in c.execute('SELECT interest FROM matches')], [self.adult['id']])
