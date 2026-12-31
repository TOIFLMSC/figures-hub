"""Loopback-only public surface. Exactly one process owns the in-memory windows."""

import asyncio
from dataclasses import dataclass, field
import ipaddress
import json
from pathlib import Path
import re
import secrets
import time

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import library
from .protection import COOKIE, LOCK, TRUST, Expired, Proof, Throttled, digest, required

HOST = "anime-figures.toinex.com"
WEB = Path(__file__).with_name("web")
ASSETS = {
    "/": ("index.html", "text/html"),
    **{f"/marin-{n}.png": (f"marin-{n}.png", "image/png") for n in (16, 32)},
    "/access.js": ("access.js", "text/javascript"),
    "/access.css": ("access.css", "text/css"),
    "/app.webmanifest": ("app.webmanifest", "application/manifest+json"),
    **{f"/icon-{n}.png": (f"icon-{n}.png", "image/png") for n in (180, 192, 512)},
}
SECURITY = {
    "cache-control": "private, no-store",
    "content-security-policy": "default-src 'self'; img-src 'self' blob:; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'; worker-src 'none'",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cross-origin-resource-policy": "same-origin",
    "x-frame-options": "DENY",
}
CONTROLS = {"lock", "sleep", "resume", "active", "check", "devices", "revoke", "logout"}
LIMITS = {"login": 96, "password": 512, "pin": 6, "code": 32}


FLOW_COOKIE = "__Host-figures-flow"
FLOW_TTL = 180
STAGES = {"full": {"login", "password"}, "code": {"code"}, "pin": {"pin"}}


@dataclass
class Flow:
    proof: Proof
    stage: str
    binding: str
    source: str
    browser: str
    until: float
    failures: int = 0
    verified: float | None = None


@dataclass
class Window:
    device: str
    until: float
    sleeping: bool = False
    tasks: set = field(default_factory=set)
    grants: dict = field(default_factory=dict)
    photo_names: dict = field(default_factory=dict)
    library_identity: tuple | None = None
    timer: asyncio.TimerHandle | None = None
    cards: list | None = None
    load: asyncio.Lock = field(default_factory=asyncio.Lock)
    confirmation: tuple | None = None
    state_task: asyncio.Task | None = None
    generation: int = 0


def trust(response, token):
    response.set_cookie(COOKIE, token, max_age=TRUST, secure=True, httponly=True, samesite="strict")
    return response


def allowed(req):
    h = req.headers
    if not req.client or req.client.host != "127.0.0.1" or "upgrade" in h:
        return False
    origin = "https://" + HOST
    if (h.getlist("host") != [HOST] or "authorization" in h
            or h.getlist("origin") not in ([], [origin])
            or h.getlist("sec-fetch-site") not in ([], ["none"], ["same-origin"])
            and req.scope["path"] != "/"):
        return False
    if req.method == "POST":
        return (h.getlist("origin") == [origin] and h.getlist("x-figures") == ["1"]
                and h.getlist("content-type") == ["application/json"])
    return req.method == "GET"


async def payload(req, *, vk_import=False):
    size = req.headers.getlist("content-length")
    limit = 262144 if req.scope["path"] == "/hub" else 4096
    if vk_import:
        limit = 8_000_000
    if len(size) != 1 or not re.fullmatch("[0-9]{1,7}", size[0]) or int(size[0]) > limit:
        raise ValueError
    body = bytearray()
    async for part in req.stream():
        body.extend(part)
        if len(body) > int(size[0]):
            raise ValueError
    if len(body) != int(size[0]):
        raise ValueError

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    data = json.loads(body, object_pairs_hook=unique)
    if not isinstance(data, dict) or vk_import and data.get("action") != "vk/import":
        raise ValueError
    return data


def media_range(header, size):
    if not header:
        return 0, size
    match = re.fullmatch(r"bytes=([0-9]{0,16})-([0-9]{0,16})", header)
    if not match or not any(match.groups()):
        raise ValueError
    first, last = match.groups()
    start = int(first) if first else max(0, size - int(last))
    stop = min(size, int(last) + 1) if first and last else size
    if start >= stop:
        raise ValueError
    return start, stop


