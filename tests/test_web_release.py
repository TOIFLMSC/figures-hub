"""No installed listener, owner account or release store required."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO
import json

import web_release as package


class ReleaseTests(unittest.TestCase):
    def test_project_inventory_includes_repost_dependencies(self):
        files = package.source(Path(__file__).resolve().parents[1])
        for name in ("reposts.py", "review_priority.py", "forum_inbox.py"):
            self.assertIn(name, files.keys())

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "releases"
        self.store.mkdir()
        entries = ["docs/fh-web.Caddyfile", "fh_web/serve_local.py", "fh_web/web/access.js",
                   "fh_web/web/hub.js", "static/index.html"]
        for name in entries:
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"figures.example.invalid")
        (self.root / "docs/fh-release-files.txt").write_text("\n".join(entries))
        (self.root / "private.sqlite").write_bytes(b"excluded")

    def build(self):
        files = package.source(self.root)
        sha = package.digest(package.manifest(files))
        package.stage(self.root, self.store, files, sha)
        return sha

    def test_new_source_and_rollback(self):
        old = self.build()
        (self.root / "static/index.html").write_bytes(b"second")
        with self.assertRaises(ValueError):
            package.stage(self.root, self.store, package.source(self.root), old)
        new = self.build()
        self.assertNotEqual(old, new)
        self.assertEqual(new, self.build())
        current = package.verify(self.root, self.store, new)
        self.assertNotIn("private.sqlite", current)
        self.assertEqual(current["static/index.html"], b"second")
        self.assertEqual(current[package.ROUTE], b"anime-figures.toinex.com")
        self.assertNotEqual(package.verify(self.root, self.store, old), current)

    def test_tamper_and_changed_route(self):
        key = self.build()
        with self.assertRaises(ValueError):
            package.verify(self.root, self.store, key[:16] + "b" * 48)
        extra = self.store / key[:16] / "unexpected"
        extra.write_bytes(b"extra")
        with self.assertRaises(ValueError):
            self.build()
        extra.unlink()
        (self.store / key[:16] / package.ROUTE).write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "changed release files"):
            package.verify(self.root, self.store, key)

    def command(self, *args):
        output = StringIO()
        with patch.object(package, "ROOT", self.root), patch.object(package, "RELEASES", self.store), \
                patch("sys.argv", ["web_release.py", *args]), redirect_stdout(output):
            package.main()
        return json.loads(output.getvalue())

    def test_proxy_upgrade_and_rollback_use_packaged_templates(self):
        old = self.build()
        template = self.root / "docs/fh-web.Caddyfile"
        template.write_bytes(b"figures.example.invalid\n# revised proxy rules\n")
        preview = self.command("--base", old)
        self.assertEqual(preview["changed"], [package.ROUTE, "docs/fh-web.Caddyfile"])
        new = preview["sha256"]
        self.assertNotEqual(old, new)
        self.assertTrue(self.command("--base", old, "--stage", new)["verified"])
        self.assertTrue(self.command("--verify", new, "--check-source")["verified"])
        with self.assertRaisesRegex(ValueError, "Source mismatch: Caddyfile.figures"):
            self.command("--verify", old, "--check-source")
        template.unlink()
        rollback = self.command("--verify", old)
        self.assertTrue(rollback["verified"])
        self.assertNotEqual(rollback["fragmentSHA256"], preview["fragmentSHA256"])

    def test_mismatched_fragment_rejected_even_with_fresh_manifest(self):
        files = package.source(self.root)
        files[package.ROUTE] = b"another.example.invalid"
        sha = package.digest(package.manifest(files))
        with self.assertRaisesRegex(ValueError, "packaged site template"):
            package.stage(self.root, self.store, files, sha)
        self.assertFalse((self.store / sha[:16]).exists())

    def test_missing_inventory_or_unsafe_file(self):
        (self.root / "static/new.js").write_bytes(b"")
        with self.assertRaises(ValueError):
            self.build()
        with (self.root / "docs/fh-release-files.txt").open("a") as file:
            file.write("\nstatic/new.js\n../outside")
        with self.assertRaises(ValueError):
            self.build()
