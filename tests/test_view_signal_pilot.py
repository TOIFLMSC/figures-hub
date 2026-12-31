from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
import importlib.util
import json
import random

from PIL import Image

import mlhub_link
import mlhub_release as releases
import view_signal_pilot as pilot


def row(ident, files, **extra):
    return dict(dict(id=ident, key=str(ident), label='adult', origin='owner', group=ident,
                     pilot_held=True, files=files, families=[], characters=[], text='sample'), **extra)


def decision(value):
    return dict(decision=value, scores={k: .8 for k in pilot.VISUAL})


class Conditions(TestCase):
    def test_copy_detection_is_order_independent(self):
        from gallery_evidence_audit import Media
        data = Path(self.enterContext(TemporaryDirectory()))
        (data / 'media').mkdir()
        im = Image.frombytes('RGB', (192, 192), random.Random(7).randbytes(192 * 192 * 3))
        overlay = im.copy()
        overlay.paste('white', (0, 0, 20, 20))
        names = []
        for sample in (im, overlay, im.crop((24, 24, 168, 168))):
            raw = BytesIO()
            sample.save(raw, 'PNG')
            name = sha256(raw.getvalue()).hexdigest() + '.png'
            (data / 'media' / name).write_bytes(raw.getvalue())
            names.append(name)
        media = Media(data)
        expected = {min(names[:2]): sorted(names)}
        self.assertEqual(pilot.views(media, names, None), expected)
        self.assertEqual(pilot.views(media, names[::-1], None), expected)
        fingerprints = {name: media.image(name)[0] for name in names}
        scope = dict(key=set(), files={names[2]}, families=set(), characters=set())
        groups, known, missing = pilot.group_rows([row(1, names[:1]), row(2, names[1:2])],
                                                  scope, fingerprints, media=media)
        self.assertEqual(groups[1], groups[2])
        self.assertEqual(known, {groups[1]})
        self.assertFalse(missing)

    def test_single_and_copies(self):
        copies = {'a': ['a', 'a2', 'a3', 'a4', 'a5', 'a6'], 'b': ['b']}
        files = [*copies['a'], 'b']
        calls = []
        def score(bags):
            calls.extend(bags)
            return {bag: decision('excluded' if bag == ('b',) else 'adult') for bag in bags}
        result = pilot.compare(row(1, files), files, copies, score)
        self.assertEqual(result['supporting_files'], ['a'])
        self.assertEqual(result['reason'], 'single_signal')
        self.assertIsNone(result['guarded'])
        self.assertEqual(result['without_strongest'], 'excluded')
        self.assertEqual(calls[-1], ('b',))
        result = pilot.compare(row(1, ['a']), ['a'], {'a': ['a']}, score)
        self.assertIsNone(result['guarded'])
        self.assertIsNone(result['without_strongest'])

    def test_independent_and_uncertain_views(self):
        files = ['a', 'b', 'c']
        copies = {f: [f] for f in files}
        def result(overrides, default='adult'):
            def score(bags):
                return {bag: decision(overrides.get(bag, default)) for bag in bags}
            return pilot.compare(row(1, files), files, copies, score)
        self.assertEqual(result({('c',): 'excluded'})['guarded'], 'adult')
        self.assertEqual(result({('a', 'b'): None})['reason'], 'strongest_dependency')
        self.assertIsNone(result({tuple(files): None})['guarded'])
        self.assertEqual(result({(f,): None for f in files})['reason'], 'no_signal')
        self.assertIsNone(result({('a',): 'adult'}, 'excluded')['guarded'])
        self.assertIsNone(result({('a',): None}, 'excluded')['guarded'])
        self.assertEqual(result({}, 'excluded')['guarded'], 'excluded')

    def test_cross_group_training_and_pending_bridge(self):
        rows = [row(1, ['a']), row(2, ['b'], families=['x'], origin='pending', label='pending'),
                row(3, ['c'], families=['x']), row(4, ['d'])]
        scope = dict(key={'1'}, files={'old'}, families=set(), characters=set())
        fingerprints = {k: [1000, '01' * 192] for k in ('a', 'b')}
        fingerprints.update(c=[1000, '80' * 192], d=[1000, 'f0' * 192], old=[1000, 'ef' * 192])
        groups, known, missing = pilot.group_rows(rows, scope, fingerprints)
        self.assertFalse(missing)
        self.assertEqual(groups[1], groups[3])
        self.assertEqual(known, {groups[1], groups[4]})
        fingerprints['old'] = None
        self.assertTrue(pilot.group_rows(rows, scope, fingerprints)[2])

    def test_fingerprint_bound_preserves_matches(self):
        from albums import same_fingerprint
        from itertools import combinations
        rng = random.Random(42)
        fingerprints = {}
        for i in range(8):
            base = rng.randbytes(192)
            for j in range(4):
                pixels = bytes(min(255, n + j) for n in base)
                fingerprints[i, j] = [1000 + j * 5, pixels.hex()]
        links = pilot.photo_links(fingerprints)
        for a, b in combinations(fingerprints, 2):
            if same_fingerprint(fingerprints[a], fingerprints[b]):
                self.assertEqual(links[a], links[b])
        self.assertEqual(len(set(links.values())), 8)

    def test_disputed_and_partial_input(self):
        rows = [row(1, ['a']), row(2, ['a']), row(3, ['b'], shared=True), row(4, ['c']),
                row(5, ['d']), row(6, []), row(7, ['e'])]
        media = type('Media', (), {'excluded': {'d'}, 'usable': lambda self, f: True})()
        fingerprints = {k: True for k in 'abcd'} | {'e': None}
        vectors = {'clip': dict.fromkeys('abcde'), 'dinov2': dict.fromkeys('abde')}
        self.assertEqual(pilot.attribution(rows, fingerprints, media, vectors),
                         {1: 'ambiguous_attribution', 2: 'ambiguous_attribution',
                          3: 'ambiguous_attribution', 4: 'incomplete_cache', 5: 'promotional',
                          6: 'no_files', 7: 'missing_media'})

    def test_admission_and_incomplete_ensemble(self):
        with patch.object(mlhub_link, 'configured', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'admission'):
                pilot.run('.', 'dataset', 'output')
        with self.assertRaisesRegex(ValueError, 'five'):
            pilot.roster(None, ['a'] * 5)
        with patch.object(releases, 'selected', return_value={}):
            with self.assertRaisesRegex(ValueError, 'manifest'):
                pilot.roster(None, list('abcde'))

    def test_five_heads_and_family_route(self):
        models = {k: dict(model=k) for k in pilot.VISUAL | {'text'}}
        def scores(samples, *args, **kwargs):
            return [dict(sample, model=mode, score=.65,
                         input=sample['text_input'] if mode == 'text' else
                         sample['fusion_input'] if mode == 'dinov2-fusion' else sample['input'])
                    for sample in samples for mode in models]
        def predict(family=False):
            return pilot.predict(row(1, ['a'], family_scope=family), [('a',)], models, {}, {}, None)
        with patch.object(pilot.visual, 'score_rows', side_effect=scores):
            self.assertEqual(predict()['a',]['decision'], 'adult')
            self.assertIsNone(predict(True)['a',]['decision'])
        with patch.object(pilot.visual, 'score_rows', side_effect=lambda *a, **kw: scores(*a, **kw)[:-1]):
            with self.assertRaisesRegex(ValueError, 'Incomplete'):
                predict()


