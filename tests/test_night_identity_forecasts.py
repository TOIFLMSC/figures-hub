"""Nightly scoring preserves frozen input and verifies model artifacts."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json

import night_identity_forecasts as forecasts


class NightIdentityForecastTests(TestCase):
    def test_reuse_requires_identical_evidence_models_and_intact_output(self):
        with TemporaryDirectory() as tmp:
            data=Path(tmp)
            artifact=data/'model.joblib'
            artifact.write_bytes(b'model')
            report=dict(scope='v1',models={'forest':dict(artifact=artifact.name,sha256=sha256(artifact.read_bytes()).hexdigest())})
            path=data/'auto-identity-learning-report.json'
            path.write_text(json.dumps(report),'utf-8')
            output=data/'result.json'
            snapshot=dict(captured='first',rows=[dict(case_id='D-example',features={'photos':4},related_cases=[['D-example']])],
                          deferred=[],active_cases=1,evidence_sha256='gallery-a')
            runs=[]
            def run():
                runs.append(snapshot['captured'])
                output.write_text(json.dumps(dict(snapshot,scored=len(runs))),'utf-8')
            def reuse():
                return forecasts.reuse_or_score(snapshot,data,output,run)[1]
            self.assertFalse(reuse())
            snapshot['captured']='second'
            snapshot['execution_order']=['D-example']
            self.assertTrue(reuse())
            self.assertEqual(runs,['first'])
            snapshot['rows'][0]['related_cases'][0].append('D-neighbour')
            self.assertFalse(reuse())
            snapshot['evidence_sha256']='gallery-b'
            self.assertFalse(reuse())
            snapshot['rows'][0]['protected']=True
            self.assertFalse(reuse())
            output.write_text('{}','utf-8')
            self.assertFalse(reuse())
            report['scope']='v2'
            path.write_text(json.dumps(report),'utf-8')
            self.assertFalse(reuse())
            artifact.write_bytes(b'other')
            with self.assertRaisesRegex(ValueError,'hash mismatch'):reuse()

    def test_score_preserves_snapshot_and_uses_frozen_artifact(self):
        class Probability(list):
            def argmax(self):
                return self.index(max(self))

        with TemporaryDirectory() as tmp:
            data = Path(tmp)
            workspace = data / 'nsfw-vision'
            workspace.mkdir()
            artifact = workspace / 'identity-model.joblib'
            artifact.write_bytes(b'expected model')
            report = dict(scope='scope', owner=12, groups=10, models={'forest': dict(
                artifact=artifact.name, sha256=sha256(artifact.read_bytes()).hexdigest(), total=12, correct=11)})
            (workspace / 'auto-identity-learning-report.json').write_text(json.dumps(report), 'utf-8')
            snapshot = dict(captured='test', active_cases=1, deferred=[], rows=[dict(
                case_id='D-example', keys=['a', 'b'], revision='frozen', features={'warnings': []})])
            source, target = data / 'input.json', data / 'output.json'
            source.write_text(json.dumps(snapshot), 'utf-8')

            model = SimpleNamespace(classes_=['same', 'variants'], predict_proba=lambda rows: [Probability([.9, .1])])
            loader = SimpleNamespace(load=lambda stream: dict(scope='scope', model=model,
                vectorizer=SimpleNamespace(transform=lambda rows: rows)))
            with patch.dict('sys.modules', {'joblib': loader}):
                result = forecasts.score(data, source, target)
                self.assertEqual(result['rows'][0]['revision'], 'frozen')
                self.assertEqual(result['rows'][0]['predictions'], [dict(model='forest', decision='same', confidence=.9)])
                self.assertEqual(result['model_scope'], 'scope')
                self.assertEqual(result['metrics']['forest']['correct'], 11)
                self.assertEqual(json.loads(target.read_text('utf-8')), result)
                self.assertEqual(json.loads(source.read_text('utf-8')), snapshot)

                artifact.write_bytes(b'tampered model')
                with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                    forecasts.score(data, source, target)
                self.assertEqual(json.loads(target.read_text('utf-8')), result)

    def test_priority_changes_scoring_order_without_reordering_frozen_rows(self):
        class Probability(list):
            def argmax(self):
                return self.index(max(self))

        data=Path(self.enterContext(TemporaryDirectory()))
        artifact=data/'model.joblib'
        artifact.write_bytes(b'model')
        report=dict(scope='scope',owner=2,models={'forest':dict(artifact=artifact.name,sha256=sha256(artifact.read_bytes()).hexdigest())})
        (data/'auto-identity-learning-report.json').write_text(json.dumps(report),'utf-8')
        rows=[dict(case_id=cid,features={'warnings':[],'photos':i}) for i,cid in enumerate(['old','new'])]
        snapshot=dict(captured='test',rows=rows,execution_order=['new','old'])
        source,target=data/'input.json',data/'output.json'
        source.write_text(json.dumps(snapshot),'utf-8')
        def predict(vectors):
            self.assertEqual([v['photos'] for v in vectors],[1,0])
            return [Probability([.9,.1]),Probability([.2,.8])]
        model=SimpleNamespace(classes_=['same','variants'],predict_proba=predict)
        loader=SimpleNamespace(load=lambda stream:dict(scope='scope',model=model,
            vectorizer=SimpleNamespace(transform=lambda rows:rows)))
        with patch.dict('sys.modules',{'joblib':loader}):
            result=forecasts.score(data,source,target,workspace=data)
        self.assertEqual([row['case_id'] for row in result['rows']],['old','new'])
        self.assertEqual([row['predictions'][0]['decision'] for row in result['rows']],['variants','same'])
