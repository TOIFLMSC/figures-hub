from unittest import TestCase

from review_pulse import question_counts
from review_questions import Questions


class PulseQuestions(TestCase):
    def test_open_comparisons_are_an_intersection(self):
        index = Questions()
        for key, route in [('direct', 'ordinary'), ('held', 'worker'), ('category', 'control')]:
            index.questions[key] = dict(state='blocked' if key == 'held' else 'open', route=route,
                                        actor='reviewer', next_step='check', relation='investigate')
        index.comparisons.update(['direct', 'held'])
        index.open_ids.update(['category', 'direct'])
        result = question_counts(index)
        self.assertEqual((result['open'], result['comparisons'], result['open_comparisons']), (2, 2, 1))
        self.assertEqual(result['open_by_route'], dict(control=1, ordinary=1))
        self.assertEqual(result['comparison_states'], dict(blocked=1, open=1))
        index.questions['held']['next_step'] = ''
        with self.assertRaises(ValueError):
            question_counts(index)
