"""One owner, per-device trust and atomic consumption of second factors."""

import base64
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import re
import secrets
import sqlite3
import time

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from cryptography.fernet import Fernet
import pyotp

DAY = 86400
TRUST = 30 * DAY
LOCK = 300
COOKIE = "__Host-figures"
HASH = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)
PIN = re.compile(r"[0-9]{6}")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def required(device, now):
    if not device or now - device["used"] >= TRUST:
        return "full"
    if now - device["used"] >= 7 * DAY or now - device["verified"] >= TRUST:
        return "code"
    return "pin"


def matches(encoded, value):
    try:
        return HASH.verify(encoded, value)
    except VerificationError:
        return False


def counter(secret, code, now):
    if PIN.fullmatch(code):
        try:
            return pyotp.TOTP(secret).verify_and_get_timecode(code, for_time=now, valid_window=1)
        except pyotp.exceptions.OTPVerificationError:
            pass
    return -1


@dataclass(frozen=True)
class Proof:
    mode: str
    device: str | None
    generation: tuple[int, int]


class Owner:
    def __init__(self, path, key, pepper, *, clock=time.time):
        self.path = path
        self.clock = clock
        self.seal = Fernet(key)
        self.pepper = base64.urlsafe_b64decode(pepper)
        if len(self.pepper) != 32 or self.pepper == base64.urlsafe_b64decode(key):
            raise ValueError("distinct keys required")

    def initialize(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS owner (
                    id INTEGER PRIMARY KEY CHECK(id=1), login TEXT, password TEXT,
                    pin TEXT, secret BLOB, last_counter INTEGER);
                CREATE TABLE IF NOT EXISTS codes (code TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, token TEXT UNIQUE, name TEXT, used REAL,
                    verified REAL, failures INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS limits (
                    bucket TEXT PRIMARY KEY, failures INTEGER, after REAL);
            """)

    @contextmanager
    def tx(self, write=True):
        uri = self.path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def pin(self, value):
        return hmac.digest(self.pepper, value.encode(), "sha256")

    def configured(self):
        with self.tx(False) as db:
            row = db.execute("SELECT secret FROM owner").fetchone()
            if row:
                self.seal.decrypt(row["secret"])
            return bool(row)

    def device(self, token):
        if not token:
            return None
        with self.tx(False) as db:
            return db.execute("SELECT * FROM devices WHERE token=?", (digest(token),)).fetchone()

    def factor(self, db, owner, code, now):
        if re.fullmatch("[0-9a-f]{24}", code):
            return bool(db.execute("DELETE FROM codes WHERE code=?", (digest(code),)).rowcount)
        count = counter(self.seal.decrypt(owner["secret"]).decode(), code, now)
        return bool(db.execute(
            "UPDATE owner SET last_counter=? WHERE last_counter<?", (count, count)
        ).rowcount)

    def enroll(self, secret, data, *, previous=None, expires):
        login, password, pin = data["login"].strip(), data["password"], data["pin"]
        if not 1 <= len(login) <= 96 or not 14 <= len(password) <= 512 or not PIN.fullmatch(pin):
            raise ValueError("invalid credentials")
        codes = [secrets.token_hex(12) for _ in range(8)]
        with self.tx() as db:
            old = db.execute("SELECT * FROM owner").fetchone()
            if bool(old) != bool(previous):
                raise ValueError("setup changed")
            if old and not (
                matches(old["password"], previous["password"])
                and matches(old["pin"], self.pin(previous["pin"]))
                and self.factor(db, old, previous["code"], self.clock())
            ):
                raise ValueError("invalid previous credentials")
            count = counter(secret, data["code"], self.clock())
            if time.monotonic() >= expires or count < 0:
                raise ValueError("invalid confirmation")
            self.invalidate(db)
            db.execute("DELETE FROM devices")
            db.execute("DELETE FROM codes")
            db.execute("DELETE FROM limits")
            db.execute("INSERT OR REPLACE INTO owner VALUES (1,?,?,?,?,?)", (
                login, HASH.hash(password), HASH.hash(self.pin(pin)),
                self.seal.encrypt(secret.encode()), count,
            ))
            db.executemany("INSERT INTO codes VALUES (?)", [(digest(c),) for c in codes])
        return codes

    @staticmethod
    def generation(db, scope=1):
        # Existing profiles acquire the revocation counter without changing credentials.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='login_epoch'").fetchone():
            return 0
        row = db.execute("SELECT value FROM login_epoch WHERE id=?", (scope,)).fetchone()
        return row[0] if row else 0

    def invalidate(self, db, scope=1):
        db.execute("CREATE TABLE IF NOT EXISTS login_epoch (id INTEGER PRIMARY KEY, value INTEGER)")
        db.execute("INSERT OR REPLACE INTO login_epoch VALUES (?,?)", (scope, self.generation(db, scope) + 1))

    def proof(self, db, token):
        row = db.execute("SELECT * FROM devices WHERE token=?", (digest(token),)).fetchone()
        # Scope 2 revokes pending first-time entrants while preserving the current device.
        generation = (self.generation(db), 0 if row else self.generation(db, 2))
        return Proof(required(row, self.clock()), row["id"] if row else None, generation)

    def begin(self, token):
        with self.tx(False) as db:
            return self.proof(db, token)

    def step(self, proof, stage, token, data, address, name, alive, verified=None):
        with self.tx() as db:
            if not alive() or proof != self.proof(db, token):
                raise Expired
            owner = db.execute("SELECT * FROM owner").fetchone()
            if not owner:
                raise Expired
            buckets = ["account", "ip:" + digest(address)]
            if proof.device:
                buckets.append("device:" + proof.device)
            now = self.clock()
            for bucket in buckets:
                limit = db.execute("SELECT after FROM limits WHERE bucket=?", (bucket,)).fetchone()
                if limit and limit["after"] > now:
                    raise Throttled
            if stage == "full":
                good = matches(owner["password"], data["password"]) and secrets.compare_digest(
                    owner["login"].encode(), data["login"].strip().encode())
            elif stage == "pin":
                good = matches(owner["pin"], self.pin(data["pin"]))
            else:
                good = self.factor(db, owner, data["code"].strip(), now)
            now = self.clock()
            if not alive() or proof != self.proof(db, token):
                raise Expired
            if not good:
                db.execute("DELETE FROM limits WHERE after<?", (now - 3600,))
                for bucket in buckets:
                    db.execute("""INSERT INTO limits VALUES (?,1,?)
                        ON CONFLICT(bucket) DO UPDATE SET failures=failures+1,
                        after=?+min(300,1<<min(failures,9))""", (bucket, now + 1, now))
                if proof.device:
                    db.execute("UPDATE devices SET failures=failures+1 WHERE id=?", (proof.device,))
                    db.execute("DELETE FROM devices WHERE failures>=5")
                return None
            if stage == "full":
                return "code"
            if stage == "code":
                return now
            if proof.mode != "pin" and verified is None:
                raise Expired
            db.executemany("DELETE FROM limits WHERE bucket=?", [(b,) for b in buckets])
            if proof.mode == "full":
                db.execute("DELETE FROM devices WHERE used<=?", (now - TRUST,))
                token = secrets.token_urlsafe(32)
                db.execute("INSERT INTO devices VALUES (?,?,?,?,?,0)",
                           (secrets.token_hex(12), digest(token), name, now, verified))
            else:
                db.execute("""UPDATE devices SET used=?,verified=COALESCE(?,verified),
                           failures=0 WHERE id=?""", (now, verified, proof.device))
            return token

    def control(self, token, device, action, target=""):
        with self.tx() as db:
            row = db.execute("SELECT * FROM devices WHERE token=?", (digest(token),)).fetchone()
            now = self.clock()
            if required(row, now) != "pin" or row["id"] != device:
                return None
            if action == "active":
                db.execute("UPDATE devices SET used=? WHERE id=?", (now, device))
            if action == "revoke":
                if target == "others":
                    self.invalidate(db, scope=2)
                    db.execute("DELETE FROM devices WHERE id<>?", (device,))
                else:
                    db.execute("DELETE FROM devices WHERE id=? AND id<>?", (target, device))
            return [dict(r, current=r["id"] == device) for r in db.execute(
                "SELECT id,name,used FROM devices WHERE used>? ORDER BY used DESC", (now - TRUST,)
            )]

    def logout(self, token):
        with self.tx() as db:
            db.execute("DELETE FROM devices WHERE token=?", (digest(token),))

    def revoke_all(self):
        with self.tx() as db:
            self.invalidate(db)
            db.execute("DELETE FROM devices")


class Throttled(Exception):
    pass


class Expired(Exception):
    pass
