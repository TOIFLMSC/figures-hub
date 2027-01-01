"""Refresh local challenger models from saved owner decisions, without applying predictions."""
from argparse import ArgumentParser
from contextlib import closing, contextmanager
from time import perf_counter_ns
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
from background_python import run_python
from mlhub_diagnostics import Diagnostics, Stopped

# Bump when shared_gallery_resolution changes which reviewed families are eligible.
FAMILY_EVIDENCE_VERSION = 'named-roster-v1'


def signature(value):
    return sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()


def assigned_owner_photos(c):
    """A later frame attribution can turn an existing text label into a visual one."""
    import nsfw_policy
    import storage
    import photo_attribution
    from collections import defaultdict
    result=defaultdict(list)
    rows=c.execute("""
        SELECT l.lot,l.value,a.files,m.value FROM listings l
        LEFT JOIN metadata m ON m.key='photo-assignment:'||l.lot
        LEFT JOIN albums a ON a.lot=l.lot
        WHERE m.key IS NOT NULL OR l.lot IN (
            SELECT json_extract(p.value,'$.lot') FROM metadata p WHERE p.key GLOB 'photo-clarification:*'
        ) ORDER BY l.lot""").fetchall()
    attributed=photo_attribution.scoped(c,(dict(json.loads(value),lot=lot) for lot,value,_,_ in rows))
    for lot,value,files,assignment in rows:
        selected=json.loads(assignment or '[]')
        item=json.loads(value)
        if lot in attributed:
            result['nsfw:feedback:'+nsfw_policy.identity(item)].append((lot,item['url'],sorted(attributed[lot])))
            continue
        if not selected:continue
        local=['/api/media/'+name for name in json.loads(files or '[]')]
        current=set(storage.assignment_frames(item,local,selected))
        cache=item.get('gallery_cache') or {}
        frames=sorted({cache.get(url,url) for url in selected if url in current})
        if frames:
            result['nsfw:feedback:'+nsfw_policy.identity(item)].append((lot,item['url'],frames))
    return result


def owner_signatures(database):
    import duplicate_review_learning as identity
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row;c.execute('BEGIN')
        model=identity.load(c)
        owners=[dict(row,group=model.components[row['case_id']]) for row in model.rows if not row['reconstructed']]
        for row in owners:
            if row['features'].get('dispatch_pair') or c.execute('SELECT 1 FROM metadata WHERE key=?',('review-dispatch-pair:'+row['case_id'],)).fetchone():
                row['dispatch_pair']=True
        feedback=[]
        assigned=assigned_owner_photos(c)
        for record in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'nsfw:feedback:%' OR key LIKE 'family-category-owner:%' ORDER BY key"):
            value=json.loads(record['value'])
            if value.get('source') in ('verified-model-link','verified-seller-version'):continue
            if value.get('source')=='pending-family-batch' and not value.get('supplemental_reviews'):continue
            fields=('decision','category','at','reason','note','sale_unverified','input','review_invalidated','supplemental_reviews')
            signature_fields={field:value.get(field) for field in fields}
            if record['key'] in assigned:
                signature_fields['assigned_photos']=assigned[record['key']]
            if value.get('source')=='pending-family-review' and value.get('original_review'):
                signature_fields['family_evidence_version']=FAMILY_EVIDENCE_VERSION
            if value.get('reviewed_training'):
                signature_fields['input']=value['reviewed_training']['input']
            if value.get('combined_gallery'):
                signature_fields['combined_gallery']=True
            feedback.append((record['key'],signature_fields))
    return owners,signature(feedback)


def retain_owner_rows(raw,baseline):
    """Preserve the curated earlier scope, admit only genuinely newer owner answers."""
    approved={row['id'] for row in baseline['rows'] if row['origin']=='owner' and not row.get('family_scope')}
    rows=[row for row in raw['rows'] if row['origin']!='owner' or row['id'] in approved
          or row.get('answered_at','')>baseline['captured']]
    return dict(raw,rows=rows,coverage=dict(raw['coverage'],previous_label_scope_removed=len(raw['rows'])-len(rows)))


