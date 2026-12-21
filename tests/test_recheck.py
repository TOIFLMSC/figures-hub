"""Offline checks for daily Telegram monitoring. No persisted user data."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import discovery
import storage as s
from domain import Settings
import telegram_bridge as tg


SOURCE = "https://t.me/test_shop"


def offer(number, price=900, **fields):
    return dict(name="Mira", url=f"{SOURCE}/{number}", price=price,
                fee=0, shipping=0, status="stock", **fields)


def post(number):
    return dict(url=f"{SOURCE}/{number}", text="Mira")


class RecheckTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "offline.sqlite"
        s.setup(self.path)
        self.q = dict(Settings(query="Mira", budget=1000).model_dump(), revision="one")
        with s.db(self.path) as c:
            self.q["id"] = s.save(c, "interests", self.q)
        self.recheck = self.enterContext(patch.object(tg, "recheck"))
        self.recheck.side_effect = lambda url, ids: ([post(i) for i in ids], [])

    def daily(self, source=SOURCE, query=None):
        return discovery.collect(self.path, query or self.q, [source], [], "daily", [])

    def test_cycle_ignores_seen_text_and_retries_failed_page(self):
        with s.db(self.path) as c:
            s.transfer(c, "interests", self.q, [offer(i) for i in range(1, 52)])
            for i in range(1, 52):
                s.remember(c, discovery.seen_key(self.q, post(i)), True)
        self.assertEqual(self.daily(), ([], {}, []))
        first = self.recheck.call_args.args[1]
        self.assertEqual(len(first), 50)
        handler = self.recheck.side_effect
        self.recheck.side_effect = tg.TelegramError("Временная ошибка")
        self.daily()
        failed = self.recheck.call_args.args[1]
        self.recheck.side_effect = handler
        self.assertEqual(self.daily(), ([], {}, []))
        self.assertEqual(self.recheck.call_args.args[1], failed)
        self.assertEqual(set(first + failed), set(range(1, 52)))
        self.daily()
        self.assertEqual(self.recheck.call_args.args[1], first)

    def test_return_to_budget_without_notifications_only_for_previously_matched_lot(self):
        with s.db(self.path) as c:
            s.transfer(c, "interests", self.q, [offer(1)])
            s.transfer(c, "interests", dict(self.q, id=2, budget=None), [offer(2, 1300)])
            s.transfer(c, "interests", self.q, [offer(1, 1100), offer(2, 1300)], live=True)
            self.assertFalse(c.execute("SELECT 1 FROM matches WHERE interest=?", (self.q["id"],)).fetchone())
        self.assertEqual(self.daily()[0], [post(1)])
        self.assertEqual(self.recheck.call_args.args[1], [1])
        self.assertFalse(self.daily(query=dict(self.q, revision="edited"))[0])
        self.assertEqual(self.recheck.call_count, 1)
        with s.db(self.path) as c:
            s.transfer(c, "interests", self.q, [offer(1)], live=True)
            self.assertEqual(c.execute("SELECT count(*) FROM matches WHERE interest=?",
                                      (self.q["id"],)).fetchone()[0], 1)

    def test_exact_post_source_and_multiple_lots(self):
        with s.db(self.path) as c:
            s.transfer(c, "interests", self.q, [offer(1), offer(2), offer(2, vendor="other")])
        self.assertEqual(self.daily(SOURCE + "/2")[0], [post(2)])
        self.recheck.assert_called_once_with(SOURCE + "/2", [2])

    def test_missing_over_budget_post_stays_hidden(self):
        with s.db(self.path) as c:
            s.transfer(c, "interests", self.q, [offer(7)])
            s.transfer(c, "interests", self.q, [offer(7, 1200)], live=True)
        self.recheck.side_effect = lambda url, ids: ([], ids)
        candidates, _, missing = self.daily(SOURCE + "/7")
        self.assertEqual(candidates, [])
        self.assertEqual(missing, [SOURCE + "/7"])
        with s.db(self.path) as c:
            discovery.mark_unavailable(c, self.q, missing)
            group, = s.library(c)
            self.assertEqual(group["matches"], [])
            self.assertEqual(group["offers"][0]["status"], "archive")