class Portal:
    def __init__(self, owner, path, *, monotonic=time.monotonic, hub=None):
        self.hub = hub
        self.owner = owner
        self.library = library.Library(path)
        self.now = monotonic
        self.windows = {}
        self.auth = asyncio.Lock()
        self.flows = {}
        self.build = None

    def arm(self, key, window):
        if window.timer:
            window.timer.cancel()
        window.until = self.now() + LOCK
        window.timer = asyncio.get_running_loop().call_later(LOCK, self.drop, key)

    def drop(self, key):
        window = self.windows.pop(key, None)
        if window:
            if window.timer:
                window.timer.cancel()
            if window.state_task:
                window.state_task.cancel()
            for task in window.tasks.copy():
                if task != asyncio.current_task():
                    task.cancel()

    def sweep(self, valid=None):
        self.flows = {k: f for k, f in self.flows.items() if self.now() < f.until}
        for key, window in list(self.windows.items()):
            if self.now() >= window.until or valid is not None and window.device not in valid:
                self.drop(key)

    def valid(self, key, token):
        window = self.windows.get(key)
        if window and self.now() < window.until:
            row = self.owner.device(token)
            if required(row, self.owner.clock()) == "pin" and row["id"] == window.device:
                return window
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        req = Request(scope, receive)
        started = False
        security = SECURITY
        if self.hub and scope["path"] == "/":
            nonce = secrets.token_urlsafe(24)
            policy = SECURITY["content-security-policy"]
            security = dict(SECURITY, **{"content-security-policy":
                policy + f"; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'"})
            scope["hub_nonce"] = nonce

        async def secure(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"] = list(message["headers"])
                message["headers"].extend((k.encode(), v.encode()) for k, v in security.items())
            await send(message)

        try:
            if not allowed(req):
                response = Response(status_code=403)
            elif scope.get("query_string") or scope.get("raw_path", b"") != scope["path"].encode():
                response = Response(status_code=404)
            else:
                response = await self.dispatch(req, secure)
            if response is not None:
                await response(scope, receive, secure)
        except asyncio.CancelledError:
            if started:
                # Terminate a partial response without sending another private chunk.
                await secure({"type": "http.response.body", "body": b"", "more_body": False})
            else:
                await Response(status_code=401)(scope, receive, secure)
        except Exception:
            if not started:
                await Response(status_code=503)(scope, receive, secure)

    async def dispatch(self, req, send):
        self.sweep()
        path = req.scope["path"]
        token = req.cookies.get(COOKIE, "")
        if req.method == "GET":
            if path in ASSETS:
                name, mime = ASSETS[path]
                content = (WEB / name).read_bytes()
                if self.hub and path == "/":
                    content = content.replace(b'<script defer', f'<script nonce="{req.scope["hub_nonce"]}" defer'.encode())
                if self.hub and path == "/access.js":
                    content = b'(() => {\n' + content + (WEB / "hub.js").read_bytes() + b'\n})();'
                return Response(content, media_type=mime)
            if self.hub and path in ("/static/atlas.png", "/static/marin.png"):
                from .hub import STATIC
                return Response((STATIC / Path(path).name).read_bytes(), media_type="image/png")
            if path == "/access/state":
                return self.state(req, token)
            if not re.fullmatch(r"/photo/[0-9a-f]{32}", path):
                return Response(status_code=404)
        else:
            action = path.removeprefix("/access/")
            if path == ("/library" if self.hub else "/hub"):
                return Response(status_code=404)
            if path not in ("/hub", "/library", "/access/unlock") and path not in {
                "/access/" + a for a in CONTROLS
            }:
                return Response(status_code=404)
            vk_import = req.headers.getlist("x-figures-import") == ["1"]
            if vk_import:
                if path != "/hub" or "vk/import" not in self.hub.actions:
                    return Response(status_code=403)
                keys = req.headers.getlist("x-window")
                window = self.valid(digest(keys[0]), token) if len(keys) == 1 else None
                if not window or window.sleeping:
                    return Response(status_code=401)
            try:
                data = await payload(req, vk_import=vk_import)
            except ValueError:
                return Response(status_code=400)
            if action == "unlock":
                return await self.unlock(req, token, data)
            if action == "logout":
                if data:
                    return Response(status_code=400)
                self.owner.logout(token)
                browser = digest(req.cookies.get(FLOW_COOKIE, ""))
                self.flows = {k: f for k, f in self.flows.items() if f.browser != browser}
                with self.owner.tx(False) as db:
                    self.sweep({row[0] for row in db.execute("SELECT id FROM devices")})
                response = JSONResponse({})
                for cookie in (COOKIE, FLOW_COOKIE):
                    response.delete_cookie(cookie, secure=True, httponly=True, samesite="strict")
                return response

        keys = req.headers.getlist("x-window")
        if len(keys) != 1:
            return Response(status_code=401)
        key = digest(keys[0])
        window = self.valid(key, token)
        if not window or window.sleeping and path not in ("/access/resume", "/access/lock"):
            return Response(status_code=401)
        if path.startswith("/access/"):
            return self.control(action, data, window, key, token)

        task = asyncio.current_task()
        window.tasks.add(task)
        try:
            if path == "/hub":
                response = await self.application(req, window, key, token, data)
            elif path == "/library":
                response = await self.listing(window, data)
            else:
                response = await self.photo(req, window, path[7:])
            if not self.valid(key, token) or window.sleeping:
                return Response(status_code=401)
            if isinstance(response, Response):
                return response
            headers, content = response
            # A lock or revocation can end the stream early. Let ASGI frame the
            # response so the final empty chunk never contradicts Content-Length.
            headers["headers"] = [(k, v) for k, v in headers["headers"] if k != b"content-length"]
            await send(headers)
            for offset in range(0, len(content), 65536):
                if not self.valid(key, token) or window.sleeping:
                    raise asyncio.CancelledError
                more = offset + 65536 < len(content)
                await send({"type": "http.response.body", "body": content[offset:offset + 65536],
                            "more_body": more})
                if more:
                    await asyncio.sleep(0)
        finally:
            window.tasks.discard(task)

    @staticmethod
    def binding(req, token, browser):
        keys = req.headers.getlist("x-login-window")
        if len(keys) != 1 or not re.fullmatch("[0-9a-f]{64}", keys[0]):
            return None
        return digest(json.dumps([keys[0], token, browser]))

    def issue(self, flow, status=200):
        value = secrets.token_urlsafe(32)
        self.flows[digest(value)] = flow
        return JSONResponse({"mode": flow.stage, "state": value}, status_code=status)

    @staticmethod
    def source(req):
        ips = req.headers.getlist("x-figures-ip")
        if len(ips) == 1:
            try:
                return str(ipaddress.ip_address(ips[0]))
            except ValueError:
                pass
        return None

    def state(self, req, token):
        if "x-login-window" not in req.headers:
            return JSONResponse({"mode": required(self.owner.device(token), self.owner.clock())})
        browser = req.cookies.get(FLOW_COOKIE, "")
        fresh = not re.fullmatch("[A-Za-z0-9_-]{43}", browser)
        if fresh:
            browser = secrets.token_urlsafe(32)
        binding = self.binding(req, token, browser)
        if not binding or req.headers.getlist("x-figures") != ["1"]:
            return Response(status_code=403)
        if self.auth.locked():
            return Response(status_code=429)
        source = self.source(req)
        if not source:
            return Response(status_code=403)
        self.flows = {key: flow for key, flow in self.flows.items() if flow.binding != binding}
        browser_id = digest(browser)
        if (len(self.flows) >= 64 or
                sum(f.source == source for f in self.flows.values()) >= 8 or
                sum(f.browser == browser_id for f in self.flows.values()) >= 8):
            return Response(status_code=429)
        proof = self.owner.begin(token)
        response = self.issue(Flow(proof, proof.mode, binding, source, browser_id, self.now() + FLOW_TTL))
        if self.hub and proof.device and proof.mode in ("pin", "code"):
            self.hub.prime_library()
        if fresh:
            response.set_cookie(FLOW_COOKIE, browser, secure=True, httponly=True, samesite="strict")
        return response

    async def unlock(self, req, token, data):
        state = req.headers.getlist("x-login-state")
        if len(state) != 1:
            return Response(status_code=400)
        key = digest(state[0])
        flow = self.flows.get(key)
        binding = self.binding(req, token, req.cookies.get(FLOW_COOKIE, ""))
        if not flow or binding != flow.binding:
            return Response(status_code=409)
        if data.keys() != STAGES[flow.stage] or any(
                not isinstance(v, str) or not v or len(v) > LIMITS[k] for k, v in data.items()):
            return Response(status_code=400)
        address = self.source(req)
        if not address:
            return Response(status_code=403)
        if address != flow.source:
            self.flows.pop(key, None)
            return Response(status_code=409)
        if self.auth.locked():
            return Response(status_code=429)
        ua = req.headers.get("user-agent", "")
        name = next((s for s in ("iPad", "iPhone", "Android", "Windows", "Macintosh", "Linux")
                     if s in ua), "Браузер")
        async with self.auth:
            def alive():
                return self.flows.get(key) is flow and self.now() < flow.until

            try:
                result = await asyncio.to_thread(
                    self.owner.step, flow.proof, flow.stage, token, data, address, name,
                    alive, flow.verified)
            except Throttled:
                if not alive() or self.owner.begin(token) != flow.proof:
                    self.flows.pop(key, None)
                    return Response(status_code=409)
                return Response(status_code=429)
            except Expired:
                self.flows.pop(key, None)
                return Response(status_code=409)
            except BaseException:
                self.flows.pop(key, None)
                raise
            if self.flows.pop(key, None) is not flow:
                # Logout can race the commit before the browser receives the new cookie.
                if flow.proof.mode == "full" and flow.stage == "pin" and result:
                    self.owner.logout(result)
                return Response(status_code=409)
            with self.owner.tx(False) as db:
                self.sweep({row[0] for row in db.execute("SELECT id FROM devices")})
            if not result:
                flow.failures += 1
                if flow.failures >= 5 or self.now() >= flow.until or self.owner.begin(token) != flow.proof:
                    return Response(status_code=409)
                return self.issue(flow, 401)
            if flow.stage != "pin":
                if self.now() >= flow.until or self.owner.begin(token) != flow.proof:
                    return Response(status_code=409)
                if flow.stage == "code":
                    flow.verified = result
                    flow.stage = "pin"
                else:
                    flow.stage = result
                    if self.hub and flow.proof.mode == "full":
                        self.hub.prime_library()
                return self.issue(flow)
            if flow.proof.mode == "full":
                self.flows = {k: f for k, f in self.flows.items() if f.browser != flow.browser}
            token = result
            device = self.owner.device(token)
            if not device or required(device, self.owner.clock()) != "pin":
                return Response(status_code=409)
            while len(self.windows) >= 32:
                self.drop(next(iter(self.windows)))
            value = secrets.token_urlsafe(32)
            key = digest(value)
            self.windows[key] = Window(device["id"], self.now() + LOCK)
            self.arm(key, self.windows[key])
            return trust(JSONResponse({"window": value}), token)

    def control(self, action, data, window, key, token):
        if action == "revoke":
            target = data.get("target")
            if not isinstance(target, str) or not re.fullmatch("others|[0-9a-f]{24}", target):
                return Response(status_code=400)
        elif data:
            return Response(status_code=400)
        if action == "lock":
            self.drop(key)
        elif action == "sleep":
            window.confirmation = None
            window.generation += 1
            if window.state_task:
                window.state_task.cancel()
                window.state_task = None
            window.sleeping = True
            self.arm(key, window)
            for task in window.tasks.copy():
                task.cancel()
        elif action == "resume":
            if not window.sleeping:
                return Response(status_code=409)
            window.sleeping = False
            self.arm(key, window)
        elif action in ("active", "devices", "revoke"):
            rows = self.owner.control(token, window.device, action, data.get("target", ""))
            if action == "revoke" and rows is not None:
                self.flows = {k: f for k, f in self.flows.items()
                              if f.proof.device == window.device or
                              data["target"] != "others" and f.proof.device != data["target"]}
            if rows is None:
                return Response(status_code=401)
            if action == "active":
                self.arm(key, window)
                return trust(JSONResponse({}), token)
            self.sweep({row["id"] for row in rows})
            return JSONResponse({"devices": rows})
        return JSONResponse({})

    async def application(self, req, window, key, token, data):
        from fastapi import HTTPException
        if not data:
            return Response(self.hub.layout, media_type="application/json")
        action, body = data.get("action"), data.get("body")
        if not isinstance(action, str) or not isinstance(body, dict):
            return Response(status_code=400)
        try:
            operation = self.hub.prepare(action, body)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, exc.status_code)
        except ValueError:
            return JSONResponse({"detail": "Проверьте поля и допустимые значения."}, 422)

        generation = window.generation

        def alive():
            return self.valid(key, token) is window and not window.sleeping and window.generation == generation

        if action in self.hub.actions:
            if window.state_task:
                return JSONResponse({"detail": "Дождитесь обновления библиотеки."}, 409)
            address = self.source(req)
            if not address:
                return Response(status_code=403)
            try:
                binding = digest(json.dumps([action, body, address], sort_keys=True, allow_nan=False))
            except ValueError:
                return Response(status_code=400)
            if data.keys() == {"action", "body"}:
                challenge = secrets.token_urlsafe(24)
                window.confirmation = (digest(challenge), binding, self.now() + 60)
                return JSONResponse({"challenge": challenge, "label": self.hub.label(action, body)})
            if data.keys() != {"action", "body", "challenge", "pin"} or not all(
                    isinstance(data[k], str) for k in ("pin", "challenge")):
                return Response(status_code=400)
            pending, window.confirmation = window.confirmation, None
            if not pending or pending[:2] != (digest(data["challenge"]), binding) or self.now() >= pending[2]:
                return JSONResponse({"detail": "Подтверждение истекло. Повторите действие."}, 409)
            if not re.fullmatch("[0-9]{6}", data["pin"]):
                return Response(status_code=400)
            if self.auth.locked():
                return Response(status_code=429)
            async with self.auth:
                try:
                    proof = self.owner.begin(token)
                    if proof.mode != "pin":
                        return Response(status_code=401)
                    result = await asyncio.to_thread(self.owner.step, proof, "pin", token,
                        {"pin": data["pin"]}, address, "", lambda: alive() and self.now() < pending[2])
                except Expired:
                    return Response(status_code=401)
                except Throttled:
                    return JSONResponse({"detail": "Подождите перед повтором."}, 429)
                if not result:
                    return JSONResponse({"detail": "Неверный PIN. Повторите действие."}, 403)
        elif data.keys() != {"action", "body"}:
            return Response(status_code=400)
        if action == "state":
            # A large library can outlast the proxy's response deadline.
            if window.state_task is None:
                # Only the current window can reuse its grants for retained photos.
                operation[1]["previous_grants"] = window.grants
                operation[1]["previous_library"] = window.library_identity
                window.state_task = asyncio.create_task(asyncio.to_thread(
                    self.hub.execute, action, operation, alive))
            task = window.state_task
            # Keep the first request open within the proxy deadline. Poll only for long builds.
            done, _ = await asyncio.wait({task}, timeout=20)
            if not done:
                return JSONResponse({"pending": True}, 202)
            if window.state_task is not task:
                return Response(status_code=409)
            window.state_task = None
            result = task.result()
        else:
            result = await asyncio.to_thread(self.hub.execute, action, operation, alive)
        if isinstance(result, Response):
            return result
        response, grants = result
        if action == "state":
            window.grants = grants
            window.photo_names = {grant: path for path, grant in grants.items()}
            window.library_identity = response.library_identity
            return ({"type": "http.response.start", "status": 200, "headers": response.raw_headers},
                    response.body)
        return response

    async def snapshot(self):
        # A cancelled client must not start another scan while the first thread is busy.
        if self.build is None:
            self.build = asyncio.create_task(asyncio.to_thread(self.library.snapshot))
            self.build.add_done_callback(self.finished)
        return await asyncio.shield(self.build)

    def finished(self, task):
        self.build = None
        if not task.cancelled():
            task.exception()

    async def listing(self, window, data):
        query = data.get("query", "")
        offset = data.get("offset", 0)
        favorite, collection = data.get("favorite", False), data.get("collection", False)
        if (not isinstance(query, str) or len(query) > 160 or type(offset) is not int
                or offset < 0 or type(favorite) is not bool or type(collection) is not bool):
            return Response(status_code=400)
        async with window.load:
            if window.cards is None:
                window.cards = await self.snapshot()
            return JSONResponse(library.page(window.cards, query, favorite, collection, offset, window.grants))

    async def photo(self, req, window, grant):
        name = (window.photo_names.get(grant) if self.hub else
                next((n for n, value in window.grants.items() if value == grant), None))
        if not name:
            return Response(status_code=404)
        if self.hub:
            name = name.removeprefix("/api/media/")
        content = await asyncio.to_thread(self.library.read, name)
        if not content:
            return Response(status_code=404)
        header = req.headers.get("range")
        size = len(content)
        try:
            start, stop = media_range(header, size)
        except ValueError:
            return Response(status_code=416, headers={"content-range": f"bytes */{size}"})
        ext = name.rsplit(".", 1)[1]
        mime = "image/jpeg" if ext == "jpg" else "image/" + ext
        response = Response(status_code=206 if header else 200, media_type=mime,
                            headers={"accept-ranges": "bytes", "content-length": str(stop - start)})
        if header:
            response.headers["content-range"] = f"bytes {start}-{stop - 1}/{size}"
        return {"type": "http.response.start", "status": response.status_code,
                "headers": response.raw_headers}, content[start:stop]
