"""Exercise the real admission loop with a local fake transport. No model loads."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import learning_refresh as refresh
import mlhub_link as hub


class TrainingQueueTests(TestCase):
    def setUp(self):
        self.data=Path(self.enterContext(TemporaryDirectory()))
        self.w=self.data/'nsfw-vision'
        self.w.mkdir()
        self.scope='a'*64
        self.config=dict(nsfw_baseline_dataset='base.json',nsfw_variants='variants.json',
                         baseline=dict(nsfw_scope='old',gallery_index='detail-v1'))
        (self.w/'learning-refresh-config.json').write_text(json.dumps(self.config),'utf8')
        self.state=self.w/'learning-refresh-state.json'
        self.owners=self.enterContext(patch.object(refresh,'owner_signatures',return_value=([],self.scope)))
        def prepare(data,baseline,target):
            target.with_name('auto-nsfw-base.json').write_text('{"rows":[]}','utf8')
            target.write_text('{"rows":[]}','utf8')
        self.prepare=self.enterContext(patch.object(refresh,'prepare_nsfw',side_effect=prepare))
        self.train=self.enterContext(patch.object(refresh,'train_nsfw'))
        self.enterContext(patch.object(hub,'configured',return_value=self.data))
        self.enterContext(patch.object(hub.time,'sleep'))
        self.enterContext(patch.dict(os.environ,{'MLHUB_SNAPSHOT':'inherited'}))
        self.claims=[]
        self.phases=[]
        self.stop=False
        def transport(home,project,path,body):
            if path=='claim':
                self.assertFalse(self.prepare.called)
                self.assertFalse(self.train.called)
                self.claims.append(body.copy())
                reasons=['game','busy','cpu']
                if len(self.claims)<=len(reasons):
                    return dict(deferred=reasons[len(self.claims)-1],job_id='one')
                return dict(attempt_id='granted',grant={})
            self.phases.append(body['phase'])
            return dict(stop=self.stop)
        self.enterContext(patch.object(hub,'request',side_effect=transport))
        self.child=self.enterContext(patch.object(refresh,'run_python',side_effect=self.run_child))

    def run_child(self,args,env=None):
        if args[2]=='prepare-nsfw':
            self.assertIn('.venv',Path(args[0]).parts)
            stage=Path(args[args.index('--prepare-dir')+1])
            if not refresh.prepare_category(self.data,args[args.index('--auto-scope')+1],stage):
                raise subprocess.CalledProcessError(refresh.RETRY_INPUT,args)
            return
        if args[2]=='verify-nsfw':
            self.assertIn('.venv',Path(args[0]).parts)
            if refresh.owner_signatures(self.data/'personal.sqlite')[1]!=args[args.index('--auto-scope')+1]:
                raise subprocess.CalledProcessError(refresh.RETRY_INPUT,args)
            return
        self.assertIn('nsfw-vision',Path(args[0]).parts)
        self.assertFalse('MLHUB_SNAPSHOT' in env)
        with patch.dict(os.environ,env,clear=True):
            scope=args[args.index('--auto-scope')+1]
            if not refresh.auto_category(self.data,scope):
                raise subprocess.CalledProcessError(refresh.RETRY_INPUT,args)

    def test_one_ticket_before_preparation_and_no_duplicate_after_success(self):
        refresh.refresh(self.data)
        self.assertEqual(len(self.claims),4)
        self.assertEqual(len({c['wait_id'] for c in self.claims}),1)
        for c in self.claims:
            self.assertTrue(c['queue'] and c['wait_ms'] and c['exit_required'])
            self.assertEqual((c['profile'],c['operation'],c['version']),('figures.category','train','stage-'+self.scope))
        self.assertEqual(json.loads(self.state.read_text('utf8'))['nsfw_scope'],self.scope)
        refresh.refresh(self.data)
        self.assertEqual([c.args[0][2] for c in self.child.call_args_list],['train-nsfw','prepare-nsfw','verify-nsfw'])
        self.prepare.assert_called_once()
        self.train.assert_called_once()
        self.assertEqual(self.phases[-1],'finished')

    def test_scope_changed_while_waiting(self):
        self.owners.side_effect=[([],self.scope),([],'b'*64)]
        refresh.refresh(self.data)
        self.assertFalse(self.state.exists())
        self.prepare.assert_not_called()
        self.train.assert_not_called()
        self.assertEqual(self.phases[-1],'failed')

    def test_changed_during_preparation(self):
        target = self.w / 'auto-nsfw-owner-training.json'
        target.write_text('previous', 'utf8')
        self.owners.side_effect=[([],self.scope),([],self.scope),([],'b'*64)]
        refresh.refresh(self.data)
        self.assertFalse(self.state.exists())
        self.prepare.assert_called_once()
        self.assertEqual(target.read_text('utf8'), 'previous')
        self.train.assert_not_called()
        self.assertEqual(self.phases[-1],'failed')

    def prior_inputs(self):
        paths=[self.w/name for name in ('auto-nsfw-base.json','auto-nsfw-owner-training.json')]
        for i,path in enumerate(paths):
            path.write_bytes(b'prior'+bytes([i]))
        return paths

    def test_stop_before_training(self):
        paths=self.prior_inputs()
        prepare = self.prepare.side_effect
        def stop(*args):
            prepare(*args)
            self.stop = True
        self.prepare.side_effect = stop
        refresh.refresh(self.data)
        self.assertEqual([p.read_bytes() for p in paths],[b'prior\x00',b'prior\x01'])
        self.assertFalse(self.state.exists())
        self.train.assert_not_called()
        self.assertEqual(self.phases[-1],'failed')

    def test_scope_changed_after_child_keeps_prior_files(self):
        paths=self.prior_inputs()
        self.owners.side_effect=[([],self.scope)]*3+[([],'b'*64)]
        refresh.refresh(self.data)
        self.assertEqual([p.read_bytes() for p in paths],[b'prior\x00',b'prior\x01'])
        self.train.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_stop_between_replaces_rolls_back(self):
        import mlhub_release as rel
        paths=self.prior_inputs()
        replace=rel.replace_snapshot
        def stop(source,target):
            replace(source,target)
            if target==paths[0]:
                self.stop=True
        with patch.object(rel,'replace_snapshot',side_effect=stop):
            refresh.refresh(self.data)
        self.assertEqual([p.read_bytes() for p in paths],[b'prior\x00',b'prior\x01'])
        self.train.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_failure_on_second_replace_restores_both_files(self):
        import mlhub_release as rel
        paths=self.prior_inputs()
        replace=rel.replace_snapshot
        def fail(source,target):
            if target==paths[1]:
                raise PermissionError()
            replace(source,target)
        with patch.object(rel,'replace_snapshot',side_effect=fail), self.assertRaises(PermissionError):
            refresh.refresh(self.data)
        self.assertEqual([p.read_bytes() for p in paths],[b'prior\x00',b'prior\x01'])
        self.train.assert_not_called()
        self.assertFalse(self.state.exists())
        self.assertEqual(self.phases[-1],'failed')

    def test_unavailable_or_failed_job_does_not_advance_scope(self):
        self.child.side_effect=subprocess.CalledProcessError(1,['child'])
        with self.assertRaises(subprocess.CalledProcessError):
            refresh.refresh(self.data)
        self.assertFalse(self.state.exists())
