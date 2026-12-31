"""Figures Hub · paid photo attribution, Sol Medium only.

Initialize once with 'init --data DIR', then explicitly 'enable --data DIR'.
Keep the ledger and its initialization marker together with the library.
A completed but unpriced request retains its full cost bound and is never replayed.
"""
from argparse import ArgumentParser
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4
import base64
import json
import os
import sqlite3

import httpx

import photo_api
import photo_key

PROFILE = 'figures.photo_sol'
MODEL = 'gpt-6.2-sol'
LIMIT = Decimal('10')
# Only this exact explicit, breakpoint-free payload is eligible for this bound.
# Long-context uncached input, full window, plus maximum output. No cache writes.
RESERVE = (Decimal(4) * 1_050_000 + Decimal(15) * 2048) / 1_000_000
LEGACY_RESERVE = Decimal('5.28072')
MSK = timezone(timedelta(hours=3))
DB = 'photo-sol.sqlite'
MARKER = DB + '.initialized'
SCHEMA = (
    'CREATE TABLE control(enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), '
    'revision INTEGER NOT NULL, seal TEXT NOT NULL)',
    'CREATE TABLE calls(id TEXT PRIMARY KEY, month TEXT NOT NULL, reserved_usd TEXT NOT NULL, '
    'settled TEXT, result TEXT, '
    'sent INTEGER NOT NULL CHECK(sent IN (0,1)))',
)


def _month():
    return datetime.now(MSK).strftime('%Y-%m')


def _json(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _seal(db, identity, active, revision):
    # Include every reservation, disposition, cached answer and receipt in the checkpoint.
    rows = db.execute('SELECT * FROM calls ORDER BY id').fetchall()
    return sha256(_json([identity, active, revision, rows]).encode()).hexdigest()


def _checkpoint(marker, identity, revision, seal):
    # Write the external high-water mark first. A crash before SQLite commits
    # leaves a detectable mismatch instead of permitting a replay.
    with NamedTemporaryFile(dir=marker.parent, delete=False) as tmp:
        path = Path(tmp.name)
        tmp.write(_json([identity, revision, seal]).encode('ascii'))
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        path.replace(marker)
    finally:
        path.unlink(missing_ok=True)


def initialize(data: Path):
    """Create a disabled ledger once. Never truncate or recreate an existing journal."""
    path = data / DB
    if path.exists():
        raise FileExistsError(path)
    identity = uuid4().hex
    with (data / MARKER).open('x', encoding='ascii') as marker:
        marker.write(identity)
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for statement in SCHEMA:
            db.execute(statement)
        seal = _seal(db, identity, 0, 0)
        db.execute('INSERT INTO control VALUES(0,0,?)', (seal,))
        _checkpoint(data / MARKER, identity, 0, seal)


@contextmanager
def _ledger(data, *, write=False):
    path, marker = data / DB, data / MARKER
    if any(p.is_symlink() or p.is_junction() for p in (path, marker)):
        raise ValueError('Unexpected journal location')
    mode = 'rw' if write else 'ro'
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=' + mode, uri=True, timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        schema = db.execute("SELECT sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'").fetchall()
        if (sorted(row[0] for row in schema) != sorted(SCHEMA)
                or db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]):
            raise ValueError('Invalid journal')
        [(active, revision, seal)] = db.execute('SELECT * FROM control').fetchall()
        identity, checkpoint, expected = json.loads(marker.read_text(encoding='ascii'))
        if (UUID(identity).hex != identity or type(checkpoint) is not int or revision != checkpoint
                or seal != expected or _seal(db, identity, active, revision) != seal):
            raise ValueError('Journal checkpoint mismatch')
        yield db
        if write and db.total_changes:
            active, = db.execute('SELECT enabled FROM control').fetchone()
            revision += 1
            seal = _seal(db, identity, active, revision)
            db.execute('UPDATE control SET revision=?,seal=?', (revision, seal))
            _checkpoint(marker, identity, revision, seal)


def _ready(db):
    active, = db.execute('SELECT enabled FROM control').fetchone()
    return bool(active and not db.execute('SELECT 1 FROM calls WHERE result IS NULL').fetchone())


def enabled(data: Path) -> bool:
    """Read-only availability check. Missing, damaged, stopped or in flight means false."""
    try:
        with _ledger(data) as db:
            return _ready(db)
    except Exception:
        return False


