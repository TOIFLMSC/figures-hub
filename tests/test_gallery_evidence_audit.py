from hashlib import sha256
from io import BytesIO
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image, ImageDraw

import albums
from domain import Item
import gallery_evidence_audit as audit
import nsfw_policy
import nsfw_shadow
import storage


class GalleryAuditTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / 'personal.sqlite'
        self.media = self.root / 'originals'
        (self.media / 'media').mkdir(parents=True)
        storage.setup(self.db)

    def photo(self, image, kind='PNG'):
        data = BytesIO()
        image.save(data, kind, quality=85)
        return albums.cache(self.media, data.getvalue())

    def picture(self, seed):
        randomizer = random.Random(seed)
        tile = Image.frombytes('RGB', (32, 32), randomizer.randbytes(32 * 32 * 3))
        return tile.resize((256, 256), Image.Resampling.BICUBIC)

    def offer(self, shop, files, *, character='Alice', family='release', variant='standard',
              scope='shared', selected=(), **fields):
        data = dict(name=character + ' Standard', character=character, franchise='Story',
                    maker='Studio', scale='1/6', model_family=character, variant='Standard',
                    url=f'https://t.me/shop{shop}/45', vendor=f'Shop {shop}', shop_id=shop,
                    source_fingerprint=f'fp{shop}', source_photo_count=len(files), photo_scope=scope,
                    status='preorder', currency='RUB', price=2000, date='2026-01-01')
        item = Item(**(data | fields)).normalized()
        with storage.db(self.db) as c:
            storage.store_item(c, item)
            c.execute('UPDATE family_members SET family=?,variant=? WHERE edition=?',
                      (family, variant, item['key']))
            albums.attach(c, item['lot'], files)
            if selected:
                storage.remember(c, 'photo-assignment:' + item['lot'], ['/api/media/' + f for f in selected])
            review_item = {k: v for k, v in item.items() if k != 'lot'}
            ident = storage.save(c, 'nsfw_reviews', dict(item=review_item, key=nsfw_policy.identity(item),
                                                          state='adult'))
        return ident, item

    def run_audit(self, ids, **options):
        return audit.audit(self.root, ids, media_root=self.media, **options)

    def source(self, ident, **options):
        return self.run_audit([ident], **options)['cases'][0]['sources'][0]

    def test_exact_proposal_uses_different_shop_and_never_mutates_originals(self):
        image = self.photo(self.picture(1))
        ident, target = self.offer(1, [image])
        self.offer(2, [image], scope='')
        before = {p: sha256(p.read_bytes()).digest() for p in self.root.rglob('*') if p.is_file()}
        source = self.source(ident)
        self.assertEqual(source['target']['lot'], target['lot'])
        self.assertEqual(source['proposed'], [image])
        self.assertEqual(source['individual_training_candidates'], [])
        self.assertEqual(source['frames'][0]['references'][0]['source']['shop'], 2)
        self.assertEqual(before, {p: sha256(p.read_bytes()).digest() for p in self.root.rglob('*') if p.is_file()})

    def test_similar_images_are_only_review_candidates(self):
        original = self.picture(1)
        overlay = original.copy()
        ImageDraw.Draw(overlay).text((180, 230), 'SHOP', fill='white')
        covered = original.copy()
        ImageDraw.Draw(covered).rectangle((85, 115, 168, 140), fill='black')
        variations = [self.photo(original, 'JPEG'), self.photo(overlay), self.photo(covered),
                      self.photo(original.crop((32, 32, 224, 224)))]
        ident, _ = self.offer(1, variations)
        self.offer(2, [self.photo(original)], scope='')
        source = self.source(ident)
        self.assertEqual(source['proposed'], [])
        self.assertEqual(source['individual_training_candidates'], [])
        self.assertEqual({f['file'] for f in source['frames'] if f['status'] == 'similar_requires_review'},
                         set(variations))

    def test_foreign_character_and_conflicting_option_block_even_identical_files(self):
        name = self.photo(self.picture(1))
        ident, _ = self.offer(1, [name])
        self.offer(2, [name], scope='')
        self.offer(3, [name], character='Bob', variant='other', scope='')
        source = self.source(ident)
        self.assertEqual(source['frames'][0]['status'], 'conflicting_assignment')
        self.assertEqual(source['proposed'], [])
        self.assertEqual(len(source['frames'][0]['references']), 2)

    def test_same_shop_repost_and_unconfirmed_variant_do_not_supply_proof(self):
        frame = self.photo(self.picture(1))
        ident, _ = self.offer(1, [frame])
        self.offer(2, [frame], scope='', vendor='Shop 1')
        self.assertEqual(self.source(ident)['proposed'], [])
        self.offer(3, [frame], scope='', source_fingerprint='fp1')
        self.assertEqual(self.source(ident)['proposed'], [])
        self.offer(4, [frame], scope='', name='Alice Deluxe', evidence='Артикул 12345')
        self.assertEqual(self.source(ident)['proposed'], [])

    def test_negative_owner_decision_and_contradictory_seller_article_block_transfer(self):
        frame = self.photo(self.picture(1))
        ident, target = self.offer(1, [frame], evidence='Артикул 12345')
        _, donor = self.offer(2, [frame], scope='', evidence='Артикул 12346')
        self.assertEqual(self.source(ident)['proposed'], [])
        with storage.db(self.db) as c:
            donor['evidence'] = 'Артикул 12345'
            c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(donor), donor['lot']))
            # These two offers can share an edition when only the seller differs.
            c.execute('UPDATE listings SET edition=? WHERE lot=?', ('donor', donor['lot']))
            c.execute('INSERT INTO family_members(edition,family,variant) VALUES (?,?,?)',
                      ('donor', 'release', 'standard'))
        self.assertEqual(self.source(ident)['proposed'], [frame])
        with storage.db(self.db) as c:
            c.execute('INSERT INTO duplicate_feedback(left_key,right_key,decision) VALUES (?,?,?)',
                      (*sorted([target['key'], 'donor']), 'distinct'))
        self.assertEqual(self.source(ident)['proposed'], [])

    def test_old_source_version_never_restores_a_cached_photo(self):
        frame = self.photo(self.picture(1))
        ident, target = self.offer(1, [frame])
        self.offer(2, [frame], scope='')
        with storage.db(self.db) as c:
            target['source_fingerprint'] = 'new'
            c.execute('UPDATE listings SET value=? WHERE lot=?', (storage.dump(target), target['lot']))
        source = self.source(ident)
        self.assertEqual(source['problem'], 'listing_missing')
        self.assertEqual(source['proposed'], [])

    def test_incomplete_shared_album_cannot_be_filled_from_its_neighbour(self):
        a, b = [self.photo(self.picture(seed)) for seed in range(2)]
        ident, _ = self.offer(1, [a], source_photo_count=2)
        self.offer(2, [a, b], scope='')
        source = self.source(ident)
        self.assertTrue(source['incomplete'])
        self.assertEqual(source['originals'], [a])
        self.assertEqual(source['proposed'], [])
        self.assertEqual(source['frames'][0]['status'], 'incomplete_gallery')
        self.assertEqual(self.run_audit([ident])['cases'][0]['result'], 'нет доказательств')

    def test_mixed_source_revisions_require_recovery_before_a_question(self):
        a, b = [self.photo(self.picture(seed)) for seed in range(2)]
        ident, _ = self.offer(1, [a, b])
        self.offer(1, [a, b], character='Bob', source_fingerprint='different')
        case = self.run_audit([ident])['cases'][0]
        self.assertEqual(case['sources'][0]['problem'], 'changed_source')
        self.assertEqual(case['result'], 'нет доказательств')
        self.assertEqual(case['diagnosis'], 'recovery_required')

    def test_two_characters_and_common_cover_have_disjoint_examples_after_shuffle(self):
        a, b = [[self.photo(self.picture(seed)) for seed in seeds] for seeds in (range(4), range(4, 8))]
        common = self.photo(self.picture(9))
        photos = [*a, *b, common]
        first, x = self.offer(1, photos, selected=a)
        second, y = self.offer(1, photos, selected=b, character='Bob', variant='other')
        with storage.db(self.db) as c:
            storage.remember(c, 'owner-family-presentation:release', dict(cover=common, title='Alice and Bob'))
        mapping = dict(groups=dict(K061=dict(reviews=[first, second], sources=[x['url']])))
        hidden = self.run_audit([first, second], mapping=mapping, without_assignments=['K061'])
        self.assertEqual([r['diagnosis'] for r in hidden['cases']], ['unknown_attribution'] * 2)
        self.assertTrue(all(not r['sources'][0]['assigned'] for r in hidden['cases']))
        result = self.run_audit([first, second], mapping=mapping)
        sources = [r['sources'][0] for r in result['focus']['K061']]
        self.assertEqual(result['counts'], {'уже подтверждено': 2})
        self.assertTrue(all(r['frame_counts']['assigned_elsewhere'] == 4 for r in result['cases']))
        self.assertTrue(all(not r['unresolved_sources'] for r in result['cases']))
        self.assertTrue(all(s['selection_confirmed'] for s in sources))
        self.assertEqual([s['individual_training_candidates'] for s in sources], [sorted(a), sorted(b)])
        self.assertEqual([s['common'] for s in sources], [[common], [common]])
        self.assertFalse(set(a) & set(b))
        with storage.db(self.db) as c:
            for item in (x, y):
                albums.attach(c, item['lot'], list(reversed(photos)))
        self.assertEqual(result, self.run_audit([first, second], mapping=mapping))

    def test_overlap_is_a_real_conflict_even_with_other_correctly_selected_frames(self):
        shared, a, b = [self.photo(self.picture(seed)) for seed in range(3)]
        first, _ = self.offer(1, [a, b, shared], selected=[a, shared])
        second, _ = self.offer(1, [a, b, shared], selected=[b, shared], character='Bob', variant='other')
        result = self.run_audit([first, second])
        self.assertEqual(result['counts'], {'требуется одно уточнение': 2})
        for row in result['cases']:
            source = row['sources'][0]
            self.assertEqual(row['frame_counts']['conflicting_assignment'], 1)
            self.assertFalse(source['selection_confirmed'])
            self.assertEqual(source['individual_training_candidates'], [])

    def test_stale_missing_and_advertising_files_never_reach_training(self):
        a, b, c = [self.photo(self.picture(seed)) for seed in range(3)]
        ident, item = self.offer(1, [a, b, c], selected=[a])
        albums.mark_promotional(self.media, c, 'poster')
        (self.media / 'media' / b).write_bytes(b'not the original')
        source = self.source(ident)
        self.assertEqual(source['originals'], sorted([a, b, c]))
        self.assertTrue(source['incomplete'])
        self.assertEqual(source['individual_training_candidates'], [])
        self.assertEqual({f['status'] for f in source['frames']}, {'assigned', 'missing_or_damaged', 'promotional'})
        with storage.db(self.db) as conn:
            storage.remember(conn, 'photo-assignment:' + item['lot'], ['/api/media/' + '0' * 64 + '.jpg'])
        self.assertEqual(self.source(ident)['problem'], 'conflicting_assignment')

    def test_missing_review_and_changed_identity_stay_in_cohort(self):
        ident, _ = self.offer(1, [self.photo(self.picture(1))])
        report = self.run_audit([999, dict(id=ident, key='old')])
        self.assertEqual([r['diagnosis'] for r in report['cases']], ['review_missing', 'changed_identity'])
        self.assertEqual(report['cohort_size'], 2)
        with self.assertRaises(ValueError):
            self.run_audit([ident, ident])

    def test_saved_predictions_require_full_revision_and_all_five_current_heads(self):
        file = self.photo(self.picture(1))
        ident, item = self.offer(1, [file], selected=[file])
        roster = ['text-a', 'visual-a', 'visual-b', 'visual-c', 'visual-d']
        def forecast():
            return self.run_audit([ident], roster=roster)['cases'][0]['forecast']['status']
        self.assertEqual(forecast(), 'not_run')
        with storage.db(self.db) as c:
            nsfw_shadow.setup(c)
            row = storage.get(c, 'nsfw_reviews', ident)
            cycle, evidence, media, revision = nsfw_shadow.current_revision(c, row, self.media)
            text = nsfw_shadow.text_revision(row)
            for model in roster:
                c.execute('INSERT INTO nsfw_shadow_predictions VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                          (ident, cycle, evidence, media, text if model.startswith('text-') else revision,
                           model, .5, 1, 'today', None, None))
        self.assertEqual(forecast(), 'uncertain')
        with storage.db(self.db) as c:
            c.execute('UPDATE nsfw_shadow_predictions SET score=.7')
        self.assertEqual(forecast(), 'threshold_passed')
        with storage.db(self.db) as c:
            storage.remember(c, 'photo-assignment:' + item['lot'], [])
        self.assertEqual(forecast(), 'stale')
