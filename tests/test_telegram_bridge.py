"""Offline checks. Never open a live session or a network connection."""
import json
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import types
from telethon.errors import AuthKeyUnregisteredError, FloodWaitError

import telegram_bridge as tg


def msg(identifier, day=10, text="Kaede"):
    return SimpleNamespace(
        id=identifier, raw_text=text, date=datetime(2026, 10, day, tzinfo=UTC),
        grouped_id=6789012345678901234, photo=object(), noforwards=False,
    )


class ReadTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.session = Path(temp, "test.session")
        self.session.touch()
        self.enterContext(patch.dict(os.environ, {
            "TIRAZH_TG_SESSION": str(self.session),
            "TIRAZH_TG_API_ID": "1111", "TIRAZH_TG_API_HASH": "a" * 32,
        }, clear=True))
        self.enterContext(patch.object(tg, "_blocked_until", 0.0))
        self.enterContext(patch("asyncio.sleep", new_callable=AsyncMock))
        self.factory = self.enterContext(patch("telethon.TelegramClient", return_value=AsyncMock()))
        client = self.client = self.factory.return_value
        self.peer = types.Channel(id=7, title="Test", username="Gallery", photo=None, date=None)
        client.connect = AsyncMock()
        client.get_entity = AsyncMock(return_value=self.peer)
        client.get_messages = AsyncMock(return_value=msg(5))
        client.download_media = AsyncMock(return_value=b"JPEG")
        client.disconnect = AsyncMock()
        self.rows = [msg(8), msg(7), msg(6, day=9)]
        self.queries = []

        async def iterate(peer, **params):
            self.assertIs(peer, self.peer)
            self.queries.append(params)
            rows = self.rows
            if "filter" in params:
                self.assertIsInstance(params["filter"], types.InputMessagesFilterPinned)
                rows = [msg(7)]
            if params.get("reverse"):
                rows = [m for m in reversed(rows) if m.id > params["min_id"]]
            for message in rows[:params["limit"]]:
                yield message

        client.iter_messages = iterate

    def test_reader_disabled_without_file(self):
        self.assertTrue(tg.reader_enabled())
        self.session.unlink()
        self.assertFalse(tg.reader_enabled())
        with self.assertRaises(tg.TelegramError):
            tg.sample("@gallery")
        self.factory.assert_not_called()

    def test_only_public_channels(self):
        for url in ("", "me", "0", "https://t.me/private?start=foo", "https://t.me/+secret",
                    "t.me/c/123/42", "t.me/joinchat/abc", "t.me/gallery/42/more", "vk.ru/gallery"):
            with self.subTest(url=url), self.assertRaises(tg.TelegramError):
                tg.sample(url)
        self.factory.assert_not_called()
        self.client.get_entity.return_value = types.User(id=9, username="Gallery")
        with self.assertRaises(tg.TelegramError):
            tg.sample("@Gallery")
        self.assertFalse(self.queries)
        self.client.disconnect.assert_awaited_once()

    def test_never_login_or_create_account(self):
        self.client.side_effect = AuthKeyUnregisteredError(None)
        with self.assertRaises(tg.TelegramError):
            tg.sample("@Gallery")
        self.client.start.assert_not_called()
        self.client.sign_in.assert_not_called()
        self.client.get_entity.assert_not_called()
        self.client.disconnect.assert_awaited_once()

    def test_only_pinned_and_two_recent(self):
        result = tg.sample("https://t.me/s/GALLERY/")
        self.assertEqual([p["id"] for p in result], [7, 8])
        self.assertTrue(result[0]["pinned"])
        self.assertEqual([q["limit"] for q in self.queries], [1, 2])
        self.assertFalse(self.client.session.save_entities)
        self.assertFalse(self.factory.call_args.kwargs["receive_updates"])

    def test_empty_terms_never_read_channel(self):
        self.assertEqual([], tg.search("@gallery", ["", "   "], None))
        with self.assertRaises(tg.TelegramError):
            tg.search("@gallery", ["Kaede"], None, 0)
        self.factory.assert_not_called()

    def test_targeted_search_cutoff_and_duplicates(self):
        hits = tg.search("t.me/gallery", ["Kaede", " kaede ", "Каэдэ"], "2026-10-10")
        self.assertEqual(self.queries, [{"search": "kaede", "limit": 30},
                                       {"search": "каэдэ", "limit": 30}])
        self.assertEqual([x["id"] for x in hits], [8, 7])
        self.assertEqual(hits[0]["album"], "6789012345678901234")
        self.assertEqual(hits[0]["url"], "https://t.me/gallery/8")
        self.assertEqual(hits[0]["date"], "2026-10-10T00:00:00+00:00")
        self.client.download_media.assert_not_called()

    def test_date_input_includes_previous_utc_evening_in_moscow(self):
        self.rows = [msg(7), msg(6)]
        self.rows[0].date = datetime(2026, 10, 9, 21, tzinfo=UTC)
        self.rows[1].date = datetime(2026, 10, 9, 20, 59, tzinfo=UTC)
        hits = tg.search("@gallery", ["Kaede"], "2026-10-10")
        self.assertEqual([x["id"] for x in hits], [7])

    def test_search_page_combines_aliases_before_cursor_and_cutoff(self):
        by_term = {"abc": [13, 10, 8, 7, 5], "xyz": [13, 12, 8, 4]}

        async def iterate(peer, **params):
            self.queries.append(params)
            found = [i for i in by_term[params["search"]] if i < params.get("offset_id", 99)]
            for i in found[:params["limit"]]:
                row = msg(i, day=9 if i < 6 else 10)
                row.grouped_id = None
                yield row

        self.client.iter_messages = iterate
        cursor = None
        for expected, offset in [([13, 12], 12), ([10, 8], 8), ([7], None)]:
            hits, cursor, truncated = tg.search_page("@gallery", ["abc", "XYZ", "abc"],
                                                     "2026-10-10", 2, cursor)
            self.assertEqual([p["id"] for p in hits], expected)
            self.assertEqual(cursor, offset)
            self.assertEqual(truncated, offset is not None)
        self.assertEqual([q.get("offset_id") for q in self.queries], [None, None, 12, 12, 8, 8])
        self.assertEqual([q["limit"] for q in self.queries], [3] * 6)
        self.assertEqual(tg.asyncio.sleep.await_count, 5)
        self.client.get_messages.assert_not_called()

    def test_exact_page_and_album_scope(self):
        self.rows = [msg(42, text="Known caption")]
        self.rows[0].photo = None
        sibling = msg(41, text="Other album text")
        protected = msg(43)
        protected.noforwards = True
        unrelated = msg(40, text="Unrelated")
        unrelated.grouped_id = 3
        self.client.get_messages.return_value = [unrelated, sibling, protected, None]
        hits, cursor, truncated = tg.search_page("@gallery", ["caption"], None, 1)
        self.assertIsNone(cursor)
        self.assertFalse(truncated)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["text"], "Known caption")
        self.assertEqual(hits[0]["photo_ids"], [41])
        self.assertEqual(hits[0]["album_ids"], [41, 42, 43])
        self.assertNotIn("Unrelated", str(hits))
        self.assertNotIn("Other album text", str(hits))
        self.client.download_media.assert_not_called()
        ids = self.client.get_messages.await_args.kwargs["ids"]
        self.assertEqual(ids, sorted(set(range(33, 52)) - {42}))

    def test_paged_post_link_no_other_messages(self):
        hits, cursor, truncated = tg.search_page("t.me/gallery/5", ["Kaede"], None)
        self.assertEqual(hits[0]["album_ids"], [5])
        self.assertIsNone(cursor)
        self.assertFalse(truncated)
        self.client.get_messages.assert_awaited_once_with(self.peer, ids=5)
        self.assertFalse(self.queries)

    def test_many_albums_bound_follow_up_queries_and_resume(self):
        self.rows = [msg(i * 20) for i in range(16, 0, -1)]
        for row in self.rows:
            row.grouped_id = row.id + 999
        self.client.get_messages.return_value = []
        hits, cursor, truncated = tg.search_page("@gallery", ["Kaede"], None, 50)
        self.assertTrue(truncated)
        self.assertEqual((len(hits), cursor), (15, 40))
        sizes = [len(call.kwargs["ids"]) for call in self.client.get_messages.await_args_list]
        self.assertEqual(sizes, [100, 100, 70])
        hits, cursor, truncated = tg.search_page("@gallery", ["Kaede"], None, 50, cursor)
        self.assertEqual([p["id"] for p in hits], [20])
        self.assertFalse(truncated)
        self.assertIsNone(cursor)

    def test_page_and_recheck_input_guards(self):
        for cursor in (0, False, "3", -1, 2**31):
            with self.assertRaises(tg.TelegramError):
                tg.search_page("@gallery", ["Kaede"], None, cursor=cursor)
        self.assertEqual(tg.search_page("@gallery", ["  "], None), ([], None, False))
        self.assertEqual(tg.recheck("@gallery", []), ([], []))
        for ids in ([False], [0], [-1], [2**31], ["1"], list(range(1, 52))):
            with self.assertRaises(tg.TelegramError):
                tg.recheck("@gallery", ids)
        with self.assertRaises(tg.TelegramError):
            tg.recheck("t.me/gallery/5", [5, 6])
        self.factory.assert_not_called()

    def test_recheck_edited_missing_and_reordered(self):
        edited = msg(7, text="Price changed")
        edited.edit_date = datetime(2026, 10, 12, tzinfo=UTC)
        self.client.get_messages.return_value = [msg(8), None, edited]
        rows, missing = tg.recheck("@gallery", [7, 8, 7, 10])
        self.assertEqual([p["id"] for p in rows], [7, 8])
        self.assertEqual(rows[0]["edited"], "2026-10-12T00:00:00+00:00")
        self.assertEqual(rows[0]["text"], "Price changed")
        self.assertEqual(rows[0]["album_ids"], [7, 8])
        self.assertIsNone(rows[1]["edited"])
        self.assertEqual(missing, [10])
        self.assertFalse(self.queries)
        self.client.get_messages.assert_awaited_once_with(self.peer, ids=[7, 8, 10])

    def test_recheck_partial_results_are_errors_not_deletions(self):
        for results in ([msg(7)], [msg(8), msg(8)], [msg(7), msg(9)]):
            self.client.get_messages.return_value = results
            with self.assertRaises(tg.TelegramError):
                tg.recheck("@gallery", [7, 8])

    def test_link_to_post_never_widens_scope(self):
        source = "https://t.me/gallery/5"
        self.assertEqual(tg.poll(source, None), ([], 5))
        self.assertEqual(tg.sample(source)[0]["id"], 5)
        self.assertEqual(tg.search(source, ["Mira"], None), [])
        self.assertEqual(tg.search(source, ["Kaede"], None)[0]["id"], 5)
        with self.assertRaises(tg.TelegramError):
            tg.photo(source, 9)
        self.assertEqual(self.queries, [])

    def test_poll_does_not_scan_history_and_advances_in_order(self):
        self.assertEqual(tg.poll("@gallery", None), ([], 8))
        self.assertEqual(self.queries, [{"limit": 1}])
        self.rows[:0] = [msg(21), msg(17), msg(13)]
        batch, cursor = tg.poll("@gallery", 8, 2)
        self.assertEqual([p["id"] for p in batch], [13, 17])
        self.assertEqual(cursor, 17)
        batch, cursor = tg.poll("@gallery", cursor, 2)
        self.assertEqual([p["id"] for p in batch], [21])
        self.assertEqual(tg.poll("@gallery", cursor), ([], 21))

    def test_acknowledge_only_the_committed_ids_in_one_channel(self):
        self.client.send_read_acknowledge = AsyncMock(return_value=True)
        self.client.side_effect = [None, SimpleNamespace(dialogs=[
            SimpleNamespace(peer=types.PeerChannel(7), read_inbox_max_id=17, unread_count=2)
        ])]
        self.assertEqual(tg.acknowledge("@gallery", 17, 7), dict(through=17, unread=2, peer=7))
        self.client.side_effect = None
        self.client.send_read_acknowledge.assert_awaited_once_with(self.peer, max_id=17)
        self.client.send_read_acknowledge.reset_mock()
        for url, cursor, channel in [("@gallery",0,7), ("@gallery",True,7),
                                     ("t.me/gallery/12",12,7), ("@gallery",17,9)]:
            with self.assertRaises(tg.TelegramError):
                tg.acknowledge(url, cursor, channel)
        self.client.send_read_acknowledge.assert_not_awaited()

    def test_no_protected_photo(self):
        self.peer.noforwards = True
        self.assertIsNone(tg.photo("@gallery", 5))
        self.client.download_media.assert_not_called()
        self.peer.noforwards = False
        self.assertEqual(tg.photo("@gallery", 5), b"JPEG")
        self.assertIs(self.client.download_media.await_args.kwargs["file"], bytes)

    def test_flood_wait_blocks_following_reads(self):
        self.client.get_entity.side_effect = FloodWaitError(request=None, capture=60)
        for _ in range(2):
            with self.assertRaises(tg.TelegramError) as exc:
                tg.sample("@Gallery")
            self.assertGreater(exc.exception.retry_after, 0)
        self.factory.assert_called_once()

    def test_redact_client_errors(self):
        self.client.connect.side_effect = OSError(str(self.session))
        with self.assertRaises(tg.TelegramError) as exc:
            tg.sample("@Gallery")
        self.assertNotIn(str(self.session), str(exc.exception))


