"""Reuse only complete local predictions. Eligibility and owner guards still run live."""
from hashlib import sha256
from pathlib import Path
import json


def digest(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def signature(data,rows,models,*,records=None,family=False):
    import mlhub_release
    workspace=data/'nsfw-vision'
    if records is None:
        records=mlhub_release.prediction_records(workspace,models)
    if set(records)!=set(models):raise ValueError('Сменился состав классификаторов')
    code=Path(__file__).parent
    scripts={f:file_hash(code/f) for f in ('nsfw_visual_learning.py','nsfw_gallery_learning.py',
           'nsfw_shadow.py','category_inference.py','nightly_family_forecasts.py','albums.py','mlhub_release.py','review_inference_cache.py')}
    weights={m:file_hash(workspace/v['file']) for m,v in records.items()}
    from nightly_regression import stamp
    from category_inference import required_encoders
    configs = required_encoders(records, full=family)
    encoders = {name: stamp(workspace / config['file']) for name, config in configs.items()}
    cache_paths = [workspace / (name + '-embeddings.npz') for name in configs]
    if family:
        cache_paths += [workspace / 'nightly-family-cache' / p.name for p in cache_paths]
    caches = [stamp(p) for p in cache_paths]
    photos={}
    for name in sorted({n for row in rows for n in row['files']}):
        path=data/'media'/name
        if not path.is_file() or path.is_symlink():return None
        photos[name]=[stamp(path), stamp(path.parent / '.fingerprints' / (name + '.json')),
                      stamp(path.parent / '.detail-v1' / name)]
    inputs=[{k:v for k,v in row.items() if k!='priority'} for row in rows]
    return digest([scripts,inputs,records,weights,photos,caches,encoders])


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


def publication(result, key):
    # A versioned envelope distinguishes even an incomplete new publication
    # from an old standalone list. Bind the input key as well as the scores.
    return dict(schema=1, input=key, result=result, checksum=digest([key,result]))


def read_publication(output):
    import mlhub_release as rel
    record=rel.read(output)
    if (not isinstance(record,dict) or set(record)!= {'schema','input','result','checksum'}
            or record['schema']!=1 or record['checksum']!=digest([record['input'],record['result']])):
        raise ValueError('Forecast changed after publication')
    return record['result'],record['input']


def shadow_path(workspace):
    from category_inference import SHADOW_OUTPUT
    path=workspace/SHADOW_OUTPUT
    try:
        path.stat()
    except FileNotFoundError:
        return workspace/'shadow-predictions.json'
    return path


def read_shadow(output):
    from category_inference import SHADOW_OUTPUT
    import mlhub_release as rel
    if output.name==SHADOW_OUTPUT or shadow_path(output.parent).name==SHADOW_OUTPUT:
        return read_publication(output.parent/SHADOW_OUTPUT)[0]
    if output.name!='shadow-predictions.json':
        raise ValueError('Invalid legacy forecast path')
    from nightly_regression import payload
    raw=payload(output)
    seal=output.with_suffix('.cache.json')
    if seal.exists() and rel.read(seal)['output']!=sha256(raw).hexdigest():
        raise ValueError('Forecast changed after publication')
    predictions=json.loads(raw)
    if not isinstance(predictions,list):
        raise ValueError('Invalid legacy forecast')
    return predictions


def cached_run(data,run,*,family=False):
    import mlhub_release as rel
    from category_inference import FAMILY_OUTPUT, FAMILY_SOURCE, SHADOW_OUTPUT, commit_lock
    from nightly_regression import stamp
    w=data/'nsfw-vision'
    source=w/(FAMILY_SOURCE if family else 'dataset.json')
    output=w/(FAMILY_OUTPUT if family else SHADOW_OUTPUT)

    def inputs():
        snapshot=rel.read(source)
        rows=[r for r in snapshot['rows'] if r['label']=='pending' and r['files']]
        if family:
            models=rel.read(w/rel.ROSTER)['models']
        else:
            from nsfw_shadow import active_shadow_models
            models=active_shadow_models(w)
        return snapshot,rows,models

    def generations():
        return [stamp(path) for path in (source,w/rel.ROSTER,w/'consensus-policy.json',output)]

    def input_key(rows,models):
        return signature(data,rows,models,family=True) if family else signature(data,rows,models)

    before=generations()
    snapshot,rows,models=inputs()
    key=input_key(rows,models) if models else None
    if key and output.exists():
        with commit_lock(w):
            try:
                result,published_key=read_publication(output)
                predictions=result['predictions'] if family else result
                if (before==generations() and published_key==key and complete(rows,models,predictions)
                        and inputs()==(snapshot,rows,models) and input_key(rows,models)==key
                        and before==generations()):
                    if family:
                        if result['models']!=models or result['snapshot']['rows']!=rows:
                            raise ValueError('Inconsistent family cache')
                        updated=dict(snapshot,coverage=dict(snapshot['coverage'],waiting_for_embeddings=0))
                        updated.pop('execution_order',None)
                        if updated!=result['snapshot']:
                            result['snapshot']=updated
                            rel.save(output,publication(result,key))
                    return True
            except (ValueError,FileNotFoundError,KeyError):
                pass
    run()
    with commit_lock(w):
        after=generations()
        result,published_key=read_publication(output)
        # The serial encoder can legitimately append vectors between the two
        # observations. Validate the latest key, never sign a shared path here.
        current,current_rows,current_models=inputs()
        if (current_models and input_key(current_rows,current_models)!=published_key
                or after!=generations()):
            raise ValueError('Forecast no longer matches its inputs')
        if family and (result['models']!=current_models or result['snapshot'].get('captured')!=current.get('captured')):
            raise ValueError('Family forecast no longer matches its source')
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
