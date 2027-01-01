"""Synthetic-only checks. No working data, credentials, or external connections."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
import sys
import secrets
import time
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
import httpx
from PIL import Image
import pyotp

import albums
from domain import Item
import families
import storage
from fh_web.library import Library, photos
from fh_web.portal import HOST, Portal, FLOW_TTL, FLOW_COOKIE, STAGES
from fh_web.protection import COOKIE, DAY, LOCK, Owner, Throttled, required

ORIGIN = "https://" + HOST
HEADERS = {"Origin": ORIGIN, "X-Figures": "1", "X-Figures-IP": "192.0.2.1"}
PIN = "001234"
CREDENTIALS = {"login": "synthetic", "password": "synthetic-password", "pin": PIN}


class Fixture:
    def __init__(self, folder, count=1):
        self.folder = Path(folder)
        self.path = self.folder / "library.sqlite"
        self.now = 1800000000
        self.mono = 1000
        self.owner = Owner(self.folder / "access.sqlite", Fernet.generate_key(), Fernet.generate_key(),
                           clock=lambda: self.now)
        self.owner.initialize()
        self.secret = pyotp.random_base32()
        self.codes = self.owner.enroll(self.secret, self.credentials(), expires=time.monotonic() + 600)
        self.now += 30
        self.app = Portal(self.owner, self.path, monotonic=lambda: self.mono)
        storage.setup(self.path)
        media = self.folder / "media"
        media.mkdir()
        self.files = []
        for color in ("red", "blue"):
            out = BytesIO()
            Image.new("RGB", (200, 150), color).save(out, "PNG")
            content = out.getvalue()
            name = hashlib.sha256(content).hexdigest() + ".png"
            self.files.append(name)
            (media / name).write_bytes(content)
        with storage.db(self.path) as db:
            for n in range(count):
                item = Item(name=f"Марин {n}", character="Китагава", maker="Studio",
                            price=12500, status="stock", vendor="Магазин", currency="CNY", deposit=3000,
                            url=f"https://example.invalid/private/{n}").normalized()
                item["evidence"] = "private-marker"
                db.execute("INSERT INTO editions(key, favorite, note) VALUES(?,?,?)",
                           (item["key"], n == 0, "private-marker"))
                db.execute("INSERT INTO listings VALUES(?,?,?,?)",
                           (item["lot"], item["key"], storage.dump(item), "2026-01-01"))
                if n == 0:
                    db.execute("INSERT INTO albums(lot, files) VALUES(?,?)",
                               (item["lot"], json.dumps(self.files)))
                    families.assign(db, item)
                    family = families.membership(db, item["key"])["family"]
                    db.execute("INSERT INTO collection_items VALUES(?,?,?,?,?)",
                               (family, "owned", item["key"], "2026-01-01", "2026-01-01"))

    def credentials(self):
        return dict(CREDENTIALS, code=pyotp.TOTP(self.secret).at(self.now))

    def client(self):
        return httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=self.app),
                                 headers=HEADERS, timeout=4)


class Protection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(tmp.name)

    def login(self, token, data, address, name):
        owner = self.f.owner
        proof = owner.begin(token)
        stage = proof.mode
        verified = None
        while stage in STAGES:
            fields = {field: data[field] for field in STAGES[stage]}
            result = owner.step(proof, stage, token, fields, address, name, lambda: True, verified)
            if stage == "code" and result is not None:
                verified = result
                stage = "pin"
            else:
                stage = result
        return stage

    def test_deadlines_and_activity(self):
        f = self.f
        token = self.login("", f.credentials(), "a", "test")
        start = f.now
        for day in range(1, 62):
            f.now = start + day * DAY
            mode = required(f.owner.device(token), f.now)
            self.assertEqual(mode, "code" if day in (30, 60) else "pin")
            data = f.credentials() if mode == "code" else {"pin": PIN}
            self.assertEqual(self.login(token, data, "a", "test"), token)
        row = f.owner.device(token)
        self.assertEqual(required(row, f.now + 7 * DAY - 1), "pin")
        self.assertEqual(required(row, f.now + 7 * DAY), "code")
        self.assertEqual(required(row, f.now + 30 * DAY - 1), "code")
        self.assertEqual(required(row, f.now + 30 * DAY), "full")

    def test_atomic_recovery_and_rotation(self):
        f = self.f
        self.assertEqual(len(set(f.codes)), 8)
        for code in (f.credentials()["code"], f.codes[0]):
            proof = f.owner.begin("")
            password = {k: CREDENTIALS[k] for k in ("login", "password")}
            def step(stage, fields, verified=None):
                return f.owner.step(proof, stage, "", fields, "a", "test", lambda: True, verified)
            for _ in range(2):
                self.assertEqual(step("full", password), "code")
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: step("code", {"code": code}), range(2)))
            self.assertCountEqual(results, [f.now, None])
            verified = f.now
            f.now += 1
            token = step("pin", {"pin": PIN}, verified)
            self.assertTrue(f.owner.device(token))
            f.now += 30
        old = dict(CREDENTIALS, code=f.codes[1])
        fresh = pyotp.random_base32()
        credentials = dict(CREDENTIALS, code=pyotp.TOTP(fresh).at(f.now))
        with self.assertRaises(ValueError):
            f.owner.enroll(fresh, credentials, previous=dict(old, pin="999999"),
                           expires=time.monotonic() + 600)
        self.assertTrue(f.owner.device(token))
        f.owner.enroll(fresh, credentials, previous=old, expires=time.monotonic() + 600)
        self.assertIsNone(f.owner.device(token))
        self.assertIsNone(self.login("", dict(CREDENTIALS, code=f.codes[2]), "a", "test"))

    def test_throttle_and_five_failures(self):
        f = self.f
        token = self.login("", f.credentials(), "a", "test")
        for n in range(5):
            self.assertIsNone(self.login(token, {"pin": "999999"}, "a", "test"))
            with self.assertRaises(Throttled):
                self.login(token, f.credentials(), "b", "test")
            f.now += 2 ** n
        self.assertIsNone(f.owner.device(token))

    def test_accessory_grant_is_separate_from_portraits(self):
        from fh_web.hub import project
        url = "/api/media/" + self.f.files[0]
        grants = {}
        item = project(dict(photos=[], accessory_photos=[url]), grants)
        self.assertEqual(set(grants), {url})
        self.assertFalse(list(photos(item)))

    def test_assigned_and_untouched_media(self):
        f = self.f
        url = "https://example.invalid/one"
        item = {"photos": [url], "photo_scope": "assigned", "gallery_urls": [url, "second"],
                "gallery_cache": {url: "/api/media/" + f.files[0], "second": f.files[1]}}
        self.assertEqual(list(photos(item)), f.files[:1])
        item["photos"] = ["/api/media/" + f.files[1]]
        self.assertEqual(list(photos(item)), f.files[1:])
        media = f.folder / "media"
        for name in f.files:
            for kind in (".detail-v1", ".fingerprints"):
                folder = media / kind
                folder.mkdir(exist_ok=True)
            (media / ".detail-v1" / name).write_bytes(b"short")
            (media / ".fingerprints" / (name + ".json")).write_text(
                json.dumps(albums.fingerprint((media / f.files[0]).read_bytes())))
        before = {p: p.read_bytes() for p in media.rglob("*") if p.is_file()}
        with patch.object(albums, "_detail_signature", side_effect=AssertionError):
            self.assertEqual(Library(f.path).snapshot()[0]["photos"], f.files)
        self.assertEqual(before, {p: p.read_bytes() for p in media.rglob("*") if p.is_file()})
        self.assertIsNone(Library(f.path).read("../library.sqlite"))
        (media / f.files[0]).write_bytes(b"tampered")
        self.assertIsNone(Library(f.path).read(f.files[0]))


class Web(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(tmp.name)
        self.client = self.f.client()
        self.addAsyncCleanup(self.client.aclose)

    async def begin(self, client):
        headers = {"X-Login-Window": secrets.token_hex(32)}
        response = await client.get("/access/state", headers=headers)
        self.assertEqual(response.status_code, 200)
        headers["X-Login-State"] = response.json()["state"]
        return headers, response.json()["mode"]

    async def unlock(self, client=None, data=None):
        client = client or self.client
        headers, stage = await self.begin(client)
        credentials = data or self.f.credentials()
        while True:
            fields = {field: credentials[field] for field in STAGES[stage]}
            result = await client.post("/access/unlock", headers=headers, json=fields)
            self.assertEqual(result.status_code, 200)
            if stage == "pin":
                break
            self.assertNotIn("window", result.json())
            self.assertNotIn("set-cookie", result.headers)
            stage = result.json()["mode"]
            headers["X-Login-State"] = result.json()["state"]
        self.assertEqual(result.status_code, 200)
        self.assertIn("Secure", result.headers["set-cookie"])
        self.assertIn("HttpOnly", result.headers["set-cookie"])
        self.assertIn("SameSite=strict", result.headers["set-cookie"])
        self.assertNotIn("Domain=", result.headers["set-cookie"])
        return {"X-Window": result.json()["window"]}

    async def test_steps_replay_binding_and_expiry(self):
        c = self.client
        headers, stage = await self.begin(c)
        self.assertEqual(stage, "full")
        self.assertNotIn(COOKIE, c.cookies)
        self.assertIn(FLOW_COOKIE, c.cookies)
        async def post(data, h=headers):
            return await c.post("/access/unlock", headers=h, json=data)
        password = {k: CREDENTIALS[k] for k in ("login", "password")}
        self.assertEqual((await post(self.f.credentials())).status_code, 400)
        self.assertEqual((await post({"pin": PIN})).status_code, 400)
        self.assertEqual((await post(password, dict(headers, **{"X-Login-Window": "a" * 64}))).status_code, 409)
        async with self.f.client() as other:
            self.assertEqual((await other.post("/access/unlock", headers=headers, json=password)).status_code, 409)
        result = await post(password)
        self.assertEqual(result.json()["mode"], "code")
        self.assertEqual((await post(password)).status_code, 409)
        headers["X-Login-State"] = result.json()["state"]
        result = await post({"code": self.f.codes[0]})
        self.assertEqual(result.json()["mode"], "pin")
        self.assertNotIn(COOKIE, c.cookies)
        self.assertFalse(self.f.app.windows)
        with self.f.owner.tx(False) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM codes").fetchone()[0], 7)
        headers["X-Login-State"] = result.json()["state"]
        failed = await post({"pin": "999999"})
        self.assertEqual(failed.status_code, 401)
        self.assertEqual(failed.json()["mode"], "pin")
        self.assertEqual((await post({"pin": PIN})).status_code, 409)
        headers["X-Login-State"] = failed.json()["state"]
        self.assertEqual((await post({"pin": PIN})).status_code, 429)
        self.f.now += 90
        self.f.mono += 90
        self.assertEqual((await post({"pin": PIN})).status_code, 200)
        self.assertEqual((await post({"pin": PIN})).status_code, 409)
        headers, stage = await self.begin(c)
        self.assertEqual(stage, "pin")
        self.f.mono += FLOW_TTL
        self.assertEqual((await post({"pin": PIN}, headers)).status_code, 409)

    async def test_accepted_totp_expires_before_pin(self):
        c = self.client
        headers, _ = await self.begin(c)
        code = self.f.credentials()["code"]
        verified = self.f.now
        for data in ({k: CREDENTIALS[k] for k in ("login", "password")}, {"code": code}):
            result = await c.post("/access/unlock", headers=headers, json=data)
            self.assertEqual(result.status_code, 200)
            headers["X-Login-State"] = result.json()["state"]
        self.f.now += 90
        self.f.mono += 90
        self.assertFalse(pyotp.TOTP(self.f.secret).verify(code, for_time=self.f.now, valid_window=1))
        result = await c.post("/access/unlock", headers=headers, json={"pin": PIN})
        self.assertEqual(result.status_code, 200)
        self.assertIn("window", result.json())
        row = self.f.owner.device(c.cookies[COOKIE])
        self.assertEqual(row["verified"], verified)
        self.assertEqual(row["used"], verified + 90)
        self.f.now = verified + 29 * DAY
        with self.f.owner.tx() as db:
            db.execute("UPDATE devices SET used=?", (self.f.now,))
        self.f.now = verified + 30 * DAY - 1
        self.assertEqual((await self.begin(c))[1], "pin")
        self.f.now += 1
        self.assertEqual((await self.begin(c))[1], "code")

    async def test_pending_revocation_and_rotation(self):
        c = self.client
        password = {k: CREDENTIALS[k] for k in ("login", "password")}
        for action in ("revoke", "rotate"):
            headers, _ = await self.begin(c)
            result = await c.post("/access/unlock", headers=headers, json=password)
            headers["X-Login-State"] = result.json()["state"]
            if action == "revoke":
                self.f.owner.revoke_all()
            else:
                secret = pyotp.random_base32()
                data = dict(CREDENTIALS, code=pyotp.TOTP(secret).at(self.f.now))
                self.f.owner.enroll(secret, data, previous=dict(CREDENTIALS, code=self.f.codes[0]),
                                    expires=time.monotonic() + 600)
            result = await c.post("/access/unlock", headers=headers, json={"code": self.f.codes[1]})
            self.assertEqual(result.status_code, 409)
            self.assertFalse(self.f.app.windows)

    async def test_pending_device_deadline_and_concurrent_step(self):
        c = self.client
        await self.unlock()
        self.f.now += 7 * DAY
        headers, mode = await self.begin(c)
        self.assertEqual(mode, "code")
        results = await asyncio.gather(*(c.post("/access/unlock", headers=headers, json={"code": self.f.codes[0]})
                                         for _ in range(2)))
        success = [r for r in results if r.status_code == 200]
        self.assertEqual(len(success), 1)
        headers["X-Login-State"] = success[0].json()["state"]
        self.f.now += 23 * DAY
        self.assertEqual((await c.post("/access/unlock", headers=headers, json={"pin": PIN})).status_code, 409)
        self.assertEqual((await self.begin(c))[1], "full")

    async def test_changed_source_restarts_login(self):
        c = self.client
        headers, _ = await self.begin(c)
        password = {k: CREDENTIALS[k] for k in ("login", "password")}
        for address, status in (("invalid", 403), ("192.0.2.2", 409), ("192.0.2.1", 409)):
            response = await c.post("/access/unlock", headers={**headers, "X-Figures-IP": address},
                                    json=password)
            self.assertEqual(response.status_code, status)

    async def test_logout_cannot_restore_old_browser_flow(self):
        c = self.client
        headers, _ = await self.begin(c)
        browser = c.cookies[FLOW_COOKIE]
        for data in ({k: CREDENTIALS[k] for k in ("login", "password")}, {"code": self.f.codes[0]}):
            result = await c.post("/access/unlock", headers=headers, json=data)
            headers["X-Login-State"] = result.json()["state"]
        await self.unlock()
        await c.post("/access/logout", json={})
        self.assertNotIn(FLOW_COOKIE, c.cookies)
        self.assertNotIn(COOKIE, c.cookies)
        c.cookies.set(FLOW_COOKIE, browser)
        self.assertEqual((await c.post("/access/unlock", headers=headers, json={"pin": PIN})).status_code, 409)

    async def test_logout_during_pending_step(self):
        c = self.client
        headers, _ = await self.begin(c)
        password = {k: CREDENTIALS[k] for k in ("login", "password")}
        async def delayed(fn, *args):
            result = fn(*args)
            await c.post("/access/logout", json={})
            return result
        with patch("fh_web.portal.asyncio.to_thread", delayed):
            response = await c.post("/access/unlock", headers=headers, json=password)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.f.app.flows)

    async def test_logout_after_pin_commit(self):
        c = self.client
        headers, _ = await self.begin(c)
        password = {k: CREDENTIALS[k] for k in ("login", "password")}
        for data in (password, {"code": self.f.codes[0]}):
            response = await c.post("/access/unlock", headers=headers, json=data)
            headers["X-Login-State"] = response.json()["state"]

        async def delayed(fn, *args):
            result = fn(*args)
            self.assertIsNotNone(self.f.owner.device(result))
            await c.post("/access/logout", json={})
            return result

        with patch("fh_web.portal.asyncio.to_thread", delayed):
            response = await c.post("/access/unlock", headers=headers, json={"pin": PIN})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn(COOKIE, c.cookies)
        self.assertFalse(self.f.app.windows)
        with self.f.owner.tx(False) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM devices").fetchone()[0], 0)

    async def test_flow_limits_and_unrelated_logout(self):
        c = self.client
        headers, mode = await self.begin(c)
        self.assertEqual(mode, "full")
        for _ in range(7):
            await self.begin(c)
        self.assertEqual((await c.get("/access/state", headers={"X-Login-Window": "b"*64})).status_code, 429)
        async with self.f.client() as other:
            await other.post("/access/logout", json={})
            other.headers["X-Figures-IP"] = "192.0.2.2"
            await self.begin(other)
        password = {k: CREDENTIALS[k] for k in ("login", "password")}
        result = await c.post("/access/unlock", headers=headers, json=password)
        self.assertEqual(result.json()["mode"], "code")

    async def test_revoke_others_during_step(self):
        c = self.client
        h = await self.unlock()
        own, _ = await self.begin(c)
        async with self.f.client() as fresh:
            pending, _ = await self.begin(fresh)
            password = {k: CREDENTIALS[k] for k in ("login", "password")}
            entered, release = asyncio.Event(), asyncio.Event()
            loop = asyncio.get_running_loop()

            async def delayed(fn, *args):
                result = await loop.run_in_executor(None, fn, *args)
                entered.set()
                await release.wait()
                return result

            with patch("fh_web.portal.asyncio.to_thread", delayed):
                task = asyncio.create_task(fresh.post("/access/unlock", headers=pending, json=password))
                await asyncio.wait_for(entered.wait(), 5)
                try:
                    response = await c.post("/access/revoke", headers=h, json={"target": "others"})
                    self.assertEqual(response.status_code, 200)
                finally:
                    release.set()
                self.assertEqual((await task).status_code, 409)
            self.assertEqual((await c.post("/access/unlock", headers=own, json={"pin": PIN})).status_code, 200)

    async def test_selective_revocation(self):
        c = self.client
        h = await self.unlock()
        async with self.f.client() as other:
            await self.unlock(other, dict(CREDENTIALS, code=self.f.codes[0]))
            device = self.f.owner.device(other.cookies[COOKIE])
            pending, _ = await self.begin(other)
            own, _ = await self.begin(c)
            await c.post("/access/revoke", headers=h, json={"target": device["id"]})
            self.assertEqual((await other.post("/access/unlock", headers=pending, json={"pin": PIN})).status_code, 409)
            self.assertEqual((await c.post("/access/unlock", headers=own, json={"pin": PIN})).status_code, 200)
        async with self.f.client() as fresh:
            pending, _ = await self.begin(fresh)
            await c.post("/access/revoke", headers=h, json={"target": "others"})
            password = {k: CREDENTIALS[k] for k in ("login", "password")}
            self.assertEqual((await fresh.post("/access/unlock", headers=pending, json=password)).status_code, 409)

    async def test_limits_and_projection(self):
        c = self.client
        for path in ("/api/state", "/settings", "/api/vk/connect", "/qr", "/data/personal.sqlite",
                     "/access/setup", "/api/media/abc", "/openapi.json", "/docs", "/../app.py"):
            self.assertEqual((await c.get(path)).status_code, 404)
        for bad in ({"Host": "tg.toinex.com"}, {"Origin": "https://tg.toinex.com"},
                    {"Authorization": "Bearer synthetic"}, {"X-Figures": "0"}):
            self.assertEqual((await c.post("/library", json={}, headers=bad)).status_code, 403)
        self.assertEqual((await c.post("/library", json={})).status_code, 401)
        response = await c.get("/")
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        for size in (16, 32):
            url = f"/marin-{size}.png"
            self.assertIn(f'href="{url}" sizes="{size}x{size}"', response.text)
            icon = await c.get(url)
            self.assertEqual(icon.headers["content-type"], "image/png")
            self.assertIn("no-store", icon.headers["cache-control"])
            self.assertEqual(Image.open(BytesIO(icon.content)).size, (size, size))
        self.assertEqual((await c.get("/marin-64.png")).status_code, 404)
        h = await self.unlock()
        self.assertEqual((await c.post("/library", json={})).status_code, 401)
        result = await c.post("/library", json={"query": "китагава", "favorite": True,
                                                "collection": True}, headers=h)
        self.assertEqual(result.status_code, 200)
        card = result.json()["cards"][0]
        self.assertEqual(card["offers"][0]["price"], 12500)
        for private in ("private-marker", "example.invalid", *self.f.files):
            self.assertNotIn(private, result.text)
        path = "/photo/" + card["photos"][0]
        self.assertEqual((await c.get(path, headers={"Range": "bytes=0-3"})).status_code, 401)
        result = await c.get(path, headers=dict(h, Range="bytes=0-3"))
        self.assertEqual((result.status_code, result.content), (206, b"\x89PNG"))
        self.assertEqual((await c.get(path, headers=dict(h, Range="bytes=99999-"))).status_code, 416)
        for _ in range(3):
            await c.post("/library", json={}, headers=h)
        self.assertEqual(len(next(iter(self.f.app.windows.values())).grants), 2)

    async def test_isolation_and_revocation(self):
        c = self.client
        h = await self.unlock()
        other = await self.unlock(data={"pin": PIN})
        await c.post("/access/lock", headers=h, json={})
        self.assertEqual((await c.post("/library", headers=h, json={})).status_code, 401)
        self.assertEqual((await c.post("/library", headers=other, json={})).status_code, 200)
        async with self.f.client() as d:
            remote = await self.unlock(d, dict(CREDENTIALS, code=self.f.codes[0]))
            self.assertEqual((await d.post("/library", headers=other, json={})).status_code, 401)
            await d.post("/access/sleep", json={}, headers=remote)
            await c.post("/access/revoke", json={"target": "others"}, headers=other)
            self.assertEqual((await d.post("/access/resume", json={}, headers=remote)).status_code, 401)
            self.assertEqual((await d.get("/access/state")).json()["mode"], "full")
        await c.post("/access/logout", json={}, headers=other)
        self.assertEqual((await c.get("/access/state")).json()["mode"], "full")

    async def test_logout_after_restart(self):
        c = self.client
        await self.unlock()
        token = c.cookies[COOKIE]
        self.f.app = Portal(self.f.owner, self.f.path)
        async with self.f.client() as restarted:
            restarted.cookies.set(COOKIE, token)
            self.assertEqual((await restarted.get("/access/state")).json()["mode"], "pin")
            self.assertEqual((await restarted.post("/access/logout", json={},
                                                   headers={"Origin": "https://other.invalid"})).status_code, 403)
            self.assertEqual((await restarted.post("/access/logout", json={})).json(), {})
            self.assertIsNone(self.f.owner.device(token))
            self.assertEqual((await restarted.get("/access/state")).json()["mode"], "full")

    async def test_background_and_idle(self):
        f = self.f
        c = self.client
        h = await self.unlock()
        row = f.owner.device(c.cookies[COOKIE])
        for elapsed, expect in ((LOCK - 1, 200), (LOCK, 401)):
            await c.post("/access/sleep", json={}, headers=h)
            self.assertEqual((await c.post("/library", json={}, headers=h)).status_code, 401)
            f.mono += elapsed
            result = await c.post("/access/resume", json={}, headers=h)
            self.assertEqual(result.status_code, expect)
        self.assertEqual(f.owner.device(c.cookies[COOKIE])["used"], row["used"])
        self.assertEqual((await c.get("/access/state")).json()["mode"], "pin")
        h = await self.unlock(data={"pin": PIN})
        with patch("fh_web.portal.LOCK", 0.01):
            await c.post("/access/active", json={}, headers=h)
            await asyncio.sleep(0.03)
        self.assertFalse(f.app.windows)

    async def test_revoke_during_transfer(self):
        c = self.client
        h = await self.unlock()
        card = (await c.post("/library", json={}, headers=h)).json()["cards"][0]
        path = "/photo/" + card["photos"][0]
        sent = []
        async def send(event):
            if event["type"] == "http.response.body":
                sent.append(event["body"])
                if event["body"]:
                    await c.post("/access/logout", headers=h, json={})
        scope = {"type": "http", "client": ("127.0.0.1", 1), "path": path, "raw_path": path.encode(), "method": "GET",
                 "headers": [(b"host", HOST.encode()), (b"x-window", h["X-Window"].encode()),
                             (b"cookie", f"{COOKIE}={c.cookies[COOKIE]}".encode())]}
        with patch.object(self.f.app.library, "read", return_value=b"a" * 200000):
            await self.f.app(scope, None, send)
        self.assertEqual(sum(map(len, sent)), 65536)


async def chrome():
    import os
    import socket
    import shutil
    import subprocess
    import uvicorn

    with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
        fixture = Fixture(tmp, 26)
        # Let the browser exercise the real cooldown after an invalid PIN.
        started = time.monotonic()
        fixture.owner.clock = lambda: fixture.now + time.monotonic() - started
        listener.bind(("127.0.0.1", 0))
        env = dict(os.environ, FH_TEST_PORT=str(listener.getsockname()[1]),
                   FH_TEST_AUTH=json.dumps(dict(fixture.credentials(), backup=fixture.codes[0])))
        server = uvicorn.Server(uvicorn.Config(fixture.app, lifespan="off", ws="none",
                                               proxy_headers=False, log_level="critical",
                                               access_log=False))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("fixture failed")
                await asyncio.sleep(0.02)
            print("Synthetic listener ready", flush=True)
            result = await asyncio.to_thread(
                subprocess.run, [shutil.which("node"), "tests/fh_web.cjs"], env=env,
                capture_output=True, timeout=240,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            print(result.stdout.decode("utf8"), flush=True)
            if result.returncode:
                print(result.stderr.decode("utf8"), file=sys.stderr, flush=True)
                result.check_returncode()
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    if sys.argv[1:] == ["--chrome"]:
        asyncio.run(chrome())
    else:
        unittest.main()
