"""Local application handlers behind the portal. No HTTP proxy or worker lifespan."""

import gzip
import inspect
import logging
from pathlib import Path
import re
import secrets
import sqlite3
from threading import Lock
from time import monotonic
import zlib

from fastapi import HTTPException
from pydantic import ValidationError
from starlette.responses import JSONResponse, Response

import albums
import app
import family_category
import storage

STATIC = Path(__file__).resolve().parents[1] / "static"
ACTIONS = {
    "repost/dismiss": "Убрать пересланное объявление из избранного",
    "collection": "Изменить статус коллекции",
    "family/favorite": "Изменить избранное семейства",
    "edition": "Изменить заметку или избранное",
    "save": "Сохранить результат поиска",
    "searches": "Поиск по сохранённым предложениям",
    "interests": "Сохранить интерес и пересчитать совпадения",
    "interest/pause": "Переключить паузу интереса",
    "interest/remove": "Удалить интерес и его совпадения",
    "shops": "Сохранить магазин и пересчитать цены",
    "tariffs": "Изменить тарифы и пересчитать цены",
    "verify": "Изменить отметку проверки цены",
    "parcel": "Изменить параметры посылки",
    "listing/photos": "Изменить привязку фотографий",
    "listing/move": "Перенести предложение",
    "family/move": "Изменить состав семейства",
    "nsfw/review": "Сохранить решение по категории",
    "nsfw/listing": "Изменить категорию предложения",
}
OPTIONAL = {
    "settings": {
        "schedule": "Изменить расписание и лимиты сбора",
        "notifications/settings": "Изменить настройки отправки в Telegram",
    },
    "jobs": {
        "jobs/retry-initial": "Повторить первичный поиск с возможным расходом лимита",
        "repost/choose": "Добавить фигурку в избранное и запустить поиск по персонажу",
        "compare": "Поставить сравнение в очередь",
        "research": "Поставить исследование магазина в очередь",
        "interest/refresh": "Обновить интерес",
        "interest/more": "Искать глубже",
    },
    "monitoring": {"watchpilot": "Изменить режим мониторинга"},
    "history": {
        "vk/history/visible": "Запустить сбор истории VK",
        "vk/history/retry": "Повторить сбор истории VK",
        "vk/history/stop": "Остановить сбор истории VK",
        "vk/history/verified": "Начать проверенный проход VK в одном окне",
        "vk/history/verified?parallel=1": "Перейти к одному окну VK",
        "vk/history/verified?parallel=3": "Перейти к трём окнам VK",
    },
    "categories": {},
    "vk-import": {"vk/import": "Импортировать публикации VK и поставить обработку в очередь"},
}
READS = {"state", "markets", "estimate", "nsfw/reviews"}
READ_ONLY = "Веб-доступ только для чтения. Изменения доступны на домашнем ПК."
LOCAL_ONLY = "Это действие доступно только на домашнем ПК."


def layout():
    html = (STATIC / "index.html").read_text("utf8")

    def assets(pattern):
        return [(STATIC / name).read_text("utf8") for name in re.findall(pattern, html)]

    return dict(html=html, styles=assets(r'href="/static/(\w+\.css)"'),
                scripts=assets(r'src="/static/(\w+\.js)"'))


PRIVATE = {"invite", "thread_id", "token", "password", "session", "api_hash", "api_key",
           "secret", "bot_token", "extension_key", "raw", "posts"}
UNSAFE_URL = re.compile(r"^\s*(?:javascript|data|vbscript|file):", re.I)


MEDIA = {"photos", "shared_photos", "gallery_cache", "portrait", "family_cover"}
GZIP_THRESHOLD = 256_000


def project(value, paths, image=False):
    """Remove private control data and collect eligible paths without issuing grants."""
    if isinstance(value, list):
        return [project(v, paths, image) for v in value]
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if k.lower() in PRIVATE and not (k == "posts" and type(v) is int):
                continue
            if k == "error" and v:
                result[k] = "Ошибка. Подробности на ПК."
            elif isinstance(v, (dict, list, str)):
                result[k] = project(v, paths, image or k in MEDIA)
            else:
                result[k] = v
        return result
    if isinstance(value, str):
        if image and value.startswith("/api/media/"):
            if albums.FILE.fullmatch(value.removeprefix("/api/media/")):
                paths.add(value)
        if ":" in value and UNSAFE_URL.match(value):
            return ""
    return value


