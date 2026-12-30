"""Offline checks for isolated Telegram failures and persisted inbox checkpoints."""
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from telethon import functions, types, utils
from telethon.client.users import UserMethods
from telethon.errors import (
    AuthKeyUnregisteredError, ChannelInvalidError, ChannelPrivateError,
    ChannelPublicGroupNaError, FloodWaitError,
)

import forum_inbox
import forum_transport as transport
import storage as s
import telegram_bridge as tg


UNAVAILABLE = (ChannelPrivateError, ChannelInvalidError, ChannelPublicGroupNaError)


def forward(number, origin, *, chat=None):
    head = types.MessageFwdHeader(date=datetime.now(UTC), from_id=types.PeerChannel(origin),
                                  channel_post=number)
    return SimpleNamespace(id=number, fwd_from=head, grouped_id=None,
                           forward=SimpleNamespace(chat=chat), raw_text='Caption')


def forbidden(identifier, **flags):
    return types.ChannelForbidden(identifier, 1, 'Unavailable', **flags)


class TelegramIsolationTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(tg, '_reader', return_value=('fake',)))
        self.enterContext(patch.object(tg, '_bot', return_value=('fake', '-1000000000222')))
        self.enterContext(patch.object(tg, '_blocked_until', 0.0))
        self.enterContext(patch.object(transport, '_call', return_value=dict(id=7, username='bot')))
        client = self.client = AsyncMock()
        self.enterContext(patch('telethon.TelegramClient', return_value=client))
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client._authorized = None
        client.is_user_authorized = UserMethods.is_user_authorized.__get__(client)
        self.inbox = types.Channel(222, 'Inbox', None, None, creator=True, broadcast=True)
        self.public = types.Channel(5, 'Public', None, None, username='Gallery', broadcast=True)
        client.get_entity = AsyncMock(return_value=self.inbox)
        client.iter_messages = self.history
        client.iter_dialogs = self.dialogs
        self.messages = []
        self.entities = []

    async def history(self, target, **options):
        for message in self.messages:
            if message.id > options.get('min_id', 0):
                yield message

    async def dialogs(self, *, limit):
        for entity in self.entities[:limit]:
            yield SimpleNamespace(id=utils.get_peer_id(entity), entity=entity)

    def init_inbox(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'library.sqlite'
        s.setup(self.path)
        with s.db(self.path) as db:
            s.remember(db, 'forum:config', dict(chat='-1000000000111', inbox='-1000000000222', cursor=10))
            s.remember(db, 'forum:inbox-cursor', 10)

    def test_one_inaccessible_forward_keeps_other_posts_and_replay_is_idempotent(self):
        self.init_inbox()
        self.messages = [forward(11, 3), forward(12, 4, chat=forbidden(4, broadcast=True)),
                         forward(13, 5), forward(14, 6, chat=self.public)]
        self.client.get_entity.side_effect = [
            self.inbox, ChannelPrivateError(None), self.public, forbidden(6, broadcast=True),
        ] * 2
        for replay in (False, True):
            self.assertTrue(forum_inbox.poll(self.path))
            with s.db(self.path) as db:
                self.assertEqual(s.meta(db, 'forum:inbox-cursor'), 14)
                self.assertEqual(s.meta(db, 'forum:inbox-error'), '')
                rows = db.execute('SELECT id,url,state FROM forum_inbox ORDER BY id').fetchall()
                self.assertEqual([tuple(row) for row in rows], [
                    (11, '', 'Нужна проверка'), (12, '', 'Нужна проверка'),
                    (13, 'https://t.me/gallery/13', 'Ожидает'), (14, '', 'Нужна проверка'),
                ])
                if not replay:
                    s.remember(db, 'forum:inbox-cursor', 10)
                    s.remember(db, 'forum:inbox-next', 0)

    def test_partial_history_or_inaccessible_inbox_never_advances_checkpoint(self):
        self.init_inbox()

        async def interrupted(target, **options):
            yield forward(11, 5, chat=self.public)
            raise ChannelPrivateError(None)

        self.client.iter_messages = interrupted
        for target in (self.inbox, forbidden(222, broadcast=True)):
            self.client.get_entity.return_value = target
            self.assertFalse(forum_inbox.poll(self.path))
            with s.db(self.path) as db:
                self.assertEqual(s.meta(db, 'forum:inbox-cursor'), 10)
                self.assertTrue(s.meta(db, 'forum:inbox-error'))
                self.assertEqual(db.execute('SELECT count(*) FROM forum_inbox').fetchone()[0], 0)
                s.remember(db, 'forum:inbox-next', 0)

    def test_origin_auth_flood_and_cancellation_propagate(self):
        self.messages = [forward(11, 3)]
        for failure in (AuthKeyUnregisteredError(None), FloodWaitError(None, capture=42),
                        asyncio.CancelledError()):
            self.client.get_entity.side_effect = [self.inbox, failure]
            expected = asyncio.CancelledError if isinstance(failure, asyncio.CancelledError) else tg.TelegramError
            with self.assertRaises(expected) as caught:
                transport.inbox_page('-1000000000222', 10)
            if isinstance(failure, FloodWaitError):
                self.assertEqual(caught.exception.retry_after, 42)
            self.client.disconnect.assert_awaited()

    def test_unavailable_origin_rpc_does_not_interrupt_next_forward(self):
        self.messages = [forward(11, 3), forward(12, 5, chat=self.public)]
        for error in UNAVAILABLE:
            with self.subTest(error=error.__name__):
                self.client.get_entity.side_effect = [self.inbox, error(None)]
                rows, cursor = transport.inbox_page('-1000000000222', 10)
                self.assertEqual(cursor, 12)
                self.assertEqual([row['url'] for row in rows], ['', 'https://t.me/Gallery/12'])

    def test_direct_channel_rejects_forbidden_and_private_error(self):
        for target in (forbidden(5, broadcast=True), ChannelPrivateError(None)):
            self.client.get_entity.side_effect = [target]
            with self.assertRaises(tg.TelegramError):
                tg.poll('@gallery', 10)

    def test_direct_read_reports_auth_failure(self):
        self.client.get_entity.side_effect = AuthKeyUnregisteredError(None)
        with self.assertRaisesRegex(tg.TelegramError, 'авториз'):
            tg.poll('@gallery', 10)

    def test_authorization_probe_preserves_flood_auth_and_cancellation(self):
        for read in (lambda: tg.poll('@gallery', 10), lambda: transport.inbox_page('-1000000000222', 10),
                     tg.notification_history):
            for failure in (FloodWaitError(None, capture=42), AuthKeyUnregisteredError(None),
                            asyncio.CancelledError()):
                with self.subTest(read=read, error=type(failure).__name__):
                    self.client.reset_mock()
                    self.client._authorized = None
                    tg._blocked_until = 0
                    self.client.side_effect = [failure]
                    expected = asyncio.CancelledError if isinstance(failure, asyncio.CancelledError) else tg.TelegramError
                    with self.assertRaises(expected) as caught:
                        read()
                    if isinstance(failure, FloodWaitError):
                        self.assertEqual(caught.exception.retry_after, 42)
                    if isinstance(failure, AuthKeyUnregisteredError):
                        self.assertIn('авториз', str(caught.exception))
                    self.client.assert_awaited_once()
                    self.assertIsInstance(self.client.await_args.args[0], functions.updates.GetStateRequest)
                    self.client.get_entity.assert_not_called()
                    self.client.disconnect.assert_awaited_once()

    def test_direct_read_uses_only_active_aliases_when_primary_username_is_absent(self):
        del self.public.username
        self.public.usernames = [types.Username('Gallery', active=True)]
        self.client.get_entity.return_value = self.public
        self.assertEqual(tg.poll('@gallery', 10), ([], 10))
        self.public.usernames[0].active = False
        with self.assertRaises(tg.TelegramError):
            tg.poll('@gallery', 10)

    def test_missing_forward_fields_and_bad_resolved_identity_require_review(self):
        self.messages = [forward(11, 3), forward(12, 4), forward(13, 5), forward(14, 5)]
        del self.messages[0].forward
        del self.messages[1].fwd_from.channel_post
        del self.messages[2].fwd_from.from_id
        self.client.get_entity.side_effect = [self.inbox, self.public, self.public]
        rows, cursor = transport.inbox_page('-1000000000222', 10)
        self.assertEqual(cursor, 14)
        self.assertEqual([row['url'] for row in rows], ['', '', '', 'https://t.me/Gallery/14'])

    def test_notification_history_accepts_configured_user_and_ordinary_group(self):
        for entity in (types.User(9, username='person'), types.Chat(8, 'Group', None, 1, None, 1)):
            self.client.get_entity.return_value = entity
            with patch.object(tg, '_bot', return_value=('fake', str(utils.get_peer_id(entity)))):
                self.assertEqual(tg.notification_history(), [])

    def test_notification_errors_preserve_auth_and_flood(self):
        self.client.get_entity.side_effect = AuthKeyUnregisteredError(None)
        with self.assertRaisesRegex(tg.TelegramError, 'авториз'):
            tg.notification_history()
        self.client.get_entity.side_effect = FloodWaitError(None, capture=42)
        with self.assertRaises(tg.TelegramError) as caught:
            tg.notification_history()
        self.assertEqual(caught.exception.retry_after, 42)
        self.client.get_entity.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            tg.notification_history()

    def test_numeric_fallback_ignores_unrelated_forbidden_dialog(self):
        self.client.get_entity.side_effect = ValueError()
        self.entities = [forbidden(99, broadcast=True), self.inbox]
        self.assertEqual(transport.inbox_page('-1000000000222', 10), ([], 10))
        self.assertEqual(tg.notification_history(), [])

    def test_notification_history_refuses_forbidden_destination(self):
        self.entities = [forbidden(222, broadcast=True)]
        for target in (self.entities[0], ValueError(), ChannelPrivateError(None)):
            with self.subTest(target=type(target).__name__):
                self.client.get_entity.side_effect = [target]
                with self.assertRaises(tg.TelegramError):
                    tg.notification_history()

    def test_notification_history_discard_partial_page(self):
        async def interrupted(target, **options):
            yield SimpleNamespace(id=1, raw_text='#figure/one', date=datetime.now(UTC))
            raise ChannelPrivateError(None)

        self.client.iter_messages = interrupted
        with self.assertRaises(tg.TelegramError):
            tg.notification_history()

    def test_provision_does_not_create_when_matching_group_cannot_be_checked(self):
        self.entities = [types.ChannelForbidden(1, 1, 'Figures Hub', megagroup=True)]
        self.client.side_effect = [None, AssertionError('Unexpected request')]
        with self.assertRaises(tg.TelegramError):
            transport.provision_group('marker')
        self.client.assert_awaited_once()
        self.assertIsInstance(self.client.await_args.args[0], functions.updates.GetStateRequest)

    def test_provision_does_not_create_when_marker_lookup_loses_access(self):
        self.entities = [types.Channel(8, 'Figures Hub', None, None, creator=True, megagroup=True, forum=True)]
        for error in UNAVAILABLE:
            with self.subTest(error=error.__name__):
                self.client.reset_mock()
                self.client.side_effect = [None, error(None)]
                with self.assertRaisesRegex(tg.TelegramError, 'проверить существующую группу'):
                    transport.provision_group('marker')
                self.assertEqual(self.client.await_count, 2)
                self.assertIsInstance(self.client.call_args.args[0], functions.channels.GetFullChannelRequest)

    def test_provision_ignores_unrelated_broadcast_even_with_matching_title(self):
        self.entities = [types.ChannelForbidden(1, 1, 'Figures Hub', broadcast=True)]
        forum = types.Channel(8, 'Figures Hub', None, None, creator=True, megagroup=True, forum=True)
        self.client.get_entity.return_value = types.User(7, bot=True)
        self.client.side_effect = [
            None, SimpleNamespace(chats=[forum]), None, None, SimpleNamespace(link='invite'),
        ]
        self.assertEqual(transport.provision_group('marker')['chat'], '-1000000000008')
        self.assertIsInstance(self.client.call_args_list[1].args[0], functions.channels.CreateChannelRequest)

    def test_provision_finds_existing_forum_after_unrelated_forbidden_dialog(self):
        forum = types.Channel(8, 'Figures Hub', None, None, creator=True, megagroup=True, forum=True)
        self.entities = [forbidden(99, broadcast=True),
                         types.ChannelForbidden(1, 1, 'Figures Hub', megagroup=True), forum]
        self.client.get_entity.return_value = types.User(7, bot=True)
        self.client.side_effect = [
            None, SimpleNamespace(full_chat=SimpleNamespace(about='Figures Hub · личная коллекция · marker')),
            None, None, SimpleNamespace(link='invite'),
        ]
        self.assertEqual(transport.provision_group('marker')['chat'], '-1000000000008')
        self.assertFalse(any(isinstance(call.args[0], functions.channels.CreateChannelRequest)
                             for call in self.client.call_args_list))
