import tempfile
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import audited_components as ac
import shared_gallery_resolution as sh


class ComponentChecks(unittest.TestCase):
    def test_no_implicit_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=Path(tmp)
            db=d/'personal.sqlite'
            db.touch()
            alias=d/'alias.sqlite'
            alias.hardlink_to(db)
            for path,approved in [(db,None),(alias,None),(db,[]),(alias,['a'])]:
                with self.assertRaises(ValueError):ac.run(d,path,approved=approved)

    def test_both_models_and_revision(self):
        row=dict(keys=['a','b'],revision='r',stable=True,case_size=2,predictions=[
            dict(model=name,decision='same',confidence=.8) for name in ['logistic','forest']])
        def matches():
            return ac.support(dict(cases=['x']),[['a','b']],{},dict(x=row))
        with patch.object(ac.batch_review,'identity_revision',return_value='r'):
            self.assertTrue(matches())
            row['predictions'][1]['confidence']=.799
            self.assertFalse(matches())
            row['predictions'][1]['confidence']=.99
            row['revision']='old'
            self.assertFalse(matches())

    def test_repost_requires_complete_reference_and_consistent_count(self):
        def group(k):
            d=dict(url='https://t.me/shop/123',shop_id=1,lot=k,currency='RUB',price=3000,
                   source_fingerprint='f',source_photo_count=3)
            return SimpleNamespace(offers=[d],media_state={k:(['1','2','3'],[],{})})
        groups={k:group(k) for k in 'ab'}
        complete=dict(a=True,b=True)
        self.assertTrue(ac.repost(groups,'ab',complete))
        complete['b']=False
        groups['b'].offers[0].update(source_fingerprint='',source_photo_count=8)
        self.assertFalse(ac.repost(groups,'ab',complete))
        groups['b'].offers[0].update(source_photo_count=0)
        groups['b'].media_state['b'][0].pop()
        self.assertFalse(ac.repost(groups,'ab',complete))

    def test_singles_must_explain_bundle(self):
        def make(name,price,label=None):
            return dict(character=name,price=price,url='u',source_fingerprint='s',shop_id=1,
                        currency='RUB',scale='1/7',height_cm=23,variant=label or 'Отдельная фигурка '+name)
        items=[make('Tea',200),make('Coffee',200),make('Tea & Coffee',350,'Набор из двух персонажей')]
        self.assertTrue(ac.priced_set(items))
        items[-1]['character']='Tea & Peach'
        self.assertFalse(ac.priced_set(items))

    def test_explicit_single_and_pair(self):
        common=dict(url='https://t.me/shop/22',maker='Studio',vendor='Shop',scale='1/6',source_fingerprint='fp',
                    status='preorder',currency='RUB',source_photo_count=5,character='Moon',photo_scope='shared')
        single=dict(common,name='Moon 1/6 — одиночная фигурка',variant='Одна фигурка',price=120)
        pair=dict(common,name='Moon 1/6 — парный набор',variant='Парный набор',price=225)
        self.assertTrue(sh.explicit_package_rows([pair,single]))
        for change in [dict(price=300),dict(character='Sky'),dict(name='Другой набор'),dict(source_fingerprint='changed'),
                       dict(variant='Тайвань'),dict(height_cm=30),dict(currency='USD'),dict(scale='1/4')]:
            self.assertFalse(sh.explicit_package_rows([dict(pair,**change),single]))

    def test_unnamed_edition_requires_exact_product(self):
        common=dict(url='https://t.me/shop/22',maker='Studio',vendor='Shop',scale='1/6',source_fingerprint='fp',
                    status='preorder',currency='RUB',source_photo_count=5,model_family='Moon',height_cm=24,photo_scope='shared')
        single=dict(common,name='Moon 1/6 — Standard Ver.',variant='Standard Ver.',price=120)
        extra=dict(common,name='Moon 1/6 — Deluxe Ver.',variant='Deluxe Ver.',price=150)
        self.assertTrue(sh.explicit_package_rows([extra,single]))
        self.assertFalse(sh.explicit_package_rows([dict(extra,name='Sky 1/6 — Deluxe Ver.'),single]))
        self.assertFalse(sh.explicit_package_rows([dict(extra,price=90),single]))
