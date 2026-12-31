"""FH-PHOTO-01. Offline, read-only comparison. See photo_eval.md for input schemas."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import json
import sys

from photo_eval_external import external_predictions
from photo_eval_inputs import SPLITS, read_json, validate_cases, validate_truth
from photo_eval_local import LIMITS, METHODS, local_predictions
from photo_eval_metrics import hybrid, pick_external, score_album, summarize


def peak_rss():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("rest", ctypes.c_size_t * 7)]

        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if kernel.K32GetProcessMemoryInfo(wintypes.HANDLE(kernel.GetCurrentProcess()),
                                          ctypes.byref(counters), counters.cb):
            return counters.peak
        return None
    import resource
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value if sys.platform == "darwin" else value * 1024


def cohort(albums, refs, names, methods, split):
    keys = sorted(key for key in albums if albums[key]["split"] == split)
    api = [key for key in keys if albums[key]["api"]]
    paired = [key for key in api if names and all(key in methods[name] for name in names)]
    return dict(all=keys, eligible=api, common_api=paired,
                difficult=[k for k in keys if albums[k].get("difficult")],
                excluded=[k for k in keys if not albums[k]["api"]],
                with_reference=[k for k in keys if refs[k]],
                no_reference=[k for k in keys if not refs[k]])


def evaluate(cases, truth, cache=None, external=None, fixed=None):
    albums = validate_cases(cases)
    methods, resources, refs = local_predictions(cases, cache)
    api, models = external_predictions({"models": []} if external is None else external, albums)
    methods.update(api)
    names = [name for name, model in models.items() if model["status"] == "ok"]
    for name in names:
        methods.setdefault(name, {})
    groups = {split: cohort(albums, refs, names, methods, split) for split in SPLITS}

    # No target labels reach the prediction functions. Only the tune subset is used for selection.
    validate_truth(albums, truth)
    scores = {name: {key: score_album(albums[key], row, truth) for key, row in rows.items()}
              for name, rows in methods.items()}
    chosen = pick_external(methods, scores, names, groups["tune"]["common_api"], fixed, models)
    if chosen and "combined" in methods:
        methods["hybrid"] = hybrid(albums, methods["combined"], methods[chosen])
        scores["hybrid"] = {key: score_album(albums[key], row, truth)
                            for key, row in methods["hybrid"].items()}

    result = dict(pilot="FH-PHOTO-01", limits=LIMITS, resources=resources, models=models,
                  selected_external=chosen, selection="fixed" if fixed else "tune",
                  unavailable=[name for name in METHODS if name not in methods], splits={})
    for split, subsets in groups.items():
        report = {}
        baseline = {key: scores["baseline"][key] for key in subsets["all"]}
        for name, rows in methods.items():
            paid = name in names or name == "hybrid"
            unallocated = models[name]["unallocated"] if name in names else None
            comparisons = {}
            for segment, keys in subsets.items():
                sample = [key for key in keys if key in rows]
                before = scores["combined"] if name == "hybrid" else scores["baseline"]
                comparisons[segment] = summarize(sample, rows, scores[name], baseline,
                                                 paid=paid, before=before, unallocated=unallocated)
            report[name] = dict(metrics=comparisons, albums={key: dict(rows[key], **scores[name][key])
                                                            for key in subsets["all"] if key in rows})
        result["splits"][split] = dict(cohorts=subsets, methods=report)
    result["peak_process_rss_bytes"] = peak_rss()
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--external-results", type=Path)
    parser.add_argument("--external", help="Preselected external model name for hybrid")
    parser.add_argument("--out", type=Path, required=True, help="New private JSON report")
    args = parser.parse_args()
    sources = dict(cases=args.cases, truth=args.truth)
    if args.external_results:
        sources["external"] = args.external_results
    raw = {key: path.read_bytes() for key, path in sources.items()}
    data = {key: read_json(value) for key, value in raw.items()}
    result = evaluate(**data, cache=args.cache, fixed=args.external)
    result["inputs_sha256"] = {key: sha256(value).hexdigest() for key, value in raw.items()}
    output = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, default=str, allow_nan=False)
    with args.out.open("x", encoding="utf-8") as stream:
        stream.write(output + "\n")


if __name__ == "__main__":
    main()