def prepare_nsfw(data,baseline_path,target):
    import nsfw_visual_learning as visual
    import shared_gallery_resolution as shared
    baseline=json.loads(baseline_path.read_text('utf-8'))
    raw_path=target.with_name('auto-nsfw-base.json')
    fingerprints={}
    visual.build_dataset(data/'personal.sqlite',raw_path,channel_weak=True,fingerprint_memo=fingerprints)
    raw=json.loads(raw_path.read_text('utf-8'))
    base=retain_owner_rows(raw,baseline)
    approved={row['id'] for row in baseline['rows'] if row['origin']=='owner' and row.get('family_scope')}
    families=shared.family_dataset(data,shared.inspect(data))
    families['rows']=[row for row in families['rows'] if row['id'] in approved or
                      row.get('answered_at','')>baseline['captured']]
    snapshot=shared.augment_training(data,base,families,fingerprint_memo=fingerprints)
    import mlhub_release
    mlhub_release.holdout(snapshot["rows"],visual.LABELS)
    visual.atomic_json(target,snapshot)
    print('Automatic NSFW training snapshot:',sum(row['origin']=='owner' for row in snapshot['rows']),'owner labels',flush=True)


class TrainingTime(Diagnostics):
    """One clock per admitted job. Never attach inputs or model identifiers to telemetry."""
    def __init__(self, grant):
        super().__init__(grant)
        self.started = perf_counter_ns()
        self.stage_start = self.started

    def finish(self, name):
        now = perf_counter_ns()
        if self.grant is not None:
            key = name + '_ms'
            self.grant[key] = self.grant.get(key, 0) + (now - self.stage_start) / 1_000_000
        self.stage_start = now

    def check(self):
        if self.stopped():
            raise StopCategory('ML Hub requested stop')

    @contextmanager
    def total(self):
        try:
            yield
        finally:
            if self.grant is not None:
                self.grant['total_ms'] = (perf_counter_ns() - self.started) / 1_000_000


