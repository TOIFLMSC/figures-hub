"""Read saved transport results. No provider SDK, network, credentials or retries."""
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

from photo_eval_inputs import check_label, identifier
from photo_eval_local import UNSURE

UNAVAILABLE = {"incompatible", "unavailable", "unknown"}
STATUSES = {"ok", "refused", "error", "unknown"}
NAMES = ("Luna", "Terra", "Sol")


def money(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid USD amount") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("Invalid USD amount")
    return amount


def cost(usage, rates):
    if usage is None or rates is None:
        return None
    if not {"input", "output"} <= usage.keys() or any(usage.get(k) is None for k in ("input", "output")):
        return None
    tokens = [usage.get(k, 0) for k in ("input", "output", "cached_input")]
    if any(type(n) is not int or n < 0 for n in tokens):
        raise ValueError("Invalid token count")
    incoming, outgoing, cached = tokens
    if cached > incoming:
        raise ValueError("Cached input exceeds total input")
    total = Decimal(0)
    for unit, count in (("input", incoming - cached), ("output", outgoing), ("cached_input", cached)):
        if count:
            rate = money(rates.get(unit))
            if rate is None:
                return None
            total += rate * count
    return total / 1_000_000


def attempt(row, rates):
    if row["status"] not in STATUSES:
        raise ValueError("Invalid attempt status")
    seconds = money(row.get("seconds"))
    return dict(status=row["status"], seconds=float(seconds) if seconds is not None else None,
                cost_usd=cost(row.get("usage"), rates), reserved_usd=money(row.get("reserved_usd")))


def total(rows, key):
    values = [row.get(key) for row in rows]
    return sum(values) if None not in values else None


def spend(attempts):
    known = [row for row in attempts if row["cost_usd"] is not None]
    failed = [row for row in attempts if row["status"] != "ok"]
    return dict(attempts=len(attempts), statuses=dict(Counter(a["status"] for a in attempts)),
                known_usd=sum(row["cost_usd"] for row in known) if known else None,
                unknown_cost=len(attempts) - len(known), total_usd=total(attempts, "cost_usd") if attempts else None,
                failed_usd=total(failed, "cost_usd") if failed else None,
                reserved_usd=total(attempts, "reserved_usd") if attempts else None)


def external_predictions(data, albums):
    predictions = {}
    models = {}
    for model in data["models"]:
        name = identifier(model["name"])
        if name in models or name not in NAMES:
            raise ValueError("Duplicate or unknown model name")
        status = model["status"]
        if status not in UNAVAILABLE | {"ok"}:
            raise ValueError("Unknown model status")
        version, mode = model.get("version"), model.get("mode")
        if status == "ok":
            identifier(version)
            if mode != "medium":
                raise ValueError("Expected medium mode")
        if status != "ok" and model.get("results"):
            raise ValueError("Unavailable model has predictions")

        calls = defaultdict(list)
        trials, unallocated = [], []
        for row in model.get("attempts", []):
            trial = attempt(row, model.get("rates"))
            key = row.get("album")
            if key is not None:
                if key not in albums or not albums[key]["api"]:
                    raise ValueError("Attempt for a non-API album")
                calls[key].append(trial)
            else:
                unallocated.append(trial)
            trials.append(trial)
        results = {}
        for row in model.get("results", []):
            key = row["album"]
            if key in results or key not in albums or not albums[key]["api"]:
                raise ValueError("Duplicate, unknown or non-API result")
            album = albums[key]
            frame_ids = {f["id"] for f in album["frames"]}
            candidates = {c["id"]: c for c in album["candidates"]}
            trial = attempt(row, model.get("rates"))
            trials.append(trial)
            calls[key].append(trial)
            frames = row.get("frames", {}) if trial["status"] == "ok" else {}
            if not frame_ids >= frames.keys():
                raise ValueError("Unknown frame in external reply")
            invalid = []
            for fid, answer in frames.items():
                try:
                    check_label(answer, candidates)
                except (ValueError, TypeError):
                    invalid.append(fid)
            missing = sorted(frame_ids - frames.keys())
            results[key] = dict(status=trial["status"], invalid=sorted(invalid), missing=missing,
                                frames={fid: frames[fid] if fid in frames and fid not in invalid else UNSURE
                                        for fid in sorted(frame_ids)})
        for key, attempts in calls.items():
            result = results.setdefault(key, dict(status="missing", missing=[], invalid=[],
                                                  frames={f["id"]: UNSURE for f in albums[key]["frames"]}))
            result.update(seconds=total(attempts, "seconds"), cost_usd=total(attempts, "cost_usd"),
                          calls=len(attempts))
        models[name] = dict(status=status, version=version, mode=mode, rates=model.get("rates"),
                            spend=spend(trials), unallocated=spend(unallocated))
        if status == "ok" and results:
            predictions[name] = results
    for name in NAMES:
        models.setdefault(name, dict(status="unknown", version=None, mode=None, rates=None,
                                     spend=spend([]), unallocated=spend([])))
    return predictions, models
