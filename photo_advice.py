"""Optional PC-only hints for unresolved public photographs. Never a review answer."""
import base64
from hashlib import sha256
from io import BytesIO
import json
import logging
from pathlib import Path
import re
import sys

from PIL import Image, ImageOps

import albums
import photo_clarification as photos
import storage

PERMITS = 'photo-sol-public.json'
LOG = logging.getLogger(__name__)


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def source(item):
    return _hash([item['url'], item['source_fingerprint']])


def _key(album, permit):
    return 'photo-advice:' + _hash([album.proof, permit, 'sol-medium-1'])


def suggestions(c, album):
    if album.protected or album.conflict or album.answer or not album.choices:
        return {}
    if not _permitted(album.item):
        return {}
    try:
        directory = Path(c.execute('PRAGMA database_list').fetchone()[2]).parent
        permit = json.loads((directory / PERMITS).read_bytes()).get(source(album.item))
    except (OSError, ValueError, AttributeError):
        return {}
    if not permit:
        return {}
    labels = storage.meta(c, _key(album, permit), {})
    return {name: labels[name] for name in album.choices if name in labels}


def _clean(data, name):
    raw = albums.cached(data, name)
    if not raw:
        raise ValueError('Missing frame')
    with Image.open(BytesIO(raw)) as im:
        if getattr(im, 'n_frames', 1) != 1 or im.width * im.height > 40_000_000:
            raise ValueError('Unsupported image')
        im.thumbnail((512, 512))
        pixels = ImageOps.exif_transpose(im).convert('RGB')
        out = BytesIO()
        Image.frombytes('RGB', pixels.size, pixels.tobytes()).save(out, 'JPEG', quality=85)
        return base64.b64encode(out.getvalue()).decode('ascii')


def _permitted(item):
    return (item.get('source_fingerprint') and not item.get('nsfw')
            and item.get('nsfw_status') in (None, '', 'excluded')
            and not any(item.get(k) for k in ('rights_restricted', 'copyright_restricted',
                         'no_forward', 'protected_content', 'private', 'restricted', 'age_restricted'))
            and (albums.POST.fullmatch(item['url'])
                 or re.fullmatch(r'https://vk\.(?:ru|com)/wall-\d+_\d+', item['url'])))


def candidate(c, album, permits, data):
    """Only pre-screened product pixels. No automatic trust based on the channel alone."""
    item = album.item
    if (not _permitted(item) or not album.mixed or album.protected or album.conflict
            or album.legacy or album.answer or album.assigned or not album.choices):
        return
    permit = permits.get(source(item))
    if not permit:
        return
    same = photos.Projection(c, [album.key]).by_lot.values()
    names = set()
    target = None
    for other in same:
        if other.item['url'] != item['url']:
            continue
        if (other.protected or other.conflict or not _permitted(other.item)
                or source(other.item) != source(item)):
            return
        # The character dictionary is local and independently checked. Never use post text.
        value = permit['characters'].get(other.item.get('character'))
        if not isinstance(value, str) or not re.fullmatch('[A-Za-z][A-Za-z -]{0,47}', value):
            return
        names.add(value)
        if other.lot == album.lot:
            target = value
    if not target or len(names) > 10:
        return
    candidates = {'C'+_hash(name)[:8]: name for name in sorted(names)}
    allowed = set(permit['files'])
    selected = sorted(set(album.choices) & allowed)
    if not 1 <= len(selected) <= 12 or len(candidates) != len(names):
        return
    frames = {}
    for name in selected:
        jpeg = _clean(data, name)
        fid = 'F' + _hash(jpeg)[:8]
        frames.setdefault(fid, (jpeg, []))[1].append(name)
        if frames[fid][0] != jpeg:
            return
    request = dict(id='A'+_hash(sorted(frames))[:8], candidates=candidates,
                   photos=[dict(id=f, jpeg=frames[f][0]) for f in sorted(frames)])
    return request, {f: v[1] for f, v in frames.items()}, target


def pending(c, review, data, only=None):
    permits = json.loads((data / PERMITS).read_bytes())
    if not permits:
        return
    index, _ = review.current_questions(c)
    for cid in sorted(index.open_ids):
        step = index.photos.get(cid, {})
        if (step.get('step') != 'photos' or (only and cid != only)
                or not step.get('advice_allowed') or index.questions[cid]['route'] == 'control'):
            continue
        album = step['album']
        if suggestions(c, album):
            continue
        try:
            job = candidate(c, album, permits, data)
        except (ValueError, KeyError, OSError, TypeError, Image.DecompressionBombError):
            continue
        if job:
            yield cid, index.questions[cid]['revision'], _key(album, permits[source(album.item)]), job


def process(review, hub, stop, *, client=None):
    import photo_sol
    data = Path(review.database).resolve().parent
    photo_sol.flush(data, hub)
    if not (data / PERMITS).is_file() or not photo_sol.enabled(data):
        return 0
    with storage.db(review.database, read_only=True) as c:
        jobs = list(pending(c, review, data))
    for job in jobs:
        cid, _, key, (request, mapping, target) = job

        def current():
            if stop.is_set():
                return False
            with storage.db(review.database, read_only=True) as db:
                return next(pending(db, review, data, cid), None) == job

        if stop.is_set():
            break
        result = photo_sol.run(data, request, current=current, hub=hub, client=client)
        if not result or set(result) != set(mapping):
            continue
        labels = {}
        for code, row in result.items():
            kind = row.get('kind')
            if kind is None:
                kind = 'character' if request['candidates'][row['character']] == target else 'other'
            for name in mapping[code]:
                labels[name] = 'shared' if kind == 'joint' else kind
        with review.lock, storage.db(review.database) as c:
            if (not stop.is_set() and photo_sol.enabled(data)
                    and next(pending(c, review, data, cid), None) == job):
                storage.remember(c, key, labels)
                return len(labels)
    return 0


def watch(review, stop):
    data = Path(review.database).resolve().parent
    # Cloud calls continue to use the project API. The external usage receipt is independent.
    while not stop.wait(60):
        if not (data / 'photo-sol.sqlite.initialized').is_file():
            continue
        try:
            sdk = str(Path(__file__).resolve().parents[3] / 'ML Hub')
            if sdk not in sys.path:
                sys.path.append(sdk)
            from mlhub.sdk import Client
            process(review, Client('figures'), stop)
        except Exception:
            LOG.warning('Photo advice deferred. Check local permissions, ledger and Hub.')
