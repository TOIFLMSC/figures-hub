"""Figures shadow releases. No production decisions, no input data in hub diagnostics."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROSTER = "active-shadow-models.json"
MANIFEST = "trained-models.json"
REPORT = "auto-nsfw-learning-report.json"
HISTORY = "mlhub-releases"
OWNER_SOURCES = ("post-round3-family-pilot-owner-training.json", "auto-nsfw-owner-training.json", "dataset.json")
OWNER_INPUTS = (*OWNER_SOURCES, "auto-identity-owner-training.json")


def _windows_handle(path, access):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    # OPEN_EXISTING with FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE.
    handle = create(os.fspath(path), access, 7, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel, handle


def _snapshot_fd(path, flags):
    import msvcrt

    kernel, handle = _windows_handle(path, 0x80000000)  # GENERIC_READ
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def open_snapshot(path, mode="rb", *, encoding=None):
    """Keep the opened generation readable while a writer replaces its name."""
    if mode not in ("rb", "r"):
        raise ValueError("Snapshot files are read-only")
    return open(path, mode, encoding=encoding, opener=_snapshot_fd if os.name == "nt" else None)


def replace_snapshot(source, target):
    """Windows MoveFileEx cannot replace an open destination even with shared delete."""
    try:
        os.replace(source, target)
        return
    except PermissionError as exc:
        if os.name != "nt" or exc.winerror not in (5, 32):
            raise

    import ctypes
    from ctypes import wintypes

    name = os.path.abspath(target)
    length = len(name.encode("utf-16-le"))

    class RenameInfo(ctypes.Structure):
        _fields_ = [("flags", wintypes.DWORD), ("directory", wintypes.HANDLE),
                    ("length", wintypes.DWORD), ("name", wintypes.WCHAR * (length // 2 + 1))]

    # FileRenameInfoEx with REPLACE_IF_EXISTS | POSIX_SEMANTICS. A reader
    # denying delete sharing still prevents replacement. Never unlink first.
    info = RenameInfo(3, None, length, name)
    kernel, handle = _windows_handle(source, 0x10000)  # DELETE
    try:
        rename = kernel.SetFileInformationByHandle
        rename.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD)
        rename.restype = wintypes.BOOL
        if not rename(handle, 22, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)


def read(path):
    with open_snapshot(path, "r", encoding="utf8") as file:
        return json.load(file)


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False, allow_nan=False)
    try:
        replace_snapshot(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


@contextmanager
def lock(root, name, *, wait=False):
    with (root / ("mlhub-" + name + ".lock")).open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


def version(models):
    return "shadow-" + hashlib.sha256(json.dumps(sorted(models)).encode()).hexdigest()[:20]


def active(root):
    return version(read(root / ROSTER)["models"]) if (root / ROSTER).is_file() else None


def selected(root, models):
    """Stream the history. The local manifest may exceed 600 MB."""
    decoder = json.JSONDecoder()
    need = set(models)
    records = {}
    with open_snapshot(root / MANIFEST, "r", encoding="utf8") as file:
        buf = file.read(262144).lstrip()
        if not buf.startswith("["):
            raise ValueError("Bad manifest")
        pos = 1
        while True:
            while pos < len(buf) and buf[pos] in " \n\r\t,":
                pos += 1
            if pos < len(buf) and buf[pos] == "]":
                break
            try:
                item, pos = decoder.raw_decode(buf, pos)
            except json.JSONDecodeError:
                chunk = file.read(1048576)
                if not chunk:
                    raise
                buf = buf[pos:] + chunk
                pos = 0
                continue
            if item["model"] in need:
                records[item["model"]] = item
    return records


def prediction_records(root, models):
    """Reuse only the matching slice of an unchanged catalog. predict_pending verifies head hashes."""
    catalog = root / MANIFEST
    index = root / "mlhub-prediction-index.json"
    before = catalog.stat()
    signature = [before.st_ino, before.st_mtime_ns, before.st_size]
    try:
        cache = read(index)
        if cache["stamp"] == signature and set(cache["records"]) == set(models):
            return cache["records"]
    except (OSError, KeyError, TypeError, ValueError):
        pass
    records = selected(root, models)
    after = catalog.stat()
    if set(records) == set(models) and signature == [after.st_ino, after.st_mtime_ns, after.st_size]:
        try:
            save(index, {"stamp": signature, "records": records})
        except OSError:
            pass
    return records


def append_heads(root, new):
    if not new:
        return
    file = root / MANIFEST
    before = file.stat()
    with file.open("rb") as src, tempfile.NamedTemporaryFile("wb", dir=root, delete=False) as dst:
        tmp = Path(dst.name)
        shutil.copyfileobj(src, dst, 1024 * 1024)
        src.seek(max(0, before.st_size - 1024))
        tail = src.read().rstrip()
        if not tail.endswith(b"]"):
            raise ValueError("Missing manifest end")
        dst.seek(max(0, before.st_size - 1024) + len(tail) - 1)
        if not tail[:-1].rstrip().endswith(b"["):
            dst.write(b",")
        dst.write(json.dumps(new, ensure_ascii=False, allow_nan=False).encode()[1:])
        dst.truncate()
    try:
        if file.stat().st_mtime_ns != before.st_mtime_ns:
            raise ValueError("Manifest changed")
        replace_snapshot(tmp, file)
    finally:
        tmp.unlink(missing_ok=True)


def heads(root, models, records=None):
    if records is None:
        records = selected(root, models)
    if not models or len(set(models)) != len(models):
        raise ValueError("Invalid roster")
    checks = {}
    for key in models:
        item = records[key]
        file = root / item["file"]
        if file.resolve().parent != root.resolve() or file.suffix != ".npz":
            raise ValueError("Invalid head")
        with file.open("rb") as data:
            digest = hashlib.file_digest(data, "sha256")
        digest.update(json.dumps(item, sort_keys=True).encode())
        checks[key] = digest.hexdigest()
    return checks


def remember(root, roster, metrics=None, *, baseline=False, records=None):
    key = version(roster["models"])
    dest = root / HISTORY / (key + ".json")
    checks = heads(root, roster["models"], records)
    if dest.exists():
        if read(dest)["checks"] != checks:
            raise ValueError("Changed head")
    else:
        save(
            dest,
            dict(
                key=key,
                created=int(time.time()),
                checks=checks,
                roster=roster,
                metrics=metrics or {},
                baseline=baseline,
            ),
        )
    return key


def releases(root):
    current = active(root)
    result = []
    for path in sorted((root / HISTORY).glob("shadow-*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[
        :50
    ]:
        info = read(path)
        key = info["key"]
        result.append(
            dict(
                version=key,
                created=info["created"],
                active=current == key,
                count=len(info["checks"]),
                baseline=info["baseline"],
                metrics={
                    k: v
                    for k, v in info["metrics"].items()
                    if k in ("samples", "score", "previous", "owner") and type(v) in (float, int)
                },
            )
        )
    if current and not any(x["active"] for x in result):
        result.insert(
            0,
            dict(
                version=current,
                created=int((root / ROSTER).stat().st_mtime),
                active=True,
                count=len(read(root / ROSTER)["models"]),
                baseline=True,
                metrics={},
            ),
        )
    return result


def switch(root, key, expected):
    if not re.fullmatch("shadow-[a-f0-9]{20}", key):
        raise ValueError("Invalid release")
    with lock(root, "publish"):
        if active(root) != expected:
            raise ValueError("Stale version")
        info = read(root / HISTORY / (key + ".json"))
        roster = info["roster"]
        prior = read(root / ROSTER) if expected else {"models": []}
        records = selected(root, set(roster["models"]) | set(prior["models"]))
        if version(roster["models"]) != key or heads(root, roster["models"], records) != info["checks"]:
            raise ValueError("Release integrity")
        if expected and not (root / HISTORY / (expected + ".json")).is_file():
            remember(root, prior, baseline=True, records=records)
        save(root / ROSTER, roster)


def merge_vectors(root, encoder, sha, vectors):
    """Serialize only the final cache merge. Readers and trainers can encode concurrently."""
    import numpy as np

    file = root / (encoder + "-embeddings.npz")
    with lock(root, encoder + "-cache", wait=True):
        if file.exists():
            with np.load(file, allow_pickle=False) as current:
                if str(current["model"]) == sha:
                    keys = current["names"].tolist()
                    if vectors.keys() <= set(keys):
                        return
                    vectors.update(zip(keys, current["vectors"], strict=True))
        with tempfile.NamedTemporaryFile(dir=root, delete=False, suffix=".npz") as out:
            tmp = Path(out.name)
        try:
            np.savez_compressed(
                tmp, model=sha, names=np.asarray(list(vectors)), vectors=np.stack(list(vectors.values()))
            )
            replace_snapshot(tmp, file)
        finally:
            tmp.unlink(missing_ok=True)


def persist_embeddings(root, work, encoders):
    import numpy as np

    for name, config in encoders.items():
        file = work / (name + "-embeddings.npz")
        if not file.exists():
            continue
        with np.load(file, allow_pickle=False) as cache:
            if str(cache["model"]) != config["sha"]:
                raise ValueError("Unexpected cache version")
            vectors = dict(zip(cache["names"].tolist(), cache["vectors"], strict=True))
        if vectors:
            merge_vectors(root, name, config["sha"], vectors)


@contextmanager
def stage(root, encoders, resume=False):
    with lock(root, "train"), tempfile.TemporaryDirectory(prefix="stage-", dir=root) as folder:
        stage = Path(folder)
        for name, cfg in encoders.items():
            file = root / cfg["file"]
            os.link(file, stage / file.name)
            cached = root / (name + "-embeddings.npz")
            if cached.exists():
                shutil.copyfile(cached, stage / cached.name)
        previous = set(read(root / ROSTER)["models"]) if (root / ROSTER).exists() else set()
        if resume:
            previous.update(
                x["model"] for x in read(root / "auto-nsfw-comment-evaluation.json")["candidates"]
            )
        save(stage / MANIFEST, list(selected(root, previous).values()))
        if resume:
            report = "auto-nsfw-comment-evaluation.json"
            shutil.copyfile(root / report, stage / report)
            previous = {x["model"] for x in read(root / report)["candidates"]}
            for m in read(stage / MANIFEST):
                if m["model"] in previous:
                    name = m["file"]
                    if Path(name).name != name:
                        raise ValueError("Bad model path")
                    shutil.copyfile(root / name, stage / name)
        yield stage


def validate(root, stage, roster):
    import nsfw_visual_learning as visual
    import numpy as np

    records = {m["model"]: m for m in read(stage / MANIFEST)}
    if len(set(roster["models"])) != 5:
        raise ValueError("Incomplete ensemble")
    for key in roster["models"]:
        m = records[key]
        if Path(m["file"]).name != m["file"]:
            raise ValueError("Bad head path")
        with np.load(stage / m["file"], allow_pickle=False) as data:
            v = visual.head_version(
                m["encoder"],
                data["coef"],
                data["intercept"],
                m["scope"],
                m.get("vocabulary"),
                m.get("idf"),
                m.get("pooling", "mean"),
            )
            if (
                key.split("@")[-1] != v
                or str(data["encoder"]) != m["encoder"]
                or not all(np.isfinite(data[k]).all() for k in ("coef", "intercept"))
            ):
                raise ValueError("Bad model version")
        if (root / m["file"]).exists():
            with (
                np.load(root / m["file"], allow_pickle=False) as old,
                np.load(stage / m["file"], allow_pickle=False) as new,
            ):
                if any(not np.array_equal(old[k], new[k]) for k in ("coef", "intercept", "encoder")):
                    raise ValueError("Head collision")


def holdout(rows, labels):
    """Keep connected families together. Never shrink a small training class below 20 groups."""
    groups = {
        label: {r["group"] for r in rows if r["origin"] == "owner" and r["label"] == label and r["files"]}
        for label in labels
    }
    if not groups or min(map(len, groups.values())) < 30:
        return
    # A fixed hash partition keeps untouched families in the same split across refreshes.
    selected_groups = {
        g
        for gs in groups.values()
        for g in gs
        if int(hashlib.sha256(str(g).encode()).hexdigest()[:8], 16) % 10 == 0
    }
    if any(len(gs - selected_groups) < 20 for gs in groups.values()):
        return
    for row in rows:
        if row.get("group") in selected_groups:
            row["pilot_held"] = True


def compare(root, stage, dataset, roster):
    """Evaluate both fixed ensembles on the same unfamiliar held-out owner groups."""
    import nsfw_visual_learning as visual

    if not (root / ROSTER).is_file():
        return {"samples": 0}
    old = set(read(root / ROSTER)["models"])
    new = set(roster["models"])
    records = {m["model"]: m for m in read(stage / MANIFEST)}
    rows = [
        r
        for r in read(dataset)["rows"]
        if r.get("pilot_held")
        and r["origin"] == "owner"
        and r["label"] in visual.LABELS
        and r.get("files")
        and not any(visual.is_familiar(r, records[k]["scope"]) for k in old | new)
    ]
    rows = list({r["group"]: r for r in sorted(rows, key=lambda r: str(r["id"]))}.values())
    if len(rows) < 20 or len({r["label"] for r in rows}) < 2:
        return {"samples": 0}
    for k in old - new:
        name = records[k]["file"]
        if Path(name).name != name:
            raise ValueError("Bad model path")
        shutil.copyfile(root / name, stage / name)
    # Owner labels have no pending-queue identifiers. Keep evaluation metadata private to stage.
    samples = [
        dict(r, label="pending", cycle="test", evidence="test", media="test", input="test", owner_comment="")
        for r in rows
    ]
    save(stage / "held.json", {"rows": samples})
    visual.predict_pending(stage / "held.json", stage, root.parent, model_ids=old | new, require_gallery=True)
    scores = {}
    for item in read(stage / "shadow-predictions.json"):
        if not item["familiar"]:
            scores.setdefault(item["id"], {})[item["model"]] = item["score"]
    pairs = [
        (visual.LABELS[r["label"]], scores[r["id"]])
        for r in rows
        if old | new <= scores.get(r["id"], {}).keys()
    ]
    if min(sum(y == v for y, _ in pairs) for v in (0, 1)) < 10:
        return {"samples": len(pairs)}

    def balanced(keys):
        def correct(y, s):
            return (sum(s[k] for k in keys) / len(keys) >= 0.5) == y

        return (
            sum(
                sum(correct(y, s) for y, s in pairs if y == v) / sum(y == v for y, _ in pairs) for v in (0, 1)
            )
            / 2
        )

    return dict(samples=len(pairs), previous=balanced(old), score=balanced(new))


def publish(root, stage, expected, metrics, *, timing=None, encoders=None):
    roster = read(stage / ROSTER)
    validate(root, stage, roster)
    if timing is not None:
        timing.finish("validate")
        timing.check()
    with lock(root, "publish", wait=True):
        if expected != active(root):
            raise ValueError("Active release changed")
        if expected and "revision" in metrics:
            st = (root / ROSTER).stat()
            if [st.st_ino, st.st_mtime_ns] != metrics["revision"]:
                raise ValueError("Active release revision changed")
        prior = read(root / ROSTER) if expected else {"models": []}
        known = selected(root, set(roster["models"]) | set(prior["models"]))
        if timing is not None:
            timing.check()
            timing.stage = 7
        if encoders is not None:
            persist_embeddings(root, stage, encoders)
            if timing is not None:
                timing.check()
        if expected:
            remember(root, prior, baseline=True, records=known)
        manifest = []
        for m in read(stage / MANIFEST):
            if m["model"] not in roster["models"]:
                continue
            if m["model"] in known:
                if m != known[m["model"]]:
                    raise ValueError("Conflicting manifest")
                continue
            path = root / m["file"]
            if not path.exists():
                os.replace(stage / m["file"], path)
            manifest.append(m)
        append_heads(root, manifest)
        report = read(stage / REPORT)
        for name in (report["evaluation"], report["gallery"], REPORT):
            if Path(name).name != name:
                raise ValueError("Bad report name")
            os.replace(stage / name, root / name)
        known.update({m["model"]: m for m in manifest})
        key = remember(root, roster, metrics, records=known)
        if not expected or ("score" in metrics and metrics["score"] >= metrics["previous"]):
            save(root / ROSTER, roster)
        return key