def enable(data: Path):
    with _ledger(data, write=True) as db:
        db.execute('UPDATE control SET enabled=1')
        if not _ready(db):
            raise RuntimeError('Unresolved charge')


def disable(data: Path):
    with _ledger(data, write=True) as db:
        db.execute('UPDATE control SET enabled=0')


def _request(album):
    raw = _json([album]).encode()
    digest = sha256(raw).hexdigest()
    [checked] = photo_api.approved(raw, digest, catalogue=True)
    for photo in checked['photos']:
        image = base64.b64decode(photo['jpeg'], validate=True)
        # Only the standard, thumbnail-free JFIF header emitted by the sanitizer.
        jfif = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
        if (not image.startswith(jfif) or image.count(b'\xff\xe0') != 1 or b'\xff\xfe' in image
                or not image.endswith(b'\xff\xd9') or image.count(b'\xff\xd9') != 1):
            raise ValueError('Unexpected JPEG metadata or trailing data')
    if (photo_api.MODELS['Sol'] != MODEL or photo_api.OUTPUT != 2048
            or photo_api.RATES['Sol'] != dict(input='2', output='10', cached_input='0.10')
            or photo_api.reserve_for('Sol') != LEGACY_RESERVE):
        raise ValueError('Unexpected Sol configuration')
    payload = photo_api.payload(checked, 'Sol')
    body = _json(payload)
    if (payload.get('prompt_cache_options') != {'mode': 'explicit', 'ttl': '30m'}
            or '"prompt_cache_breakpoint":' in body or payload.get('model') != MODEL
            or payload.get('max_output_tokens') != 2048 or payload.get('service_tier') != 'default'
            or set(payload) != {'model', 'store', 'service_tier', 'max_output_tokens', 'reasoning',
                               'prompt_cache_options', 'input', 'text'}):
        raise ValueError('Unverified request cost bound')
    return 'FH-SOL-' + sha256(body.encode()).hexdigest(), checked, payload


def _spent(db, month):
    # Keep unknown costs separate from actual spend. A legacy terminal failure has
    # no end month, so also hold its original reservation across the next boundary.
    total = Decimal(0)
    for start, end, reserve, raw in db.execute('SELECT month,settled,reserved_usd,result FROM calls'):
        row = json.loads(raw)
        if end is not None:
            if month in (start, end):
                total += Decimal(row['amount'])
            continue
        if row.get('status') != 'unknown' or Decimal(reserve) not in (LEGACY_RESERVE, RESERVE):
            raise ValueError('Unrecognized reservation')
        last = row.get('end_month')
        if last is None:
            y, m = map(int, start.split('-'))
            last = f'{y + m // 12:04d}-{1 + m % 12:02d}'
        if min(start, last) <= month <= max(start, last):
            total += Decimal(reserve)
    return total


def candidates(data, jobs):
    """Skip terminal failures before costly gallery rechecks. Always prefer cache hits.

    Each watch tick may attempt at most one new request. The write transaction
    still verifies the actual balance, switch and uniqueness just before sending.
    """
    with _ledger(data) as db:
        if not _ready(db):
            return []
        known = {key: json.loads(raw)['status'] for key, raw in db.execute('SELECT id,result FROM calls')}
        room = _spent(db, _month()) + RESERVE <= LIMIT
    fresh, cached = [], []
    for job in jobs:
        try:
            key = _request(job[-1][0])[0]
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if known.get(key) == 'ok':
            cached.append(job)
        elif room and key not in known and not fresh:
            fresh.append(job)
    return cached + fresh


def _claim(data, key):
    """Reserve before leaving the transaction. An unresolved placeholder survives a crash."""
    with _ledger(data, write=True) as db:
        if not _ready(db):
            return None
        row = db.execute('SELECT result FROM calls WHERE id=?', (key,)).fetchone()
        if row:
            return json.loads(row[0])
        month = _month()
        if _spent(db, month) + RESERVE > LIMIT:
            return None
        db.execute('INSERT INTO calls VALUES(?,?,?,NULL,NULL,0)', (key, month, str(RESERVE)))
        return month