class PreparedLibrary:
    """A single generation's sanitized JSON prefix, independent of window grants."""
    def __init__(self, rows):
        self.generation = getattr(rows, "generation", None)
        paths = set()
        self.prefix = b'{"library":' + JSONResponse(project(rows, paths)).body
        # Compact clients collect the same distinct paths under MEDIA fields
        # and sort them lexicographically (the allowed filenames are ASCII).
        self.paths = tuple(sorted(paths))
        self.compressor = None
        if len(self.prefix) > GZIP_THRESHOLD:
            # Copy the unfinished stream for each response. The caller's suffix
            # supplies the final checksum and length for one complete gzip member.
            self.compressor = zlib.compressobj(level=3, wbits=31)
            self.prefix = self.compressor.compress(self.prefix) + self.compressor.flush(zlib.Z_SYNC_FLUSH)

    def response(self, data, compact):
        suffix = None if self.compressor else JSONResponse(data).body
        if compact and self.paths and (self.compressor or len(self.prefix) + len(suffix) > GZIP_THRESHOLD):
            extra = data["media"].copy()
            data["mediaIds"] = [extra.pop(path) for path in self.paths]
            data["media"] = extra
            suffix = None
        if suffix is None:
            suffix = JSONResponse(data).body
        suffix = b"," + suffix[1:]
        if self.compressor:
            stream = self.compressor.copy()
            body = self.prefix + stream.compress(suffix) + stream.flush()
            return Response(body, media_type="application/gzip")
        return state_response(self.prefix + suffix)


def state_response(content):
    if len(content) > GZIP_THRESHOLD:
        return Response(gzip.compress(content, compresslevel=3), media_type="application/gzip")
    return Response(content, media_type="application/json")