def _train(data,dataset,variants_path,workspace,*,resume_gallery=False,timing):
    import nsfw_visual_learning as visual
    import nsfw_comment_learning as comments
    import nsfw_gallery_learning as gallery
    timing.stage = 2
    snapshot=json.loads(dataset.read_text('utf-8'))
    variants={row['mode']:row['variant'] for row in json.loads(variants_path.read_text('utf-8'))['candidates']}
    timing.stage = 4
    labelled=visual.model_rows(data,[row for row in snapshot['rows'] if row['label'] in visual.LABELS],build=True)
    if any(row['origin']=='owner' and row['files'] and row['label'] not in visual.LABELS
           for row in snapshot['rows']):
        gallery_rows=None
    else:
        gallery_rows=labelled
    images={name for row in labelled for name in row['files']}
    timing.finish('prepare')
    timing.stage = 5
    for encoder in visual.ENCODERS:visual.encode_images(data,workspace,encoder,images)
    timing.finish('encode')
    timing.check()
    evaluation_path=workspace/'auto-nsfw-comment-evaluation.json'
    gallery_path=workspace/'auto-nsfw-gallery-evaluation.json'
    if resume_gallery:
        timing.stage = 6
        completed=json.loads(evaluation_path.read_text('utf-8'))
        manifest={row['model']:row for row in json.loads((workspace/'trained-models.json').read_text('utf-8'))}
        if (completed['captured']!=snapshot['captured'] or completed['fixed_variants']!=variants
                or {row['mode'] for row in completed['candidates']}!=set(variants)
                or any(not (workspace/manifest[row['model']]['file']).is_file() for row in completed['candidates'])):
            raise ValueError('The completed classifier stage does not match the training snapshot')
    else:
        comments.run(workspace,dataset,evaluation_path,fixed_variants=variants,data_root=data,labelled=labelled,check=timing.check)
    timing.finish('fit')
    timing.check()
    timing.stage = 5
    gallery.run(data,freeze=True,dataset=dataset,report_path=gallery_path,workspace=workspace,labelled=gallery_rows)
    timing.finish('gallery')
    timing.check()
    timing.stage = 6
    evaluation=json.loads(evaluation_path.read_text('utf-8'));gallery_result=json.loads(gallery_path.read_text('utf-8'))
    modes={row['model']:row['mode'] for row in evaluation['candidates']}
    modes[gallery_result['shadow_candidate']['model']]='clip-per-frame'
    if evaluation['captured']!=snapshot['captured'] or gallery_result['captured']!=snapshot['captured'] or len(modes)!=5:
        raise ValueError('Automatic training produced an incomplete challenger ensemble')
    visual.atomic_json(workspace/'auto-nsfw-learning-report.json',dict(captured=snapshot['captured'],models=modes,
                      training=dict(owner=sum(row['origin']=='owner' for row in snapshot['rows']),
                                    visual=sum(row['origin']=='owner' and bool(row['files']) for row in snapshot['rows'])),
                      frames=dict(original=sum(len(row['files']) for row in snapshot['rows'] if row['label'] in visual.LABELS),
                                  unique=sum(len(row['files']) for row in labelled)),
                      evaluation=evaluation_path.name,gallery=gallery_path.name))
    # This roster runs predictions only. Production applications remain tied to frozen owner-reviewed packages.
    visual.atomic_json(workspace/'active-shadow-models.json',dict(models=sorted(modes),source='auto-nsfw-learning-report.json'))


def manual_category(data,dataset,variants_path,*,resume_gallery=False):
    from mlhub_link import gate
    with gate("figures.category", "train", until_exit=True) as grant:
        timing = TrainingTime(grant)
        with timing.errors(), timing.total():
            timing.check()
            train_nsfw(data,dataset,variants_path,resume_gallery=resume_gallery,timing=timing)


def train_nsfw(data,dataset,variants_path,*,resume_gallery=False,timing=None):
    import category_race
    import mlhub_release as releases
    import nsfw_visual_learning as visual
    timing = timing or TrainingTime(None)
    root=data/'nsfw-vision'
    timing.stage = 4
    with releases.lock(root, 'publish', wait=True):
        expected=releases.active(root)
        revision=category_race.stamp(root) if expected else None
    with releases.stage(root,visual.ENCODERS,resume_gallery) as work:
        _train(data,dataset,variants_path,work,resume_gallery=resume_gallery,timing=timing)
        roster=releases.read(work/releases.ROSTER)
        stats=releases.compare(root,work,dataset,roster)
        stats["owner"]=releases.read(work/releases.REPORT)["training"]["owner"]
        # Retrospective results can veto, never replace the prospective owner audit.
        if expected:
            stats=dict(owner=stats['owner'], against=expected, revision=revision,
                       regression_failed='score' in stats and stats['score']<stats['previous'],
                       retrospective=stats)
        releases.publish(root,work,expected,stats,timing=timing,encoders=visual.ENCODERS)
        timing.finish('publish')


RETRY_INPUT=75


class RetryCategory(ValueError):
    """Abandon the prepared input without recording a successful training job."""


class StopCategory(RetryCategory, Stopped):
    """Stop at the next safe boundary and leave the job for the project queue."""