@skipUnless(all(importlib.util.find_spec(k) for k in ('numpy', 'scipy', 'sklearn')),
            'Requires the vision test environment')
class SyntheticPilot(TestCase):
    def test_candidate_index_finds_crop_and_overlay_without_all_pairs(self):
        from gallery_evidence_audit import Media
        rng = random.Random(7)
        im = Image.frombytes('RGB', (192, 192), rng.randbytes(192 * 192 * 3))
        overlay = im.copy()
        overlay.paste('white', (0, 0, 20, 20))
        samples = [im, overlay, im.crop((24, 24, 168, 168))]
        samples.extend(Image.frombytes('RGB', (192, 192), rng.randbytes(192 * 192 * 3)) for _ in range(40))
        names = []
        for image in samples:
            raw = BytesIO()
            image.save(raw, 'PNG')
            name = sha256(raw.getvalue()).hexdigest() + '.png'
            (self.data / 'media' / name).write_bytes(raw.getvalue())
            names.append(name)
        media = Media(self.data)
        fps = {name: media.image(name)[0] for name in names}
        scope = dict(key=set(), files={names[2]}, families=set(), characters=set())
        samples = [row(i, [name]) for i, name in enumerate(names) if i != 2]
        with patch.object(media, 'compare', wraps=media.compare) as compare:
            groups, known, missing = pilot.group_rows(samples, scope, fps, media=media)
        self.assertLess(compare.call_count, len(names))
        self.assertEqual(groups[0], groups[1])
        self.assertEqual(known, {groups[0]})
        self.assertFalse(missing)

    def test_recheck_reuses_scores_without_inference(self):
        original = pilot.run(self.data, self.dataset, self.output)
        requests = list(self.requests)
        updated = self.data / 'recheck.json'
        with patch.object(pilot.visual, 'score_rows', side_effect=AssertionError), \
                patch.object(pilot, 'vectors_for', side_effect=AssertionError):
            report = pilot.run(self.data, self.dataset, updated, previous=self.output)
        self.assertEqual(self.requests, requests)
        self.assertEqual(report['rows'], original['rows'])
        self.assertEqual(report['summary'], original['summary'])
        self.assertEqual(report['previous_report_sha256'], sha256(self.output.read_bytes()).hexdigest())
        self.dataset.write_bytes(self.dataset.read_bytes() + b' ')
        with self.assertRaisesRegex(ValueError, 'dataset'):
            pilot.run(self.data, self.dataset, self.data / 'changed.json', previous=self.output)

    def setUp(self):
        import numpy as np
        from nsfw_visual_learning import features, head_version
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.data / 'nsfw-vision'
        self.root.mkdir()
        (self.data / 'media').mkdir()
        self.output = self.data / 'trial.json'
        files = []
        for color in ['red', 'blue', 'green']:
            raw = BytesIO()
            Image.new('RGB', (128, 128), color).save(raw, 'PNG')
            name = sha256(raw.getvalue()).hexdigest() + '.png'
            (self.data / 'media' / name).write_bytes(raw.getvalue())
            files.append(name)
        self.dataset = self.data / 'input.json'
        self.rows = [row(1, files[:2]), row(2, files[2:], key='train'),
                     row(3, [], origin='pending', label='pending'), row(4, [], origin='seller-18plus')]
        releases.save(self.dataset, dict(rows=self.rows))
        self.encoders = {}
        for enc in ('clip', 'dinov2'):
            self.encoders[enc] = dict(sha=sha256(enc.encode()).hexdigest(), file=enc+'.onnx')
            (self.root / (enc+'.onnx')).write_bytes(enc.encode())
            np.savez(self.root / (enc+'-embeddings.npz'), model=self.encoders[enc]['sha'],
                     names=files, vectors=np.array([[1, 0], [0, 1], [1, 0]], dtype='float32'))
        self.enterContext(patch.object(pilot.visual, 'ENCODERS', self.encoders))
        manifest = []
        scope = dict(key=['train'], files=files[2:], families=[], characters=[])
        for mode in sorted(pilot.VISUAL | {'text'}):
            enc = mode.split('-')[0]
            pooling = pilot.POOLING if mode == 'clip-per-frame' else 'mean'
            params = {}
            width = 2
            if mode in ('text', 'dinov2-fusion'):
                x, v = features(mode.split('-')[-1], self.rows, [0], {1: np.ones(2)})
                params = dict(vocabulary=v.vocabulary_, idf=v.idf_.tolist())
                width = x.shape[1]
            coef, intercept = np.zeros((1, width)), np.array([1.5])
            version = head_version(enc, coef, intercept, scope, pooling=pooling, **params)
            name = mode+'@'+version
            np.savez(self.root / (name+'.npz'), coef=coef, intercept=intercept, encoder=enc)
            manifest.append(dict(model=name, encoder=enc, file=name+'.npz', pooling=pooling,
                                 scope=scope, **params))
        releases.save(self.root / releases.MANIFEST, manifest)
        self.roster = dict(models=[m['model'] for m in manifest])
        releases.save(self.root / releases.ROSTER, self.roster)
        self.enterContext(patch.object(mlhub_link, 'configured', return_value=self.data))
        self.enterContext(patch.object(mlhub_link, 'request', side_effect=self.transport))
        self.enterContext(patch.object(pilot.visual, 'encode_images', side_effect=AssertionError))
        self.requests = []
        self.stop = False

    def transport(self, home, project, path, body):
        self.requests.append(body)
        if path == 'claim':
            return dict(attempt_id='fake')
        return dict(stop=self.stop)

    def test_frozen_inputs_and_one_vote(self):
        before = {f: f.read_bytes() for f in self.data.rglob('*') if f.is_file()}
        report = pilot.run(self.data, self.dataset, self.output)
        self.assertEqual(json.loads(self.output.read_text('utf8')), report)
        self.assertEqual([r['independent'] for r in report['rows']], [True, False, False])
        self.assertEqual([r['guarded'] for r in report['rows']], ['adult', None, None])
        self.assertEqual(self.requests[0]['profile'], 'figures.category')
        self.assertEqual(self.requests[0]['operation'], 'inference')
        self.assertEqual(self.requests[0]['version'], releases.version(self.roster['models']))
        self.assertEqual(self.requests[-1]['phase'], 'finished')
        self.assertEqual(self.requests[-1]['metrics']['trial'], report['trial'])
        self.assertEqual(self.requests[-1]['metrics']['independent'], 1)
        self.assertTrue(all(type(n) is int for n in self.requests[-1]['metrics'].values()))
        self.assertEqual({f: f.read_bytes() for f in self.data.rglob('*') if f.is_file() and f != self.output}, before)
        with self.assertRaises(ValueError):
            pilot.run(self.data, self.dataset, self.output)

    def test_stop_and_changed_snapshot_never_publish(self):
        original = pilot.evaluate
        for change in ('stop', 'dataset'):
            def evaluate(*args):
                result = original(*args)
                if change == 'stop':
                    self.stop = True
                else:
                    self.dataset.write_bytes(self.dataset.read_bytes() + b' ')
                return result
            with patch.object(pilot, 'evaluate', side_effect=evaluate):
                with self.assertRaises(ValueError):
                    pilot.run(self.data, self.dataset, self.output)
            self.stop = False
            self.assertFalse(self.output.exists())
            self.assertEqual(self.requests[-1]['phase'], 'failed')
