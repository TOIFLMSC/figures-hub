"""Synthetic publisher posts and original albums only."""
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import albums
import family_category
import feed_queue
import forum_inbox
import my_collection
import nsfw_policy
import repost_composition
import reposts
import review_media
import storage as s
from domain import Item, digest


SOURCE = 'https://t.me/yumegram'
STANDARD = 'Стандартная версия\nДепозит: 8 100 ₽\nПолная стоимость: 21 600 ₽'
DLC = 'Версия с DLC (сменное тело 18+)\nДепозит: 13 200 ₽\nПолная стоимость: 32 900 ₽'


def pair(c, number, *, reverse=False, review=False):
    url = SOURCE + '/' + str(number)
    shop = s.save(c, 'shops', dict(name='Shop', sources=[dict(url=SOURCE, role='Товары')]))
    blocks = (DLC, STANDARD) if reverse else (STANDARD, DLC)
    post = dict(url=url, source=SOURCE, date='2026-01-01', text='\n'.join((
        'Предзаказ открыт', 'Персонаж: Hero', 'Источник: Story', 'Производитель: Studio',
        'Масштаб: 1/6', *blocks, 'Депозит входит в полную стоимость', 'Артикул: 12345')))
    base = dict(url=url, source_url=SOURCE, source_fingerprint=digest(post['text']), shop_id=shop,
                vendor='Shop', status='preorder', maker='Studio', character='Hero', franchise='Story',
                model_family='Hero', scale='1/6', date=post['date'], photo_scope='shared')
    standard = dict(base, name='Hero — Standard', variant='Стандартная версия', price=21600, deposit=8100)
    dlc = dict(base, name='Hero — DLC', variant='DLC', price=32900, deposit=13200,
               nsfw=not review, nsfw_status='review' if review else 'adult', nsfw_reason='Признаки версии DLC')
    return post, [Item.model_validate(item).model_dump() for item in (standard, dlc)]


def prepare_pair(c, number, *, review=False, date=None):
    post, items = pair(c, number, review=review)
    if date is not None:
        post['date'] = date
        for item in items:
            item['date'] = date
    c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(?,?,?,'В работе') "
              "ON CONFLICT(id) DO UPDATE SET url=excluded.url,state='В работе'",
              (number, str(number), post['url']))
    forum_inbox.commit(c, dict(id=number), items, [], post)
    return [json.loads(row[0]) for row in c.execute(
        "SELECT value FROM listings WHERE json_extract(value,'$.url')=? ORDER BY json_extract(value,'$.price')",
        (post['url'],))]


