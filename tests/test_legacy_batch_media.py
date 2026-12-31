"""Past model decisions need both a valid control group and intact, attributable photos."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from PIL import Image

import albums
from domain import digest
from duplicate_review_pilot import pilot_signature
from duplicate_review_queue import nsfw_evidence
import nsfw_policy as ns
import storage as s


class HistoricalDecision(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        path = self.folder / 'history.sqlite'
        s.setup(path)
        self.c = self.enterContext(s.db(path))
        stream = BytesIO()
        Image.new('RGB', (32, 32), 'blue').save(stream, format='PNG')
        self.file = albums.cache(self.folder, stream.getvalue())
        self.item = dict(url='https://t.me/synthetic/5', name='Item', lot='one',
                         source_fingerprint='source', gallery_cache={'test': self.file})
        self.key = ns.identity(self.item)
        self.record = dict(key=self.key, item=self.item, state='adult', decision_origin='model-rule')
        self.rid = s.save(self.c, 'nsfw_reviews', self.record)
        self.signature = ns.model_signature(self.c, self.item)
        self.model = dict(decision='adult', batch='test-1', signatures=[self.signature])
        self.c.executescript("""
            CREATE TABLE IF NOT EXISTS duplicate_review_answers(
                case_id TEXT PRIMARY KEY, keys_json TEXT, decision TEXT, note TEXT,
                status TEXT, detail TEXT, updated TEXT);
            CREATE TABLE IF NOT EXISTS duplicate_review_derived(
                case_id TEXT PRIMARY KEY, evidence TEXT, created TEXT, kind TEXT);
            INSERT INTO duplicate_review_answers VALUES ('manual','[]','excluded','','applied','','then');
            INSERT INTO duplicate_review_answers VALUES ('photo','[]','adult','','applied','','then');
            INSERT INTO duplicate_review_derived VALUES ('photo','proof','then','batch-validated');
        """)
        self.proposal = dict(case_id='photo', review_id=self.rid, kind='nsfw', decision='adult',
                             media=digest('True', 'media/' + self.file), key=self.key,
                             source_signatures=[self.signature], evidence=nsfw_evidence(self.record))
        self.group = dict(id='test-1', proposals=[dict(case_id='manual', kind='nsfw', decision='excluded'), self.proposal],
                          sample=['manual'])
        self.freeze()
        s.remember(self.c, 'review-batch-result:test-1', dict(state='applied', answered=1, wrong=[],
                                                              waiting=[], stale=[]))
        s.remember(self.c, 'nsfw:model-batch-approved:test-1', dict(sample=['manual'], approved_at='then'))

    def freeze(self):
        plan = dict(id='test', groups=[self.group])
        s.remember(self.c, 'review-batch-plan:test', dict(authorized=True, plan=plan,
                                                        signature=pilot_signature(plan)))

    def check(self, expected, selection=()):
        index = ns.model_media_index(self.c, [(self.item, [], list(selection))])
        self.assertIs(ns.model_matches(self.c, self.item, self.model, media_index=index), expected)
        if not selection:
            self.assertIs(ns.model_matches(self.c, self.item, self.model), expected)

    def test_intact_source_recovered_without_database_writes(self):
        before = self.c.total_changes
        self.check(True)
        self.assertEqual(self.c.total_changes, before)
        self.check(False, [self.file])
        (self.folder / 'media' / self.file).unlink()
        self.check(False)

    def test_different_product_or_shared_assignment_cannot_inherit(self):
        self.check(True)
        s.save(self.c, 'nsfw_reviews', dict(key='other', item=dict(self.item, name='Other')))
        self.check(False)

    def test_missing_control_or_missing_derived_origin_revokes_proof(self):
        self.check(True)
        self.c.execute("DELETE FROM duplicate_review_derived WHERE case_id='photo'")
        self.check(False)
        self.c.execute("INSERT INTO duplicate_review_derived VALUES ('photo','proof','then','batch-validated')")
        self.c.execute("DELETE FROM duplicate_review_answers WHERE case_id='manual'")
        self.check(False)

    def test_changed_review_evidence_with_same_source_text(self):
        self.check(True)
        s.save(self.c, 'nsfw_reviews', dict(self.record, id=self.rid,
                                          item=dict(self.item, nsfw_reason='underage')))
        self.check(False)

    def test_family_control_requires_original_manual_application(self):
        self.group['proposals'][0].update(kind='family', row=dict(id='manual', input='first'))
        self.freeze()
        self.check(False)
        s.remember(self.c, 'pending-family-application:manual', dict(
            id='manual', input='first', decision='excluded', source='pending-family-review'))
        self.check(True)
        s.remember(self.c, 'pending-family-application:manual', dict(
            id='manual', input='changed', decision='excluded', source='pending-family-review'))
        self.check(False)

    def test_invalid_authorization_or_changed_selection_fails_closed(self):
        self.check(True)
        s.remember(self.c, 'review-batch-plan:test', dict(authorized=True, plan={'id': 'test'},
                                                        signature='outdated'))
        self.check(False)
        self.freeze()
        self.proposal['media'] = digest('True', 'media/other')
        self.freeze()
        self.check(False)

    def test_newer_owner_or_deleted_review_cannot_be_overwritten(self):
        self.check(True)
        s.save(self.c, 'nsfw_reviews', dict(self.record, id=self.rid, decision_origin='owner'))
        self.check(False)
        self.c.execute('DELETE FROM records WHERE id=?', (self.rid,))
        self.check(False)

    def test_rechecked_or_failed_control_never_reuses_original(self):
        self.check(True)
        s.remember(self.c, 'review-batch-revalidation:test-1',
                   dict(original=pilot_signature(self.group), cases=['photo']))
        self.check(False)
        s.remember(self.c, 'review-batch-revalidation:test-1', {})
        s.remember(self.c, 'review-batch-result:test-1',
                   dict(state='applied', answered=1, wrong=['manual'], waiting=[], stale=[]))
        self.check(False)