def prepare_category(data,scope,stage):
    # The app environment owns catalogue dependencies. The child may only
    # write into the empty, private directory allocated by the admitted parent.
    workspace=data/'nsfw-vision'
    if (stage.parent.resolve()!=workspace.resolve() or not stage.name.startswith('prepare-')
            or stage.is_symlink() or not stage.is_dir() or any(stage.iterdir())):
        raise ValueError('Expected a private preparation directory')
    config=json.loads((workspace/'learning-refresh-config.json').read_text('utf8'))
    if owner_signatures(data/'personal.sqlite')[1]!=scope:return False
    prepare_nsfw(data,workspace/config['nsfw_baseline_dataset'],stage/'auto-nsfw-owner-training.json')
    return owner_signatures(data/'personal.sqlite')[1]==scope


def publish_preparation(workspace,stage,timing,verify_scope):
    import mlhub_release as releases
    from nightly_regression import payload, stamp
    targets=[workspace/name for name in ('auto-nsfw-base.json','auto-nsfw-owner-training.json')]
    prepared={target:stage/target.name for target in targets}
    revisions={path:stamp(path) for path in prepared.values()}
    for path in prepared.values():
        if path.is_symlink() or not path.is_file() or not isinstance(releases.read(path)['rows'],list):
            raise ValueError('Invalid prepared category input')
    with releases.lock(workspace,'owner-inputs',wait=True):
        timing.check()
        backups={}
        for target in targets:
            previous=payload(target,optional=True)
            if previous is not None:
                backup=stage/(target.name+'.previous')
                backup.write_bytes(previous)
                backups[target]=backup
        # Recheck the actual database in the app environment. ML Hub may
        # withdraw this grant while either child is running or waiting.
        verify_scope()
        committed=[]
        try:
            for target,path in prepared.items():
                timing.check()
                if stamp(path)!=revisions[path]:
                    raise ValueError('Changed prepared category input')
                releases.replace_snapshot(path,target)
                committed.append(target)
        except BaseException:
            for target in reversed(committed):
                if target in backups:
                    releases.replace_snapshot(backups[target],target)
                else:
                    target.unlink(missing_ok=True)
            raise


def auto_category(data,scope):
    """One queued admission covers preparation and training in the isolated child."""
    import os,re,time,subprocess
    from mlhub_link import gate
    if not re.fullmatch(r'[0-9a-f]{64}',scope) or os.environ.get('MLHUB_SNAPSHOT'):
        raise ValueError('Invalid automatic category training scope')
    workspace=data/'nsfw-vision'
    config=json.loads((workspace/'learning-refresh-config.json').read_text('utf8'))
    dataset=workspace/'auto-nsfw-owner-training.json'
    started=time.monotonic()
    print('ML Hub: requesting figures.category train, queue enabled',flush=True)
    try:
        with gate('figures.category','train',version='stage-'+scope,wait=True,until_exit=True) as grant:
            timing = TrainingTime(grant)
            with timing.errors(), timing.total():
                print('ML Hub: figures.category admitted after %.1fs'%(time.monotonic()-started),flush=True)
                timing.check()
                timing.stage = 4
                script=Path(__file__).resolve()
                app=script.parent/'.venv'/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                def child(action,*options):
                    try:
                        run_python([str(app),str(script),action,'--data',str(data),'--auto-scope',scope,*options])
                    except subprocess.CalledProcessError as exc:
                        if exc.returncode!=RETRY_INPUT:raise
                        raise RetryCategory('owner answers changed') from exc
                with TemporaryDirectory(dir=workspace,prefix='prepare-') as temporary:
                    stage=Path(temporary)
                    child('prepare-nsfw','--prepare-dir',str(stage))
                    timing.check()
                    publish_preparation(workspace,stage,timing,lambda:child('verify-nsfw'))
                timing.check()
                train_nsfw(data,dataset,workspace/config['nsfw_variants'],timing=timing)
    except RetryCategory as exc:
        print('Category training deferred:',exc,flush=True)
        return False
    return True


def refresh(data):
    import mlhub_release as releases
    with releases.lock(data/'nsfw-vision','refresh'):
        _refresh(data)