class RepostCompositionTests(TestCase):
    def test_unlabelled_price_cannot_confirm_one_of_two_products(self):
        post = dict(url=SOURCE + '/1', date='2026-01-01', text="""Предзаказ открыт
Производитель: Studio
Источник: Story
Масштаб: 1/6
Персонаж: Hero
Артикул: 54321
Высота: 46,5 см

Персонаж: Other
Артикул: 54322
Высота: 42 см

Полная стоимость: 21 600 ₽
Депозит: 8 100 ₽""")
        hero = dict(url=post['url'], status='preorder', currency='RUB', scale='1/6',
                    character='Hero', maker='Studio', model_family='Hero', variant='',
                    price=21600, deposit=8100, height_cm=46.5, evidence='Артикул 54321')
        report = repost_composition.coverage(post, [hero])
        self.assertEqual(report['mixed_reason'], 'multiple_products')
        self.assertEqual(len(report['products']), 2)
        self.assertFalse(report['complete'])
        self.assertFalse(report['verified_variants'])

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'library.sqlite'
        s.setup(self.path)
        with s.db(self.path) as c:
            s.remember(c, 'forum:config', dict(chat='-100111', inbox='-100222', cursor=10))
            self.post, self.items = pair(c, 11)
        self.recheck = self.enterContext(patch.object(forum_inbox.tg, 'recheck',
                                                       return_value=([self.post], [])))
        self.album = self.enterContext(patch.object(forum_inbox.tg, 'album', return_value=[]))
        self.invoke = self.enterContext(patch.object(forum_inbox.budget, 'invoke',
                                                      side_effect=AssertionError('Paid invocation')))
        self.enterContext(patch.object(forum_inbox.ai, 'enabled', return_value=True))

    def forward(self, c, number=11):
        c.execute("INSERT INTO forum_inbox(id,album,url,state) VALUES(?,?,?,'Ожидает')",
                  (number, str(number), self.post['url']))

    def test_recover_from_saved_dlc_and_keep_six_photos(self):
        photos = []
        for n in range(6):
            stream = BytesIO()
            Image.new('RGB', (64, 64), (n*30, 10, 20)).save(stream, format='JPEG')
            photos.append(stream.getvalue())
        self.album.return_value = photos
        self.post['photo_ids'] = list(range(6))
        with s.db(self.path) as c:
            s.store_item(c, Item.model_validate(self.items[1]).normalized())
            self.forward(c)
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            choices = reposts.choice_labels(c, 11, self.post['url'])
            self.assertEqual(len(choices), 2)
            self.assertEqual(reposts.pending(c)[0]['composition']['status'], 'choice')
            self.assertEqual([len(json.loads(row[0])) for row in c.execute('SELECT files FROM albums')], [6, 6])
            self.assertEqual(c.execute('SELECT count(DISTINCT family) FROM family_members').fetchone()[0], 1)
            self.assertEqual(reposts.pending(c)[0]['interest']['status'], 'local')
            self.assertFalse(s.rows(c, 'jobs'))
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            key = next(k for k,v in choices.items() if '8100' in v)
            self.assertTrue(reposts.bind_choice(c, 11, key))
            self.assertFalse(reposts.bind_choice(c, 11, key))
            self.assertEqual(len(s.rows(c, 'interests')), 1)
            self.assertFalse(s.rows(c, 'interests')[0]['paused'])
            self.assertTrue(s.rows(c, 'interests')[0]['notify'])
            self.assertEqual(len(s.rows(c, 'jobs')), 1)
        self.assertFalse(forum_inbox.process(self.path))

    def test_stale_choice_after_change_to_other_price(self):
        with s.db(self.path) as c:
            self.forward(c)
            forum_inbox.commit(c, dict(id=11), self.items, [], self.post)
            choices = reposts.choice_labels(c, 11, self.post['url'])
            key = next(k for k,v in choices.items() if 'DLC' in v)
            c.execute("UPDATE listings SET value=json_set(value,'$.price',1000) WHERE json_extract(value,'$.price')=21600")
            self.assertFalse(reposts.bind_choice(c, 11, key))
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            self.assertTrue(s.rows(c, 'interests')[0]['paused'])
            self.assertFalse(s.rows(c, 'jobs'))

    def test_incomplete_never_becomes_single_choice(self):
        with s.db(self.path) as c:
            self.forward(c)
            forum_inbox.commit(c, dict(id=11), [self.items[1]], [], self.post)
            view = reposts.pending(c)[0]['composition']
            self.assertEqual(view['status'], 'incomplete')
            self.assertEqual([b['price'] for b in view['blocks']], [21600, 32900])
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
            self.assertFalse(s.rows(c, 'interests'))
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())

    def test_reverse_order_and_existing_standard(self):
        with s.db(self.path) as c:
            self.post['text'] = self.post['text'].replace(STANDARD, 'temporary').replace(DLC, STANDARD).replace('temporary', DLC)
            for item in self.items:
                item['source_fingerprint'] = digest(self.post['text'])
            s.store_item(c, Item.model_validate(self.items[0]).normalized())
            self.forward(c)
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertEqual(reposts.pending(c)[0]['composition']['status'], 'category')
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
            review, = s.rows(c, 'nsfw_reviews')
            nsfw_policy.decide(c, review['id'], 'adult', 'Подтверждено')
            self.assertEqual(len(reposts.choice_labels(c, 11, self.post['url'])), 2)
            self.assertTrue(s.rows(c, 'interests')[0]['paused'])
            self.assertFalse(s.rows(c, 'jobs'))
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
        self.invoke.assert_not_called()

    def test_restore_existing_choice_without_restarting_search_or_resurrecting_star(self):
        with s.db(self.path) as c:
            self.forward(c)
            saved = Item.model_validate(self.items[1]).normalized()
            s.store_item(c, saved)
            c.execute('UPDATE editions SET favorite=1 WHERE key=?', (saved['key'],))
            c.execute("UPDATE forum_inbox SET state='Добавлено',edition=? WHERE id=11", (saved['key'],))
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)
            self.assertEqual([r[0] for r in c.execute('SELECT key FROM editions WHERE favorite=1')], [saved['key']])
            self.assertFalse(s.rows(c, 'interests'))
            self.assertFalse(s.rows(c, 'jobs'))
            my_collection.favorite(c, saved['key'], False, edition=True)
        self.assertFalse(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            self.assertFalse(reposts.priority_urls(c))

    def test_failed_paid_response_is_not_repeated_after_expiry(self):
        with s.db(self.path) as c:
            self.forward(c)
        self.invoke.side_effect = RuntimeError('No reply')
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            c.execute('UPDATE forum_inbox SET attempt=0')
        self.assertTrue(forum_inbox.process(self.path))
        self.assertFalse(forum_inbox.process(self.path))
        self.invoke.assert_called_once()
        with s.db(self.path) as c:
            self.assertFalse(s.rows(c, 'interests'))
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))

    def test_legacy_incomplete_row_rechecked_once_after_parser_upgrade(self):
        with s.db(self.path) as c:
            self.forward(c)
            c.execute("UPDATE forum_inbox SET state='Нужна проверка',variants='{}' WHERE id=11")
        self.invoke.side_effect = None
        self.invoke.return_value = dict(items=[dict(self.items[1], model_family='')])
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            c.execute('UPDATE forum_inbox SET attempt=0')
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
        self.assertFalse(forum_inbox.process(self.path))
        with patch.object(repost_composition, 'VERSION', repost_composition.VERSION+1):
            self.assertTrue(forum_inbox.process(self.path))
            self.assertFalse(forum_inbox.process(self.path))
        self.invoke.assert_called_once()

    def legacy_stage(self, c, *, items=None, photos=()):
        self.forward(c)
        data = dict(items=self.items if items is None else items, post=self.post, photos=list(photos),
                    version=review_media.feed_version(c, self.items[0]), previous=[])
        snapshot = s.dump(data)
        c.execute("UPDATE forum_inbox SET state='Нужна проверка',variants=? WHERE id=11", (snapshot,))
        return snapshot

    def test_legacy_staged_variants_reused_without_another_paid_call(self):
        with s.db(self.path) as c:
            self.legacy_stage(c)
        self.invoke.side_effect = None
        self.invoke.return_value = dict(items=[])
        self.assertTrue(forum_inbox.process(self.path))
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            row = c.execute('SELECT * FROM forum_inbox').fetchone()
            self.assertEqual(row['variants'], '')
            self.assertEqual(repost_composition.evidence(c, row)['status'], 'choice')
            self.assertEqual(len(reposts.choice_labels(c, 11, self.post['url'])), 2)
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            self.assertFalse(s.rows(c, 'jobs'))

    def test_legacy_partial_snapshot_recovers_missing_standard_from_saved_dlc(self):
        with s.db(self.path) as c:
            dlc = Item.model_validate(self.items[1]).normalized()
            s.store_item(c, dlc)
            self.legacy_stage(c, items=[self.items[1]])
        self.assertTrue(forum_inbox.process(self.path))
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            offers = repost_composition.listings(c, self.post['url'])
            self.assertEqual({(d['price'],d['deposit']) for d in offers}, {(21600,8100),(32900,13200)})
            self.assertIn(dlc['lot'], {d['lot'] for d in offers})
            self.assertEqual(len(reposts.choice_labels(c, 11, self.post['url'])), 2)
            self.assertEqual(c.execute('SELECT variants FROM forum_inbox').fetchone()[0], '')
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            self.assertFalse(s.rows(c, 'jobs'))

    def test_legacy_partial_snapshot_combines_standard_with_saved_dlc(self):
        with s.db(self.path) as c:
            s.store_item(c, Item.model_validate(self.items[1]).normalized())
            self.legacy_stage(c, items=[self.items[0]])
        self.assertTrue(forum_inbox.process(self.path))
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(len(reposts.choice_labels(c, 11, self.post['url'])), 2)
            self.assertEqual({d['name'] for d in repost_composition.listings(c, self.post['url'])},
                             {d['name'] for d in self.items})
            self.assertFalse(s.rows(c, 'jobs'))

    def test_legacy_partial_unproven_sibling_stays_pending_without_another_call(self):
        with s.db(self.path) as c:
            snapshot = self.legacy_stage(c, items=[dict(self.items[1],model_family='')])
        self.assertTrue(forum_inbox.process(self.path))
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT variants FROM forum_inbox').fetchone()[0], snapshot)
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
            self.assertFalse(c.execute('SELECT 1 FROM listings').fetchone())
            self.assertFalse(s.rows(c, 'jobs'))

    def test_legacy_partial_snapshot_cannot_replace_a_saved_quote_with_a_false_price(self):
        with s.db(self.path) as c:
            dlc = Item.model_validate(self.items[1]).normalized()
            s.store_item(c, dlc)
            snapshot = self.legacy_stage(c, items=[dict(self.items[1],price=31000)])
        self.assertTrue(forum_inbox.process(self.path))
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT variants FROM forum_inbox').fetchone()[0], snapshot)
            self.assertEqual([d['price'] for d in repost_composition.listings(c, self.post['url'])], [32900])
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
            self.assertFalse(s.rows(c, 'jobs'))

    def test_legacy_snapshot_retained_on_failed_validation(self):
        for cause in ('price', 'revision', 'feed', 'veto', 'missing_photo'):
            with self.subTest(cause=cause):
                path = self.path.with_name(cause + '.sqlite')
                s.setup(path)
                with s.db(path) as c:
                    s.remember(c, 'forum:config', dict(chat='-100111', inbox='-100222', cursor=10))
                    self.post, self.items = pair(c, 11)
                    items = [dict(self.items[0]), dict(self.items[1])]
                    if cause == 'price':
                        items[0]['price'] = 100
                    photos = ['a'*64+'.jpg'] if cause == 'missing_photo' else []
                    snapshot = self.legacy_stage(c, items=items, photos=photos)
                    if cause == 'feed':
                        s.remember(c, feed_queue.latest_key(self.post), 'changed')
                    if cause == 'veto':
                        s.remember(c, 'nsfw:veto:'+nsfw_policy.identity(items[1]), 'Запрет')
                self.recheck.return_value = ([dict(self.post, edited='2026-01-02') if cause == 'revision' else self.post], [])
                self.assertTrue(forum_inbox.process(path))
                self.invoke.assert_not_called()
                with s.db(path) as c:
                    self.assertEqual(c.execute('SELECT variants FROM forum_inbox').fetchone()[0], snapshot)
                    self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
                    self.assertFalse(c.execute('SELECT 1 FROM listings').fetchone())
                    self.assertFalse(s.rows(c, 'interests'))

    def test_legacy_snapshot_preserves_cached_originals_and_category_gate(self):
        stream = BytesIO()
        Image.new('RGB', (64, 64), 'blue').save(stream, format='JPEG')
        original = albums.cache(self.path.parent, stream.getvalue())
        self.post['photo_ids'] = [11]
        items = [dict(item, source_photo_count=1) for item in self.items]
        items[1].update(nsfw=False, nsfw_status='review')
        with s.db(self.path) as c:
            snapshot = self.legacy_stage(c, items=items, photos=[original])
        self.assertTrue(forum_inbox.process(self.path))
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT variants FROM forum_inbox').fetchone()[0], snapshot)
            self.assertEqual(reposts.pending(c)[0]['composition']['status'], 'category')
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
            self.assertEqual([json.loads(row[0]) for row in c.execute('SELECT files FROM albums')], [[original], [original]])
            review, = s.rows(c, 'nsfw_reviews')
            nsfw_policy.decide(c, review['id'], 'adult', 'Подтверждено')
            self.assertEqual(c.execute('SELECT variants FROM forum_inbox').fetchone()[0], '')
            self.assertEqual(len(reposts.choice_labels(c, 11, self.post['url'])), 2)

    def test_legacy_snapshot_replaced_during_recovery_is_not_consumed(self):
        with s.db(self.path) as c:
            self.legacy_stage(c)
        original = repost_composition.legacy_snapshot
        def concurrent_update(c, row, post):
            result = original(c, row, post)
            c.execute("UPDATE forum_inbox SET variants=? WHERE id=11", ('{"replacement": true}',))
            return result
        with patch.object(repost_composition, 'legacy_snapshot', side_effect=concurrent_update):
            self.assertTrue(forum_inbox.process(self.path))
        self.invoke.assert_not_called()
        with s.db(self.path) as c:
            self.assertEqual(c.execute('SELECT variants FROM forum_inbox').fetchone()[0], '{"replacement": true}')
            self.assertFalse(c.execute('SELECT 1 FROM listings').fetchone())

    def test_choice_rechecks_model_media_and_scope(self):
        with s.db(self.path) as c:
            self.forward(c)
            forum_inbox.commit(c, dict(id=11), self.items, [], self.post)
            dlc = next(d for d in repost_composition.listings(c, self.post['url']) if d['nsfw'])
            stream = BytesIO()
            Image.new('RGB', (64, 64), 'blue').save(stream, format='JPEG')
            original = albums.cache(self.path.parent, stream.getvalue())
            albums.attach(c, dlc['lot'], [original])
            signature = nsfw_policy.model_signature(c, dlc)
            key = 'nsfw:model-feedback:' + nsfw_policy.identity(dlc)
            s.remember(c, key, dict(decision='adult', batch='approved', signatures=[signature],
                                    media={signature: nsfw_policy._model_media(c, dlc)}))
            token = next(iter(reposts.choice_labels(c, 11, self.post['url'])))
            albums.attach(c, dlc['lot'], [original, 'a'*64 + '.jpg'])
            self.assertEqual(set(family_category.project(c).values()), {'review'})
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
            self.assertFalse(reposts.bind_choice(c, 11, token))
            self.assertFalse(reposts.eligible(c, dlc))
            self.assertFalse(c.execute('SELECT 1 FROM editions WHERE favorite=1').fetchone())
            self.assertTrue(s.rows(c, 'interests')[0]['paused'])
            self.assertFalse(s.rows(c, 'jobs'))

    def test_stale_feed_revision_during_extraction_cannot_apply(self):
        with s.db(self.path) as c:
            self.forward(c)
        def changed(*args):
            with s.db(self.path) as c:
                s.remember(c, feed_queue.latest_key(self.post), 'new revision')
            return dict(items=self.items)
        self.invoke.side_effect = changed
        self.assertTrue(forum_inbox.process(self.path))
        with s.db(self.path) as c:
            self.assertFalse(c.execute('SELECT 1 FROM listings').fetchone())
            self.assertFalse(s.rows(c, 'jobs'))
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))

    def test_same_product_two_dispatch_quotes_do_not_ask_for_a_variant(self):
        text = ('Предзаказ открыт\nДоставка из Китая\nПолная стоимость: 12 000 ₽\n'
                'Доставка из Тайваня\nПолная стоимость: 12 000 ₽')
        post = dict(self.post, text=text)
        base = dict(self.items[1], name='Hero 1/6', variant='', price=12000,
                    deposit=None, source_fingerprint=digest(text))
        items = [dict(base, evidence='Поставка из '+country) for country in ('Китая', 'Тайваня')]
        with s.db(self.path) as c:
            self.forward(c)
            forum_inbox.commit(c, dict(id=11), items, [], post)
            self.assertFalse(reposts.pending(c))
            self.assertFalse(reposts.choice_labels(c, 11, self.post['url']))
            self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0], 2)
            self.assertEqual(c.execute('SELECT count(*) FROM editions WHERE favorite=1').fetchone()[0], 1)
            self.assertEqual(len(s.rows(c, 'interests')), 1)
