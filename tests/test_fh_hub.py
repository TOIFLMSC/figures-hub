"""Exercise the original UI and the protected interface on one synthetic database."""

import asyncio
from contextlib import closing
import gzip
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zlib

import uvicorn

import albums
import app
from domain import Settings
from fh_web.hub import ACTIONS, OPTIONAL, READS, Hub
from fh_web.portal import Portal
import storage
import test_fh_web as gate


def fixture(folder):
    f = gate.Fixture(folder, 4)
    f.path = f.path.rename(Path(folder) / "personal.sqlite")
    f.files = [albums.cache(folder, Path("static", name).read_bytes()) for name in ("marin.png", "atlas.png")]
    with storage.db(f.path) as db:
        db.execute("UPDATE albums SET files=?", (json.dumps(f.files),))
        db.execute("UPDATE editions SET manual=1 WHERE favorite=0")
        db.execute("UPDATE editions SET manual=0 WHERE rowid=4")
        storage.save(db, "interests", dict(Settings(query="Марин").model_dump(),
                     paused=False, created="2026-01-01", gaps=[], revision="interest"))
        storage.save(db, "shops", dict(name="Тестовый магазин", sources=[
            {"url": "https://t.me/example_shop", "role": "Товары"},
            {"url": "https://vk.ru/club321", "role": "Товары"}], tariffs=[], revision="shop"))
        storage.remember(db, "vk:extension-key", "private-marker")
        storage.remember(db, "watchpilot", {"active": True})
        storage.remember(db, "bot_test", {"token": "private-marker"})
    f.app = Portal(f.owner, f.path, monotonic=lambda: f.mono, hub=Hub(f.path))
    return f


class HubTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, FIGURES_HUB_HOME=folder))
        self.f = fixture(folder)
        self.addCleanup(lambda: self.f.app.hub.close())
        self.client = self.f.client()
        self.addAsyncCleanup(self.client.aclose)
        self.assertEqual((await self.client.post("/hub", json={})).status_code, 401)
        self.headers = await gate.Web.unlock(self)

    begin = gate.Web.begin

    async def request(self, action, body, **extra):
        return await self.client.post("/hub", headers=self.headers,
                                      json=dict(action=action, body=body, **extra))

    async def test_warmup_requires_trusted_device_or_verified_password(self):
        hub = self.f.app.hub
        with patch.object(hub, "prime_library") as prime:
            await self.client.get("/access/state")
            prime.assert_not_called()
            _, mode = await self.begin(self.client)
            self.assertEqual(mode, "pin")
            prime.assert_called_once_with()
            prime.reset_mock()
            self.f.now += 7 * gate.DAY
            _, mode = await self.begin(self.client)
            self.assertEqual(mode, "code")
            prime.assert_called_once_with()
            prime.reset_mock()
            async with self.f.client() as other:
                headers, mode = await self.begin(other)
                self.assertEqual(mode, "full")
                failed = await other.post("/access/unlock", headers=headers,
                                          json=dict(login="synthetic", password="wrong"))
                self.assertEqual(failed.status_code, 401)
                prime.assert_not_called()
                self.f.now += 2
                headers["X-Login-State"] = failed.json()["state"]
                valid = await other.post("/access/unlock", headers=headers,
                                         json={k: gate.CREDENTIALS[k] for k in gate.STAGES["full"]})
                self.assertEqual(valid.json()["mode"], "code")
                prime.assert_called_once_with()
                self.assertEqual((await other.post("/hub", json={})).status_code, 401)

    async def test_compact_media_and_single_gzip_member(self):
        paths = sorted("/api/media/" + name for name in self.f.files)
        extra = "/api/media/" + "a" * 64 + ".png"
        small = (await self.request("state", {"compactMedia": True})).json()
        self.assertNotIn("mediaIds", small)
        self.assertEqual(sorted(small["media"]), paths)
        with storage.db(self.f.path) as db:
            db.execute("UPDATE editions SET note=?", (extra + "Ж" * 40000,))
            interest = storage.rows(db, "interests")[0]
            storage.remember(db, "portrait:" + str(interest["id"]),
                             dict(query=interest["query"], kind=interest["kind"], file=extra.split("/")[-1]))
        legacy = await self.request("state", {})
        compact = await self.request("state", {"compactMedia": True})
        self.assertEqual(compact.headers["content-type"], "application/gzip")
        decoder = zlib.decompressobj(31)
        data = json.loads(decoder.decompress(compact.content))
        self.assertTrue(decoder.eof)
        self.assertFalse(decoder.unused_data)
        self.assertEqual(list(data["media"]), [extra])
        self.assertEqual(len(data["mediaIds"]), len(paths))
        data["media"].update(zip(paths, data.pop("mediaIds")))
        self.assertEqual(data, json.loads(gzip.decompress(legacy.content)))
        for path in paths:
            photo = await self.client.get("/photo/" + data["media"][path], headers=self.headers)
            self.assertEqual(photo.content, (self.f.path.parent / "media" / path.split("/")[-1]).read_bytes())
        with storage.db(self.f.path) as db:
            storage.enqueue(db, "shops", data["shops"][0]["id"])
        reuse = await self.request("state", dict(revision=data["revision"], reuseLibrary=True, compactMedia=True))
        self.assertTrue(reuse.json()["reuseMedia"])
        self.assertNotIn("mediaIds", reuse.json())
        with storage.db(self.f.path) as db:
            storage.remember(db, "portrait:" + str(interest["id"]), {})
        changed = await self.request("state", dict(revision=reuse.json()["revision"], reuseLibrary=True,
                                                   compactMedia=True))
        self.assertTrue(changed.json()["reuseLibrary"])
        self.assertNotIn("mediaIds", changed.json())
        self.assertEqual(changed.json()["media"], {path: data["media"][path] for path in paths})
        self.assertEqual((await self.request("state", {"compactMedia": 1})).status_code, 422)

    async def test_warmup_single_flight_and_fresh_per_window_grants(self):
        self.f.app.hub.close()
        hub = self.f.app.hub = Hub(self.f.path)
        started, release = threading.Event(), threading.Event()
        original = storage.library

        def blocked(c):
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return original(c)

        with patch.object(storage, "library", side_effect=blocked) as build:
            with patch("fh_web.hub.monotonic", return_value=100):
                hub.prime_library()
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 3))
                    with patch("fh_web.hub.monotonic", return_value=120):
                        _, mode = await self.begin(self.client)
                        self.assertEqual(mode, "pin")
                    self.assertEqual(build.call_count, 1)
                    self.assertIsNone(hub._prepared)
                finally:
                    release.set()
                await asyncio.to_thread(hub._worker.join)
                prepared = hub._prepared
                self.assertIsNotNone(prepared)
                hub.prime_library()
                self.assertFalse(hub._worker.is_alive())
            first = (await self.request("state", {})).json()
            other = await gate.Web.unlock(self)
            second = (await self.client.post("/hub", headers=other, json=dict(action="state", body={}))).json()
            self.assertIs(hub._prepared, prepared)
            self.assertEqual(build.call_count, 1)
            self.assertEqual(first["library"], second["library"])
            self.assertEqual(first["media"].keys(), second["media"].keys())
            self.assertTrue(set(first["media"].values()).isdisjoint(second["media"].values()))
            grant = next(iter(first["media"].values()))
            self.assertEqual((await self.client.get("/photo/" + grant, headers=other)).status_code, 404)
            with storage.db(self.f.path) as db:
                db.execute("UPDATE editions SET note='changed after warmup'")
            latest = (await self.request("state", {})).json()
            self.assertEqual(latest["library"][0]["note"], "changed after warmup")
            self.assertIsNot(hub._prepared, prepared)
            self.assertEqual(build.call_count, 2)

    async def test_failed_warmup_never_serves_an_old_prepared_library(self):
        hub = self.f.app.hub
        await asyncio.to_thread(hub._worker.join)
        first = (await self.request("state", {})).json()
        with storage.db(self.f.path) as db:
            db.execute("UPDATE editions SET note='fresh after error'")
        with patch("fh_web.hub.monotonic", return_value=hub._next_warmup + 1):
            with patch.object(storage, "library", side_effect=OSError), self.assertLogs("library_state", "WARNING"):
                hub.prime_library()
                await asyncio.to_thread(hub._worker.join)
        state = (await self.request("state", dict(revision=first["revision"], reuseLibrary=True))).json()
        self.assertEqual(state["library"][0]["note"], "fresh after error")
        self.assertNotIn("reuseLibrary", state)

    async def test_grants_follow_only_current_window_photos(self):
        initial = (await self.request("state", {})).json()["media"]
        retained, removed = ("/api/media/" + name for name in self.f.files)
        with storage.db(self.f.path) as db:
            db.execute("UPDATE albums SET files=?", (json.dumps(self.f.files[:1]),))
        current = (await self.request("state", {})).json()["media"]
        self.assertEqual(current, {retained: initial[retained]})
        for path, status in ((retained, 200), (removed, 404)):
            reply = await self.client.get("/photo/" + initial[path], headers=self.headers)
            self.assertEqual(reply.status_code, status)
        await self.client.post("/access/lock", headers=self.headers, json={})
        reply = await self.client.get("/photo/" + initial[retained], headers=self.headers)
        self.assertEqual(reply.status_code, 401)

    async def test_interface(self):
        layout = await self.client.post("/hub", headers=self.headers, json={})
        self.assertIn("static/app.js", layout.json()["html"])
        repeated = await self.client.post("/hub", headers=self.headers, json={})
        self.assertEqual(layout.headers.get_list("cache-control"), repeated.headers.get_list("cache-control"))
        state = (await self.request("state", {})).json()
        self.assertEqual(len(state["library"]), 4)
        self.assertEqual(state["config"]["permissions"], [])
        self.assertNotIn("schedule", self.f.app.hub.handlers)
        self.assertNotIn("notifications/settings", self.f.app.hub.handlers)
        self.assertNotIn("watchpilot", self.f.app.hub.handlers)
        self.assertNotIn("private-marker", str(state["config"]))
        self.assertEqual((await self.request("state", {"demo": True})).status_code, 422)
        for action in ("bot/save", "vk/pair", "rebuild/forum/cleanup", "telegram/qr",
                       "compare", "interest/refresh", "notify", "../state"):
            self.assertEqual((await self.request(action, {})).status_code, 403)
        for path in ("/api/state", "/static/app.js", "/api/media/" + self.f.files[0]):
            self.assertEqual((await self.client.get(path, headers=self.headers)).status_code, 404)
        grant = state["media"]["/api/media/" + self.f.files[0]]
        self.assertEqual((await self.client.get("/photo/" + grant)).status_code, 401)
        self.assertEqual((await self.client.get("/photo/" + grant, headers=self.headers)).status_code, 200)
        await self.client.post("/access/sleep", headers=self.headers, json={})
        self.assertEqual((await self.request("state", {})).status_code, 401)

    async def test_full_profile_required_for_listener(self):
        from fh_web import cli
        profile = "write settings jobs monitoring history categories vk-import"
        with patch.object(cli, "owner_store", return_value=self.f.owner), patch.object(
                cli.uvicorn, "run") as run, patch.object(sys, "argv", ["cli", "serve"]):
            for permissions in ("", "write", profile + " unknown"):
                with patch.dict(os.environ, FH_WEB_PRIVATE=str(self.f.folder), TIRAZH_DATA=str(self.f.folder),
                                FH_WEB_PERMISSIONS=permissions), self.assertRaises(SystemExit):
                    cli.main()
            run.assert_not_called()
            # The mocked listener returns immediately. Finish this CLI's real
            # warmup before the temporary database and its WAL are removed.
            warmups = []

            def track_warmup(*args, **kwargs):
                thread = threading.Thread(*args, **kwargs)
                warmups.append(thread)
                return thread

            with patch.dict(os.environ, FH_WEB_PRIVATE=str(self.f.folder), TIRAZH_DATA=str(self.f.folder),
                            FH_WEB_PERMISSIONS=profile), patch("library_state.Thread", side_effect=track_warmup):
                try:
                    cli.main()
                finally:
                    for thread in warmups:
                        thread.join(timeout=10)
                        self.assertFalse(thread.is_alive())
            self.assertEqual(len(warmups), 1)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0].hub.permissions, set(profile.split()))
            self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")

    async def test_default_denies_all_writes(self):
        hub = self.f.app.hub
        self.assertEqual(set(hub.handlers), READS)
        with storage.db(self.f.path, read_only=True) as db:
            before = list(db.iterdump())
        for action in (*ACTIONS, *(a for group in OPTIONAL.values() for a in group)):
            for extra in ({}, {"pin": gate.PIN, "challenge": "invalid"}):
                response = await self.request(action, {}, **extra)
                self.assertEqual(response.status_code, 403, action)
                self.assertNotIn("challenge", response.json())
        with storage.db(self.f.path, read_only=True) as db:
            self.assertEqual(before, list(db.iterdump()))
        for permission in (*OPTIONAL, "unknown"):
            with self.assertRaises(ValueError):
                Hub(self.f.path, (permission,))
        with closing(Hub(self.f.path, ("write",))) as writable:
            self.assertEqual(set(writable.actions), set(ACTIONS))

    async def test_reads_preserve_storage(self):
        media = self.f.folder / "media"
        detail = media / ".detail-v1"
        detail.mkdir()
        for name in self.f.files:
            (media / ".fingerprints" / (name + ".json")).write_text('[100,"0000"]')
            (detail / name).write_bytes(b"truncated")
        albums.file_fingerprint.cache_clear()
        def snapshot():
            with storage.db(self.f.path, read_only=True) as db:
                return list(db.iterdump()), {p: p.read_bytes() for p in media.rglob("*") if p.is_file()}
        before = snapshot()
        state = (await self.request("state", {})).json()
        offer = next(g for g in state["library"] if g["favorite"])["offers"][0]
        for action, body in (("markets", {"query": "Марин"}), ("estimate", {"lot": offer["lot"]}),
                             ("nsfw/reviews", {})):
            self.assertEqual((await self.request(action, body)).status_code, 200, action)
        grant = state["media"]["/api/media/" + self.f.files[0]]
        self.assertEqual((await self.client.get("/photo/" + grant, headers=self.headers)).status_code, 200)
        self.assertEqual(snapshot(), before)

    async def test_service_flags_and_monitoring(self):
        import private_config
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write", "monitoring"))
        with patch.dict(os.environ, TIRAZH_CODEX="1", FIGURES_HUB_ALERTS="1"), patch.object(
                private_config, "read", side_effect=AssertionError):
            for name in ("application.json", "reader.session", "bot.json", "vk.json"):
                (self.f.folder / name).touch()
            state = (await self.request("state", {})).json()
            for flag in ("codex", "telegram", "bot", "vk", "alerts"):
                self.assertTrue(state["config"][flag], flag)
            for mode in ("start", "stop"):
                body = {"mode": mode}
                challenge = (await self.request("watchpilot", body)).json()["challenge"]
                result = await self.request("watchpilot", body, challenge=challenge, pin=gate.PIN)
                self.assertEqual(result.status_code, 200)
                self.assertEqual((await self.request("state", {})).json()["watchpilot"]["active"], mode == "start")

    async def test_vk_import(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write", "jobs", "vk-import"))
        source = "https://vk.ru/club123"
        with storage.db(self.f.path) as db:
            storage.save(db, "shops", dict(name="VK", sources=[dict(url=source, role="Товары")],
                                          revision="test", tariffs=[]))
        record = {"url": "https://vk.ru/wall-123_42", "text": "Марин", "date": "2026-01-02T10:00:00Z"}
        body = {"source": source, "records": [record]}
        self.assertEqual((await self.request("vk/import", dict(body, watch=True))).status_code, 422)
        challenge = (await self.request("vk/import", body)).json()["challenge"]
        result = await self.request("vk/import", body, challenge=challenge, pin=gate.PIN)
        self.assertEqual(result.json()["posts"], 1)
        with storage.db(self.f.path, read_only=True) as db:
            self.assertIsNone(storage.meta(db, "vk:browser-cursor:" + source))
            self.assertTrue(storage.rows(db, "jobs"))
        self.assertEqual((await self.request("vk/extension/import", body)).status_code, 403)
        for action in ("bot/save", "vk/pair", "vk/connect", "telegram/start", "bot/test",
                       "notifications/reconcile", "notifications/verify-reply"):
            self.assertEqual((await self.request(action, {})).status_code, 403, action)

    async def test_vk_import_preserves_live_job(self):
        import feed_queue
        from domain import now
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write", "jobs", "vk-import"))
        source = "https://vk.ru/club321"
        post = dict(url="https://vk.ru/wall-321_7", text="Марин", date=now(), id=7, source=source)
        with storage.db(self.f.path) as db:
            feed_queue.enqueue(db, source, storage.rows(db, "shops")[0], [post])
            self.assertTrue(storage.rows(db, "jobs"))
            before = list(db.iterdump())
        body = {"source": source, "records": [dict(post, text="Изменённый текст")]}
        challenge = (await self.request("vk/import", body)).json()["challenge"]
        result = await self.request("vk/import", body, challenge=challenge, pin=gate.PIN)
        self.assertEqual(result.status_code, 422)
        with storage.db(self.f.path, read_only=True) as db:
            self.assertEqual(list(db.iterdump()), before)

    async def test_refresh_after_job(self):
        state = (await self.request("state", {})).json()
        revision = {"revision": state["revision"]}
        self.assertEqual((await self.request("state", revision)).json(), {"unchanged": True})
        with storage.db(self.f.path) as db:
            job = storage.enqueue(db, "shops", state["shops"][0]["id"])
        pending = (await self.request("state", revision)).json()
        self.assertEqual(pending["jobs"][0]["state"], "В очереди")
        with storage.db(self.f.path) as db:
            storage.save(db, "jobs", dict(storage.get(db, "jobs", job), state="Готово"))
        final = (await self.request("state", {"revision": pending["revision"]})).json()
        self.assertEqual(final["jobs"][0]["state"], "Готово")

    async def test_refresh_reuses_only_accepted_window_and_current_library(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path)
        with patch.object(storage, 'library', wraps=storage.library) as build:
            first = (await self.request("state", {})).json()
            request = dict(revision=first["revision"], reuseLibrary=True)
            with storage.db(self.f.path) as db:
                storage.enqueue(db, "shops", first["shops"][0]["id"])
            update = (await self.request("state", request)).json()
            self.assertTrue(update["reuseLibrary"])
            self.assertTrue(update["reuseMedia"])
            self.assertNotIn("media", update)
            self.assertNotIn("library", update)
            self.assertEqual(update["jobs"][0]["state"], "В очереди")
            self.assertEqual(build.call_count, 1)
            # The client may have discarded a background reply while editing.
            retry = (await self.request("state", request)).json()
            self.assertEqual(retry["library"], first["library"])
            self.assertEqual(retry["media"], first["media"])
            with storage.db(self.f.path) as db:
                db.execute("UPDATE editions SET note='new note'")
                db.execute("UPDATE albums SET files='[]'")
            changed = (await self.request("state", dict(request, revision=retry["revision"]))).json()
            self.assertEqual(changed["library"][0]["note"], "new note")
            self.assertFalse(changed["media"])
            self.assertEqual(build.call_count, 2)
            for grant in first["media"].values():
                self.assertEqual((await self.client.get("/photo/" + grant, headers=self.headers)).status_code, 404)
            self.assertEqual((await self.request("state", dict(request, reuseLibrary=1))).status_code, 422)
            self.assertEqual((await self.request("state", {"reuseLibrary": True})).status_code, 422)

    async def test_local_generation_ignores_worker_ticks_but_tracks_catalogue(self):
        local = app.create_app(self.f.path.parent, background=False)
        async with gate.httpx.AsyncClient(base_url="http://127.0.0.1", transport=gate.httpx.ASGITransport(app=local)) as client:
            first = await client.get("/api/state")
            headers = {"X-Figures-Library": first.headers["x-figures-library"]}
            self.assertEqual(len(first.json()["library"]), 4)
            with storage.db(self.f.path) as db:
                storage.remember(db, "forum:inbox-next", 1234)
            self.assertTrue((await client.get("/api/state", headers=headers)).json()["reuseLibrary"])
            self.assertIn("library", (await client.get("/api/state")).json())
            with storage.db(self.f.path) as db:
                db.execute("UPDATE editions SET favorite=1")
            changed = await client.get("/api/state", headers=headers)
            self.assertNotEqual(changed.headers["x-figures-library"], headers["X-Figures-Library"])
            self.assertTrue(all(g["favorite"] for g in changed.json()["library"]))

    async def test_refresh_checks_existing_media_even_when_sqlite_is_idle(self):
        with patch("fh_web.hub.monotonic", return_value=100):
            first = (await self.request("state", {})).json()
        request = dict(revision=first["revision"], reuseLibrary=True)
        path = self.f.path.parent / 'media' / self.f.files[0]
        path.write_bytes(b'corrupt')
        with patch("fh_web.hub.monotonic", return_value=116):
            refreshed = (await self.request("state", request)).json()
        self.assertIn("library", refreshed)
        self.assertEqual(refreshed['revision'], first['revision'])

    async def test_review_inputs_invalidate_a_warm_catalogue(self):
        from library_state import _signature
        with storage.db(self.f.path) as db:
            previous = _signature(db, self.f.path.parent)
            storage.save(db, 'nsfw_reviews', dict(state='pending'))
            current = _signature(db, self.f.path.parent)
            self.assertNotEqual(current, previous)
            for prefix in ('feed:latest:', 'review-media:', 'photo-assignment:', 'compare:',
                           'family-category-owner:', 'shared-gallery-owner:', 'owner-family-presentation:'):
                storage.remember(db, prefix + 'test', 'changed')
                previous, current = current, _signature(db, self.f.path.parent)
                self.assertNotEqual(current, previous, prefix)

    async def test_busy_and_large_state(self):
        self.f.app.hub.busy.acquire()
        try:
            self.assertEqual((await self.request("state", {})).status_code, 202)
        finally:
            self.f.app.hub.busy.release()
        with storage.db(self.f.path) as db:
            for index in range(220):
                storage.save(db, "reports", dict(shop=1, summary="Тариф" * 120, checked="2026-01-01"))
        response = await self.request("state", {})
        self.assertEqual(response.headers["content-type"], "application/gzip")
        self.assertEqual(len(json.loads(gzip.decompress(response.content))["reports"]), 220)

    async def test_write_binding(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write",))
        state = (await self.request("state", {})).json()
        family = next(iter(state["collection"]))
        body = {"key": family, "status": "want"}
        async def confirm():
            challenge = (await self.request("collection", body)).json()["challenge"]
            return dict(challenge=challenge, pin=gate.PIN)
        proof = await confirm()
        self.assertEqual((await self.request("collection", dict(body, status="remove"), **proof)).status_code, 409)
        self.assertEqual((await self.request("collection", body, **proof)).status_code, 409)
        proof = await confirm()
        self.f.mono += 60
        self.assertEqual((await self.request("collection", body, **proof)).status_code, 409)
        proof = await confirm()
        self.assertEqual((await self.request("collection", body, **proof)).status_code, 200)
        self.assertEqual((await self.request("collection", body, **proof)).status_code, 409)
        state = (await self.request("state", {})).json()
        self.assertEqual(state["collection"][family]["status"], "want")
        self.assertFalse(state["jobs"])
        self.assertEqual((await self.request("collection", body, **dict(await confirm(), pin="987654"))).status_code, 403)

    async def test_repost_preview_pin_and_job_permissions(self):
        with storage.db(self.f.path) as db:
            db.execute("""INSERT INTO forum_inbox(id,album,url,state,photo)
                          VALUES(42,'42','https://t.me/example_shop/42','Ожидает',?)""",(self.f.files[0],))
        state=(await self.request("state",{})).json()
        preview=state["pendingFavorites"][0]
        self.assertEqual(preview["id"],42)
        self.assertIn(preview["photos"][0],state["media"])
        self.assertEqual((await self.request("repost/dismiss",{"id":42})).status_code,403)
        self.f.app.hub.close()
        self.f.app.hub=Hub(self.f.path,("write",))
        self.assertEqual((await self.request("repost/choose",{"id":42,"key":"x"})).status_code,403)
        prompt=(await self.request("repost/dismiss",{"id":42})).json()
        self.assertEqual(len((await self.request("state",{})).json()["pendingFavorites"]),1)
        reply=await self.request("repost/dismiss",{"id":42},challenge=prompt["challenge"],pin=gate.PIN)
        self.assertEqual(reply.status_code,200)
        self.assertEqual((await self.request("state",{})).json()["pendingFavorites"],[])

    async def test_repost_choice_requires_confirmation_and_replaces_preview(self):
        from test_repost_composition import prepare_pair
        with storage.db(self.f.path) as db:
            standard,dlc=prepare_pair(db,55)
        self.f.app.hub.close()
        self.f.app.hub=Hub(self.f.path,("write","jobs"))
        state=(await self.request("state",{})).json()
        choices=state["pendingFavorites"][0]["choices"]
        self.assertEqual(len(choices),2)
        body={"id":55,"key":next(d['key'] for d in choices if 'DLC' in d['label'])}
        challenge=(await self.request("repost/choose",body)).json()["challenge"]
        result=await self.request("repost/choose",body,challenge=challenge,pin=gate.PIN)
        self.assertEqual(result.status_code,200)
        state=(await self.request("state",{})).json()
        self.assertEqual(state["pendingFavorites"],[])
        with storage.db(self.f.path) as db:
            self.assertEqual(db.execute("SELECT edition FROM forum_inbox WHERE id=55").fetchone()[0],dlc['key'])
            self.assertFalse(db.execute("SELECT favorite FROM editions WHERE key=?",(standard['key'],)).fetchone()[0])
        self.assertTrue(any(group["key"] in (standard['key'],dlc['key']) and group["favorite"] for group in state["library"]))
        self.assertTrue(any(job.get("repost") for job in state["jobs"]))

    async def test_card_actions(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write",))
        async def save(action, body, status=200):
            challenge = (await self.request(action, body)).json()["challenge"]
            response = await self.request(action, body, challenge=challenge, pin=gate.PIN)
            self.assertEqual(response.status_code, status, action)

        state = (await self.request("state", {})).json()
        card = next(g for g in state["library"] if g["favorite"])
        offer = card["offers"][0]
        await save("family/favorite", {"key": card["key"]})
        await save("family/favorite", {"key": card["key"]})
        await save("verify", {"lot": offer["lot"], "version": "obsolete", "verified": True}, 409)
        await save("listing/photos", {"lot": offer["lot"], "version": "obsolete", "positions": [1]}, 422)
        await save("listing/photos", {"lot": offer["lot"], "version": storage.digest(*offer["photos"]),
                                      "positions": [1]})
        await save("family/move", {"edition": card["key"], "target": "", "single_edition": True})
        await save("listing/move", {"lot": offer["lot"], "target": state["library"][0]["key"]})
        await save("interests", {"query": "Синтетический интерес"})
        state = (await self.request("state", {})).json()
        interest = next(q for q in state["interests"] if q["query"] == "Синтетический интерес")
        await save("interest/pause", {"id": interest["id"]})
        await save("interest/remove", {"id": interest["id"]})
        state = (await self.request("state", {})).json()
        self.assertNotIn(interest["id"], [item["id"] for item in state["interests"]])
        self.assertEqual(state["jobs"], [])
        with storage.db(self.f.path, read_only=True) as db:
            self.assertEqual(storage.meta(db, "photo-assignment:" + offer["lot"]), offer["photos"][:1])

    async def test_optional_actions(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write", "settings", "jobs", "monitoring", "history", "categories", "vk-import"))
        async def save(action, body, status=200):
            challenge = (await self.request(action, body)).json()["challenge"]
            response = await self.request(action, body, challenge=challenge, pin=gate.PIN)
            self.assertEqual(response.status_code, status, action)

        await save("schedule", {"hour": 17, "monitor": False, "active": False})
        await save("notifications/settings", {"hold": True, "price_rub": 123})
        await save("watchpilot", {"mode": "stop"})
        initial = (await self.request("state", {})).json()
        await save("research", {"id": initial["shops"][0]["id"]})
        await save("interest/refresh", {"id": initial["interests"][0]["id"]})
        await save("vk/history/stop", {})
        await save("interests", {"kind": "NSFW", "query": "Проверка", "months": 0})
        state = (await self.request("state", {})).json()
        self.assertEqual(state["config"]["schedule"]["hour"], 17)
        self.assertTrue(state["config"]["notificationsHeld"])
        self.assertEqual(state["config"]["notificationSettings"]["settings"]["price_rub"], 123)
        self.assertFalse(state["watchpilot"]["active"])
        self.assertEqual(len(state["jobs"]), 2)
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write",))
        category = next(q for q in state["interests"] if q["kind"] == "NSFW")
        body = {"id": category["id"], "kind": "Тема", "query": "Проверка"}
        await save("interests", body, 403)
        self.assertIn(category, (await self.request("state", {})).json()["interests"])

    async def test_topic_alias_requires_category_grant_even_when_editing_an_old_interest(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write", "jobs"))
        for body in ({"query": " NSFW "}, {"kind": "Тема", "query": "#nsfw"}):
            self.assertEqual((await self.request("interests", body)).status_code, 403)
        with storage.db(self.f.path) as db:
            identifier = storage.save(db, 'interests', dict(kind='Тема', query='nsfw', paused=True))
        for action, body in (("interests", {"id": identifier, "kind": "Тема", "query": "Regular"}),
                             ("interest/remove", {"id": identifier}), ("interest/pause", {"id": identifier})):
            challenge = (await self.request(action, body)).json()["challenge"]
            reply = await self.request(action, body, challenge=challenge, pin=gate.PIN)
            self.assertEqual(reply.status_code, 403)
        with storage.db(self.f.path, read_only=True) as db:
            self.assertTrue(storage.get(db, 'interests', identifier)['paused'])

    async def test_sleep_during_write(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write",))
        hub = self.f.app.hub
        family = next(iter((await self.request("state", {})).json()["collection"]))
        body = {"key": family, "status": "remove"}
        challenge = (await self.request("collection", body)).json()["challenge"]
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        original = hub.execute

        def paused(*args):
            started.set()
            try:
                release.wait(4)
                return original(*args)
            finally:
                finished.set()

        with patch.object(hub, "execute", paused):
            write = asyncio.create_task(self.request("collection", body, challenge=challenge, pin=gate.PIN))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                for action in ("sleep", "resume"):
                    response = await self.client.post("/access/" + action, headers=self.headers, json={})
                    self.assertEqual(response.status_code, 200)
            finally:
                release.set()
            self.assertEqual((await write).status_code, 401)
            self.assertTrue(await asyncio.to_thread(finished.wait, 3))
        self.assertIn(family, (await self.request("state", {})).json()["collection"])

    async def test_restrict_media_grants(self):
        name = "/api/media/" + "a" * 64 + ".png"
        with storage.db(self.f.path) as db:
            db.execute("UPDATE editions SET note=?", (name,))
        state = (await self.request("state", {})).json()
        self.assertNotIn(name, state["media"])
        self.assertEqual(len(state["media"]), 2)

    async def test_expiry_rolls_back(self):
        self.f.app.hub.close()
        self.f.app.hub = Hub(self.f.path, ("write",))
        hub = self.f.app.hub
        state = (await self.request("state", {})).json()
        family = next(iter(state["collection"]))
        operation = hub.prepare("collection", {"key": family, "status": "remove"})
        self.assertEqual(hub.execute("collection", operation, iter([True, False]).__next__).status_code, 401)
        self.assertIn(family, (await self.request("state", {})).json()["collection"])


async def chrome():
    with tempfile.TemporaryDirectory() as folder, socket.socket() as listener, patch.dict(
            os.environ, FIGURES_HUB_HOME=folder, TIRAZH_DATA=folder, TIRAZH_CODEX="0",
            FIGURES_HUB_ALERTS="0", TIRAZH_TG_SESSION="", TIRAZH_TG_API_ID="",
            TIRAZH_TG_API_HASH="", TIRAZH_BOT_TOKEN="", TIRAZH_CHAT_ID=""):
        f = fixture(folder)
        local = Path(folder) / "local"
        local.mkdir()
        baseline = fixture(local)
        baseline.app.hub.close()
        original = app.create_app(local, background=False)
        if "--write" in sys.argv:
            f.app.hub.close()
            f.app.hub = Hub(f.path, ("write",))
        if "--permissions" in sys.argv:
            f.app.hub.close()
            f.app.hub = Hub(f.path, ("write", "settings", "jobs", "monitoring", "history", "categories", "vk-import"))
        listener.bind(("127.0.0.1", 0))

        async def finish_test_job():
            # Simulate a separate worker completing a queued test job.
            while not server.should_exit:
                await asyncio.sleep(0.25)
                with storage.db(f.path, read_only=True) as db:
                    jobs = [job for job in storage.rows(db, "jobs") if job["kind"] == "feed"]
                if jobs:
                    await asyncio.sleep(2)
                    with storage.db(f.path) as db:
                        storage.save(db, "jobs", dict(jobs[0], state="Готово"))
                    return

        async def serve(scope, receive, send):
            target = original if dict(scope["headers"]).get(b"host") == b"127.0.0.1:8787" else f.app
            await target(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(serve, lifespan="off", ws="none", proxy_headers=False,
                                               access_log=False, log_level="critical"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        job = asyncio.create_task(finish_test_job())
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("fixture failed")
                await asyncio.sleep(.02)
            env = dict(os.environ, FH_TEST_PORT=str(listener.getsockname()[1]),
                       FH_TEST_WRITE=str(int("write" in f.app.hub.permissions)),
                       FH_TEST_OPTIONAL=str(int("--permissions" in sys.argv)),
                       FH_TEST_AUTH=json.dumps(dict(f.credentials(), backup=f.codes[0])))
            result = await asyncio.to_thread(subprocess.run, [shutil.which("node"), "tests/fh_hub.cjs"],
                env=env, capture_output=True, timeout=150, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            print(result.stdout.decode('utf8'), result.stderr.decode('utf8'), flush=True)
            result.check_returncode()
            if "write" in f.app.hub.permissions:
                def saved(path):
                    with storage.db(path, read_only=True) as db:
                        return (list(map(tuple, db.execute("SELECT key,note FROM editions ORDER BY key"))),
                                list(map(tuple, db.execute("SELECT family,status FROM collection_items"))),
                                [(shop["name"], shop["tariffs"]) for shop in storage.rows(db, "shops")],
                                storage.meta(db, "notifications:settings"), storage.meta(db, "notifications:hold"))
                assert saved(baseline.path) == saved(f.path)
                print("Database parity OK")
        finally:
            server.should_exit = True
            await task
            await job
            f.app.hub.close()


if __name__ == "__main__":
    if "--chrome" in sys.argv:
        asyncio.run(chrome())
    else:
        unittest.main()
