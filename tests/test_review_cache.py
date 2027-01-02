from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

import duplicate_review_live
from review_cache import Controls
import storage
import unified_review


class CachedControls(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))/'personal.sqlite'
        self.audit = self.path.with_name('nsfw-retrained-audit.sqlite')
        for db in (self.path,self.audit):
            storage.setup(db)
        duplicate_review_live.Review(self.path,dict(cases=[]))
        self.cache = Controls(self.path)
        self.addCleanup(self.cache.close)
        self.specs = {}
        self.enterContext(patch('nightly_family_forecasts.reserved_family_rows',return_value=(set(),set())))
        self.snapshot = unified_review.snapshot
        self.build = self.enterContext(patch('unified_review.snapshot',wraps=unified_review.snapshot))

    def test_file_database_and_manifest_revisions(self):
        def check(n):
            self.cache.select(self.specs,set())
            self.assertEqual(self.build.call_count,n)
            self.assertFalse(any(c.in_transaction for c in self.cache.connections))
        check(1)
        check(1)
        for n,db in enumerate([self.path,self.audit],2):
            with storage.db(db) as c:
                storage.remember(c,'revision',n)
            check(n)
        self.specs = {}
        check(4)
        media = self.path.parent/'media'
        media.mkdir(exist_ok=True)
        frame = media/('a'*64+'.jpg')
        frame.write_bytes(b'first')
        check(5)
        frame.write_bytes(b'replaced')
        check(6)
        check(6)
        (media/'.promotional').mkdir(exist_ok=True)
        (media/'.promotional'/frame.name).touch()
        check(7)

    def test_poll_timers_are_not_user_answers(self):
        with storage.db(self.path) as c:
            storage.remember(c,'forum:callback-next',1)
            storage.remember(c,'review-test','alpha')
        self.cache.select(self.specs,set())
        for key in ('forum:callback-next','forum:inbox-next','forum:buttons-error','forum:inbox-error','vk:browser-monitor'):
            with storage.db(self.path) as c:
                storage.remember(c,key,123)
            self.cache.select(self.specs,set())
            self.assertEqual(self.build.call_count,1)
        for n, sql in enumerate([
                "UPDATE metadata SET value='1' WHERE key='review-test'",
                "UPDATE metadata SET value='2' WHERE key='review-test'",
                "DELETE FROM metadata WHERE key='review-test'",
                "INSERT INTO duplicate_review_answers VALUES('id','[]','same','','applied','','now')",
                "UPDATE duplicate_review_answers SET status='waiting'",
                "ALTER TABLE metadata ADD COLUMN extra TEXT"],2):
            with storage.db(self.path) as c:
                c.execute(sql)
            self.cache.select(self.specs,set())
            self.assertEqual(self.build.call_count,n,sql)
            self.assertFalse(any(db.in_transaction for db in self.cache.connections))

    def test_timer_write_cannot_mask_a_background_change(self):
        with storage.db(self.path) as c:
            c.execute('CREATE TABLE extra_inputs (note TEXT COLLATE NOCASE)')
            c.execute("INSERT INTO extra_inputs VALUES ('Test')")
        def snapshot(c,*args):
            c.execute('SELECT note FROM extra_inputs').fetchall()
            return self.snapshot(c,*args)
        self.build.side_effect = snapshot
        self.cache.select(self.specs,set())
        for key, text in (('forum:buttons-error','test'),('vk:browser-monitor','Other')):
            with storage.db(self.path) as c:
                storage.remember(c,key,1)
                c.execute('UPDATE extra_inputs SET note=?',(text,))
            self.cache.select(self.specs,set())
        self.assertEqual(self.build.call_count,3)
        self.assertFalse(any(db.in_transaction for db in self.cache.connections))

    def test_concurrent_readers_share_one_build_only(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures=[pool.submit(self.cache.select,self.specs,{str(i)}) for i in range(4)]
        for f in futures:
            self.assertEqual(f.result()['cases'],[])
        self.assertEqual(self.build.call_count,1)
        with storage.db(self.audit) as c:
            storage.remember(c,'revision',2)
        self.build.side_effect=ValueError('invalid signature')
        with self.assertRaises(ValueError):
            self.cache.select(self.specs,set())
        self.assertFalse(any(c.in_transaction for c in self.cache.connections))

    def test_state_filter_is_authenticated_and_backward_compatible(self):
        review=duplicate_review_live.Review(self.path,dict(cases=[
            dict(id=cid,keys=['a','b']) for cid in ('first','second')]))
        with storage.db(self.path) as c:
            for cid in review.cases:
                c.execute("""INSERT INTO duplicate_review_answers(case_id,keys_json,decision,note,status,detail,updated)
                          VALUES(?, '[]','same','','applied','','now')""",(cid,))
        app = duplicate_review_live.create_app(review,self.path.with_suffix('.html'),'test',8792)
        client = TestClient(app,base_url='http://127.0.0.1:8792')
        self.assertEqual(client.get('/api/state?ids=first').status_code,403)
        client.headers['x-review-token']='test'
        self.assertEqual(set(client.get('/api/state').json()),set(review.cases))
        self.assertEqual(client.get('/api/state?ids=').json(),{})
        self.assertEqual(set(client.get('/api/state?ids=first,absent').json()),{'first'})
