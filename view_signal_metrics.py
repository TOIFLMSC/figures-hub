"""Quality report for a frozen offline comparison. Never writes labels or forecasts."""
from math import sqrt
from collections import Counter, defaultdict

MODES = ('baseline', 'deduplicated', 'guarded')
RULE = 1


def rate(n, total):
    result = dict(n=n, total=total, fraction=None, interval95=None)
    if total:
        p = n/total
        z = 1.95996398454
        a = z*z/total
        half = z*sqrt((p*(1-p) + a/4)/total)
        result.update(fraction=p, interval95=[max(0., (p+a/2-half)/(1+a)),
                                             min(1., (p+a/2+half)/(1+a))])
    return result


def segment(row):
    if 'copies' not in row:
        return 'unavailable'
    n = len(row['supporting_files'])
    if n != 1:
        return str(n) if n < 3 else '3+'
    views = len(row['copies'])
    return '1/1' if views == 1 else '1/2-5' if views <= 5 else '1/6+'


def outcome(rows, mode):
    ordinary = [r for r in rows if r['label'] == 'excluded']
    adult = [r for r in rows if r['label'] == 'adult']
    fp = sum(r[mode] == 'adult' for r in ordinary)
    fn = sum(r[mode] == 'excluded' for r in adult)
    count = Counter(r[mode] for r in rows)
    return dict(total=len(rows), false_adult=rate(fp, len(ordinary)),
                wrong_among_adult=rate(fp, count['adult']),
                missed_adult=rate(fn, len(adult)), manual=rate(count[None], len(rows)),
                manual_per_100=100*count[None]/len(rows) if rows else None,
                coverage=rate(len(rows)-count[None], len(rows)))


def comparison(rows):
    return {mode: outcome(rows, mode) for mode in MODES}


def summarize(rows):
    independent = [r for r in rows if r['independent']]
    if (len({r['group'] for r in independent}) != len(independent)
            or any(r['familiar'] or not r['pilot_held'] or r['label'] not in ('adult', 'excluded')
                   for r in independent)):
        raise ValueError('Independent groups must have one held owner answer each')
    held = {r['group'] for r in independent}
    other = [r for r in rows if r['label'] in ('adult', 'excluded') and r['group'] not in held]
    # These are regression checks by row. Linked rows are not independent votes.
    regressions = [r['id'] for r in other if r['guarded'] and r['guarded'] != r['label']
                   and r['baseline'] != r['guarded']]
    buckets = defaultdict(list)
    for r in independent:
        buckets[segment(r)].append(r)
    return dict(rule=RULE, independent=comparison(independent),
                segments={s: comparison(buckets[s]) for s in
                          ('0', '1/1', '1/2-5', '1/6+', '2', '3+', 'unavailable')},
                regression_rows=comparison(other), new_errors=regressions,
                reasons=dict(Counter(r['reason'] for r in rows)))


def telemetry(rows, summary, elapsed, trial):
    """Only aggregate counts and an opaque run ID. Leave room for err_kind and err_stage."""
    metrics = dict(view_rule=RULE, trial=trial, items=len(rows), compute_ms=round(1000*elapsed),
                   views=sum(len(r.get('copies', {})) for r in rows),
                   unscored=sum('copies' not in r for r in rows),
                   singles=sum(len(r['supporting_files']) == 1 for r in rows),
                   abstained=sum(r['guarded'] is None for r in rows),
                   independent=summary['independent']['guarded']['total'])
    for mode in ('baseline', 'guarded'):
        values = summary['independent'][mode]
        metrics[mode+'_fp'] = values['false_adult']['n']
        metrics[mode+'_fn'] = values['missed_adult']['n']
        metrics[mode+'_manual'] = values['manual']['n']
    return metrics
