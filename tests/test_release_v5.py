from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import albums
import batch_review
import category_recheck
import duplicate_review_queue as queue
import families
import family_category
import nsfw_policy
import nsfw_shadow
import nsfw_visual_learning
import storage
from domain import Item, now


class CategoryTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / 'test.sqlite'
        storage.setup(self.path)
        self.c = self.enterContext(storage.db(self.path))
        self.files = [self.photo(color) for color in ('red', 'black', 'green', 'gold', 'blue')]

    def photo(self, color, fmt='PNG'):
        stream = BytesIO()
        Image.new('RGB', (80, 100), color).save(stream, fmt)
        return albums.cache(self.folder, stream.getvalue())

    def offer(self, variant='', **changes):
        data = dict(name='Hero ' + variant, character='Hero', franchise='Story', maker='Studio',
                    variant=variant, scale='1/6', price=1000, status='preorder', vendor='Shop',
                    url='https://t.me/testshop/1', source_fingerprint='first', source_photo_count=5,
                    date=now()[:10], nsfw_status='review', nsfw_reason='Требуется проверка')
        item = Item(**(data | changes)).normalized()
        storage.store_item(self.c, item)
        albums.attach(self.c, item['lot'], self.files)
        return item

    def test_one_confirmed_variant_determines_release_and_not_neighbor(self):
        lots = []
        for i in range(6):
            item = self.offer('DLC' if i == 5 else 'Standard ' + str(i), model_family='Hero',
                              url='https://t.me/testshop/' + str(i + 1), source_fingerprint=str(i))
            lots.append(item['lot'])
            nsfw_policy.remember_review(self.c, item)
            rid = storage.meta(self.c, 'nsfw:review:' + nsfw_policy.identity(item))
            nsfw_policy.decide(self.c, rid, 'adult' if i == 5 else 'excluded', 'Подтверждено')
        sibling = self.offer(name='Other', character='Other', model_family='Other',
                             url='https://t.me/testshop/7', source_fingerprint='6')
        self.assertEqual(family_category.project(self.c), {
            **dict.fromkeys(lots, 'adult'), sibling['lot']: 'review'})
        storage.remember(self.c, 'nsfw:veto:' + nsfw_policy.identity(item), True)
        self.assertEqual(set(family_category.project(self.c).values()), {'review'})

    def test_shared_post_does_not_extend_answer_to_a_second_product(self):
        first = self.offer(photo_scope='shared', nsfw=True, nsfw_status='adult', nsfw_reason='18+')
        second = self.offer(name='Other', character='Other', model_family='Other', photo_scope='shared')
        self.assertEqual(family_category.project(self.c)[second['lot']], 'review')
        self.assertNotEqual(families.membership(self.c, first['key'])['family'],
                            families.membership(self.c, second['key'])['family'])

    def test_raw_model_signal_is_not_confirmed(self):
        item = self.offer(nsfw=True, nsfw_status='adult', nsfw_reason='Результат модели')
        self.assertEqual(family_category.project(self.c), {item['lot']: 'review'})

    def test_batch_rechecks_complete_attributed_gallery(self):
        item = self.offer(photo_scope='shared')
        rid = nsfw_policy.remember_review(self.c, item)
        row = storage.get(self.c, nsfw_policy.REVIEW_KIND, rid)
        assigned = self.files[:3]
        storage.remember(self.c, 'photo-assignment:' + item['lot'], ['/api/media/' + n for n in assigned])
        identities = nsfw_shadow.source_identities(self.c)
        inputs = nsfw_shadow.source_identities(self.c, include_non_sale=True)
        sources = nsfw_shadow.source_items(self.c)
        cycle, evidence, media, revision = nsfw_shadow.current_revision(
            self.c, row, self.folder, identities, inputs, sources)
        head = dict(model='clip-per-frame-gallery@fixture', score=.1, frame_logits=dict.fromkeys(assigned[:2], -2))
        proposal = dict(key=row['key'], decision='excluded', cycle=cycle, evidence=evidence, media=media,
                        input=revision, source_signatures=[nsfw_policy.model_signature(self.c, row['item'])],
                        forecasts=[head])

        def eligible():
            return batch_review.stable_category(self.c, row, proposal, self.folder, identities, inputs, sources)

        self.assertFalse(eligible())
        head.update(id=rid, cycle=cycle, evidence=evidence, media=media, input=revision, familiar=False)
        self.assertEqual(nsfw_shadow.record_predictions(self.c, [head], self.folder), 0)
        head['frame_logits'][assigned[2]] = 1
        self.assertFalse(eligible())
        head['frame_logits'][assigned[2]] = -2
        self.assertTrue(eligible())
        self.assertEqual(nsfw_shadow.record_predictions(self.c, [head], self.folder), 1)
        head['frame_logits'][self.files[3]] = -2
        self.assertFalse(eligible())

    def test_visual_scores_require_every_embedding(self):
        rows = [dict(files=self.files[:3]), dict(files=self.files[:2]), dict(files=[])]
        vectors = dict.fromkeys(self.files[:2], object())
        self.assertEqual(nsfw_visual_learning._complete_galleries(rows, vectors), [rows[1]])
        vectors[self.files[2]] = object()
        self.assertEqual(nsfw_visual_learning._complete_galleries(rows, vectors), rows[:2])

    def test_visual_heads_skip_incomplete_input_before_scoring(self):
        from types import ModuleType
        from nsfw_gallery_learning import POOLING
        modules = {name: ModuleType(name) for name in ('numpy', 'scipy.special', 'sklearn.feature_extraction.text')}
        modules['scipy.special'].expit = None
        modules['sklearn.feature_extraction.text'].TfidfVectorizer = None
        row = dict(id=1, label='pending', files=self.files[:3])
        models = [dict(encoder='clip', pooling=POOLING), dict(encoder='clip', pooling='mean')]
        with patch.dict('sys.modules', modules):
            result = nsfw_visual_learning.score_rows(
                [row], models, lambda model: self.fail('Incomplete gallery was scored'),
                lambda encoder: dict.fromkeys(self.files[:2], object()))
        self.assertEqual(result, [])

    def test_independent_views_and_legacy_predictions(self):
        head = dict(model='clip-per-frame-gallery@fixture', score=.8)
        self.assertFalse(nsfw_shadow.frame_guard(self.folder, [head], 'adult'))
        copy = self.photo('red', 'JPEG')
        head['frame_logits'] = {self.files[0]: 3, copy: 2, self.files[1]: -1}
        self.assertEqual(nsfw_shadow.frame_evidence(self.folder, [head]),
                         dict(views=2, signals=[self.files[0]]))
        for decision in ('adult', 'excluded'):
            self.assertFalse(nsfw_shadow.frame_guard(self.folder, [head], decision))
        head['frame_logits'][self.files[1]] = 1
        self.assertTrue(nsfw_shadow.frame_guard(self.folder, [head], 'adult'))
        self.assertFalse(nsfw_shadow.frame_guard(self.folder, [head], 'adult', self.files))
        scores = {x: dict(score=.6) for x in ('clip', 'dino', 'fusion', 'gallery', 'text')}
        scores['clip']['score'] = .39
        self.assertIsNone(batch_review.calibrated_proposal(scores, set(scores) - {'text'}))
        albums.mark_promotional(self.folder, self.files[1], 'Реклама')
        self.assertFalse(nsfw_shadow.frame_guard(self.folder, [head], 'adult'))


