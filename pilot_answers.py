"""Local pilot answers. Only the active trial can be read or updated."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
import json
import os
import re
import secrets


class Conflict(Exception):
    """Another edit or a change in the active evidence invalidated this request."""


class UnknownTrial(ValueError):
    """The requested trial is outside the active pilot."""


def _folder(data_dir):
    folder = data_dir.resolve() / 'remaining-review-v4'
    if not folder.is_dir() or folder.resolve() != folder:
        raise ValueError('Invalid pilot directory')
    return folder


def authorized(data_dir: Path, supplied: str, service_token: str) -> bool:
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', supplied):
        return False
    try:
        path = _folder(data_dir) / 'pilot-answers.key'
        if path.is_symlink() or not path.is_file():
            return False
        with path.open('rb') as stream:
            secret = stream.read(44)
    except (OSError, ValueError):
        return False
    return (re.fullmatch(rb'[A-Za-z0-9_-]{43}', secret) is not None
            and not secrets.compare_digest(secret, service_token.encode('utf-8'))
            and secrets.compare_digest(secret, supplied.encode('ascii')))


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON key')
    return result


def decode(raw):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError('Invalid JSON nesting') from exc


@contextmanager
def _locked(folder):
    # A stable lock survives replacement of the journal and works across processes.
    path = folder / 'pilot-answers.lock'
    if path.is_symlink():
        raise ValueError('Invalid lock path')
    with path.open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read(path):
    if path.is_symlink():
        raise ValueError('Invalid file path')
    return decode(path.read_bytes())


def _active(path, trial):
    try:
        manifest = _read(path)
    except FileNotFoundError as exc:
        raise UnknownTrial('No active pilot') from exc
    if not isinstance(manifest, dict) or manifest.get('trial') != trial:
        raise UnknownTrial('Unknown trial')
    items = manifest.get('items')
    if not isinstance(items, dict) or not items:
        raise ValueError('Invalid pilot items')
    for code, item in items.items():
        if not re.fullmatch(r'KП[0-9]{2,}', code) or not isinstance(item, dict):
            raise ValueError('Invalid pilot item')
        files = item.get('files')
        if not isinstance(files, list) or not files:
            raise ValueError('Invalid gallery')
        if any(not isinstance(f, str) or f in ('.', '..') or not re.fullmatch(r'[^/\\:\x00-\x1f]+', f)
               for f in files):
            raise ValueError('Invalid photo name')
        if len({f.casefold() for f in files}) != len(files):
            raise ValueError('Duplicate photo name')
    # A photo number is meaningful only for the exact evidence shown to the owner.
    canonical = json.dumps(manifest, sort_keys=True, ensure_ascii=True)
    return items, sha256(canonical.encode('ascii')).hexdigest()


def _validate(revision, answers, items):
    if type(revision) is not int or revision < 0 or not isinstance(answers, dict):
        raise ValueError('Invalid revision or answers')
    for code, answer in answers.items():
        if code not in items or not isinstance(answer, str):
            raise ValueError('Invalid answer')
        if answer in ('В', 'О', '?'):
            continue
        if not re.fullmatch(r'фото-[1-9][0-9]*(?:,[1-9][0-9]*)*', answer):
            raise ValueError('Invalid photo selection')
        numbers = answer.removeprefix('фото-').split(',')
        if len(set(numbers)) != len(numbers) or any(int(n) > len(items[code]['files']) for n in numbers):
            raise ValueError('Invalid photo selection')


def _current(path, trial, items, digest):
    try:
        journal = _read(path)
    except FileNotFoundError:
        return dict(trial=trial, revision=0, answers={}), []
    if not isinstance(journal, dict) or journal.get('trial') != trial:
        raise ValueError('Invalid journal')
    if journal.get('manifest_sha256') != digest:
        raise Conflict('Pilot evidence changed')
    history = journal.get('history')
    if not isinstance(history, list):
        raise ValueError('Invalid history')
    current = dict(trial=trial, revision=journal.get('revision'), answers=journal.get('answers'))
    for number, entry in enumerate([*history, current], start=1):
        if not isinstance(entry, dict) or entry.get('revision') != number:
            raise ValueError('Invalid journal sequence')
        _validate(entry['revision'], entry.get('answers'), items)
    return current, history


def _save(path, journal, manifest):
    stream = NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(json.dumps(journal, ensure_ascii=False).encode('utf-8'))
            stream.flush()
            os.fsync(stream.fileno())
        if _active(manifest, journal['trial'])[1] != journal['manifest_sha256']:
            raise Conflict('Pilot evidence changed')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def exchange(data_dir: Path, payload: dict) -> dict:
    """Read with {trial}, or submit a complete answer map at the next revision."""
    if not isinstance(payload, dict) or payload.keys() not in ({'trial'}, {'trial', 'revision', 'answers'}):
        raise ValueError('Invalid request')
    trial = payload['trial']
    if not isinstance(trial, str) or not re.fullmatch(r'[a-f0-9]{16}', trial):
        raise ValueError('Invalid trial')
    folder = _folder(data_dir)
    manifest = folder / 'active-pilot.json'
    path = folder / f'pilot-answers-{trial}.json'
    with _locked(folder):
        items, digest = _active(manifest, trial)
        current, history = _current(path, trial, items, digest)
        if 'revision' not in payload:
            return current
        revision, answers = payload['revision'], payload['answers']
        _validate(revision, answers, items)
        previous = current['revision']
        if revision in (previous, previous - 1) and answers == current['answers']:
            return current
        if revision != previous + 1:
            raise Conflict('Stale pilot revision')
        if previous:
            history.append(dict(revision=previous, answers=current['answers']))
        updated = dict(trial=trial, revision=revision, answers=answers)
        _save(path, dict(updated, history=history, manifest_sha256=digest), manifest)
        return updated
