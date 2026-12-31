"""Offline caption, copy and cached visual comparisons for FH-PHOTO-01."""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
from time import perf_counter, process_time
import re

from domain import norm
from local_extract import article_codes
from nsfw_visual_learning import ENCODERS
from photo_eval_inputs import label_of, references_for, same_image

UNSURE = {"kind": "unsure"}
METHODS = ("baseline", "clip", "dinov2", "combined")
# Conservative initial operating points, fixed before looking at the blind answers.
LIMITS = {"clip": (0.90, 0.04), "dinov2": (0.85, 0.06)}


def read_cache(path, encoder, needed):
    import numpy as np

    raw = path.read_bytes()
    with np.load(BytesIO(raw), allow_pickle=False) as data:
        if str(data["model"]) != ENCODERS[encoder]["sha"]:
            raise ValueError("Unexpected encoder cache version")
        names, vectors = data["names"], data["vectors"]
        if (names.ndim != 1 or names.dtype.kind != "U" or vectors.ndim != 2
                or vectors.dtype.kind != "f" or len(names) != len(vectors)
                or len(set(names)) != len(names)):
            raise ValueError("Invalid encoder cache index")
        selected = {name: vectors[i].copy() for i, name in enumerate(names.tolist()) if name in needed}
    for vector in selected.values():
        if not np.isfinite(vector).all() or abs(np.linalg.norm(vector) - 1) > 1e-4:
            raise ValueError("Invalid cached embedding")
    return selected, sha256(raw).hexdigest()


def caption_evidence(frame, candidates):
    """Only a frame-specific caption is evidence. An album description is insufficient."""
    text = frame.get("caption", "")
    if not text:
        return []
    codes = {code.casefold() for code in article_codes({"evidence": text})}
    normalized = f" {norm(text)} "
    evidence = []
    for item in candidates:
        name = norm(item.get("name", ""))
        if name and f" {name} " in normalized:
            evidence.append({"character": item["id"]})
        for version, articles in [(None, item.get("articles", [])),
                                  *item.get("version_articles", {}).items()]:
            for code in articles:
                if (code.casefold() in codes or
                        re.search(r"(?<![\w./-])" + re.escape(code) + r"(?![\w./-])", text, re.I)):
                    label = {"character": item["id"]}
                    if version:
                        label["version"] = version
                    evidence.append(label)
    return evidence


def reconcile(labels):
    if not labels:
        return UNSURE
    identities = {("kind", label["kind"]) if "kind" in label else ("character", label["character"])
                  for label in labels}
    versions = {label["version"] for label in labels if label.get("version")}
    if len(identities) != 1 or len(versions) > 1:
        return UNSURE
    key, value = identities.pop()
    return {key: value, "version": versions.pop()} if versions else {key: value}


def baseline(frame, candidates, refs):
    evidence = caption_evidence(frame, candidates)
    evidence.extend(label_of(ref) for ref in refs if same_image(frame, ref))
    return reconcile(evidence), bool(evidence)


def visual(frame, candidates, refs, vectors, encoder):
    query = vectors.get(frame["cache"])
    if query is None:
        return UNSURE
    scores = defaultdict(dict)
    for ref in refs:
        vector = vectors.get(ref["cache"])
        if vector is None:
            continue
        identity = ("kind", ref["kind"]) if "kind" in ref else ("character", ref["character"])
        # A repost cannot add votes. Use the best angle for each independent example.
        cluster = ref["copy"]
        scores[identity][cluster] = max(scores[identity].get(cluster, -1), float(query @ vector))
    if any(("character", item["id"]) not in scores for item in candidates):
        return UNSURE
    ranked = sorted(((max(angles.values()), key) for key, angles in scores.items()), reverse=True)
    minimum, margin = LIMITS[encoder]
    if ranked[0][0] < minimum or len(ranked) > 1 and ranked[0][0] - ranked[1][0] < margin:
        return UNSURE
    # Similarity alone cannot prove a variant.
    return dict([ranked[0][1]])


def predict(album, refs, vectors, method):
    decisions = {}
    conflicts = []
    for frame in album["frames"]:
        direct, evidence = baseline(frame, album["candidates"], refs)
        answer = direct
        if method != "baseline" and direct == UNSURE and not evidence:
            encoders = LIMITS if method == "combined" else [method]
            answers = [visual(frame, album["candidates"], refs, vectors.get(encoder, {}), encoder)
                       for encoder in encoders]
            answer = reconcile(answers)
            # The saved external reply may break a visual tie, but cannot override conflicting direct evidence.
        if evidence and direct == UNSURE:
            conflicts.append(frame["id"])
        decisions[frame["id"]] = answer
    return decisions, sorted(conflicts)


def local_predictions(cases, cache):
    albums = cases["albums"]
    refs = {a["id"]: references_for(a, cases["references"]) for a in albums}
    needed = {p["cache"] for a in albums for p in [*a["frames"], *refs[a["id"]]]}
    vectors = {}
    resources = {}
    for encoder in ENCODERS:
        path = cache / f"{encoder}-embeddings.npz" if cache else None
        if path is None or not path.is_file():
            resources[encoder] = {"status": "unavailable"}
            continue
        start, cpu = perf_counter(), process_time()
        vectors[encoder], digest = read_cache(path, encoder, needed)
        resources[encoder] = dict(status="ok", model=ENCODERS[encoder]["sha"], sha256=digest,
                                  hits=len(vectors[encoder]), requested=len(needed),
                                  fraction=len(vectors[encoder]) / len(needed),
                                  load_seconds=perf_counter() - start, load_cpu=process_time() - cpu)
    predictions = {}
    for method in METHODS:
        required = set(ENCODERS) if method == "combined" else {method}
        if method != "baseline" and not required <= vectors.keys():
            continue
        predictions[method] = {}
        for album in albums:
            key = album["id"]
            start, cpu = perf_counter(), process_time()
            frames, conflicts = predict(album, refs[key], vectors, method)
            predictions[method][key] = dict(frames=frames, conflicts=conflicts,
                                             seconds=perf_counter() - start,
                                             cpu_seconds=process_time() - cpu, gpu_seconds=0)
    return predictions, resources, refs
