from tests import test_offer_alignment_matrix as matrix
from unittest import TestCase
from domain import Settings, Item
import storage
import json


class RepeatQuote(TestCase):
    def test_direct_save_cannot_erase_price_on_same_revision(self):
        fix=matrix.OfferMatrixTests()
        self.addCleanup(fix.doCleanups)
        fix.setUp()
        c=fix.c
        q=dict(Settings(query='Hero',kind='Персонаж').model_dump(),revision='test')
        q['id']=storage.save(c,'interests',q)
        original=Item.model_validate(fix.offer('First','A')).model_dump()
        d=storage.transfer(c,'interests',q,[original])[0][0]
        for change in [dict(price=None),dict(deposit=None),dict(currency='JPY')]:
            with self.assertRaises(ValueError):
                storage.store_item(c,dict(d,**change))
        storage.store_item(c,dict(d))
        self.assertEqual(json.loads(c.execute('SELECT value FROM listings').fetchone()[0])['price'],100)
