from unittest import TestCase
import feed_composition

from tests import test_feed_composition as fixtures
from domain import digest
import discovery
import feed_queue
import historical_photos as history
import photo_attribution
import storage


class HistoricalTests(TestCase):
    def setUp(self):
        f=fixtures.FeedCompositionTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        hero,_=f.mixed_post()
        self.f=f
        p=f.post
        p.update(edited=None,photo_ids=list(range(1,7)))
        c=self.enterContext(storage.db(f.path))
        self.c=c
        hero.update(source_url=f.source,shop_id=f.shop['id'],source_fingerprint=digest(p['text']),
                    source_photo_count=6,photo_scope='shared')
        self.hero=storage.transfer(c,'interests',f.q,[hero])[0][0]
        storage.remember(c,feed_queue.latest_key(p),discovery.fingerprint(p))
        storage.save(c,'jobs',dict(kind='feed',decisions=[dict(url=p['url'])],
                                  gaps=['Other исключён, персонажу 17 лет.']))

    def test_older_survivor_never_owns_the_album(self):
        c,f=self.c,self.f
        count=c.total_changes
        result=history.audit(c,{f.url:f.post})
        self.assertEqual(result['counts'],{'restricted':1})
        self.assertEqual(count,c.total_changes)
        for _ in range(2):
            history.audit(c,{f.url:f.post},record=True)
            self.assertEqual(photo_attribution.scoped(c,[self.hero]),{self.hero['lot']:[]})
        self.assertEqual(c.execute('SELECT count(*) FROM listings').fetchone()[0],1)
        self.assertFalse(c.execute("SELECT 1 FROM metadata WHERE key GLOB 'feed-composition:*'").fetchone())

    def test_changed_photo_order_and_missing_source(self):
        c,f=self.c,self.f
        self.assertEqual(history.audit(c,{})['counts'],{'missing_or_changed_source':1})
        post=dict(f.post,photo_ids=f.post['photo_ids'][::-1])
        self.assertEqual(history.audit(c,{f.url:post})['counts'],{'unknown_revision':1})
        self.assertEqual(history.audit(c,{f.url:[post,f.post]})['counts'],{'missing_or_changed_source':1})

    def test_old_composition_without_products_does_not_allow_the_album(self):
        c,f=self.c,self.f
        c.execute("DELETE FROM records WHERE kind='jobs'")
        storage.remember(c,feed_composition._key(f.post),dict(version=1))
        storage.remember(c,feed_composition._context_key(f.url),'stale')
        audit=history.audit(c,{f.url:f.post},record=True)
        self.assertEqual(audit['counts'],{'held_unresolved':1})
        self.assertEqual(photo_attribution.scoped(c,[self.hero]),{self.hero['lot']:[]})
