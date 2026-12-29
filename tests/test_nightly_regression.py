from unittest import TestCase

from nightly_regression import identity_outcomes


class IdentityRegressionTests(TestCase):
    def test_each_pair_inside_one_review_is_counted(self):
        class Probability(list):
            def argmax(self):
                return self.index(max(self))

        rows=[dict(case_id='example',left_key='a',right_key='b',decision='same'),
              dict(case_id='example',left_key='a',right_key='c',decision='same'),
              dict(case_id='example',left_key='b',right_key='c',decision='same')]
        outcomes=identity_outcomes(rows,[Probability([.9,.1]),Probability([.2,.8]),Probability([.9,.1])],['same','variants'])
        self.assertEqual(len(outcomes),3)
        self.assertEqual(sum(row['label']==row['prediction'] for row in outcomes.values()),2)
        self.assertEqual({(row['left_key'],row['right_key']) for row in outcomes.values()},{('a','b'),('a','c'),('b','c')})
