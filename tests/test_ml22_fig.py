"""ML22-FIG. Local synthetic inputs only. The actual gate uses a fake transport."""
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch
import importlib.util
import json
import os

import albums
import learning_refresh as refresh
import mlhub_link as hub
import mlhub_release as rel
import nightly_regression as regression
import nsfw_visual_learning as visual

HAS_VISION = all(importlib.util.find_spec(name) for name in ('numpy', 'sklearn', 'joblib'))


class Vectorizer:
    def transform(self, rows):
        return rows


class Identity:
    classes_ = ['same', 'distinct']

    def predict_proba(self, rows):
        import numpy as np
        return np.array([[.9, .1] for row in rows])


@skipUnless(HAS_VISION, 'Requires the vision test environment')
class Evaluation(TestCase):
    def setUp(self):
        import numpy as np
        import joblib
        from PIL import Image
        from nsfw_gallery_learning import POOLING
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.data / 'nsfw-vision'
        self.root.mkdir()
        self.target = self.root / regression.TARGET
        self.media = self.data / 'media'
        self.media.mkdir()
        self.names = []
        for kind in ['PNG', 'JPEG']:
            raw = BytesIO()
            Image.new('RGB', (16, 16), 'white').save(raw, kind)
            name = sha256(raw.getvalue()).hexdigest() + ('.png' if kind == 'PNG' else '.jpg')
            self.names.append(name)
            (self.media / name).write_bytes(raw.getvalue())
        self.encoders = {}
        for enc in ('clip', 'dinov2'):
            raw = enc.encode()
            self.encoders[enc] = dict(sha=sha256(raw).hexdigest(), file=enc+'.onnx')
            (self.root / (enc+'.onnx')).write_bytes(raw)
            self.cache(enc)
        self.enterContext(patch.object(visual, 'ENCODERS', self.encoders))
        self.rows = [dict(id='1', key='1', text='one example', origin='owner', label='adult',
                          characters=[], families=[], files=self.names + self.names[:1]),
                     dict(id='2', key='2', text='two examples', origin='owner', label='excluded',
                          characters=[], families=[], files=['missing'])]
        self.dataset = self.root / 'dataset.json'
        rel.save(self.dataset, dict(rows=self.rows))
        self.manifest = []
        for enc, mode in [('clip','image'), ('dinov2','image'), ('dinov2','fusion'),
                          ('text','text'), ('clip','per-frame')]:
            pooling = POOLING if mode == 'per-frame' else 'mean'
            params = {}
            width = 2
            if mode in ('text','fusion'):
                x, v = visual.features(mode, self.rows, [0], {'1':np.ones(2)})
                params = dict(vocabulary={k:int(i) for k,i in v.vocabulary_.items()}, idf=v.idf_.tolist())
                width = x.shape[1]
            coef = np.arange(width, dtype=float).reshape(1,-1)
            intercept = np.array([-.4])
            version = visual.head_version(enc,coef,intercept,{},pooling=pooling,**params)
            key = enc+'-'+mode+'@'+version
            name = key+'.npz'
            np.savez(self.root / name, coef=coef, intercept=intercept, encoder=enc)
            self.manifest.append(dict(model=key, file=name, encoder=enc, scope={}, pooling=pooling, **params))
        rel.save(self.root / rel.MANIFEST, self.manifest)
        self.roster = dict(models=[m['model'] for m in self.manifest])
        rel.save(self.root / rel.ROSTER, self.roster)
        self.identity = [dict(case_id='id',left_key='a',right_key='b',decision='same',features={'warnings':[]})]
        rel.save(self.root / 'auto-identity-owner-training.json',dict(owner=self.identity))
        scope = regression.digest(self.identity)
        self.artifact = self.root / 'identity.joblib'
        joblib.dump(dict(scope=scope,vectorizer=Vectorizer(),model=Identity()), self.artifact)
        self.report = self.root / 'auto-identity-learning-report.json'
        self.identity_report = dict(scope=scope,models={'fake':dict(total=1,correct=1,artifact=self.artifact.name,
                                   sha256=sha256(self.artifact.read_bytes()).hexdigest())})
        rel.save(self.report, self.identity_report)
        self.enterContext(patch.object(hub,'configured',return_value=self.data))
        self.enterContext(patch.object(hub,'request',side_effect=self.transport))
        self.enterContext(patch.object(visual,'encode_images',side_effect=AssertionError('Live encode')))
        self.events = []
        self.stop = False
        self.mutate = lambda: None

    def cache(self, enc, extra=False, change=False):
        import numpy as np
        keys = self.names + (['unrelated'] if extra else [])
        vectors = [[1,2] if change else [1,0],[0,1]] + ([[1,1]] if extra else [])
        np.savez(self.root / (enc+'-embeddings.npz'), model=self.encoders[enc]['sha'],
                 names=keys, vectors=np.asarray(vectors,dtype='float32'))

    def transport(self, home, project, path, body):
        self.events.append((path,body.copy()))
        if path == 'claim':
            self.mutate()
            return dict(attempt_id='granted',grant={})
        return dict(stop=self.stop)

    def test_exact_frozen_prediction_and_gallery(self):
        import numpy as np
        snapshot = regression.capture(self.data)
        expected = albums.distinct_files(self.data,self.names,build=True,readonly=True)
        self.assertEqual(snapshot.audit[0]['files'],expected)
        self.assertEqual(expected,self.names[:1])
        self.assertEqual(snapshot.audit[1]['files'],[])
        self.assertEqual(snapshot.unavailable,1)
        self.assertEqual(set(self.media.iterdir()),{self.media / n for n in self.names})
        result = regression.regression(self.data)
        self.assertEqual(self.events[0][1]['version'],snapshot.version)
        self.assertRegex(snapshot.version,'^eval-[0-9a-f]{64}$')
        self.assertEqual(self.events[0][1]['operation'],'evaluate')
        self.assertEqual(result,rel.read(self.target))
        self.assertEqual(result['identity']['fake']['correct'],1)
        self.assertEqual(len(result['category']),5)
        self.assertEqual(result['category']['text']['total'],2)
        self.assertEqual(result['category']['clip-image']['total'],1)
        self.assertEqual(result['category']['clip-image']['outcomes']['1']['score'],float(1/(1+np.exp(.4))))
        self.assertFalse((self.root/'nightly-nsfw-regression-input.json').exists())
        self.assertFalse((self.root/'nightly-nsfw-regression-predictions.json').exists())
        self.assertFalse((self.root/'mlhub-prediction-index.json').exists())

    def test_pinned_while_unrelated_data_changes(self):
        expected = regression.score(regression.capture(self.data))
        def append():
            self.cache('clip',extra=True)
            rel.save(self.dataset,dict(captured='next',rows=self.rows+[dict(origin='pending')]))
            rel.append_heads(self.root,[dict(model='unrelated')])
        self.mutate = append
        actual = regression.regression(self.data)
        self.assertEqual(actual['category'],expected['category'])
        self.assertEqual(actual['identity'],expected['identity'])
        self.assertNotEqual(self.events[0][1]['version'],regression.capture(self.data).version)

    def test_embedding_merge_preserves_open_cache_generation(self):
        import numpy as np
        path = self.root/'clip-embeddings.npz'
        previous = regression.stamp(path)
        with rel.open_snapshot(path) as raw:
            rel.merge_vectors(self.root,'clip',self.encoders['clip']['sha'],
                              {'new':np.ones(2,dtype='float32')})
            with np.load(raw,allow_pickle=False) as old:
                self.assertEqual(old['names'].tolist(),self.names)
            with np.load(path,allow_pickle=False) as current:
                self.assertEqual(set(current['names'].tolist()),set(self.names+['new']))
        self.assertNotEqual(previous,regression.stamp(path))

    def test_stale_changes_and_aba(self):
        rel.save(self.target,dict(prior=True))
        def aba():
            rel.save(self.root/rel.ROSTER,dict(models=['switch']))
            rel.save(self.root/rel.ROSTER,self.roster)
        for change in (aba,lambda: self.cache('dinov2',change=True),
                       lambda: rel.save(self.root/regression.OWNER_FILES[0],dict(rows=[])),
                       lambda: rel.save(self.dataset,dict(rows=self.rows[:1])),
                       lambda: rel.save(self.root/rel.MANIFEST,[dict(m,training=123) for m in self.manifest]),
                       lambda: rel.save(self.target,dict(prior=True))):
            with self.subTest(change=change):
                self.mutate = change
                with self.assertRaises(ValueError):
                    regression.regression(self.data)
                self.assertEqual(rel.read(self.target),dict(prior=True))
                self.assertEqual(self.events[-1][1]['phase'],'failed')

    def test_late_identity_change_and_stop(self):
        original = regression.check
        def check(grant):
            original(grant)
            if len(self.events)>3:
                rel.save(self.report,dict(self.identity_report,changed=True))
        with patch.object(regression,'check',side_effect=check), self.assertRaises(ValueError):
            regression.regression(self.data)
        self.assertFalse(self.target.exists())
        self.stop = True
        with self.assertRaises(hub.Deferred):
            regression.regression(self.data)
        self.assertFalse(self.target.exists())

    def test_unsafe_identity_rejected_before_gate(self):
        for name in ('../identity.joblib',str(self.artifact),'identity.joblib'):
            model = dict(self.identity_report['models']['fake'],artifact=name,sha256='bad')
            rel.save(self.report,dict(self.identity_report,models={'fake':model}))
            with self.assertRaises(ValueError):
                regression.regression(self.data)
        self.assertEqual(self.events,[])

    def test_stop_while_waiting_for_publish_lock(self):
        rel.save(self.target,dict(prior=True))
        lock = rel.lock
        @contextmanager
        def stop_after_wait(root,name,**kwargs):
            with lock(root,name,**kwargs):
                if name=='publish':
                    self.stop = True
                yield
        with patch.object(rel,'lock',stop_after_wait), self.assertRaises(ValueError):
            regression.regression(self.data)
        self.assertEqual(rel.read(self.target),dict(prior=True))
        self.assertEqual(self.events[-1][1]['phase'],'failed')
        self.assertEqual(self.events[-1][1]['metrics'],dict(err_stage=1,err_kind=7))

    def test_dataset_change_during_final_media_checks(self):
        rel.save(self.target,dict(prior=True))
        lock,stamp = rel.lock,regression.stamp
        publishing = False
        changed = False
        @contextmanager
        def observe_publish(root,name,**kwargs):
            nonlocal publishing
            with lock(root,name,**kwargs):
                if name=='publish':
                    publishing = True
                yield
        def change_dataset(path):
            nonlocal changed
            if publishing and not changed and path.parent==self.media:
                rel.save(self.dataset,dict(rows=self.rows[1:]))
                changed = True
            return stamp(path)
        with patch.object(rel,'lock',observe_publish), patch.object(regression,'stamp',change_dataset):
            with self.assertRaises(ValueError):
                regression.regression(self.data)
        self.assertTrue(changed)
        self.assertEqual(rel.read(self.target),dict(prior=True))
        self.assertEqual(self.events[-1][1]['phase'],'failed')

    def test_sidecar_changed_while_waiting_for_commit(self):
        lock = rel.lock
        @contextmanager
        def change_after_wait(root,name,**kwargs):
            with lock(root,name,**kwargs):
                if name=='publish':
                    sidecar = self.media/'.detail-v1'/self.names[0]
                    sidecar.parent.mkdir()
                    sidecar.write_bytes(bytes(64*64*3))
                yield
        with patch.object(rel,'lock',change_after_wait), self.assertRaises(ValueError):
            regression.regression(self.data)
        self.assertFalse(self.target.exists())

    def test_invalid_head_rejected_even_without_image_candidates(self):
        rel.save(self.dataset,dict(rows=self.rows[1:]))
        (self.root/self.manifest[0]['file']).write_bytes((self.root/self.manifest[1]['file']).read_bytes())
        with self.assertRaises(ValueError):
            regression.regression(self.data)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.events[-1][1]['metrics'],dict(err_stage=3,err_kind=5))

    def test_dedup_reads_changed_sidecar_and_ignores_previous_lru(self):
        expected = albums.distinct_files(self.data,self.names,build=True)
        self.assertEqual(regression.capture(self.data).audit[0]['files'],expected)
        detail = self.media / '.detail-v1' / self.names[1]
        detail.write_bytes(bytes(64*64*3))
        self.assertEqual(regression.capture(self.data).audit[0]['files'],self.names)
        self.mutate = lambda: detail.write_bytes(bytes([255])*(64*64*3))
        with self.assertRaises(ValueError):
            regression.regression(self.data)
        self.assertFalse(self.target.exists())

    def test_failure_and_withdrawal_leave_target_untouched(self):
        rel.save(self.target,dict(prior=True))
        with patch.object(visual,'score_rows',side_effect=RuntimeError), self.assertRaises(RuntimeError):
            regression.regression(self.data)
        self.assertEqual(rel.read(self.target),dict(prior=True))
        original = regression.score
        self.assertEqual(self.events[-1][1]['metrics'],dict(err_stage=5,err_kind=10))
        def score(snapshot,diagnostics):
            result = original(snapshot,diagnostics)
            self.stop = True
            return result
        with patch.object(regression,'score',side_effect=score), self.assertRaises(ValueError):
            regression.regression(self.data)
        self.assertEqual(rel.read(self.target),dict(prior=True))
        self.assertEqual(self.events[-1][1]['phase'],'failed')
        self.assertEqual(self.events[-1][1]['metrics'],dict(err_stage=1,err_kind=7))

    def test_intersection_with_stage_using_real_gate(self):
        started, resume = Event(), Event()
        errors = []
        def train():
            try:
                with hub.gate('figures.category','train',version='stage-'+'a'*64,until_exit=True):
                    started.set()
                    if not resume.wait(20):
                        raise TimeoutError()
            except Exception as exc:
                errors.append(exc)
        worker = Thread(target=train)
        worker.start()
        try:
            self.assertTrue(started.wait(10))
            regression.regression(self.data)
            self.assertTrue(worker.is_alive())
        finally:
            resume.set()
            worker.join(10)
        self.assertEqual(errors,[])
        self.assertEqual([event[1]['operation'] for event in self.events if event[0]=='claim'],['train','evaluate'])


