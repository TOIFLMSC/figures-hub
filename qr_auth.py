"""Single-user Telegram QR login. All temporary state lives on the ASGI event loop."""
from __future__ import annotations

import asyncio
from base64 import b64encode
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from io import BytesIO
import os
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from telethon import TelegramClient, errors
from telethon.sessions import MemorySession, SQLiteSession


def _settings():
    app = os.getenv("TIRAZH_TG_API_ID", "")
    key = os.getenv("TIRAZH_TG_API_HASH", "")
    path = Path(os.getenv("TIRAZH_TG_SESSION", ""))
    if not (re.fullmatch(r"[1-9][0-9]{0,9}", app) and re.fullmatch(r"[0-9a-fA-F]{32}", key)
            and path.is_absolute() and path.suffix == ".session"):
        return None
    try:
        if path.resolve().is_relative_to(Path(__file__).resolve().parent):
            return None
    except (OSError, ValueError):
        return None
    return int(app), key, path


def configured() -> bool:
    return _settings() is not None


def _qr_image(uri: str) -> str:
    import qrcode
    from qrcode.image.svg import SvgPathFillImage

    output = BytesIO()
    qrcode.make(uri, image_factory=SvgPathFillImage, border=4).save(output)
    return "data:image/svg+xml;base64," + b64encode(output.getvalue()).decode("ascii")


def _store(source: MemorySession, destination: Path):
    """Persist only the authorised DC and key. Never overwrite another login."""
    if not source.auth_key or not source.dc_id:
        raise ValueError("Missing Telegram authorisation")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with TemporaryDirectory(dir=destination.parent) as temp:
        staged = Path(temp) / "user.session"
        staged.touch(mode=0o600)
        session = SQLiteSession(str(staged))
        try:
            session.set_dc(source.dc_id, source.server_address, source.port)
            session.auth_key = source.auth_key
            session.save()
        finally:
            session.close()
        if os.name == "nt":
            # Windows rename is atomic and refuses a pre-existing destination.
            staged.rename(destination)
        else:
            os.link(staged, destination)


async def _personal_only(demo: bool = False):
    if demo:
        raise HTTPException(403, "В учебной базе подключения отключены.")


class LoginRouter(APIRouter):
    def __init__(self):
        super().__init__(prefix="/api/telegram", dependencies=[Depends(_personal_only)])
        self.task: asyncio.Task | None = None
        self.password_slot: asyncio.Future | None = None
        self.state = {}
        self.cooldown = 0.0
        self.post("/start")(self.start)
        self.post("/status")(self.status)
        self.post("/password")(self.password)
        self.post("/cancel")(self.cancel)

    def _set(self, status, **details):
        # Replacing the entire response removes the QR on every state transition.
        self.state = {"id": self.state["id"], "status": status, **details}

    async def _validate(self, request):
        # Keep passwords and attempt IDs out of query strings and validation errors.
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "Нужен JSON.") from None
        token = body.get("id") if isinstance(body, dict) else None
        if not (isinstance(token, str) and token.isascii() and token and
                secrets.compare_digest(token, self.state.get("id", ""))):
            raise HTTPException(404, "Попытка входа не найдена.")
        return body

    async def start(self):
        settings = _settings()
        if not settings:
            raise HTTPException(503, "Проверьте локальные настройки Telegram.")
        if self.task and not self.task.done():
            raise HTTPException(409, "Вход уже начат. Завершите его в исходной вкладке.")
        if settings[2].exists():
            raise HTTPException(409, "Сессия уже существует. Повторный вход отключён.")
        if self.cooldown > time.monotonic():
            raise HTTPException(429, "Подождите перед следующей попыткой входа.")
        self.state = {"id": secrets.token_urlsafe(32), "status": "connecting"}
        self.task = asyncio.create_task(self._run(*settings))
        return self.state

    async def status(self, request: Request):
        await self._validate(request)
        return self.state

    async def password(self, request: Request):
        body = await self._validate(request)
        if not self.password_slot or self.password_slot.done():
            raise HTTPException(409, "Telegram сейчас не ожидает пароль.")
        password = body.get("password")
        if not isinstance(password, str) or not 1 <= len(password) <= 1024:
            raise HTTPException(422, "Введите облачный пароль Telegram.")
        self.password_slot.set_result(password)
        self._set("verifying")
        return self.state

    async def cancel(self, request: Request):
        await self._validate(request)
        await self.shutdown()
        return self.state

    async def shutdown(self):
        task = self.task
        if task and not task.done():
            if self.state["status"] in ("connecting", "qr", "password", "verifying"):
                self._set("cancelled")
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _second_factor(self, client):
        deadline = datetime.now(UTC) + timedelta(minutes=3)
        message = "Подтвердите вход облачным паролем Telegram."
        async with asyncio.timeout(180):
            while True:
                self.password_slot = asyncio.get_running_loop().create_future()
                self._set("password", expires=deadline.isoformat(), message=message)
                try:
                    await client.sign_in(password=await self.password_slot)
                    return
                except errors.PasswordHashInvalidError:
                    message = "Неверный пароль. Попробуйте ещё раз."
                finally:
                    self.password_slot = None

    async def _run(self, app_id: int, app_hash: str, target: Path):
        client = None
        try:
            client = TelegramClient(
                MemorySession(), app_id, app_hash, device_model="Figures Hub",
                request_retries=0, connection_retries=0, auto_reconnect=False,
                timeout=10, flood_sleep_threshold=0,
            )
            async with asyncio.timeout(25):
                await client.connect()
                login = await client.qr_login()
            if login.expires <= datetime.now(UTC):
                raise TimeoutError
            self._set("qr", qr=_qr_image(login.url), expires=login.expires.isoformat())
            try:
                # Telethon registers the update handler before yielding to HTTP polling.
                async with asyncio.timeout(90):
                    await login.wait()
            except errors.SessionPasswordNeededError:
                await self._second_factor(client)
            self._set("verifying")
            async with asyncio.timeout(15):
                if not await client.is_user_authorized():
                    raise ValueError("Telegram did not authorise this session")
            _store(client.session, target)
            self._set("connected")
        except errors.FloodWaitError as exc:
            seconds = max(1, exc.seconds)
            self.cooldown = time.monotonic() + seconds
            self._set("error", message=f"Telegram просит повторить через {seconds} с.")
        except (TimeoutError, errors.AuthTokenExpiredError):
            self._set("expired", message="Время ожидания истекло. Запросите новый код.")
        except Exception:
            self._set("error", message="Вход не завершён. Проверьте сеть и локальные настройки.")
        finally:
            if client:
                with suppress(Exception):
                    async with asyncio.timeout(8):
                        await client.disconnect()


def build_router(folder: Path) -> LoginRouter:
    # folder holds catalogue data, not authorisation keys.
    return LoginRouter()
