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
        self.prepare=self.enterContext(patch.object(refresh,'prepare_nsfw'))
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
            if not refresh.prepare_category(self.data,args[args.index('--auto-scope')+1]):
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
        self.assertEqual([c.args[0][2] for c in self.child.call_args_list],['train-nsfw','prepare-nsfw'])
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
        self.owners.side_effect=[([],self.scope),([],self.scope),([],'b'*64)]
        refresh.refresh(self.data)
        self.assertFalse(self.state.exists())
        self.prepare.assert_called_once()
        self.train.assert_not_called()
        self.assertEqual(self.phases[-1],'failed')

    def test_stop_before_training(self):
        self.prepare.side_effect=lambda *a:setattr(self,'stop',True)
        refresh.refresh(self.data)
        self.assertFalse(self.state.exists())
        self.train.assert_not_called()
        self.assertEqual(self.phases[-1],'failed')

    def test_unavailable_or_failed_job_does_not_advance_scope(self):
        self.child.side_effect=subprocess.CalledProcessError(1,['child'])
        with self.assertRaises(subprocess.CalledProcessError):
            refresh.refresh(self.data)
        self.assertFalse(self.state.exists())
