import os
import tempfile
import unittest
from unittest.mock import patch

import photo_key


class KeyTests(unittest.TestCase):
    def test_rejects_non_project_values(self):
        for prefix in ('sk-admin-', 'sk-', '', 'sk-proj- '):
            with self.assertRaises(ValueError):
                photo_key.validate(prefix + 'x' * 50)

    @unittest.skipUnless(os.name == 'nt', 'Windows user vault')
    def test_roundtrip_and_invalid_replacement(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, LOCALAPPDATA=temp):
            fake = 'sk-proj-' + 'x' * 36
            photo_key.save(fake)
            self.assertNotIn(fake.encode(), photo_key.location().read_bytes())
            self.assertEqual(photo_key.read(), fake)
            with self.assertRaises(ValueError):
                photo_key.save('wrong')
            self.assertEqual(photo_key.read(), fake)
            photo_key.location().write_bytes(b'broken')
            with self.assertRaises(OSError):
                photo_key.read()