def _refresh(data):
    """One training pipeline runs alongside the shadow prediction loop."""
    from domain import now
    import nsfw_visual_learning as visual
    import os
    workspace=data/'nsfw-vision';config_path=workspace/'learning-refresh-config.json'
    if not config_path.is_file():return
    config=json.loads(config_path.read_text('utf-8'));state_path=workspace/'learning-refresh-state.json'
    state=json.loads(state_path.read_text('utf-8')) if state_path.is_file() else dict(config['baseline'])
    owners,nsfw_scope=owner_signatures(data/'personal.sqlite');identity_scope=signature(owners)
    python=workspace/'venv'/'Scripts'/'python.exe';root=Path(__file__).resolve().parent
    if owners and identity_scope!=state.get('identity_scope'):
        dataset=workspace/'auto-identity-owner-training.json';report=workspace/'auto-identity-learning-report.json'
        visual.atomic_json(dataset,dict(captured=now(),owner=owners,candidates=[]))
        run_python([str(python),str(root/'identity_feature_learning.py'),str(dataset),str(report)],env={**os.environ,'MLHUB_SNAPSHOT':identity_scope})
        state.update(identity_scope=identity_scope,identity_labels=len(owners),identity_trained_at=now());visual.atomic_json(state_path,state)
    if owners and identity_scope != state.get('text_identity_scope'):
        import identity_text_learning
        identity_text_learning.capture(data)
        run_python([str(python),str(root/'identity_text_learning.py'),'train','--data',str(data)],env={**os.environ,'MLHUB_SNAPSHOT':identity_scope})
        state.update(text_identity_scope=identity_scope, text_identity_trained_at=now())
        visual.atomic_json(state_path,state)
    if nsfw_scope!=state.get('nsfw_scope') or state.get('gallery_index')!='detail-v1':
        import subprocess
        # The shared adapter forces non-queued training for MLHUB_SNAPSHOT.
        # Pass the stage version explicitly and keep the parent's other routes intact.
        env=os.environ.copy()
        env.pop('MLHUB_SNAPSHOT',None)
        try:
            run_python([str(python),str(Path(__file__).resolve()),'train-nsfw','--data',str(data),
                        '--auto-scope',nsfw_scope],env=env)
        except subprocess.CalledProcessError as exc:
            if exc.returncode==RETRY_INPUT:return
            raise
        state.update(nsfw_scope=nsfw_scope,nsfw_trained_at=now(),gallery_index='detail-v1');visual.atomic_json(state_path,state)
    state['last_checked']=now();visual.atomic_json(state_path,state)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=['refresh','train-nsfw','prepare-nsfw','verify-nsfw']);parser.add_argument('--data',type=Path,default=Path('data'));parser.add_argument('--dataset',type=Path);parser.add_argument('--variants',type=Path)
    parser.add_argument('--auto-scope')
    parser.add_argument('--prepare-dir',type=Path)
    parser.add_argument('--resume-gallery',action='store_true')
    args=parser.parse_args()
    if args.action=='prepare-nsfw':
        if not args.auto_scope or args.prepare_dir is None:parser.error('Expected owner scope and private directory')
        if not prepare_category(args.data.resolve(),args.auto_scope,args.prepare_dir):raise SystemExit(RETRY_INPUT)
    elif args.action=='verify-nsfw':
        if not args.auto_scope:parser.error('Expected owner scope')
        if owner_signatures(args.data.resolve()/'personal.sqlite')[1]!=args.auto_scope:raise SystemExit(RETRY_INPUT)
    elif args.auto_scope is not None:
        if args.action!='train-nsfw' or args.dataset or args.variants or args.resume_gallery:
            parser.error('Automatic training uses the configured owner dataset')
        if not auto_category(args.data.resolve(),args.auto_scope):raise SystemExit(RETRY_INPUT)
    elif args.action=='refresh':refresh(args.data.resolve())
    else:
        manual_category(args.data.resolve(),args.dataset,args.variants,resume_gallery=args.resume_gallery)
