from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
import importlib.util
import random

import albums
import category_inference as inference
import mlhub_link as hub
import mlhub_release as rel
import nsfw_visual_learning as visual
from review_inference_cache import read_publication


class Forecast(TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.data / 'nsfw-vision'
        self.root.mkdir()
        self.media = self.data / 'media'
        self.media.mkdir()
        raw = b'synthetic'
        self.name = sha256(raw).hexdigest() + '.png'
        self.photo = self.media / self.name
        self.photo.write_bytes(raw)
        self.row = dict(id='one', key='one', label='pending', files=[self.name], cycle='c', media='m',
                        input='i', text_input='t', evidence='e', text='sample', characters=[], families=[])
        self.dataset = self.root / 'dataset.json'
        self.family = self.root / inference.FAMILY_SOURCE
        for file in (self.dataset, self.family):
            rel.save(file, dict(rows=[self.row], coverage={}))
        self.output = self.root / inference.SHADOW_OUTPUT
        self.head = self.root / 'head.npz'
        self.head.write_bytes(b'synthetic head')
        self.model = dict(model='clip-image@v1', file=self.head.name, encoder='clip', scope={})
        rel.save(self.root / rel.MANIFEST, [self.model])
        self.roster = dict(models=[self.model['model']])
        rel.save(self.root / rel.ROSTER, self.roster)
        self.encoder = self.root / 'encoder.onnx'
        self.encoder.write_bytes(b'fake encoder')
        self.enterContext(patch.object(visual, 'ENCODERS', dict(clip=dict(
            file=self.encoder.name, sha=sha256(self.encoder.read_bytes()).hexdigest()))))
        self.cache = self.root / 'clip-embeddings.npz'
        self.cache.write_bytes(b'synthetic cache')
        self.enterContext(patch.object(inference, 'capture_cache', return_value=('hash', {self.name: [1, 0]})))
        self.enterContext(patch.object(visual, 'encode_images', side_effect=AssertionError('Unexpected encode')))
        self.enterContext(patch.object(visual, 'score_rows', side_effect=self.score))
        self.enterContext(patch.object(hub, 'configured', return_value=self.data))
        self.enterContext(patch.object(hub, 'request', side_effect=self.request))
        self.events = []
        self.stop = False
        self.change = lambda: None

    def request(self, home, project, path, body):
        self.events.append(body.copy())
        if path == 'claim':
            self.change()
            return dict(attempt_id='fake', grant={})
        return dict(stop=self.stop)

    def score(self, rows, models, open_head, embeddings, **kwargs):
        self.assertEqual(open_head(models[0]).read(), b'synthetic head')
        self.assertEqual(embeddings('clip')[self.name], [1, 0])
        return [dict(r, model=models[0]['model'], score=.2) for r in rows]

    def test_three_paths_use_pinned_read_only_generation(self):
        work = self.root / 'trial'
        work.mkdir()
        rel.save(work / 'input.json', dict(rows=[self.row], models=[self.roster['models']]))
        for options in ({}, {'family': True}, {'paired_work': work}):
            inference.run(self.data, **options)
            self.assertEqual(self.events[0]['version'], rel.version(self.roster['models']))
            self.assertEqual(self.events[-1]['phase'], 'finished')
            self.events.clear()
        self.assertFalse((self.root / 'nightly-family-cache').exists())
        self.assertEqual(self.cache.read_bytes(), b'synthetic cache')
        self.assertEqual(read_publication(self.output)[0], rel.read(work / 'scores.json'))

    def test_inference_during_stage_and_stopping_before_commit(self):
        from contextlib import contextmanager
        original = rel.lock
        @contextmanager
        def stop_at_lock(root, name, **kwargs):
            with original(root, name, **kwargs):
                if name == 'forecast':
                    self.stop = True
                yield
        with hub.gate('figures.category', 'train', version='stage-'+'a'*64, until_exit=True):
            inference.run(self.data, family=True)
            self.assertEqual(self.events[0]['version'], 'stage-'+'a'*64)
            claims = [event for event in self.events if 'version' in event]
            self.assertEqual(claims[1]['version'], rel.version(self.roster['models']))
            with patch.object(rel, 'lock', side_effect=stop_at_lock), self.assertRaises(inference.Stopped):
                inference.run(self.data)
            self.assertFalse(self.output.exists())

    def test_incomplete_cache_is_serial(self):
        self.cache.unlink()
        def fill(*args):
            self.assertEqual(self.events[0]['version'], 'current')
            self.cache.write_bytes(b'filled')
        with patch.object(visual, 'encode_images', side_effect=fill):
            inference.run(self.data)
        self.assertEqual(self.events[-1]['phase'], 'finished')

    def test_stale_or_stopped_keeps_old_forecast(self):
        rel.save(self.output, ['prior'])
        def aba():
            rel.save(self.root / rel.ROSTER, dict(models=['other']))
            rel.save(self.root / rel.ROSTER, self.roster)
        for action in (aba, lambda: rel.save(self.dataset, dict(rows=[])),
                       lambda: self.cache.write_bytes(b'changed'),
                       lambda: self.photo.write_bytes(b'changed'),
                       lambda: self.head.write_bytes(b'changed'),
                       lambda: self.encoder.write_bytes(b'changed'),
                       lambda: setattr(self, 'stop', True)):
            with self.subTest(action=action):
                self.change = action
                with self.assertRaises((ValueError, hub.Deferred)):
                    inference.run(self.data)
                self.assertEqual(rel.read(self.output), ['prior'])
                self.assertEqual(self.events[-1]['phase'], 'failed')
                self.photo.write_bytes(b'synthetic')
                self.head.write_bytes(b'synthetic head')
                self.encoder.write_bytes(b'fake encoder')
                rel.save(self.dataset, dict(rows=[self.row]))

    def test_family_failure_keeps_previous_generation(self):
        path = self.root / inference.FAMILY_OUTPUT
        rel.save(path, ['prior'])
        with patch.object(rel, 'replace_snapshot', side_effect=PermissionError), self.assertRaises(PermissionError):
            inference.run(self.data, family=True)
        self.assertEqual(rel.read(path), ['prior'])

    def test_crash_at_single_commit_point(self):
        import os
        import subprocess
        import sys
        from review_inference_cache import publication, read_shadow
        import json
        code = '''
import json, os, sys
from pathlib import Path
import category_inference as inference
import mlhub_release as rel
from mlhub_diagnostics import Diagnostics
root = Path(sys.argv[1])
output = root / sys.argv[3]
replace = rel.replace_snapshot
def crash(source, target):
    if sys.argv[2] == 'after':
        replace(source, target)
    os._exit(23)
rel.replace_snapshot = crash
inference.publish(root, output, json.loads(sys.argv[4]),
                  {output:inference.stamp(output)}, Diagnostics({}),cache_key='new')
'''
        executable = Path(sys.executable)
        if os.name == 'nt':
            executable = executable.with_name('pythonw.exe')
        for path in (self.root/inference.FAMILY_OUTPUT,self.output):
            old,new=([dict(self.row,score=value)] for value in (.2,.9))
            if path!=self.output:
                old=dict(snapshot={'captured':'old'},models=['previous'],predictions=old)
                new=dict(snapshot={'captured':'new'},models=['next'],predictions=new)
            rel.save(path,publication(old,'old'))
            for phase,expected,key in (('before',old,'old'),('after',new,'new')):
                child = subprocess.run([str(executable),'-B','-c',code,str(self.root),phase,path.name,json.dumps(new)],
                                       cwd=Path(inference.__file__).parent,timeout=30,
                                       creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                self.assertEqual(child.returncode,23)
                self.assertEqual(read_publication(path),(expected,key))
                if path==self.output:
                    self.assertEqual(read_shadow(path),expected)

    @skipUnless(importlib.util.find_spec('pydantic'), 'application environment')
    def test_readers_seal_at_single_replace_even_on_interruption(self):
        import nightly_review
        import nightly_family_forecasts as family
        import nsfw_shadow
        from mlhub_diagnostics import Diagnostics
        models=['text-owner@1','clip-image@1','clip-per-frame@1','dinov2-image@1','dinov2-fusion@1']
        row=dict(self.row,origin='pending',owner_category='',previous='excluded',fusion_input='f')
        snapshot=dict(captured='fixture',rows=[row],coverage=dict(waiting_for_embeddings=0))
        rel.save(self.dataset,snapshot)
        rel.save(self.root/rel.ROSTER,dict(models=models))
        def scores(value):
            return [dict(row,model=m,score=value,input='t' if m.startswith('text') else
                         'f' if 'fusion' in m else 'i') for m in models]
        def result(value):
            return dict(snapshot=snapshot,models=models,predictions=scores(value))
        def publish(path,record):
            inference.publish(self.root,path,record,{path:inference.stamp(path)},Diagnostics({}),cache_key='fixture')
        original=rel.replace_snapshot
        for path,records in ((self.output,scores),(self.root/inference.FAMILY_OUTPUT,result)):
            publish(path,records(.2))
            for phase in ('before','after'):
                def fail(source,target):
                    if phase=='after':
                        original(source,target)
                    raise PermissionError()
                with patch.object(rel,'replace_snapshot',side_effect=fail),self.assertRaises(PermissionError):
                    publish(path,records(.9))
                value=.2 if phase=='before' else .9
                self.assertEqual(read_publication(path),(records(value),'fixture'))
                if path==self.output:
                    with rel.lock(self.root,'publish'):
                        current=nightly_review.current_category_forecasts(self.data)
                    self.assertEqual(current['predictions'][row['id']]['text']['score'],value)
                    import storage
                    database=self.data/'test.sqlite'
                    storage.setup(database)
                    with patch.object(nsfw_shadow,'record_predictions',return_value=0) as write:
                        nsfw_shadow.import_predictions(database,self.root)
                        self.assertEqual(write.call_args.args[1][0]['score'],value)
                else:
                    report=family.report(self.data)
                    self.assertEqual(report['rows'][0]['forecasts'][0]['score'],value)
                self.assertFalse(path.with_suffix('.cache.json').exists())

    def test_missing_detached_seal_cannot_downgrade_new_generation(self):
        from review_inference_cache import read_shadow
        inference.run(self.data)
        legacy=self.root/'shadow-predictions.json'
        rel.save(legacy,[dict(self.row,score=.1)])
        self.assertEqual(read_shadow(legacy)[0]['score'],.2)
        self.output.with_suffix('.cache.json').unlink(missing_ok=True)
        self.assertEqual(read_shadow(self.output)[0]['score'],.2)
        rel.save(self.output,[dict(self.row,score=.99)])
        with self.assertRaises(ValueError):
            read_shadow(legacy)
        with self.assertRaises(ValueError):
            read_shadow(self.output)

    def test_signature_ignores_unrequested_encoders_and_private_family_cache(self):
        import review_inference_cache as cache
        configs=dict(visual.ENCODERS,dinov2=dict(file='unused.onnx',sha='not-used'))
        records={self.model['model']:self.model}
        private=self.root/'nightly-family-cache'
        private.mkdir()
        unused=[self.root/'unused.onnx',self.root/'dinov2-embeddings.npz',
                private/'dinov2-embeddings.npz',private/self.cache.name]
        for encoder in ('clip','text'):
            self.model['encoder']=encoder
            blocked=unused+([self.encoder,self.cache] if encoder=='text' else [])
            def stamp(path):
                if path in blocked:
                    raise PermissionError(path)
                return inference.stamp(path)
            with patch.object(visual,'ENCODERS',configs),patch('nightly_regression.stamp',side_effect=stamp):
                key=cache.signature(self.data,[self.row],records,records=records)
                for path in blocked:
                    path.write_bytes(b'irrelevant')
                self.assertEqual(cache.signature(self.data,[self.row],records,records=records),key)
                with self.assertRaises(PermissionError):
                    cache.signature(self.data,[self.row],records,records=records,family=True)

    def test_failed_cached_family_refresh_keeps_old_generation(self):
        from review_inference_cache import cached_run
        def run():
            inference.run(self.data,family=True)
        self.assertFalse(cached_run(self.data,run,family=True))
        path=self.root/inference.FAMILY_OUTPUT
        before=path.read_bytes()
        snapshot=rel.read(self.family)
        snapshot['captured']='next'
        rel.save(self.family,snapshot)
        with patch.object(rel,'replace_snapshot',side_effect=PermissionError),self.assertRaises(PermissionError):
            cached_run(self.data,run,family=True)
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(read_publication(path)[0]['snapshot'].get('captured'),None)
        self.assertTrue(cached_run(self.data,run,family=True))

    def test_family_cache_refreshes_capture_without_running_again(self):
        from review_inference_cache import cached_run
        calls=[]
        def run():
            calls.append(1)
            inference.run(self.data,family=True)
        self.assertFalse(cached_run(self.data,run,family=True))
        snapshot=rel.read(self.family)
        snapshot.update(captured='new',execution_order=[self.row['id']])
        rel.save(self.family,snapshot)
        self.assertTrue(cached_run(self.data,run,family=True))
        self.assertTrue(cached_run(self.data,run,family=True))
        self.assertEqual(calls,[1])
        self.assertEqual(rel.read(self.family),snapshot)
        generation=read_publication(self.root/inference.FAMILY_OUTPUT)[0]
        self.assertEqual(generation['snapshot']['captured'],'new')
        self.assertEqual(generation['snapshot']['coverage']['waiting_for_embeddings'],0)

    @skipUnless(importlib.util.find_spec('pydantic'), 'application environment')
    def test_cache_rejects_changed_inputs_or_roster_between_key_and_proof(self):
        import review_inference_cache as cache
        original=cache.signature
        for family in (False,True):
            source=self.family if family else self.dataset
            def run():
                inference.run(self.data,family=family)
            cache.cached_run(self.data,run,family=family)
            for change in ('source','roster','vectors'):
                with self.subTest(change=change,family=family):
                    changes=[]
                    def mutate(*args,**kwargs):
                        key=original(*args,**kwargs)
                        if "records" in kwargs or changes:
                            return key
                        changes.append(1)
                        if change=='source':
                            rel.save(source,dict(rows=[dict(self.row,input='changed')],coverage={}))
                        elif change=='roster':
                            rel.save(self.root/rel.ROSTER,dict(models=['other']))
                        else:
                            self.cache.write_bytes(b'changed')
                        return key
                    def retry():
                        rel.save(self.root/rel.ROSTER,self.roster)
                        run()
                    with patch.object(cache,'signature',side_effect=mutate):
                        self.assertFalse(cache.cached_run(self.data,retry,family=family))
                    rel.save(source,dict(rows=[self.row],coverage={}))
                    rel.save(self.root/rel.ROSTER,self.roster)
                    self.cache.write_bytes(b'synthetic cache')
                    cache.cached_run(self.data,run,family=family)

    @skipUnless(importlib.util.find_spec('pydantic'), 'application environment')
    def test_cache_cannot_seal_a_replaced_score(self):
        from review_inference_cache import cached_run, read_publication
        for family in (False,True):
            with self.subTest(family=family):
                path=self.root/inference.FAMILY_OUTPUT if family else self.output
                def replace_score():
                    inference.run(self.data,family=family)
                    result=rel.read(path)
                    value=result['result']
                    (value['predictions'] if family else value)[0]['score']=.99
                    rel.save(path,result)
                with self.assertRaisesRegex(ValueError,'changed after publication'):
                    cached_run(self.data,replace_score,family=family)
                with self.assertRaises(ValueError):
                    read_publication(path)
                if family:
                    import nightly_family_forecasts
                    with self.assertRaisesRegex(ValueError,'changed after publication'):
                        nightly_family_forecasts.report(self.data)
                else:
                    import nsfw_shadow
                    with self.assertRaisesRegex(ValueError,'changed after publication'):
                        nsfw_shadow.import_predictions(self.data/'missing.sqlite',self.root)
                def retry():
                    inference.run(self.data,family=family)
                self.assertFalse(cached_run(self.data,retry,family=family))
                self.assertTrue(cached_run(self.data,retry,family=family))
                result,_=read_publication(path)
                self.assertEqual((result['predictions'] if family else result)[0]['score'],.2)

    def test_serial_clip_only_never_encodes_dinov2(self):
        self.cache.unlink()
        def fill(data,workspace,encoder,names):
            self.assertEqual(encoder,'clip')
            self.cache.write_bytes(b'filled')
        configs=dict(visual.ENCODERS,dinov2=dict(file='missing.onnx',sha='missing'))
        with patch.object(visual,'ENCODERS',configs),patch.object(visual,'encode_images',side_effect=fill) as encode:
            inference.run(self.data,ids=self.roster['models'])
        self.assertEqual(self.events[0]['version'],'current')
        encode.assert_called_once()

    def test_explicit_models_only_use_their_encoders(self):
        for encoder in ('clip','text'):
            with self.subTest(encoder=encoder):
                self.model['encoder']=encoder
                rel.save(self.root/rel.MANIFEST,[self.model])
                self.events.clear()
                configs=dict(visual.ENCODERS,dinov2=dict(file='missing.onnx',sha='missing'))
                if encoder=='text':
                    self.encoder.unlink()
                    self.cache.unlink()
                def score(rows,models,open_head,embeddings,**kwargs):
                    self.assertEqual(set(kwargs['encoders']),{'clip'} if encoder=='clip' else set())
                    return []
                with patch.object(visual,'ENCODERS',configs),patch.object(visual,'score_rows',side_effect=score):
                    inference.run(self.data,ids=self.roster['models'])
                self.assertEqual(self.events[0]['version'],rel.version(self.roster['models']))
                visual.encode_images.assert_not_called()

    @skipUnless(importlib.util.find_spec('numpy') and importlib.util.find_spec('sklearn'), 'vision')
    def test_text_only_cli_without_encoder_files(self):
        import numpy as np
        import runpy
        import sys
        self.encoder.unlink()
        self.cache.unlink()
        matrix,vectorizer=visual.features('text',[self.row],[0],{})
        vocab={k:int(v) for k,v in vectorizer.vocabulary_.items()}
        idf=vectorizer.idf_.tolist()
        coef,intercept=np.ones((1,matrix.shape[1])),np.zeros(1)
        model='text-owner@'+visual.head_version('text',coef,intercept,{},vocab,idf)
        np.savez(self.head,coef=coef,intercept=intercept,encoder='text')
        rel.save(self.root/rel.MANIFEST,[dict(self.model,encoder='text',model=model,vocabulary=vocab,idf=idf)])
        rel.save(self.root/rel.ROSTER,dict(models=[model]))
        argv=['nsfw_visual_learning.py','predict','--data',str(self.data),'--model-id',model]
        with patch.object(sys,'argv',argv),patch.object(visual,'score_rows',wraps=original_score), \
                self.assertRaises(SystemExit) as finish:
            runpy.run_module('nsfw_visual_learning',run_name='__main__')
        self.assertEqual(finish.exception.code,0)
        self.assertEqual(self.events[0]['version'],rel.version([model]))
        self.assertEqual(read_publication(self.output)[0][0]['model'],model)
        visual.encode_images.assert_not_called()

    @skipUnless(importlib.util.find_spec('numpy') and importlib.util.find_spec('sklearn'), 'vision')
    def test_frozen_scores_exactly_match_serial(self):
        import numpy as np
        coef, intercept = np.array([[.7, .8]]), np.array([-.1])
        self.model['model'] = 'clip-image@' + visual.head_version('clip', coef, intercept, {})
        self.roster['models'] = [self.model['model']]
        rel.save(self.root / rel.ROSTER, self.roster)
        rel.save(self.root / rel.MANIFEST, [self.model])
        np.savez(self.head, coef=coef, intercept=intercept, encoder='clip')
        with patch.object(visual, 'score_rows', wraps=original_score), \
             patch.object(visual, 'encode_images', return_value={self.name: np.array([1., 0.])}), \
             patch.object(inference, 'capture_cache', return_value=('hash', {self.name: np.array([1., 0.])})):
            visual.predict_pending(self.dataset, self.root, self.data, model_ids=self.roster['models'], require_gallery=True)
            expected = rel.read(self.root/'shadow-predictions.json')
            inference.run(self.data)
            self.assertEqual(read_publication(self.output)[0], expected)
            inference.run(self.data, family=True)
            self.assertEqual(read_publication(self.root / inference.FAMILY_OUTPUT)[0]['predictions'], expected)


original_score = visual.score_rows


class Preparation(TestCase):
    def test_fingerprint_groups_preserve_order_and_boundaries(self):
        randomizer = random.Random(23)
        keys = list(range(140))
        rows = [dict(id=k, characters=[], families=[], files=[str(k)]) for k in keys]
        prints = {str(k): [1000, bytes(randomizer.randrange(256) for _ in range(192)).hex()] for k in keys}
        for k in range(0, 50, 2):
            pixel = bytes.fromhex(prints[str(k)][1])
            prints[str(k+1)] = [1000, bytes([min(255, pixel[0]+18)]).hex() + pixel[1:].hex()]
        base = {k:k//3 for k in keys}
        expected = visual.connected_groups(rows, base, prints, lambda a,b: albums.same_fingerprint(a,b))
        self.assertEqual(visual.connected_groups(rows, base, prints, albums.same_fingerprint), expected)

    def test_memo_checks_integrity_and_sidecar_revision(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        raw = b'fixture'
        name = sha256(raw).hexdigest()+'.png'
        photo = folder/'media'/name
        photo.parent.mkdir()
        photo.write_bytes(raw)
        memo = {}
        with patch.object(albums, 'fingerprint', return_value=[1, 'aa']) as compute:
            self.assertEqual(visual.training_fingerprints(folder, [name], memo)[name], [1, 'aa'])
            visual.training_fingerprints(folder, [name], memo)
            compute.assert_called_once()
            sidecar = photo.parent/'.fingerprints'/(name+'.json')
            rel.save(sidecar, [2, 'bb'])
            self.assertEqual(visual.training_fingerprints(folder, [name], memo)[name], [2, 'bb'])
            photo.write_bytes(b'tamper')
            self.assertEqual(visual.training_fingerprints(folder, [name], memo), {})