class BotTests(unittest.TestCase):
    def setUp(self):
        self.token = "123456:" + "z" * 32
        self.enterContext(patch.dict(os.environ, {
            "TIRAZH_BOT_TOKEN": self.token, "TIRAZH_CHAT_ID": "-100234567890"
        }, clear=True))
        self.https = self.enterContext(patch("http.client.HTTPSConnection"))
        self.conn = self.https.return_value
        self.reply = self.conn.getresponse.return_value
        self.reply.status = 200
        self.reply.read.return_value = b'{"ok":true,"result":{"message_id":71}}'

    def test_only_fixed_recipient(self):
        self.assertTrue(tg.bot_enabled())
        self.assertEqual(tg.send("Объявление"), 71)
        self.https.assert_called_once_with("api.telegram.org", timeout=20)
        method, path, body, headers = self.conn.request.call_args.args
        self.assertTrue(path.endswith("/sendMessage"))
        self.assertEqual(json.loads(body)["chat_id"], "-100234567890")
        self.assertEqual(method, "POST")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.conn.close.assert_called_once()

    def test_album_all_frames_in_order_once(self):
        from email.parser import BytesParser
        from email.policy import default
        self.reply.read.return_value=b'{"ok":true,"result":[{"message_id":51},{"message_id":52}]}'
        text="Карточка "*180+"\nhttps://t.me/shop/18"
        self.assertEqual(tg.send(text,[b'photo1',b'photo2',b'photo1']),51)
        _, path, body, headers=self.conn.request.call_args.args
        self.assertTrue(path.endswith('/sendMediaGroup'))
        decoded=BytesParser(policy=default).parsebytes(
            ('Content-Type: '+headers['Content-Type']+'\r\n\r\n').encode()+body)
        fields={p.get_param('name',header='content-disposition'):p.get_payload(decode=True)
                for p in decoded.iter_parts()}
        self.assertEqual(fields['chat_id'],b'-100234567890')
        entries=json.loads(fields['media'])
        self.assertLessEqual(len(entries[0]['caption']),1024)
        self.assertTrue(entries[0]['caption'].endswith('https://t.me/shop/18'))
        self.assertNotIn('caption',entries[1])
        self.assertEqual([fields[x['media'].removeprefix('attach://')] for x in entries],[b'photo1',b'photo2'])
        self.conn.request.assert_called_once()

    def test_photo_count_boundaries_and_partial_send(self):
        with patch.object(tg,'_request',return_value=11) as send:
            for n,groups in [(0,[1]),(1,[1]),(2,[2]),(10,[10]),(11,[9,2]),(21,[10,9,2])]:
                send.reset_mock()
                tg.send('Figure',[bytes([i]) for i in range(n)])
                self.assertEqual([x.args[4] if len(x.args)>4 else 1 for x in send.call_args_list],groups)
                self.assertEqual(send.call_args_list[0].args[1],
                                 'sendMediaGroup' if n>1 else 'sendPhoto' if n else 'sendMessage')
                if n>10:
                    self.assertIn(b'disable_notification',send.call_args_list[-1].args[2])
                    self.assertNotIn(b'caption',send.call_args_list[-1].args[2])
            send.reset_mock()
            send.side_effect=[1,tg.TelegramError('stop')]
            with self.assertRaises(tg.TelegramError) as exc:
                tg.send('Figure',[bytes([i]) for i in range(12)])
            self.assertTrue(exc.exception.uncertain)
            self.assertEqual(send.call_count,2)

    def test_photo_url_and_bytes(self):
        tg.send("Test", "https://example.org/kit.jpg")
        _, path, body, _ = self.conn.request.call_args.args
        self.assertTrue(path.endswith("/sendPhoto"))
        self.assertEqual(json.loads(body)["caption"], "Test")
        tg.send("Test", b"jpeg-file")
        _, path, body, headers = self.conn.request.call_args.args
        self.assertTrue(path.endswith("/sendPhoto"))
        self.assertIn(b"jpeg-file", body)
        self.assertIn(b"-100234567890", body)
        self.assertIn("multipart/form-data", headers["Content-Type"])
        tg.send("Test", [b"\x89PNG\r\n"])
        body = self.conn.request.call_args.args[2]
        self.assertIn(b'filename="photo.png"', body)
        self.assertIn(b"Content-Type: image/png", body)

    def test_reject_invalid_configuration_and_image(self):
        for bad in ["file:///C:/secret", "http://example.org/image"]:
            with self.assertRaises(tg.TelegramError):
                tg.send("Test", bad)
        del os.environ["TIRAZH_CHAT_ID"]
        self.assertFalse(tg.bot_enabled())
        with self.assertRaises(tg.TelegramError):
            tg.send("Oops")
        self.https.assert_not_called()

    def test_rate_limit_does_not_retry(self):
        self.reply.status = 429
        self.reply.read.return_value = b'{"ok":false,"parameters":{"retry_after":8}}'
        with self.assertRaises(tg.TelegramError) as exc:
            tg.send("Test")
        self.assertEqual(exc.exception.retry_after, 8)
        self.assertFalse(exc.exception.uncertain)
        self.conn.request.assert_called_once()

    def test_unknown_delivery_never_retried(self):
        self.conn.getresponse.side_effect = TimeoutError(self.token)
        with self.assertRaises(tg.TelegramError) as exc:
            tg.send("Test")
        self.assertTrue(exc.exception.uncertain)
        self.assertNotIn(self.token, str(exc.exception))
        self.conn.request.assert_called_once()


    def test_missing_bot_ack_is_uncertain(self):
        self.reply.status=200
        self.reply.read.return_value=b'{}'
        with self.assertRaises(tg.TelegramError) as exc:
            tg.send("Test")
        self.assertTrue(exc.exception.uncertain)
