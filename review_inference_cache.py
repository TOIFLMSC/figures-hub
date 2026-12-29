"""Reuse only complete local predictions. Eligibility and owner guards still run live."""
from hashlib import sha256
from pathlib import Path
import json

from night_identity_forecasts import _write_json


def digest(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def signature(data,rows,models):
    import mlhub_release
    workspace=data/'nsfw-vision'
    records=mlhub_release.prediction_records(workspace,models)
    if set(records)!=set(models):raise ValueError('Сменился состав классификаторов')
    code=Path(__file__).parent
    scripts={f:file_hash(code/f) for f in ('nsfw_visual_learning.py','nsfw_gallery_learning.py',
           'nsfw_shadow.py','nightly_family_forecasts.py','albums.py','mlhub_release.py','review_inference_cache.py')}
    weights={m:file_hash(workspace/v['file']) for m,v in records.items()}
    photos={}
    for name in sorted({n for row in rows for n in row['files']}):
        path=data/'media'/name
        if not path.is_file() or path.is_symlink():return None
        stat=path.stat()
        photos[name]=(stat.st_size,stat.st_mtime_ns)
    inputs=[{k:v for k,v in row.items() if k!='priority'} for row in rows]
    return digest([scripts,inputs,records,weights,photos])


def complete(rows,models,predictions):
    def revision(row):
        return tuple(row[k] for k in ('id','cycle','evidence','media'))
    def model_input(row,model):
        if model.startswith('text-'):return row['text_input']
        if 'fusion' in model:return row.get('fusion_input',row['input'])
        return row['input']
    expected={(revision(row),model,model_input(row,model)) for row in rows for model in models}
    return len(expected)==len(rows)*len(models)==len(predictions) and expected=={
        (revision(r),r['model'],r['input']) for r in predictions}


def cached_run(data,run,*,family=False):
    from nsfw_shadow import active_shadow_models
    w=data/'nsfw-vision'
    source=w/('nightly-family-candidates.json' if family else 'dataset.json')
    output=w/('nightly-family-predictions.json' if family else 'shadow-predictions.json')
    seal=output.with_suffix('.cache.json')
    snapshot=json.loads(source.read_text('utf8'))
    rows=[r for r in snapshot['rows'] if r['label']=='pending' and r['files']]
    models=json.loads((w/'active-shadow-models.json').read_text('utf8'))['models'] if family else active_shadow_models(w)
    if not models:return run()
    key=signature(data,rows,models)
    def proof():
        return dict(input=key,output=file_hash(output),
                    roster=file_hash(w/'nightly-family-roster.json') if family else None)
    if key and seal.exists() and output.exists():
        try:
            if json.loads(seal.read_text('utf8'))==proof():
                if family:
                    snapshot['coverage']['waiting_for_embeddings']=0
                    _write_json(w/'nightly-family-model-input.json',snapshot)
                return True
        except (ValueError,FileNotFoundError):pass
    run()
    raw=output.read_bytes()
    if (key and complete(rows,models,json.loads(raw)) and json.loads(source.read_text('utf8'))==snapshot
            and signature(data,rows,models)==key):
        if not family or json.loads((w/'nightly-family-model-input.json').read_text('utf8'))['rows']==rows:
            _write_json(seal,dict(proof(),output=sha256(raw).hexdigest()))
    return False

def neighbor_inputs(database):
    # A short-lived negative cache for the background sweep only. Never cache a write.
    from contextlib import closing
    import sqlite3
    path=Path(database).resolve()
    h=sha256()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
        c.execute('BEGIN')
        tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('listings','albums','family_members','duplicate_baseline','family_redirects',
                      'duplicate_review_features','duplicate_review_answers','duplicate_review_derived',
                      'duplicate_feedback','duplicate_identity','duplicate_learning_merges',
                      'collection_items','forum_posts','editions','family_aliases'):
            if table not in tables:continue
            h.update(table.encode())
            for row in c.execute('SELECT * FROM '+table):h.update(repr(row).encode())
        for row in c.execute("SELECT key,value FROM metadata WHERE key LIKE 'owner-%' OR key LIKE 'photo-%' OR key LIKE 'shared-%' OR key LIKE 'family-%' OR key LIKE 'nsfw:%' OR key LIKE 'sources:%' OR key LIKE 'review-%'"):
            h.update(repr(row).encode())
    for d in ('','.fingerprints','.promotional'):
        directory=path.parent/'media'/d
        if directory.exists():h.update(str(directory.stat().st_mtime_ns).encode())
    return h.hexdigest()
