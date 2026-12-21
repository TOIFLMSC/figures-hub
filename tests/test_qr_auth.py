"""Offline QR login tests with an in-memory Telegram double and synthetic credentials."""
import asyncio
from base64 import b64decode
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from telethon.crypto import AuthKey

import qr_auth as qr


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = folder / "private" / "test.session"
        self.enterContext(patch.dict(os.environ, {
            "TIRAZH_TG_API_ID": "1111", "TIRAZH_TG_API_HASH": "a" * 32,
            "TIRAZH_TG_SESSION": str(self.path),
        }))
        self.client_type = self.enterContext(patch.object(qr, "TelegramClient"))
        self.client = self.client_type.return_value
        self.client.connect = AsyncMock()
        self.client.disconnect = AsyncMock()
        self.client.sign_in = AsyncMock()
        self.client.is_user_authorized = AsyncMock(return_value=True)
        self.client.session = qr.MemorySession()
        self.client.session.set_dc(2, "192.0.2.1", 443)
        self.client.session.auth_key = AuthKey(data=b"x" * 256)
        self.client.qr_login = AsyncMock()
        self.login = self.client.qr_login.return_value
        self.login.url = "tg://login?token=synthetic"
        self.login.expires = datetime.now(UTC) + timedelta(seconds=20)
        self.scan = asyncio.Event()
        self.login.wait = AsyncMock(side_effect=self.scan.wait)
        self.router = qr.build_router(folder)
        app = FastAPI()
        app.include_router(self.router)
        self.http = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost/api/telegram/",
        ))
        self.addAsyncCleanup(self.router.shutdown)

    async def start(self):
        response = await self.http.post("start", json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "connecting")
        self.handle = {"id": response.json()["id"]}

    async def status(self):
        await asyncio.sleep(0)
        response = await self.http.post("status", json=self.handle)
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def test_success_writes_only_after_authorisation(self):
        await self.start()
        status = await self.status()
        self.assertEqual(status["status"], "qr")
        self.assertTrue(status["qr"].startswith("data:image/svg+xml;base64,"))
        self.assertIn(b"<svg", b64decode(status["qr"].split(",")[1]))
        self.assertNotIn(self.login.url, str(status))
        self.assertFalse(self.path.exists())
        self.scan.set()
        await self.router.task
        self.assertEqual(await self.status(), dict(self.handle, status="connected"))
        self.client.disconnect.assert_awaited_once()
        session = qr.SQLiteSession(str(self.path))
        try:
            self.assertEqual(session.dc_id, self.client.session.dc_id)
            self.assertTrue(session.auth_key.key == self.client.session.auth_key.key)
        finally:
            session.close()
        self.assertEqual((await self.http.post("start")).status_code, 409)

    async def test_attempt_id_protected_and_cancellable(self):
        await self.start()
        self.assertEqual((await self.http.post("start")).status_code, 409)
        for path in ("status", "password", "cancel"):
            result = await self.http.post(path, json={"id":"different", "password":"test-secret"})
            self.assertEqual(result.status_code, 404)
            self.assertNotIn("test-secret", result.text)
            self.assertNotIn("data:image", result.text)
        cancelled = await self.http.post("cancel", json=self.handle)
        self.assertEqual(cancelled.json(), dict(self.handle, status="cancelled"))
        self.assertFalse(self.path.exists())
        old = self.handle
        await self.start()
        self.assertNotEqual(self.handle, old)
        self.assertEqual((await self.http.post("status", json=old)).status_code, 404)

    async def test_cloud_password_retry_and_success(self):
        self.login.wait.side_effect = qr.errors.SessionPasswordNeededError(request=None)
        self.client.sign_in.side_effect = [qr.errors.PasswordHashInvalidError(request=None), True]
        await self.start()
        self.assertEqual((await self.status())["status"], "password")
        for secret in ("wrong-password", "right-password"):
            response = await self.http.post("password", json=dict(self.handle, password=secret))
            self.assertEqual(response.json()["status"], "verifying")
            status = await self.status()
            self.assertNotIn(secret, response.text + str(status))
            self.assertNotIn("qr", status)
            if secret == "wrong-password":
                self.assertFalse(self.path.exists())
                self.assertEqual(status["status"], "password")
            else:
                self.assertEqual(status["status"], "connected")
        self.assertIsNone(self.router.password_slot)

    async def test_shutdown_during_second_factor(self):
        self.login.wait.side_effect = qr.errors.SessionPasswordNeededError(request=None)
        await self.start()
        self.assertEqual((await self.status())["status"], "password")
        await self.router.shutdown()
        self.assertEqual((await self.status())["status"], "cancelled")
        self.client.disconnect.assert_awaited_once()
        self.client.sign_in.assert_not_awaited()
        self.assertIsNone(self.router.password_slot)
        self.assertFalse(self.path.exists())

    async def test_expiry_flood_and_retry(self):
        self.login.wait.side_effect = TimeoutError()
        await self.start()
        self.assertEqual((await self.status())["status"], "expired")
        self.login.wait.side_effect = qr.errors.FloodWaitError(request=None, capture=60)
        await self.start()
        self.assertEqual((await self.status())["status"], "error")
        self.assertEqual((await self.http.post("start")).status_code, 429)
        self.assertFalse(self.path.exists())

    async def test_failed_or_conflicting_login_does_not_replace_a_session(self):
        self.client.is_user_authorized.return_value = False
        await self.start()
        self.scan.set()
        await self.router.task
        self.assertEqual((await self.status())["status"], "error")
        self.assertFalse(self.path.exists())
        self.client.is_user_authorized.return_value = True
        await self.start()
        self.path.parent.mkdir()
        self.path.write_bytes(b"existing")
        await self.router.task
        self.assertEqual((await self.status())["status"], "error")
        self.assertEqual(self.path.read_bytes(), b"existing")

    async def test_settings_and_demo_guard(self):
        self.assertTrue(qr.configured())
        self.assertEqual((await self.http.post("start?demo=true")).status_code, 403)
        with patch.dict(os.environ, TIRAZH_TG_SESSION=str(Path(qr.__file__).with_suffix(".session"))):
            self.assertFalse(qr.configured())
        with patch.dict(os.environ, TIRAZH_TG_API_HASH=""):
            self.assertFalse(qr.configured())
            self.assertEqual((await self.http.post("start")).status_code, 503)
        self.client_type.assert_not_called()
