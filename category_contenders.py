"""Pinned challenger slots and comparison on their shared prospective answers."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import subprocess

import mlhub_release as rel

LIMIT = 3
DEFERRED = (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError, subprocess.CalledProcessError)


def members(trial):
    return [trial, *trial.get('others', [])]


def options(root, active, revision, trial, bootstrap):
    """Keep occupied slots. A release of the same age can be a different ensemble."""
    pinned = {pair['candidate'] for pair in members(trial)} if trial else set()
    if len(pinned) >= LIMIT:
        return []
    choices = []
    for path in (root / rel.HISTORY).glob('shadow-*.json'):
        try:
            info = rel.read(path)
            key = info['key']
            if (info['baseline'] or key == active or key in pinned or path.stem != key
                    or (path.parent / ('trial-' + key + '.json')).exists()):
                continue
            m = info['metrics']
            if type(info['created']) is not int or info['created'] < 0 or not isinstance(m, dict):
                continue
            datetime.fromtimestamp(info['created'], timezone.utc)
            if m.get('regression_failed'):
                continue
            if m.get('against') != active or m.get('revision') != revision:
                if (trial or (active, key) != bootstrap or revision[1] > path.stat().st_mtime_ns):
                    continue
            # The legacy primary may be staged before the weights are available.
            if 'roster' in info:
                ids = info['roster']['models']
                if len(ids) != 5 or len(set(ids)) != 5 or rel.version(ids) != key:
                    continue
            elif trial:
                continue
            choices.append(info)
        except DEFERRED:
            logging.warning('Invalid category release metadata')
    choices.sort(key=lambda info: (info['created'], info['key']), reverse=True)
    return choices[:LIMIT - len(pinned)]


@dataclass
class Run:
    pair: dict
    models: list = field(default_factory=list)
    groups: dict = field(default_factory=dict)
    review_ids: dict = field(default_factory=dict)
    fresh: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    dates: dict = field(default_factory=dict)
    reason: str = ''

    @property
    def entries(self):
        return self.pair['entries']


def freeze(data, runs, forecast, evidence, now):
    """Use one scored row per compatible set. Retry an incomplete batch per pair."""
    batches = defaultdict(dict)
    for run in runs:
        for key, row in run.fresh.items():
            batches[key][run.pair['candidate']] = row
    by_membership = defaultdict(dict)
    for key, eligible in batches.items():
        by_membership[tuple(eligible)][key] = next(iter(eligible.values()))
    by_key = {run.pair['candidate']: run for run in runs}
    for keys, rows in by_membership.items():
        cohort = [by_key[k] for k in keys]
        if not _freeze_batch(data, cohort, rows, forecast, evidence, now) and len(cohort) > 1:
            for run in cohort:
                _freeze_batch(data, [run], rows, forecast, evidence, now)


def _freeze_batch(data, cohort, rows, forecast, evidence, now):
    models = [cohort[0].models[0], *(run.models[1] for run in cohort)]
    try:
        scores = forecast(data, list(rows.values()), models)
        # Build the entire batch before mutating any ledger.
        pending = [{} for run in cohort]
        for key, row in rows.items():
            values = scores[row['id']]
            if len(values) != len(models) or not all(0 <= value <= 1 for value in values):
                raise ValueError('Incomplete category forecasts')
            for i, entries in enumerate(pending, 1):
                entries[key] = dict(row=evidence(row), scores=[values[0], values[i]])
    except DEFERRED:
        if len(cohort) == 1:
            cohort[0].reason = 'forecast_deferred'
            logging.warning('Category forecasts deferred')
        return False
    at = now()
    for run, entries in zip(cohort, pending, strict=True):
        for entry in entries.values():
            entry['at'] = at
        run.entries.update(entries)
    return True


def first(entries, groups, labels):
    votes = {}
    for key in sorted(labels.keys() & groups.keys(), key=lambda k: (entries[k]['at'], k)):
        votes.setdefault(groups[key], key)
    return votes


def answer_dates(keys, labels, dates):
    days = {}
    times = []
    for key in keys:
        if key not in dates:
            continue
        answer = datetime.fromisoformat(dates[key])
        times.append(answer)
        day = days.setdefault(answer.date().isoformat(), dict(adult=0, ordinary=0))
        day['adult' if labels[key] else 'ordinary'] += 1
    return dict(first_answer=min(times).isoformat() if times else None,
                last_answer=max(times).isoformat() if times else None, answer_days=days)


def common(runs):
    """Choose one identical answer per group, independent of the scores and labels."""
    if not runs:
        return []
    keys = set.intersection(*(run.labels.keys() & run.groups.keys() for run in runs))
    first_run = runs[0]
    shared = {}
    for key in sorted(keys, key=lambda k: (max(run.entries[k]['at'] for run in runs), k)):
        if all(run.labels[key] == first_run.labels[key] and run.dates.get(key) == first_run.dates.get(key)
               and run.entries[key]['scores'][0] == first_run.entries[key]['scores'][0] for run in runs):
            shared.setdefault(first_run.groups[key], key)
    return list(shared.values())


def shared_metrics(runs, metrics):
    keys = common(runs)
    return {run.pair['candidate']: metrics([(run.labels[k], *run.entries[k]['scores']) for k in keys])
            for run in runs}


def winner(runs, reports, metrics):
    finalists = [(run, report) for run, report in zip(runs, reports, strict=True)
                 if report['state'] == 'passed']
    if not finalists:
        return None
    if len(finalists) == 1:
        return finalists[0][1]
    # Only finalists can constrain the decision. The public comparison covers all slots.
    shared = shared_metrics([run for run, _ in finalists], metrics)
    if any('candidate' not in m for m in shared.values()):
        return finalists[0][1]

    def rank(finalist):
        m = shared[finalist[1]['challenger']]
        return m['candidate'], -m['candidate_misses']

    return max(finalists, key=rank)[1]
