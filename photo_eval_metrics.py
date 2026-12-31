"""Score the frozen answers. This module has no input to frame prediction."""
from collections import Counter
from decimal import Decimal
from math import ceil
from statistics import median

from photo_eval_external import total
from photo_eval_local import UNSURE, reconcile
from view_signal_metrics import rate


def timing(rows):
    times = sorted(r["seconds"] for r in rows if r.get("seconds") is not None)
    return dict(measured=len(times), median_seconds=median(times) if times else None,
                p95_seconds=times[ceil(len(times) * .95) - 1] if times else None,
                cpu_seconds=total(rows, "cpu_seconds") if rows else None,
                gpu_seconds=total(rows, "gpu_seconds") if rows else None)


def needs_question(album, decisions):
    candidates = {c["id"]: c for c in album["candidates"]}
    for decision in decisions.values():
        if decision == UNSURE:
            return True
        if "character" in decision and not decision.get("version"):
            if len(candidates[decision["character"]].get("versions", [])) > 1:
                return True
    return False


def score_album(album, prediction, truth):
    answers = prediction["frames"]
    counts = Counter()
    errors, unresolved = [], []
    for key, answer in answers.items():
        expected = truth.get(key, UNSURE)
        if expected == UNSURE:
            counts["unverified"] += 1
            continue
        counts["verified"] += 1
        if answer == UNSURE:
            unresolved.append(key)
            continue
        counts["automatic"] += 1
        same_identity = (answer.get("character") == expected.get("character")
                         and answer.get("kind") == expected.get("kind"))
        if same_identity:
            counts["correct_identity"] += 1
            if expected.get("version") and not answer.get("version"):
                unresolved.append(key)
                continue
            if not answer.get("version") or answer.get("version") == expected.get("version"):
                counts["correct"] += 1
                continue
            if not expected.get("version"):
                counts["unverified_version"] += 1
                unresolved.append(key)
                continue
            counts["wrong_version"] += 1
        elif "character" in answer:
            counts["foreign"] += 1
            if expected.get("kind") == "joint":
                counts["joint_as_individual"] += 1
        elif "character" in expected:
            counts["lost_individual"] += 1
        errors.append(key)
    verified = counts["verified"] == len(answers) and not counts["unverified_version"]
    manual = bool(unresolved) or needs_question(album, answers)
    complete = verified and not errors and not manual
    return dict(counts=dict(counts), errors=errors, unresolved=unresolved, verified=verified,
                complete=complete, manual=manual, group=album["group"])


def summarize(keys, predictions, scored, baseline, *, paid=False, before=None, unallocated=None):
    rows = [predictions[key] for key in keys]
    scores = [scored[key] for key in keys]
    counts = sum((Counter(s["counts"]) for s in scores), Counter())
    groups = {s["group"] for s in scores}
    manual = {s["group"] for s in scores if s["manual"]}
    before = baseline if before is None else before
    baseline_manual = {before[key]["group"] for key in keys if before[key]["manual"]}
    # Only count a saved question when the entire group is correctly resolved.
    unsafe = {s["group"] for s in scores if not s["complete"]}
    # A group can span several albums. A selected slice must not claim a question
    # as saved if a sibling album outside that slice would still need review.
    included = set(keys)
    unsafe.update(s["group"] for key, s in baseline.items() if key not in included)
    saved = baseline_manual - manual - unsafe
    verified = sum(s["verified"] for s in scores)
    failures = [s for s in scores if s["errors"]]
    regressions = [fid for key in keys for fid in scored[key]["errors"]
                   if fid not in baseline[key]["errors"]]
    summary = dict(albums=len(keys), verified_albums=verified, groups=len(groups),
                   frames=sum(len(row["frames"]) for row in rows), verified_frames=counts["verified"],
                   unverified_frames=counts["unverified"], correct=rate(counts["correct"], counts["automatic"]),
                   correct_identity=rate(counts["correct_identity"], counts["automatic"]),
                   automatic=rate(counts["automatic"], counts["verified"]),
                   foreign=counts["foreign"], joint_as_individual=counts["joint_as_individual"],
                   wrong_version=counts["wrong_version"], lost_individual=counts["lost_individual"],
                   unverified_version=counts["unverified_version"], new_errors=sorted(regressions),
                   error_albums=len(failures), fully_resolved=rate(sum(s["complete"] for s in scores), verified),
                   unresolved_frames=sum(len(s["unresolved"]) for s in scores),
                   fully_automatic=rate(sum(not s["manual"] for s in scores), len(scores)),
                   manual_questions=len(manual), manual_per_100=100 * len(manual) / len(groups) if groups else None,
                   saved_questions=len(saved), timing=timing(rows))
    if paid:
        run_cost = total(rows, "cost_usd") if rows else None
        # Unattributed probes have no defensible allocation to a split or segment.
        # Keep the measured route separate from the experiment, including unknown charges.
        value = None if unallocated and unallocated["attempts"] else run_cost
        summary.update(run_cost_usd=run_cost,
                       run_cost_per_100_albums=run_cost * 100 / len(keys) if run_cost is not None else None,
                       run_cost_per_saved_question=run_cost / len(saved) if saved and run_cost is not None else None,
                       cost_usd=value, cost_per_100_albums=value * 100 / len(keys) if value is not None else None,
                       cost_per_saved_question=value / len(saved) if saved and value is not None else None,
                       unallocated_attempts=unallocated["attempts"] if unallocated else 0,
                       statuses=dict(Counter(row.get("status", "local") for row in rows)),
                       incomplete=sum(bool(row.get("missing") or row.get("invalid")) for row in rows),
                       attempted_albums=sum(bool(row.get("calls")) for row in rows))
    return summary


def pick_external(methods, scores, names, common, fixed, models):
    """Do not select a winner from blind outcomes, even for the simulated route."""
    if fixed:
        return fixed if fixed in names and methods[fixed] else None
    if not names or not common:
        return None
    ranked = []
    for name in names:
        report = summarize(common, methods[name], scores[name], scores["baseline"], paid=True)
        if (report["error_albums"] or report["verified_albums"] != len(common)
                or report["unverified_version"] or models[name]["unallocated"]["unknown_cost"]
                or report["cost_usd"] is None or report["incomplete"]
                or report["statuses"] != {"ok": len(common)}):
            continue
        ranked.append((report["manual_questions"], report["cost_usd"], name))
    return min(ranked)[2] if ranked else None


def hybrid(albums, local, external):
    results = {}
    for key, album in albums.items():
        base = local[key]
        frames = base["frames"].copy()
        result = dict(base, frames=frames, cost_usd=Decimal(0), calls=0, status="local")
        if album["api"] and needs_question(album, frames):
            reply = external.get(key)
            if not reply:
                result.update(status="missing", cost_usd=None, seconds=None)
            else:
                result.update(status=reply["status"], cost_usd=reply["cost_usd"], calls=reply["calls"],
                              missing=reply["missing"], invalid=reply["invalid"],
                              seconds=total([base, reply], "seconds"))
                for fid, answer in reply["frames"].items():
                    if fid in base["conflicts"] or answer == UNSURE:
                        continue
                    if frames[fid] == UNSURE:
                        frames[fid] = answer
                    else:
                        frames[fid] = reconcile([frames[fid], answer])
        results[key] = result
    return results
