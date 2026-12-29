from unittest import TestCase
from unittest.mock import patch

from pending_family_batch import _groups, sample_gate


class FamilyBatchGateTests(TestCase):
    def test_family_priority_uses_both_members_and_pending_review_ids(self):
        import duplicate_review_queue as queue
        with (patch('review_priority.ranks',return_value={'a':1,'b':2}),
              patch('review_priority.review_ranks',return_value={80:0})):
            priorities=queue.ReviewPriorities(None)
            self.assertEqual(priorities.family(dict(member_keys=['c','b'],review_ids=[80])),0)
            self.assertEqual(priorities.family(dict(member_keys=['a','b'])),1)
            self.assertEqual(priorities.family(dict(catalog_snapshot=[{'edition':'b'}])),2)
            self.assertEqual(priorities.family(dict(review_ids=[81])),3)

    def test_uncertain_groups_require_each_owner_answer_and_never_pass_automatically(self):
        rows=[dict(id=str(i),decision='uncertain',scope='pending-source-family') for i in range(9)]
        group=dict(rows=rows[:8],total=8,decision='uncertain',sample=[row['id'] for row in rows[:8]])
        self.assertEqual(_groups(dict(review_only=True,groups=[group])),[group])
        with self.assertRaises(ValueError):
            _groups(dict(review_only=True,groups=[dict(group,rows=rows,total=9)]))
        answers={key:dict(decision='adult') for key in group['sample']}
        self.assertEqual(sample_gate(group,answers,answers),('manual',[]))
        self.assertEqual(sample_gate(group,{},{}),('manual',[]))

    def test_group_requires_the_frozen_sample(self):
        row=dict(id='x',decision='excluded',scope='pending-source-family')
        group=dict(sample=['x'],rows=[row],total=1,decision='excluded')
        self.assertEqual(_groups(dict(review_only=True,groups=[group])),[group])
        with self.assertRaises(ValueError):_groups(dict(review_only=True,groups=[dict(group,sample=['y'])]))

    def test_all_owner_answers_have_to_be_materialized_and_match(self):
        group=dict(sample=['x','y'],decision='excluded')
        first={'x':{'decision':'excluded'}};both=dict(first,y={'decision':'excluded'})
        self.assertEqual(sample_gate(group,first,{'x':1}),('checking',[]))
        self.assertEqual(sample_gate(group,both,{'x':1}),('checking',[]))
        self.assertEqual(sample_gate(group,both,{'x':1,'y':1}),('passed',[]))
        self.assertEqual(sample_gate(group,dict(first,y={'decision':'adult'}),{'x':1,'y':1}),('failed',['y']))
        self.assertEqual(sample_gate(group,dict(first,y={'decision':'split'}),{'x':1}),('failed',['y']))
