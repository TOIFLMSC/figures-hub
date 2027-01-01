"""Optional PC-only hints for unresolved catalogue photographs. Never a review answer."""
import base64
from hashlib import sha256
from io import BytesIO
import json
import logging
import re
from pathlib import Path
import sys

from PIL import Image, ImageOps

import albums
import storage

LOG = logging.getLogger(__name__)


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _character(item):
    """Use the existing catalogue label. Prefer its Latin alias when one is provided."""
    for field in ('character', 'name', 'model_family'):
        name = re.sub(r'(?i)\S*@\S+|(?:https?://|www\.|t\.me/|vk\.com/|tg://)\S+'
                      r'|(?<!\w)\+?\d(?:[\s().-]*\d){9,14}(?!\w)', '', str(item.get(field) or ''))
        parts = [' '.join(part.split()) for part in name.split(' / ') if part.strip()]
        if parts:
            return next((p for p in parts if p.isascii() and any(c.isalpha() for c in p)), parts[0])[:96]
    return ''


def _key(album):
    return 'photo-advice:' + _hash([album.proof, album.cast, 'sol-medium-2'])


def suggestions(c, album):
    if album.answer or not album.choices:
        return {}
    labels = storage.meta(c, _key(album), {})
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


def candidate(album, data, selected):
    """Build a bounded API request from the same unresolved frames the owner sees."""
    from photo_clarification import _named_character
    if (not _named_character(album.item) or album.protected or album.conflict or album.legacy
            or album.answer or album.assigned):
        return
    target = _character({'character': album.item.get('character')})
    if not target:
        return
    names = sorted(set(filter(None, (_character({'character': n}) for n in album.named_cast))) | {target})
    if len(names) > 10:
        names = [target] + [n for n in names if n != target][:9]
    candidates = {'C'+_hash(name)[:8]: name for name in names}
    if len(candidates) != len(names):
        return
    frames = {}
    for name in selected:
        if name not in album.choices or name in album.common:
            continue
        try:
            jpeg = _clean(data, name)
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
        fid = 'F' + _hash(jpeg)[:8]
        frames.setdefault(fid, (jpeg, []))[1].append(name)
        if frames[fid][0] != jpeg:
            return
    if not frames:
        return
    request = dict(id='A'+_hash(sorted(frames))[:8], candidates=candidates,
                   photos=[dict(id=f, jpeg=frames[f][0]) for f in sorted(frames)])
    return request, {f: v[1] for f, v in frames.items()}, target


def pending(c, review, data, only=None):
    from photo_clarification import media_allowed
    index, _ = review.current_questions(c)
    seen = set()
    for cid in sorted(index.open_ids):
        step = index.photos.get(cid, {})
        if (step.get('step') != 'photos' or (only and cid != only[0])
                or not step.get('advice_allowed') or index.questions[cid]['route'] == 'control'):
            continue
        album = step['album']
        key = _key(album)
        if key in seen:
            continue
        seen.add(key)
        remaining = sorted(set(album.choices) - suggestions(c, album).keys())
        shared = {name for side in step['sides'] for other in side
                  if other.item['url'] != album.item['url'] for name in other.shown}
        remaining = [name for name in remaining if name not in shared and media_allowed(c, name)]
        for start in range(0, len(remaining), 12):
            if only and start != only[1]:
                continue
            job = candidate(album, data, remaining[start:start+12])
            if job:
                yield (cid, start), index.questions[cid]['revision'], key, album.key, album.lot, job


def process(review, hub, stop, *, client=None):
    import photo_sol
    data = Path(review.database).resolve().parent
    photo_sol.flush(data, hub)
    if not photo_sol.enabled(data):
        return 0
    with storage.db(review.database, read_only=True) as c:
        jobs = list(pending(c, review, data))
    for job in photo_sol.candidates(data, jobs):
        cid, _, key, edition, lot, (request, mapping, target) = job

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
        # run() has rechecked the full question after the HTTP response. In the
        # writer only revalidate its source, never rebuild the entire review queue.
        from photo_clarification import Projection
        with review.lock, storage.db(review.database) as c:
            projection = Projection(c, [edition])
            fresh = projection.by_lot.get(lot)
            if fresh:
                fresh = projection.visible(fresh)
            if (not fresh or _key(fresh) != key or not labels.keys() <= set(fresh.choices)
                    or stop.is_set() or not photo_sol.enabled(data)):
                continue
            existing = storage.meta(c, key, {})
            if labels.keys() & existing.keys():
                continue
            storage.remember(c, key, {**existing, **labels})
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
            LOG.warning('Photo advice deferred. Check the current queue, ledger and Hub.')
