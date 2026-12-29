"""Library reads must preserve the full offer view without per-offer SQL or file probes."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import albums
import families
import family_category
from domain import Item
import storage as s


class LibrarySpeedTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / 'library.sqlite'
        s.setup(self.path)

    def offer(self, number):
        return Item(name=f'Figure {number}', url=f'https://example.org/{number}',
                    price=1000, status='stock', evidence='Seller quote').normalized()

    def test_many_offers_use_bounded_sql_and_preserve_history(self):
        with s.db(self.path) as c:
            for number in range(120):
                s.store_item(c, self.offer(number))
            item = self.offer(3)
            for price in range(1001, 1013):
                s.store_item(c, dict(item, price=price))
            expected = s.history(c, item['lot'])
        with s.db(self.path, read_only=True) as c:
            queries = []
            c.set_trace_callback(queries.append)
            library = s.library(c)
            self.assertEqual(len(library), 120)
            self.assertLess(len(queries), 30)
            offer = next(g['offers'][0] for g in library if g['key'] == item['key'])
            self.assertEqual(offer['history'], expected[:10])
            self.assertEqual(offer['history_count'], len(expected))
            self.assertEqual(s.library(c, family_ids={offer['family_id']}), [
                g for g in library if g['key'] == item['key']
            ])

    def test_sidecars_are_read_in_bulk_and_changes_visible_on_next_read(self):
        folder = self.folder / 'media' / '.fingerprints'
        folder.mkdir(parents=True)
        names = [f'{n:064x}.jpg' for n in range(120)]
        for name in names:
            (folder / (name + '.json')).write_text(json.dumps([100, 'ff']), encoding='utf-8')
        item = self.offer(0)
        with s.db(self.path) as c:
            s.store_item(c, item)
            albums.attach(c, item['lot'], names)

        def read():
            with s.db(self.path, read_only=True) as c:
                return s.library(c)[0]['offers'][0]['photo_fingerprints']

        with patch.object(Path, 'is_file', autospec=True, side_effect=Path.is_file) as probe:
            self.assertEqual(len(read()), 120)
            self.assertLess(probe.call_count, 10)
        sidecar = folder / (names[0] + '.json')
        sidecar.write_text(json.dumps([101, 'abcd']), encoding='utf-8')
        (folder / (names[1] + '.json')).unlink()
        fingerprints = read()
        self.assertEqual(fingerprints['/api/media/' + names[0]], [101, 'abcd'])
        self.assertNotIn('/api/media/' + names[1], fingerprints)

    def test_detail_comparison_keeps_pixel_and_total_limits(self):
        base = bytes(64 * 64 * 3)
        self.assertTrue(albums._same_details(base, bytes([3]) * len(base)))
        self.assertFalse(albums._same_details(base, bytes([4]) * len(base)))
        self.assertTrue(albums._same_details(base, bytes([22]) + base[1:]))
        self.assertFalse(albums._same_details(base, bytes([23]) + base[1:]))

    def test_scoped_category_still_requires_valid_original_and_complete_source(self):
        from io import BytesIO
        from PIL import Image

        stream = BytesIO()
        Image.new('RGB', (40, 60), 'blue').save(stream, format='PNG')
        name = albums.cache(self.folder, stream.getvalue())
        item = dict(self.offer(1), url='https://t.me/test_shop/11')
        with s.db(self.path) as c:
            s.store_item(c, item)
            albums.attach(c, item['lot'], [name])
            family = families.membership(c, item['key'])['family']
            s.remember(c, 'family-category-owner:' + family,
                       dict(category='excluded', source='family-review',
                            catalog_snapshot=family_category.snapshot(c, family),
                            **family_category.catalog_evidence(c, family)))

            def status():
                offer = s.library(c, family_ids={family})[0]['offers'][0]
                return offer.get('family_nsfw_status')

            self.assertEqual(status(), 'excluded')
            path = self.folder / 'media' / name
            path.write_bytes(b'corrupt')
            self.assertIsNone(status())
            path.write_bytes(stream.getvalue())
            self.assertEqual(status(), 'excluded')
            other = dict(self.offer(2), url=item['url'])
            s.store_item(c, other)
            self.assertIsNone(status())