def _can_send(data, key, month, current):
    # A short-circuit here is the only case where we can prove no request was attempted.
    try:
        fresh = current() is True
    except Exception:
        fresh = False
    with _ledger(data, write=True) as db:
        active, = db.execute('SELECT enabled FROM control').fetchone()
        reservation = db.execute('SELECT month,reserved_usd FROM calls WHERE id=? AND result IS NULL',
                                 (key,)).fetchone()
        if reservation != (month, str(RESERVE)):
            raise RuntimeError('Reservation lost')
        if fresh and active and month == _month():
            return True
        db.execute('DELETE FROM calls WHERE id=? AND result IS NULL', (key,))
        return False


def _call(client, key, album, payload):
    row = {'status': 'unknown'}
    try:
        response = client.post('https://api.openai.com/v1/responses', json=payload,
                               headers={'X-Client-Request-Id': key})
        if response.status_code != 200:
            row['reason'] = f'http_{response.status_code}'
        else:
            body = response.json()
            photo_api.decode(body, 'Sol', album, row)
            if row['status'] == 'unknown':
                row['reason'] = 'unverified_usage' if 'version' in row else 'unexpected_model'
    except httpx.ReadTimeout:
        row['reason'] = 'read_timeout'
    except httpx.TimeoutException:
        row['reason'] = 'transport_timeout'
    except httpx.RequestError:
        row['reason'] = 'transport_error'
    except Exception:
        row['reason'] = 'invalid_response'
    return row


def _settle(data, key, result):
    with _ledger(data, write=True) as db:
        # If a call straddles midnight on the first, charge both months conservatively.
        end = _month()
        if 'amount' not in result:
            result = dict(result, end_month=end)
            end = None
        updated = db.execute('UPDATE calls SET settled=?, result=? WHERE id=? AND result IS NULL',
                             (end, _json(result), key))
        if updated.rowcount != 1:
            raise RuntimeError('Reservation lost')


def flush(data: Path, hub) -> bool:
    """Retry ready receipts only, even while stopped or blocked by an unpriced call.

    True means all ready receipts in this snapshot were acknowledged. A reservation
    without a result is still in flight or awaiting reconciliation.
    """
    # ML Hub deduplicates charges by project and request ID.
    try:
        with _ledger(data) as db:
            pending = db.execute('SELECT id,result FROM calls WHERE sent=0 AND result IS NOT NULL').fetchall()
        confirmed = True
        for key, raw in pending:
            row = json.loads(raw)
            usage = row.get('usage')
            try:
                ack = hub.usage(PROFILE, row.get('version', MODEL), key,
                                usage['input'] + usage['output'] if usage else None,
                                float(row['amount']) if usage else None)
            except Exception:
                confirmed = False
                continue
            if not isinstance(ack, dict) or ack.get('ok') is not True:
                confirmed = False
                continue
            with _ledger(data, write=True) as db:
                db.execute('UPDATE calls SET sent=1 WHERE id=?', (key,))
        return confirmed
    except Exception:
        return False


def _client():
    return httpx.Client(headers={'Authorization': 'Bearer ' + photo_key.read()},
                        timeout=httpx.Timeout(45, connect=5, write=15, pool=5),
                        transport=httpx.HTTPTransport(retries=0, trust_env=False),
                        follow_redirects=False, trust_env=False)


def run(data: Path, album: dict, *, current, hub, client=None) -> dict | None:
    """Return only complete, current assignments. The caller decides their meaning."""
    try:
        key, checked, payload = _request(album)
        flush(data, hub)
        if not enabled(data) or current() is not True:
            return None
        claimed = _claim(data, key)
        if claimed is None:
            return None
        if isinstance(claimed, dict):
            result = claimed
        else:
            try:
                connection = _client() if client is None else nullcontext(client)
            except Exception:
                _can_send(data, key, claimed, lambda: False)
                return None
            with connection as transport:
                if not _can_send(data, key, claimed, current):
                    return None
                result = _call(transport, key, checked, payload)
                _settle(data, key, result)
            flush(data, hub)
        if result['status'] == 'ok' and enabled(data) and current() is True:
            return result['frames']
    except Exception:
        return None
    return None


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['init', 'enable', 'disable'])
    parser.add_argument('--data', type=Path, required=True)
    args = parser.parse_args()
    {'init': initialize, 'enable': enable, 'disable': disable}[args.action](args.data)


if __name__ == '__main__':
    main()