def prepared_child(args):
    if args[2]=='prepare-nsfw':
        stage=Path(args[args.index('--prepare-dir')+1])
        for name in ('auto-nsfw-base.json','auto-nsfw-owner-training.json'):
            rel.save(stage/name,dict(captured='fixture',rows=[]))


class Timing(TestCase):
    def test_selected_and_payload_read_old_generations_during_atomic_replace(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        manifest, dataset = root/rel.MANIFEST, root/'dataset.json'
        old = dict(model='v0',padding='x'*300000)
        new = dict(model='v1')
        rel.save(manifest,[old])
        rel.save(dataset,dict(rows=[]))
        before = [regression.stamp(path) for path in (manifest,dataset)]
        original = rel.open_snapshot
        active = []
        @contextmanager
        def concurrent_reader(path,*args,**kwargs):
            with original(path,*args,**kwargs) as reader:
                active.append(path)
                if path == dataset:
                    self.assertEqual(active,[manifest,dataset])
                    rel.append_heads(root,[new])
                    visual.atomic_json(dataset,dict(rows=[new]))
                elif path == manifest:
                    with self.assertRaisesRegex(ValueError,'changed while capturing'):
                        regression.payload(dataset)
                yield reader
        with patch.object(rel,'open_snapshot',concurrent_reader):
            self.assertEqual(rel.selected(root,['v0','v1']),{'v0':old})
        self.assertEqual(rel.selected(root,['v0','v1']),{'v0':old,'v1':new})
        self.assertEqual(json.loads(regression.payload(dataset)),dict(rows=[new]))
        for path, version in zip((manifest,dataset),before):
            self.assertNotEqual(regression.stamp(path),version)

    def test_two_open_snapshot_files_keep_old_contents(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        manifest, dataset = root/rel.MANIFEST, root/'dataset.json'
        rel.save(manifest,[dict(model='v0')])
        rel.save(dataset,dict(rows=[]))
        with rel.open_snapshot(manifest,'r',encoding='utf8') as catalog, rel.open_snapshot(dataset) as rows:
            rel.append_heads(root,[dict(model='v1')])
            visual.atomic_json(dataset,dict(rows=[1]))
            self.assertEqual(json.load(catalog),[dict(model='v0')])
            self.assertEqual(json.load(rows),dict(rows=[]))
            self.assertEqual(len(rel.read(manifest)),2)
            self.assertEqual(rel.read(dataset),dict(rows=[1]))

    @skipUnless(os.name=='nt','Windows sharing modes')
    def test_windows_reader_denying_delete_keeps_previous_file(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        manifest = root/rel.MANIFEST
        rel.save(manifest,[dict(model='v0')])
        with manifest.open('r',encoding='utf8') as reader:
            with self.assertRaises(PermissionError):
                rel.append_heads(root,[dict(model='v1')])
            self.assertEqual(json.load(reader),[dict(model='v0')])
        self.assertEqual(rel.read(manifest),[dict(model='v0')])
        self.assertEqual(list(root.iterdir()),[manifest])

    def test_owner_writers_only_lock_the_final_replace(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        lock = rel.lock
        calls = []
        @contextmanager
        def observe(directory,name,**kwargs):
            with lock(directory,name,**kwargs):
                self.assertEqual(directory,root)
                self.assertEqual(name,'owner-inputs')
                self.assertTrue(kwargs['wait'])
                self.assertEqual(rel.read(target),dict(old=True))
                calls.append(target.name)
                yield
                self.assertEqual(rel.read(target),dict(new=True))
        with patch.object(rel,'lock',observe):
            for name in rel.OWNER_INPUTS:
                target = root/name
                rel.save(target,dict(old=True))
                visual.atomic_json(target,dict(new=True))
            visual.atomic_json(root/'unrelated.json',dict(new=True))
        self.assertEqual(calls,list(rel.OWNER_INPUTS))

    def test_manual_train_and_resume_report_on_serial_gate(self):
        data = Path(self.enterContext(TemporaryDirectory()))
        claims, reports = [], []
        def transport(home,project,path,body):
            if path=='claim':
                claims.append(body)
                return dict(attempt_id='granted',grant={})
            reports.append(body)
            return dict(stop=False)
        def train(*args,resume_gallery,timing):
            timing.finish('prepare')
            timing.stage = 6
            if resume_gallery:
                raise ValueError('incomplete fixture')
            for name in ('encode','fit','gallery','validate','publish'):
                timing.finish(name)
        with patch.object(hub,'configured',return_value=data), patch.object(hub,'request',side_effect=transport), \
             patch.object(refresh,'train_nsfw',side_effect=train):
            refresh.manual_category(data,data/'dataset.json',data/'variants.json')
            self.assertEqual(reports[-1]['phase'],'finished')
            self.assertEqual(len(reports[-1]['metrics']),7)
            with self.assertRaises(ValueError):
                refresh.manual_category(data,data/'dataset.json',data/'variants.json',resume_gallery=True)
        self.assertEqual([(c['operation'],c['version']) for c in claims],[('train','current')]*2)
        self.assertEqual(reports[-1]['phase'],'failed')
        metrics = reports[-1]['metrics']
        self.assertEqual((metrics['err_stage'],metrics['err_kind']),(6,5))
        self.assertIn('total_ms',metrics)
        self.assertIn('prepare_ms',metrics)

    def test_failure_kind_and_stage(self):
        import asyncio
        from mlhub_diagnostics import Diagnostics
        for exc,kind in [(TimeoutError(),1),(ConnectionError(),2),(MemoryError(),4),
                         (refresh.RetryCategory('changed'),5),(PermissionError(),6),
                         (refresh.StopCategory('stop'),7),(asyncio.CancelledError(),7),
                         (BlockingIOError(),8),(OSError(),9),(RuntimeError(),10),(Exception(),12)]:
            grant = hub.Measurements()
            diagnostics = Diagnostics(grant)
            diagnostics.stage = 4
            with self.assertRaises(type(exc)), diagnostics.errors():
                raise exc
            self.assertEqual(grant,dict(err_stage=4,err_kind=kind))

    def test_stage_measurements_exclude_admission_and_preserve_queue(self):
        data = Path(self.enterContext(TemporaryDirectory()))
        root = data / 'nsfw-vision'
        rel.save(root/'learning-refresh-config.json',dict(nsfw_variants='variants.json'))
        reports = []
        def transport(home,project,path,body):
            if path == 'claim':
                return dict(attempt_id='granted',grant={})
            reports.append(body)
            return dict(stop=False)
        def train(*args,timing):
            for name in ('prepare','encode','fit','gallery','validate','publish'):
                timing.finish(name)
        with patch.object(hub,'configured',return_value=data), patch.object(hub,'request',side_effect=transport), \
             patch.object(refresh,'perf_counter_ns',side_effect=range(0,8_000_000,1_000_000)), \
             patch.object(refresh,'train_nsfw',side_effect=train), patch.object(refresh,'run_python',side_effect=prepared_child):
            self.assertTrue(refresh.auto_category(data,'a'*64))
        self.assertEqual(reports[-1]['phase'],'finished')
        self.assertEqual(reports[-1]['metrics'],dict(prepare_ms=1,encode_ms=1,fit_ms=1,gallery_ms=1,
                                                    validate_ms=1,publish_ms=1,total_ms=7))

    def test_automatic_stage_uses_one_grant_through_publish(self):
        data = Path(self.enterContext(TemporaryDirectory()))
        root = data / 'nsfw-vision'
        rel.save(root/'learning-refresh-config.json',dict(nsfw_variants='variants.json'))
        rel.save(root/'variants.json',dict(candidates=[dict(mode=str(i),variant='comments') for i in range(4)]))
        rel.save(root/'auto-nsfw-owner-training.json',dict(captured='fixture',rows=[]))
        rel.save(root/rel.MANIFEST,[])
        calls = []
        def transport(home,project,path,body):
            if path=='claim':
                calls.append('claim')
                return dict(attempt_id='granted',grant={})
            if body['phase']!='heartbeat':
                calls.append(body)
            return dict(stop=False)
        def comments(work,dataset,report,**kwargs):
            calls.append('fit')
            rel.save(report,dict(captured='fixture',candidates=[dict(mode=str(i),model=str(i)) for i in range(4)]))
        def gallery(data,*,report_path,workspace,**kwargs):
            calls.append('gallery')
            rel.save(report_path,dict(captured='fixture',shadow_candidate=dict(model='4')))
            rel.save(workspace/rel.MANIFEST,[dict(model=str(i),file=str(i)+'.npz') for i in range(5)])
            for i in range(5):
                (workspace/(str(i)+'.npz')).write_bytes(b'fake')
        def validate(*args):
            calls.append('validate')
        def child(args):
            prepared_child(args)
            if args[2]=='prepare-nsfw':
                calls.append('prepare')
        with patch.object(hub,'configured',return_value=data), patch.object(hub,'request',side_effect=transport), \
             patch.object(refresh,'run_python',side_effect=child), \
             patch.object(visual,'ENCODERS',{}), patch('nsfw_comment_learning.run',comments), \
             patch('nsfw_gallery_learning.run',gallery), patch.object(rel,'validate',validate), \
             patch.object(rel,'persist_embeddings',side_effect=lambda *args:calls.append('merge')):
            self.assertTrue(refresh.auto_category(data,'a'*64))
        self.assertEqual(calls[:-1],['claim','prepare','fit','gallery','validate','merge'])
        self.assertEqual(calls[-1]['phase'],'finished')
        metrics = calls[-1]['metrics']
        self.assertEqual(set(metrics),{name+'_ms' for name in ('prepare','encode','fit','gallery','validate','publish','total')})
        self.assertGreaterEqual(metrics['total_ms']+1e-9,sum(v for k,v in metrics.items() if k!='total_ms'))
        self.assertEqual(rel.read(root/rel.ROSTER)['models'],list('01234'))

    def test_publish_rejects_aba_before_shared_writes(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        roster = dict(models=['old'])
        rel.save(root/rel.ROSTER,roster)
        st = (root/rel.ROSTER).stat()
        metrics = dict(revision=[st.st_ino,st.st_mtime_ns])
        rel.save(root/rel.ROSTER,dict(models=['new']))
        rel.save(root/rel.ROSTER,roster)
        stage = root/'stage'
        rel.save(stage/rel.ROSTER,dict(models=['candidate']))
        with patch.object(rel,'validate'), patch.object(rel,'persist_embeddings') as merge, self.assertRaises(ValueError):
            rel.publish(root,stage,rel.active(root),metrics,encoders={})
        merge.assert_not_called()


@skipUnless(HAS_VISION, 'Requires the vision test environment')
class Projection(TestCase):
    def test_exact_cross_fit_order_and_reuse(self):
        from functools import lru_cache
        import numpy as np
        from scipy.sparse import csr_matrix
        from sklearn.linear_model import Ridge
        import nsfw_comment_learning as comments
        rows = [dict(origin='owner',group=group,owner_comment='caption '+str(i))
                for i,group in enumerate('abacbde')]
        rows.append(dict(origin='seller-channel',group='a'))
        indices = [6,0,7,3,1,5,4,2]
        matrix = csr_matrix(np.arange(24,dtype=float).reshape(8,3))
        cache = lru_cache(maxsize=32)(comments.comment_targets)
        original = Ridge.fit
        samples = []
        def fit(model,x,y):
            samples.append(x.toarray()[:,0].tolist())
            return original(model,x,y)
        with patch.object(Ridge,'fit',fit):
            projector, result = comments.comment_projection(matrix,rows,indices,targets=cache)
            other, again = comments.comment_projection(matrix,rows,indices,targets=cache)
        annotated = [i for i,index in enumerate(indices) if rows[index]['origin']=='owner']
        groups = {rows[indices[i]]['group'] for i in annotated}
        self.assertEqual(len(samples),2*(len(groups)+1))
        self.assertEqual(samples[0], [i*3 for i in annotated])
        for group in groups:
            expected = [i*3 for i in annotated if rows[indices[i]]['group']!=group]
            self.assertEqual(samples.count(expected),2)
        self.assertEqual(cache.cache_info().hits,1)
        np.testing.assert_array_equal(projector.coef_,other.coef_)
        np.testing.assert_array_equal(result,again)
