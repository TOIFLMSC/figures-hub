from unittest import TestCase
import view_signal_metrics as stats


def row(group, label, signal, n, result=None):
    return dict(group=group, id=group, label=label, baseline=result, guarded=None,
                deduplicated=None, reason='test', independent=True, familiar=False,
                pilot_held=True, supporting_files=list(range(signal)), copies=dict.fromkeys(range(n)))


class QualityReport(TestCase):
    def test_one_owner_one_vote_and_no_unlabeled_errors(self):
        rows = [row(1, 'excluded', 1, 6, 'adult'), row(2, 'adult', 0, 1, 'excluded'),
                dict(row(1, 'excluded', 1, 6, 'adult'), independent=False),
                dict(row(3, 'pending', 1, 1), independent=False)]
        report = stats.summarize(rows)
        before = report['independent']['baseline']
        self.assertEqual(before['total'], 2)
        self.assertEqual(before['missed_adult']['fraction'], 1)
        self.assertEqual(before['false_adult']['n'], 1)
        self.assertGreater(before['false_adult']['interval95'][0], 0)
        after = report['independent']['guarded']
        self.assertEqual(after['manual_per_100'], 100)
        self.assertIsNone(after['wrong_among_adult']['fraction'])
        self.assertEqual(report['segments']['1/6+']['baseline']['total'], 1)
        self.assertEqual(report['regression_rows']['baseline']['total'], 0)
        metrics = stats.telemetry(rows, report, 1.123, 123)
        self.assertEqual(metrics['compute_ms'], 1123)
        self.assertEqual(metrics['guarded_manual'], 2)
        self.assertTrue(all(type(v) is int for v in metrics.values()))
        self.assertLessEqual(len(metrics), 18)
        for extra in (rows[0], dict(rows[1], group=8, familiar=True), dict(rows[-1], independent=True)):
            with self.assertRaises(ValueError):
                stats.summarize([*rows, extra])

    def test_only_unavailable_evidence_is_not_zero_support(self):
        sample = row(2, 'adult', 0, 3)
        self.assertEqual(stats.segment(sample), '0')
        del sample['copies']
        self.assertEqual(stats.segment(sample), 'unavailable')
        for views, expected in ((1, '1/1'), (4, '1/2-5'), (7, '1/6+')):
            self.assertEqual(stats.segment(row(1, 'adult', 1, views)), expected)
