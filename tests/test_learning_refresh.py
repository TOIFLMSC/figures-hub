from unittest import TestCase

from learning_refresh import retain_owner_rows


class LearningRefreshTests(TestCase):
    def test_family_evidence_revision_invalidates_only_category_scope(self):
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import storage,learning_refresh
        with TemporaryDirectory() as tmp:
            db=Path(tmp)/'personal.sqlite'
            storage.setup(db)
            with storage.db(db) as c:
                storage.remember(c,'family-category-owner:X',dict(category='adult',source='pending-family-review',
                                original_review={'review_ids':[4,5,6]},input='frozen'))
            owners,scope=learning_refresh.owner_signatures(db)
            with patch.object(learning_refresh,'FAMILY_EVIDENCE_VERSION','older',create=True):
                previous,old_scope=learning_refresh.owner_signatures(db)
            self.assertEqual(owners,previous)
            self.assertNotEqual(scope,old_scope)

    def test_reposts_and_seller_rules_are_not_new_owner_inputs(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import storage,learning_refresh
        with TemporaryDirectory() as tmp, patch('duplicate_review_learning.load',return_value=SimpleNamespace(rows=[])):
            db=Path(tmp)/'personal.sqlite'
            storage.setup(db)
            owner=dict(category='adult',source='family-review',input='old')
            with storage.db(db) as c:storage.remember(c,'family-category-owner:X',owner)
            before=learning_refresh.owner_signatures(db)
            with storage.db(db) as c:
                storage.remember(c,'family-category-owner:X',dict(owner,input='new',reviewed_training=dict(input='old')))
                storage.remember(c,'family-category-owner:Y',dict(owner,source='verified-seller-version'))
            self.assertEqual(before,learning_refresh.owner_signatures(db))

    def test_keeps_curated_labels_and_adds_only_new_owner_answers(self):
        baseline={'captured':'2026-12-23T12:00:00+03:00','rows':[
            {'id':1,'origin':'owner'}, {'id':'F-old','origin':'owner','family_scope':True}]}
        raw={'coverage':{},'rows':[
            {'id':1,'origin':'owner','answered_at':'2026-12-22T12:00:00+03:00'},
            {'id':2,'origin':'owner','answered_at':'2026-12-22T12:00:00+03:00'},
            {'id':3,'origin':'owner','answered_at':'2026-12-23T12:10:00+03:00'},
            {'id':4,'origin':'owner','answered_at':''},
            {'id':5,'origin':'pending'}, {'id':'W-1','origin':'seller-18plus'}]}
        current=retain_owner_rows(raw,baseline)
        self.assertEqual([row['id'] for row in current['rows']],[1,3,5,'W-1'])
        self.assertEqual(current['coverage']['previous_label_scope_removed'],2)