class SavedAnswerTests(TestCase):
    def setUp(self):
        self.env = env = CategoryTests()
        self.addCleanup(env.doCleanups)
        env.setUp()
        self.c = c = env.c
        source = 'https://t.me/testshop'
        shop_id = storage.save(c, 'shops', dict(name='Shop', sources=[dict(url=source, role='Все данные')]))
        self.item = env.offer(photo_scope='shared', source_url=source, shop_id=shop_id, vendor='SHOP',
                              production='official')
        self.rid = nsfw_policy.remember_review(c, dict(self.item, vendor='Shop', shop_id=None,
                                                   evidence='Цена 1 000 рублей'))
        self.row = storage.get(c, nsfw_policy.REVIEW_KIND, self.rid)
        self.family = families.membership(c, self.item['key'])['family']
        self.key = 'nsfw:feedback:' + self.row['key']
        self.spec = dict(id='N-current', kind='nsfw', review_id=self.rid, review_key=self.row['key'],
                         cycle=queue.nsfw_revision(c, self.row), evidence_revision=queue.nsfw_evidence(self.row),
                         media_revision=queue.category_media(c, self.row, env.folder)[2],
                         reason=self.item['nsfw_reason'], keys=[])
        old = dict(self.spec, id='N-old', superseded=True, reason='Старая причина', evidence_revision='old')
        self.specs = {spec['id']: spec for spec in (old, self.spec)}
        c.execute('''CREATE TABLE duplicate_review_answers(case_id TEXT PRIMARY KEY,keys_json TEXT,
                    decision TEXT,note TEXT,status TEXT,detail TEXT,updated TEXT)''')
        c.execute('CREATE TABLE duplicate_review_derived(case_id TEXT)')
        c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                  ('N-old', '[]', 'uncertain', '', 'review', 'Сохранено', now()))
        self.saved = now()
        c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                  ('N-current', '[]', 'excluded', 'Обычная', 'review', category_recheck.BLOCKED, self.saved))
        self.assignment = 'photo-assignment:' + self.item['lot']

    def assign(self):
        storage.remember(self.c, self.assignment, ['/api/media/' + name for name in self.env.files[:3]])

    def retry(self, **kwargs):
        return category_recheck.retry(self.c, self.specs, **kwargs).get('N-current')

    def test_recheck_on_current_attribution_is_idempotent(self):
        self.assertEqual(self.retry()[0], 'review')
        self.assertFalse(storage.meta(self.c, self.key))
        self.assign()
        with patch('reposts.on_decision', side_effect=AssertionError), patch('storage.transfer', side_effect=AssertionError):
            self.assertEqual(self.retry()[0], 'applied')
        self.assertEqual(family_category.project(self.c), {self.item['lot']: 'excluded'})
        feedback = storage.meta(self.c, self.key)
        self.assertEqual(feedback['at'], self.saved)
        self.assertEqual(feedback['catalog_snapshot'][0]['files'], sorted(self.env.files[:3]))
        self.assertEqual(storage.get(self.c, nsfw_policy.REVIEW_KIND, self.rid)['state'], 'excluded')
        self.assertEqual(self.c.execute('SELECT count(*) FROM notices').fetchone()[0], 0)
        self.assertEqual(self.c.execute('SELECT count(*) FROM duplicate_review_answers').fetchone()[0], 2)
        changes = self.c.total_changes
        self.assertIsNone(self.retry())
        self.assertEqual(changes, self.c.total_changes)
        storage.remember(self.c, self.assignment, [])
        self.assertEqual(family_category.project(self.c), {self.item['lot']: 'review'})

    def test_blocked_and_stale_answers_keep_their_original_decision(self):
        self.assign()
        self.assertIsNone(self.retry(reserved_reviews={self.rid}))
        self.assertIsNone(self.retry(reserved_cases={'N-current'}))
        for prefix in ('nsfw:veto:', 'nsfw:conflict:', 'nsfw:feedback:'):
            key = prefix + self.row['key']
            storage.remember(self.c, key, {'decision': 'adult'})
            self.assertEqual(self.retry()[0], 'review')
            self.assertEqual(storage.meta(self.c, key), {'decision': 'adult'})
            self.c.execute('DELETE FROM metadata WHERE key=?', (key,))
        self.spec['evidence_revision'] = 'revised'
        self.assertIn('Изменились сведения', self.retry()[1])
        self.assertFalse(storage.meta(self.c, self.key))
        self.assertEqual(storage.get(self.c, nsfw_policy.REVIEW_KIND, self.rid)['state'], 'pending')

    def test_new_variant_and_changed_media_block_replay(self):
        self.assign()
        self.spec['media_revision'] = 'changed'
        self.assertIn('набор фотографий', self.retry()[1])
        self.assertFalse(storage.meta(self.c, self.key))

    def test_new_variant_blocks_replay(self):
        self.assign()
        added = self.env.offer('DLC', url='https://t.me/testshop/2')
        self.c.execute('UPDATE family_members SET family=? WHERE edition=?', (self.family, added['key']))
        self.assertIn('состав комплектаций', self.retry()[1])
        self.assertFalse(storage.meta(self.c, self.key))

    def test_ambiguous_or_different_shop_blocks_replay(self):
        self.assign()
        other_id = storage.save(self.c, 'shops', dict(name='Other', sources=[
            dict(url=self.item['source_url'], role='Все данные')]))
        self.assertIn('продавец', self.retry()[1])
        self.c.execute("DELETE FROM records WHERE kind='shops' AND id=?", (other_id,))
        item = dict(self.row['item'], shop_id=other_id)
        storage.save(self.c, nsfw_policy.REVIEW_KIND, dict(self.row, item=item, items=[item]))
        self.assertIn('продавец', self.retry()[1])
        self.assertFalse(storage.meta(self.c, self.key))

    def test_unsupported_archive_does_not_inherit_the_answer(self):
        self.assign()
        archived = self.env.offer(url='https://t.me/another/2', vendor='Other', price=None, status='archive',
                                  nsfw_status='', nsfw_reason='', source_fingerprint='archive')
        self.c.execute('UPDATE family_members SET family=?,variant=? WHERE edition=?',
                       (self.family, families.membership(self.c, self.item['key'])['variant'], archived['key']))
        self.assertEqual(self.retry()[0], 'applied')
        self.assertEqual(family_category.project(self.c, active_only=True),
                         {self.item['lot']: 'excluded', archived['lot']: 'review'})
        self.assertEqual(family_category.project(self.c)[archived['lot']], 'review')
        self.assertEqual(nsfw_policy.apply_feedback(self.c, archived)['nsfw_status'], '')
        self.assertEqual(nsfw_policy.apply_feedback(self.c, self.item)['nsfw_status'], 'excluded')

    def test_changed_terms_or_age_block_replay(self):
        self.assign()
        for fields in (dict(price=900), dict(deposit=100), dict(evidence='Персонажу 16 лет')):
            self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                           (storage.dump(dict(self.item, **fields)), self.item['lot']))
            self.assertEqual(self.retry()[0], 'review')
            self.assertFalse(storage.meta(self.c, self.key))

    def test_altered_production_and_catalogue_codes_block_replay(self):
        self.assign()
        for fields in (dict(production='replica'), dict(evidence='JAN 4901234567894'),
                       dict(evidence='Артикул 12345')):
            self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                           (storage.dump(dict(self.item, **fields)), self.item['lot']))
            self.assertEqual(self.retry()[0], 'review')
            self.assertFalse(storage.meta(self.c, self.key))

    def test_ambiguous_source_even_with_equal_shop_ids(self):
        self.assign()
        storage.save(self.c, 'shops', dict(name='Other', sources=[
            dict(url=self.item['source_url'], role='Все данные')]))
        for shop_id in (self.item['shop_id'], None):
            item = dict(self.row['item'], shop_id=shop_id)
            storage.save(self.c, nsfw_policy.REVIEW_KIND, dict(self.row, item=item, items=[item]))
            self.c.execute('UPDATE listings SET value=? WHERE lot=?',
                           (storage.dump(dict(self.item, shop_id=shop_id)), self.item['lot']))
            self.assertIn('продавец', self.retry()[1])
            self.assertFalse(storage.meta(self.c, self.key))
