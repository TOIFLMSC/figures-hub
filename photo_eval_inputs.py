"""FH-PHOTO-01. Validate the frozen, label-free input before predicting."""
from collections import defaultdict
from itertools import combinations
import json
import re

from albums import same_fingerprint

KINDS = {"joint", "other", "ad", "unsure"}
SPLITS = ("tune", "blind")


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def read_json(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)


def identifier(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("Expected a nonempty string identifier")
    return value


def check_label(label, candidates, *, reference=False):
    """Check the same decision vocabulary for the gold set and external answers."""
    if not isinstance(label, dict):
        raise ValueError("Expected an object for each frame decision")
    if set(label) == {"kind"} and isinstance(label["kind"], str) and label["kind"] in KINDS:
        if reference and label["kind"] == "unsure":
            raise ValueError("Unverified reference")
        return
    if not {"character"} <= label.keys() <= {"character", "version"}:
        raise ValueError("Invalid frame decision")
    character = identifier(label["character"])
    if character not in candidates:
        raise ValueError("Unknown character")
    version = label.get("version")
    if version is not None and identifier(version) not in candidates[character].get("versions", []):
        raise ValueError("Unknown version")


def same_image(left, right):
    return (left["copy"] == right["copy"] or left["cache"] == right["cache"]
            or same_fingerprint(left.get("fingerprint"), right.get("fingerprint")))


def check_photo(photo):
    for key in ("id", "copy", "cache"):
        identifier(photo[key])
    fp = photo.get("fingerprint")
    if fp is not None and (not isinstance(fp, list) or len(fp) != 2
                           or type(fp[0]) is not int or fp[0] <= 0
                           or not isinstance(fp[1], str) or not re.fullmatch("[0-9a-fA-F]{384}", fp[1])):
        raise ValueError("Invalid 8x8 RGB fingerprint")


def validate_cases(cases):
    if not cases["albums"]:
        raise ValueError("Empty cohort")
    owners = {}
    photos = defaultdict(list)
    ids = set()
    albums = {}
    releases = {}

    def claim(key, split):
        if split not in SPLITS or owners.setdefault(key, split) != split:
            raise ValueError("Group, release or photo crosses tune/blind")

    def add_photo(photo, split):
        check_photo(photo)
        if photo["id"] in ids:
            raise ValueError("Duplicate frame/reference ID")
        ids.add(photo["id"])
        photos[split].append(photo)
        for field in ("copy", "cache"):
            claim((field, photo[field]), split)
        if owners.setdefault(("cache-copy", photo["cache"]), photo["copy"]) != photo["copy"]:
            raise ValueError("A cache key has conflicting copy clusters")

    for album in cases["albums"]:
        name = identifier(album["id"])
        if name in albums or not album["frames"] or not album["candidates"]:
            raise ValueError("Duplicate or empty album")
        albums[name] = album
        split = album["split"]
        claim(("group", identifier(album["group"])), split)
        if type(album["api"]) is not bool or type(album.get("difficult", False)) is not bool:
            raise ValueError("Explicit API eligibility and boolean difficulty required")
        candidates = {}
        for item in album["candidates"]:
            character = identifier(item["id"])
            release = identifier(item["release"])
            claim(("release", release), split)
            if character in candidates:
                raise ValueError("Duplicate candidate")
            candidates[character] = item
            versions = item.get("versions", [])
            if not isinstance(versions, list) or len({identifier(v) for v in versions}) != len(versions):
                raise ValueError("Invalid candidate versions")
            codes = item.get("version_articles", {})
            if not codes.keys() <= set(versions):
                raise ValueError("Article for unknown version")
            for values in [item.get("articles", []), *codes.values()]:
                if not isinstance(values, list):
                    raise ValueError("Expected a list of articles")
                for value in values:
                    identifier(value)
            if "name" in item:
                identifier(item["name"])
            releases.setdefault((release, character), set()).update(versions)
        for frame in album["frames"]:
            add_photo(frame, split)
            if {"character", "kind", "version", "truth", "label"} & frame.keys():
                raise ValueError("Target labels must be in the separate truth file")
            if not isinstance(frame.get("caption", ""), str):
                raise ValueError("Invalid frame caption")
            if "api" in frame and (type(frame["api"]) is not bool or album["api"] and not frame["api"]):
                raise ValueError("Ineligible frame inside API album")

    for ref in cases["references"]:
        split = ref["split"]
        release = identifier(ref["release"])
        claim(("release", release), split)
        add_photo(ref, split)
        if type(ref["api"]) is not bool:
            raise ValueError("Explicit reference eligibility required")
        if "album" in ref and ref["album"] in albums:
            raise ValueError("A reference came from a target album")
        key = (release, ref.get("character"))
        candidates = {key[1]: {"versions": releases[key]}} if key in releases else {}
        check_label(label_of(ref), candidates, reference=True)

    if any(same_fingerprint(a.get("fingerprint"), b.get("fingerprint"))
           for a in photos["tune"] for b in photos["blind"]):
        raise ValueError("Near copies cross tune/blind")
    return albums


def label_of(ref):
    return {key: ref[key] for key in ("character", "version", "kind") if key in ref}


def references_for(album, references):
    candidates = {(item["id"], item["release"]): item.get("versions", []) for item in album["candidates"]}
    scope = {release for _, release in candidates}

    def matches(ref):
        if "kind" in ref:
            return ref["release"] in scope
        key = (ref["character"], ref["release"])
        return key in candidates and (not ref.get("version") or ref["version"] in candidates[key])

    return [ref for ref in references
            if ref["split"] == album["split"] and (not album["api"] or ref["api"])
            and matches(ref)]


def validate_truth(albums, truth):
    frames = {frame["id"]: {c["id"]: c for c in album["candidates"]}
              for album in albums.values() for frame in album["frames"]}
    if not truth.keys() <= frames.keys():
        raise ValueError("Unknown frame in truth")
    for key, decision in truth.items():
        check_label(decision, frames[key])