class Hub:
    def __init__(self, path, permissions=()):
        permissions = frozenset(permissions)
        if not permissions <= OPTIONAL.keys() | {"write"}:
            raise ValueError("Unknown web permission")
        if "vk-import" in permissions and "jobs" not in permissions:
            raise ValueError("VK import requires jobs")
        if permissions and "write" not in permissions:
            raise ValueError("Additional permissions require write")
        self.actions = ACTIONS.copy() if "write" in permissions else {}
        for permission in permissions - {"write"}:
            self.actions.update(OPTIONAL[permission])
        if "jobs" in permissions:
            for action in ("edition", "family/favorite", "shops", "searches", "interests", "interest/pause"):
                self.actions[action] += " с возможным запуском внешнего сбора"
        for action in ("interests", "shops", "interest/pause"):
            if action in self.actions:
                self.actions[action] += ". Изменение повлияет на сбор по расписанию."
        self.permissions = permissions
        path = Path(path).resolve(strict=True)
        if path.name != "personal.sqlite" or not path.is_file():
            raise ValueError("Expected personal.sqlite")
        self.layout = JSONResponse(layout()).body
        # SQLite data_version is comparable only on the same connection.
        self.observer = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        self.observer.execute("PRAGMA query_only=ON")
        self.busy = Lock()
        self.handlers = {}
        local = app.create_app(path.parent, background=False, remote=True, permissions=permissions)
        self._prime = local.state.prime_library
        self._warm_lock = Lock()
        self._worker = None
        self._next_warmup = 0
        self._prepare_lock = Lock()
        self._prepared = None
        routes = {route.path: route.endpoint for route in local.routes if hasattr(route, "endpoint")}
        for name in READS | self.actions.keys():
            route = "/api/" + ("interest/{action}" if name.startswith("interest/") else name)
            endpoint = routes[route.partition("?")[0]]
            model = inspect.signature(endpoint).parameters.get("data")
            self.handlers[name] = (endpoint, model.annotation if model else None)

    def prime_library(self):
        # The login path must never wait for the projection or its encoder.
        with self._warm_lock:
            now = monotonic()
            if not self._prime or (self._worker and self._worker.is_alive()) or now < self._next_warmup:
                return
            self._next_warmup = now + 15
            try:
                self._worker = self._prime(self._prepare_library)
            except RuntimeError:
                logging.getLogger(__name__).warning("Could not start library warmup")

    def _prepare_library(self, rows):
        with self._prepare_lock:
            generation = getattr(rows, "generation", None)
            if generation is None:
                return PreparedLibrary(rows)
            if not self._prepared or self._prepared.generation is not generation:
                self._prepared = PreparedLibrary(rows)
            return self._prepared

    def close(self):
        with self._warm_lock:
            self._prime = None
        if self._worker:
            self._worker.join()
        self._prepared = None
        self.observer.close()

    def prepare(self, action, body):
        if action not in self.handlers:
            raise HTTPException(403, READ_ONLY if action in ACTIONS else LOCAL_ONLY)
        endpoint, model = self.handlers[action]
        if not model:
            if action == "nsfw/reviews" and body.keys() == {"review"} and type(body["review"]) is int:
                return endpoint, {"review": body["review"]}
            if action == "markets":
                if body.keys() != {"query"} or not isinstance(body["query"], str):
                    raise ValueError
                return endpoint, {"query": body["query"][:180]}
            if action == "state":
                if (body.keys() <= {"revision", "reuseLibrary", "compactMedia"}
                        and body.get("compactMedia", True) is True
                        and body.get("reuseLibrary", True) is True
                        and ("revision" not in body or type(body["revision"]) is int)
                        and ("reuseLibrary" not in body or "revision" in body)):
                    return endpoint, body.copy()
            if body:
                raise ValueError
            if action.startswith("vk/history/verified?parallel="):
                return endpoint, {"parallel": action[-1]}
            return endpoint, {}
        if body.keys() - model.model_fields.keys():
            raise ValueError
        if action == "vk/import" and body.keys() != {"source", "records"}:
            raise ValueError
        values = {"data": model.model_validate(body)}
        if (action == "interests" and "categories" not in self.permissions
                and family_category.is_nsfw(values["data"].model_dump())):
            raise HTTPException(403, LOCAL_ONLY)
        if action.startswith("interest/"):
            values["action"] = action.split("/")[1]
        return endpoint, values

    def label(self, action, body):
        if action == "edition" and body.get("note") is not None:
            return "Сохранить заметку"
        if action == "edition" and "jobs" not in self.permissions:
            return "Изменить избранное"
        if action == "collection" and body.get("status") == "remove":
            return "Удалить из коллекции"
        if action.startswith("nsfw/"):
            return "Подтвердить категорию для взрослых" if body["decision"] == "adult" else "Исключить предложение"
        return self.actions[action]

    def execute(self, action, operation, alive):
        if action not in self.handlers or operation[0] is not self.handlers[action][0]:
            return Response(status_code=403)
        if not self.busy.acquire(blocking=False):
            if action == "state":
                return JSONResponse({"pending": True}, 202)
            return JSONResponse({"detail": "Библиотека занята. Повторите запрос."}, 409)
        try:
            if not alive():
                return Response(status_code=401)
            endpoint, params = operation
            previous = None
            if action == "state":
                compact = params.get("compactMedia")
                previous = params.get("previous_grants")
                last = params.get("previous_library")
                accepted = last if params.get("reuseLibrary") else None
                requested = params.get("revision")
                revision = self.observer.execute("PRAGMA data_version").fetchone()[0]
                # Media changes outside SQLite and date-sensitive data must
                # eventually reach a window even when all workers are idle.
                if requested == revision and last and last[0] == revision and monotonic() - last[3] < 15:
                    return JSONResponse({"unchanged": True})
                params = {}
            marker = storage.commit_guard.set(alive if action in self.actions else None)
            jobs = storage.repost_jobs_allowed.set("jobs" in self.permissions)
            try:
                result = endpoint(**params)
            finally:
                storage.repost_jobs_allowed.reset(jobs)
                storage.commit_guard.reset(marker)
            grants = {}
            if action == "state":
                # Only the last reply served to this window may be reused. A
                # discarded update or a replaced projection forces a full reply.
                result = result.copy()
                rows = result.pop("library")
                generation = getattr(rows, "generation", None)
                reuse = (accepted and accepted[0] == requested and generation is not None
                         and accepted[1] is generation)
                if reuse:
                    grants.update((path, previous[path]) for path in accepted[2])
                else:
                    library = self._prepare_library(rows)
                    for path in library.paths:
                        grants[path] = (previous and previous.get(path)) or secrets.token_hex(16)
                identity = (revision, generation, tuple(grants), monotonic())
            paths = set()
            data = project(result, paths)
            for path in paths - grants.keys():
                grants[path] = (previous and previous.get(path)) or secrets.token_hex(16)
            if action == "state":
                config = data["config"]
                config.pop("botTest", None)
                config["vkBrowserChecks"] = [
                    {k: row[k] for k in ("source", "checked", "jobs", "posts", "dated", "photos", "with_photos")
                     if k in row} for row in config["vkBrowserChecks"]
                ]
                config.pop("vkChecks", None)
                data["revision"] = revision
                if reuse:
                    data["reuseLibrary"] = True
                if reuse and grants == previous:
                    data["reuseMedia"] = True
                else:
                    data["media"] = grants
                response = state_response(JSONResponse(data).body) if reuse else library.response(data, compact)
                response.library_identity = identity
                return response, grants
            return JSONResponse(data), grants
        except PermissionError:
            return Response(status_code=401)
        except LookupError:
            return JSONResponse({"detail": "Запись не найдена. Обновите страницу."}, 404)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, exc.status_code)
        except (ValueError, ValidationError):
            return JSONResponse({"detail": "Проверьте поля и допустимые значения."}, 422)
        finally:
            self.busy.release()
