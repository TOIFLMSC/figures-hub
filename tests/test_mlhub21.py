import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import mlhub_release as rel


class Releases(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.old={"models":["v0"]}
        rel.save(self.root/rel.ROSTER,self.old)
        (self.root/"a.npz").write_bytes(b"baseline")
        rel.save(self.root/rel.MANIFEST,[{"model":"v0","file":"a.npz","padding":"x"*300000}])
        self.v0=rel.active(self.root)

    def test_atomic_history_and_gate(self):
        with rel.stage(self.root,{}) as work:
            self.assertEqual(rel.active(self.root),self.v0)
            rel.save(work/rel.MANIFEST,[{"model":"v1","file":"b.npz"}])
            (work/"b.npz").write_bytes(b"new")
            rel.save(work/rel.ROSTER,{"models":["v1"]})
            rel.save(work/rel.REPORT,{"evaluation":"e.json","gallery":"g.json"})
            for name in ("e.json","g.json"):rel.save(work/name,{})
            with patch.object(rel,"validate"):
                v1=rel.publish(self.root,work,self.v0,{"samples":0})
        self.assertEqual(rel.active(self.root),self.v0)
        self.assertEqual(len(rel.releases(self.root)),2)
        rel.switch(self.root,v1,self.v0)
        with self.assertRaises(ValueError):rel.switch(self.root,v1,self.v0)
        (self.root/"b.npz").write_bytes(b"bad")
        rel.switch(self.root,self.v0,v1)
        with self.assertRaises(ValueError):rel.switch(self.root,v1,self.v0)
        self.assertEqual(rel.active(self.root),self.v0)

    def test_cache_refresh(self):
        initial=rel.prediction_records(self.root,['v0'])
        with patch.object(rel,'selected',side_effect=AssertionError):
            self.assertEqual(rel.prediction_records(self.root,['v0']),initial)
        rel.save(self.root/rel.MANIFEST,[dict(model='v0',file='changed.npz')])
        self.assertEqual(rel.prediction_records(self.root,['v0'])['v0']['file'],'changed.npz')

    def test_holdout(self):
        import learning_refresh
        import nsfw_visual_learning as visual
        import shared_gallery_resolution as shared
        dataset=self.root/'data.json'
        rows=[dict(id=str(i),group=str(i),key=str(i),files=[str(i)],origin='owner',
                   label='adult' if i%2 else 'excluded') for i in range(1000)]
        rows.append(dict(rows[1],id='weak',origin='seller-18plus'))
        baseline=self.root/'baseline.json'
        rel.save(baseline,dict(captured='1',rows=rows))
        def build(db,path,**kwargs):
            rel.save(path,dict(rows=rows,coverage={}))
        with patch.object(visual,"build_dataset",build),patch.object(shared,"inspect"),patch.object(shared,"family_dataset",return_value=dict(rows=[])),patch.object(shared,"augment_training",side_effect=lambda d,b,f,**kwargs:b):
            learning_refresh.prepare_nsfw(self.root,baseline,dataset)
        sample=rel.read(dataset)["rows"]
        self.assertEqual(sample[-1].get("pilot_held"),sample[1].get("pilot_held"))
        work=self.root/'stage'
        rel.save(work/rel.MANIFEST,[dict(model=k,file='a.npz',scope={}) for k in ('v0','v1')])
        def predict(path,folder,*args,**kwargs):
            held=rel.read(path)["rows"]
            for r in held:
                self.assertTrue(r['pilot_held'] and r['cycle'] and r['media'] and r['input'] and r['label']=='pending')
            rel.save(folder/'shadow-predictions.json',[dict(id=r['id'],model=m,score=(int(r['id'])%2 if m=='v1' else 0),familiar=False) for r in held for m in ('v0','v1')])
        with patch.object(visual,"predict_pending",predict):
            result=rel.compare(self.root,work,dataset,dict(models=['v1']))
        self.assertEqual((result["score"],result["previous"]),(1,.5))

    def test_private_cache_and_interruption(self):
        (self.root/"fake.onnx").write_bytes(b"model")
        cache=self.root/"fake-embeddings.npz"
        cache.write_bytes(b"cache")
        with self.assertRaises(RuntimeError),rel.stage(self.root,{"fake":{"file":"fake.onnx"}}) as work:
            (work/cache.name).write_bytes(b"changed")
            raise RuntimeError
        self.assertEqual(cache.read_bytes(),b"cache")
        self.assertEqual(rel.active(self.root),self.v0)
