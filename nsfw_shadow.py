"""Prospective evaluation of frozen visual classifiers against owner answers."""
from argparse import ArgumentParser
from collections import defaultdict
from contextlib import closing
from functools import cached_property
from hashlib import sha256
from pathlib import Path
import json
import logging
import math
from background_python import run_python
import sys
import time
import sqlite3

from domain import now
import storage


TABLE='nsfw_shadow_predictions'
CHOICES={'adult','excluded'}


def setup(c):
    c.execute('''CREATE TABLE IF NOT EXISTS nsfw_shadow_predictions(
        review_id INTEGER NOT NULL, cycle TEXT NOT NULL, evidence TEXT NOT NULL, media TEXT NOT NULL, input_revision TEXT NOT NULL,
        model TEXT NOT NULL, score REAL NOT NULL, familiar INTEGER NOT NULL, predicted_at TEXT NOT NULL,
        owner_decision TEXT, decided_at TEXT,
        PRIMARY KEY(review_id,cycle,evidence,media,input_revision,model))''')


def exists(c):
    return bool(c.execute('SELECT 1 FROM sqlite_master WHERE name=? AND type=\'table\'',(TABLE,)).fetchone())


def source_identities(c,include_non_sale=False,*,reviews=None):
    identities=defaultdict(set)
    if reviews is None:reviews=storage.rows(c,'nsfw_reviews')
    for row in reviews:
        for item in row.get('items',[row['item']]):
            if not item.get('source_disabled'):identities[item['url']].add(row['key'])
        if include_non_sale:
            for item in row.get('non_sale_items',[]):identities[item['url']].add(row['key'])
    return identities


def source_items(c,*,reviews=None):
    items=defaultdict(list)
    if reviews is None:reviews=storage.rows(c,'nsfw_reviews')
    for row in reviews:
        for item in [*row.get('items',[row['item']]),*row.get('non_sale_items',[])]:
            if not item.get('source_disabled'):items[item['url']].append(item)
    return items


class CategorySources:
    """One set of category records for a single review build, including hidden siblings."""
    def __init__(self, c):
        self.connection = c

    @cached_property
    def records(self):
        return [(raw, dict(json.loads(raw), id=number)) for number, raw in self.connection.execute(
            "SELECT id,value FROM records WHERE kind='nsfw_reviews' ORDER BY id DESC")]

    @cached_property
    def by_id(self):
        return {row['id']: row for _, row in self.records}

    @cached_property
    def media_identities(self):
        # Display checks include disabled items. Model inputs have a different scope.
        return media_identities(self.by_id.values())

    @cached_property
    def input_identities(self):
        return source_identities(self.connection, include_non_sale=True, reviews=self.by_id.values())

    @cached_property
    def items_by_source(self):
        return source_items(self.connection, reviews=self.by_id.values())


def media_identities(reviews):
    identities = defaultdict(set)
    for row in reviews:
        for item in row.get('items', [row['item']]):
            identities[item['url']].add(row['key'])
    return identities


def classifier_text(items):
    fields=('name','character','franchise','maker','variant','tags','evidence')
    return ' '.join(str(item.get(key) or '') for item in items for key in fields)


def text_revision(row):
    import sale_policy
    items=[item for item in row.get('items',[row['item']]) if sale_policy.supported(item)]
    return 'text:'+sha256(classifier_text(items).encode('utf-8')).hexdigest()


def expected_input(model,recorded,visual_revision,text_input):
    if model.startswith('text-') and recorded.startswith('text:'):return text_input
    return visual_revision


def _gallery_head(forecast):
    return forecast.get('model', '').startswith('clip-per-frame-gallery@')


def frame_evidence(folder, forecasts, files=None):
    """Count independent raw signals only on current, already attributed gallery inputs."""
    from gallery_evidence_audit import Media
    heads = [p for p in forecasts if _gallery_head(p)]
    if len(heads) != 1 or not isinstance(logits := heads[0].get('frame_logits'), dict) or not logits:
        return None
    if any(type(n) not in (int, float) or not math.isfinite(n) for n in logits.values()):
        return None
    import albums
    if any(not isinstance(name, str) or not albums.FILE.fullmatch(name) for name in logits):
        return None
    if files is not None and set(logits) != set(albums.distinct_files(
            folder, files, build=True, readonly=True)):
        return None
    media = Media(folder)
    if not all(media.usable(name) for name in logits):
        return None
    # Keep the strongest signal in a group of copies, independently of seller or order.
    representatives = []
    try:
        for name in sorted(logits, key=lambda name: (-logits[name], name)):
            if not any(media.compare(name, previous) for previous in representatives):
                representatives.append(name)
    except (OSError, ValueError):
        return None
    signals = [name for name in representatives if logits[name] > 0]
    return dict(views=len(representatives), signals=signals)


def frame_guard(folder, forecasts, decision, files=None):
    """A lone signal needs review even if the gallery average suggests ordinary."""
    evidence = frame_evidence(folder, forecasts, files)
    if evidence is None:
        return decision != 'adult' and not any(_gallery_head(p) for p in forecasts)
    count = len(evidence['signals'])
    return count >= 2 if decision == 'adult' else count == 0


def current_frame_guard(c,row,folder,forecasts,decision,identities,source_items):
    """Check the live attributed file set, never the gallery claimed by the prediction."""
    if not any(_gallery_head(p) for p in forecasts):
        return decision == 'excluded'
    import nsfw_visual_learning
    files=nsfw_visual_learning.current_gallery(c,row,folder,identities,source_items)
    return frame_guard(folder,forecasts,decision,files)


def model_input_revision(c,row,identities=None,items_by_source=None):
    """Include model-relevant metadata and photo attribution beyond displayed media."""
    import sale_policy
    import nsfw_policy
    import photo_attribution
    fields=('url','source_url','name','character','franchise','maker','variant','tags','evidence','photo_scope','image','gallery_urls','gallery_cache','lot')
    def item_values(item):return {**{key:item.get(key) for key in fields},'commercial':sale_policy.supported(item)}
    items=row.get('items',[row['item']]);sources=[]
    if identities is None:
        identities=source_identities(c,include_non_sale=True)
    for item in items:
        source=item['url'];listings=[];listing_items=[]
        for stored,files,family,variant in c.execute('''SELECT l.value,a.files,m.family,m.variant FROM listings l
            JOIN family_members m ON m.edition=l.edition LEFT JOIN albums a ON a.lot=l.lot
            WHERE json_extract(l.value,'$.url')=? ORDER BY l.lot''',(source,)):
            listing=json.loads(stored);lot=listing['lot']
            listing_items.append(listing)
            listings.append([item_values(listing),json.loads(files or '[]'),family,variant,
                storage.meta(c,'photo-assignment:'+lot,[]),storage.meta(c,'owner-gallery-order:'+lot,{})])
        attributed=photo_attribution.scoped(c,listing_items)
        for listing,proof in zip(listing_items,listings):
            if listing['lot'] in attributed:
                proof.append(['individual-v1',sorted(attributed[listing['lot']])])
        source_value=[item_values(item),sorted(identities.get(source,[])),listings]
        if item.get('photo_scope')=='shared' and not listings:
            import source_gallery_proof
            verified=source_gallery_proof.gallery(c,row,item,identities)
            if verified:source_value.append(['whole-product-v1',verified])
        latest=storage.meta(c,'feed:latest:'+storage.digest(item.get('source_url') or source.rsplit('/',1)[0],source),'')
        if latest:source_value.append(['feed-version',latest])
        if nsfw_policy.accessory_gallery_variant(item) and len(identities.get(source,[]))>1:
            if items_by_source is None:items_by_source=source_items(c)
            source_value.append(['accessory-gallery-v1',nsfw_policy.shared_base_gallery([*items_by_source.get(source,[]),*listing_items])])
        sources.append(source_value)
    return sha256(json.dumps(sources,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()


def current_revision(c,row,folder,identities=None,input_identities=None,items_by_source=None,*,categories=None):
    import duplicate_review_queue as queue
    if categories is not None:
        identities = categories.media_identities
        input_identities = categories.input_identities
        items_by_source = categories.items_by_source
    return (queue.nsfw_revision(c,row),queue.nsfw_evidence(row),queue.category_media(c,row,folder,identities)[2],model_input_revision(c,row,input_identities,items_by_source))


def record_predictions(c,predictions,folder):
    """Reject already answered or changed cards before storing any predictions."""
    setup(c);by_review=defaultdict(list);added=0
    for prediction in predictions:by_review[prediction['id']].append(prediction)
    identities=source_identities(c);input_identities=source_identities(c,include_non_sale=True);items_by_source=source_items(c)
    for review_id,values in by_review.items():
        try:row=storage.get(c,'nsfw_reviews',review_id)
        except LookupError:continue
        if row['state']!='pending':continue
        values=[p for p in values if not c.execute('''SELECT 1 FROM nsfw_shadow_predictions
            WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND input_revision=? AND model=?''',
            (review_id,p['cycle'],p['evidence'],p['media'],p.get('input',''),p['model'])).fetchone()]
        if not values:continue
        cycle,evidence,media,input_revision=current_revision(c,row,folder,identities,input_identities,items_by_source)
        text_input=text_revision(row)
        for p in values:
            if (p['cycle'],p['evidence'],p['media'])!=(cycle,evidence,media):continue
            if p.get('input','')!=expected_input(p['model'],p.get('input',''),input_revision,text_input):continue
            if _gallery_head(p):
                import nsfw_visual_learning
                files=nsfw_visual_learning.current_gallery(c,row,folder,input_identities,items_by_source)
                if frame_evidence(folder,[p],files) is None:continue
            score=p['score']
            if not math.isfinite(score) or not 0<=score<=1:continue
            added+=c.execute('''INSERT OR IGNORE INTO nsfw_shadow_predictions
                (review_id,cycle,evidence,media,input_revision,model,score,familiar,predicted_at) VALUES(?,?,?,?,?,?,?,?,?)''',
                (review_id,cycle,evidence,media,p['input'],p['model'],score,int(p['familiar']),now())).rowcount
    return added


def record_owner_decision(c,row,decision):
    """Score only forecasts committed before the owner changed this evidence."""
    c.execute('SAVEPOINT nsfw_shadow_owner')
    try:
        return _score_owner_decision(c,row,decision)
    except Exception:
        c.execute('ROLLBACK TO nsfw_shadow_owner')
        logging.exception('Visual benchmark failed while recording owner answer')
        return []
    finally:
        c.execute('RELEASE nsfw_shadow_owner')


def _score_owner_decision(c,row,decision):
    if row['state']!='pending' or decision not in CHOICES or not exists(c):return []
    if not c.execute('SELECT 1 FROM nsfw_shadow_predictions WHERE review_id=? AND owner_decision IS NULL',(row['id'],)).fetchone():return []
    path=c.execute('PRAGMA database_list').fetchone()[2]
    if not path:return []
    cycle,evidence,media,input_revision=current_revision(c,row,Path(path).parent)
    keys=(row['id'],cycle,evidence,media);text_input=text_revision(row);result=[];seen=set();decided_at=now()
    for model,score,recorded in c.execute('''SELECT model,score,input_revision FROM nsfw_shadow_predictions
        WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND owner_decision IS NULL ORDER BY predicted_at,input_revision''',keys).fetchall():
        if model in seen or recorded!=expected_input(model,recorded,input_revision,text_input):continue
        c.execute('''UPDATE nsfw_shadow_predictions SET owner_decision=?,decided_at=?
            WHERE review_id=? AND cycle=? AND evidence=? AND media=? AND input_revision=? AND model=? AND owner_decision IS NULL''',
            (decision,decided_at,*keys,recorded,model))
        result.append(dict(model=model,prediction='adult' if score>=.5 else 'excluded'));seen.add(model)
    return result


def stats(c,specs=None):
    if not exists(c):return []
    import duplicate_review_queue as queue
    result=[]
    active=None if specs is None else {(spec['review_id'],spec.get('cycle'),spec.get('evidence_revision'),spec.get('media_revision'))
        for spec in specs if spec.get('kind')=='nsfw' and not spec.get('superseded')}
    rows={row['id']:row for row in storage.rows(c,'nsfw_reviews') if row['state']=='pending'}
    identities=source_identities(c,include_non_sale=True);pending_by_model=defaultdict(set);revisions={};inputs={}
    for review_id,cycle,evidence,media,recorded,model in c.execute('''SELECT review_id,cycle,evidence,media,input_revision,model
        FROM nsfw_shadow_predictions WHERE owner_decision IS NULL'''):
        if review_id not in rows or (active is not None and (review_id,cycle,evidence,media) not in active):continue
        row=rows[review_id]
        if review_id not in revisions:revisions[review_id]=(queue.nsfw_revision(c,row),queue.nsfw_evidence(row))
        if revisions[review_id]!=(cycle,evidence):continue
        text_only=model.startswith('text-') and recorded.startswith('text:');key=(review_id,text_only)
        if key not in inputs:inputs[key]=text_revision(row) if text_only else model_input_revision(c,row,identities)
        if recorded==inputs[key]:pending_by_model[model].add(review_id)
    for model, in c.execute('SELECT DISTINCT model FROM nsfw_shadow_predictions ORDER BY model'):
        scored=list(c.execute('SELECT score,owner_decision,familiar FROM nsfw_shadow_predictions WHERE model=? AND owner_decision IS NOT NULL',(model,)))
        pending=len(pending_by_model[model])
        row=dict(model=model,pending=pending,total=len(scored),correct=0,false_adult=0,false_excluded=0,novel=0,novel_correct=0,confident=0,confident_correct=0)
        for score,decision,familiar in scored:
            predicted='adult' if score>=.5 else 'excluded';correct=predicted==decision
            row['correct']+=correct
            if not correct:row['false_'+predicted]+=1
            if not familiar:row['novel']+=1;row['novel_correct']+=correct
            if max(score,1-score)>=.8:row['confident']+=1;row['confident_correct']+=correct
        result.append(row)
    return result


def evaluation(c):
    """Compare model versions on the same owner-labelled cards as well as their own coverage."""
    if not exists(c):return dict(cases=0,models={},common_cases=0,common_models={},cohorts=[])
    cases=defaultdict(dict);models=defaultdict(list)
    for row in c.execute('''SELECT review_id,cycle,evidence,media,input_revision,model,score,familiar,owner_decision,decided_at
                            FROM nsfw_shadow_predictions WHERE owner_decision IS NOT NULL'''):
        review,cycle,evidence,media,revision,model,score,familiar,owner,at=row
        key=(review,cycle,evidence,media,at)
        outcome=dict(score=score,familiar=bool(familiar),owner=owner,at=at)
        cases[key][model]=outcome;models[model].append(outcome)
    def summarize(values):
        result=dict(total=len(values),correct=0,owner_adult=0,owner_excluded=0,false_adult=0,false_excluded=0,thresholds={})
        for value in values:
            owner=value['owner'];predicted='adult' if value['score']>=.5 else 'excluded'
            result['owner_'+owner]+=1;result['correct']+=predicted==owner
            if predicted!=owner:result['false_'+predicted]+=1
        for threshold in (.7,.8,.9,.95):
            selected=[v for v in values if max(v['score'],1-v['score'])>=threshold]
            result['thresholds'][str(threshold)]=dict(total=len(selected),correct=sum((v['score']>=.5)==(v['owner']=='adult') for v in selected))
        if result['owner_adult'] and result['owner_excluded']:
            result['balanced_accuracy']=1-(result['false_adult']/result['owner_excluded']+result['false_excluded']/result['owner_adult'])/2
        return result
    common=[case for case in cases.values() if case.keys()==models.keys()]
    cohorts=defaultdict(list)
    for case in cases.values():cohorts[tuple(sorted(case))].append(case)
    return dict(cases=len(cases),models={name:summarize(values) for name,values in models.items()},
                common_cases=len(common),common_models={name:summarize([case[name] for case in common]) for name in models},
                cohorts=[dict(cases=len(group),models={name:summarize([case[name] for case in group]) for name in names})
                         for names,group in sorted(cohorts.items(),key=lambda item:(-len(item[0]),-len(item[1]),item[0]))])


def consensus_evaluation(c,policy,snapshot):
    """Evaluate a frozen, abstaining rule on the same four visual forecasts."""
    models=set(policy['models']);threshold=policy['threshold'];activated=policy['activated'];cards=defaultdict(dict)
    placeholders=','.join('?' for _ in models)
    for review,cycle,evidence,media,revision,model,score,owner,at in c.execute(f'''SELECT review_id,cycle,evidence,media,input_revision,model,score,owner_decision,decided_at
        FROM nsfw_shadow_predictions WHERE model IN ({placeholders})''',tuple(models)):
        cards[(review,cycle,evidence,media,revision)][model]=(score,owner,at)
    current_pending={row['id'] for row in storage.rows(c,'nsfw_reviews') if row['state']=='pending'}
    pending={(row['id'],row.get('cycle'),row.get('evidence'),row.get('media'),row.get('input')) for row in snapshot['rows']
             if row['label']=='pending' and row['id'] in current_pending}
    def counters():return dict(total=0,covered=0,correct=0,adult=0,excluded=0,false_adult=0,false_excluded=0)
    report=dict(policy=policy,exploratory=counters(),prospective=counters(),pending=counters())
    for key,card in cards.items():
        if card.keys()!=models:continue
        answers={answer for _,answer,_ in card.values()};times={time for _,_,time in card.values()}
        scores=[score for score,_,_ in card.values()]
        if answers=={None} and key in pending:bucket='pending';owner=None
        elif len(answers)==1 and answers<={'adult','excluded'} and len(times)==1 and None not in times:
            owner=next(iter(answers));bucket='prospective' if next(iter(times))>activated else 'exploratory'
        else:continue
        counts=report[bucket];counts['total']+=1;prediction=None
        if min(scores)>=threshold:prediction='adult'
        elif max(scores)<=1-threshold:prediction='excluded'
        if prediction is None:continue
        counts['covered']+=1;counts[prediction]+=1
        if owner is not None:
            if owner==prediction:counts['correct']+=1
            else:counts['false_'+prediction]+=1
    return report


def write_benchmark(database,workspace):
    from nsfw_visual_learning import atomic_json
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        report=evaluation(c);report['captured']=now();atomic_json(workspace/'benchmark-live.json',report)
        policy_path=workspace/'consensus-policy.json'
        if policy_path.exists() and exists(c):
            policy=json.loads(policy_path.read_text('utf-8'));snapshot=json.loads((workspace/'dataset.json').read_text('utf-8'))
            combined=consensus_evaluation(c,policy,snapshot);combined['captured']=report['captured'];atomic_json(workspace/'consensus-live.json',combined)
            print('Consensus prospective:',combined['prospective'],'pending:',combined['pending']['covered'],flush=True)
    print('Benchmark cases:',report['cases'],flush=True)
    from nsfw_review_pilot import write_results
    write_results(database.parent)


def consensus_sample(c,policy,snapshot,manifest,size=20):
    """Freeze a balanced, diverse review sample without displaying model labels."""
    if size<2 or size%2:raise ValueError('Sample must have an even size')
    models=set(policy['models']);threshold=policy['threshold'];placeholders=','.join('?' for _ in models)
    pending={row['id'] for row in storage.rows(c,'nsfw_reviews') if row['state']=='pending'}
    rows={(row['id'],row.get('cycle'),row.get('evidence'),row.get('media'),row.get('input')):row
          for row in snapshot['rows'] if row['label']=='pending' and row['id'] in pending}
    cases={(spec['review_id'],spec.get('cycle'),spec.get('evidence_revision'),spec.get('media_revision')):spec['id']
           for spec in manifest['cases'] if spec.get('kind')=='nsfw' and not spec.get('superseded')}
    groups=defaultdict(dict)
    for review,cycle,evidence,media,revision,model,score,familiar in c.execute(f'''SELECT review_id,cycle,evidence,media,input_revision,model,score,familiar
        FROM nsfw_shadow_predictions WHERE model IN ({placeholders}) AND owner_decision IS NULL''',tuple(models)):
        key=(review,cycle,evidence,media,revision)
        if key in rows and key[:4] in cases:groups[key][model]=(score,familiar)
    candidates=defaultdict(list)
    for key,forecasts in groups.items():
        if forecasts.keys()!=models:continue
        scores=[score for score,_ in forecasts.values()]
        if min(scores)>=threshold:label='adult'
        elif max(scores)<=1-threshold:label='excluded'
        else:continue
        row=rows[key];case_id=cases[key[:4]]
        candidates[label].append(dict(case_id=case_id,id=row['id'],cycle=key[1],evidence=key[2],media=key[3],input=key[4],
            prediction=label,shops=row['shops'],characters=row['characters'],families=row['families'],
            familiar=any(f for _,f in forecasts.values()),scores={model:score for model,(score,_) in forecasts.items()}))
    picked=[];used_characters=set();used_families=set();used_shops=defaultdict(int)
    for label in ('adult','excluded'):
        for _ in range(size//2):
            available=[row for row in candidates[label] if not (used_characters.intersection(row['characters']) or used_families.intersection(row['families']))]
            if not available:raise ValueError('Not enough independent consensus candidates')
            def rank(row):return (row['familiar'],sum(used_shops[shop] for shop in row['shops']),sha256((policy['id']+row['case_id']).encode()).hexdigest())
            chosen=min(available,key=rank);candidates[label].remove(chosen);picked.append(chosen)
            used_characters.update(chosen['characters']);used_families.update(chosen['families'])
            for shop in chosen['shops']:used_shops[shop]+=1
    # The review order must not reveal which predicted class is being tested.
    picked.sort(key=lambda row:sha256(('sample-order:'+policy['id']+row['case_id']).encode()).hexdigest())
    return dict(policy=policy['id'],created=now(),cases=picked)


def save_consensus_sample(database,workspace,size):
    from nsfw_visual_learning import atomic_json
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        policy=json.loads((workspace/'consensus-policy.json').read_text('utf-8'));snapshot=json.loads((workspace/'dataset.json').read_text('utf-8'))
        manifest=json.loads((database.parent/'duplicate-review-current.json').read_text('utf-8'));sample=consensus_sample(c,policy,snapshot,manifest,size)
    path=workspace/('consensus-sample-'+str(size)+'-'+sample['created'].replace(':','').replace('+','-')+'.json');atomic_json(path,sample)
    print('Sample:',path.name,flush=True);print('http://127.0.0.1:8792/?sample='+','.join(row['case_id'] for row in sample['cases']),flush=True)


def import_predictions(database,workspace):
    from category_inference import commit_lock
    from review_inference_cache import read_shadow, shadow_path
    with commit_lock(workspace):
        predictions=read_shadow(shadow_path(workspace))
    # Most forecasts are already frozen. Use a read snapshot to avoid taking
    # hundreds of needless write locks while the owner is submitting answers.
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        if exists(c):
            frozen=set(c.execute('SELECT review_id,cycle,evidence,media,input_revision,model FROM nsfw_shadow_predictions'))
            predictions=[p for p in predictions if (p['id'],p['cycle'],p['evidence'],p['media'],p.get('input',''),p['model']) not in frozen]
    by_review=defaultdict(list)
    for p in predictions:by_review[p['id']].append(p)
    ids=list(by_review);added=0
    for begin in range(0,len(ids),32):
        batch=[p for ident in ids[begin:begin+32] for p in by_review[ident]]
        with storage.db(database) as c:added+=record_predictions(c,batch,database.resolve().parent)
    print('Frozen predictions committed:',added,flush=True)


def active_shadow_models(workspace):
    """Only active challengers and the prospective consensus need new forecasts."""
    roster=workspace/'active-shadow-models.json'
    if not roster.is_file():return None
    selected=set(json.loads(roster.read_text('utf-8'))['models'])
    consensus=workspace/'consensus-policy.json'
    if consensus.is_file():selected.update(json.loads(consensus.read_text('utf-8'))['models'])
    import mlhub_release as releases
    known=set(releases.prediction_records(workspace,selected))
    if not selected or not selected<=known:raise ValueError('Active shadow roster references an unavailable model')
    return sorted(selected)


def watch(data,interval):
    import learning_refresh
    workspace=data/'nsfw-vision';script=Path(__file__).resolve().with_name('nsfw_visual_learning.py')
    python=workspace/'venv'/'Scripts'/'python.exe'
    import threading
    training=comparison=None
    changed=threading.Event()

    def compare():
        try:
            import mlhub_release as releases
            import category_race
            previous=releases.active(workspace)
            category_race.check(data)
            if releases.active(workspace)!=previous:changed.set()
        except Exception:logging.exception('Paired category comparison deferred')

    def refresh():
        try:
            import mlhub_release as releases
            previous=releases.active(workspace)
            learning_refresh.refresh(data)
            if releases.active(workspace)!=previous:changed.set()
        except Exception:logging.exception('Challenger training failed; will retry')

    alignment_cache={}
    # Isolate audit latency from both ordinary inference and scheduled training.
    while True:
        try:
            import source_alignment
            source_alignment.before_inference(data,alignment_cache)
        except Exception:logging.exception('Cross-source alignment deferred')
        try:
            run_python([sys.executable,str(script),'dataset','--data',str(data)])
            from review_inference_cache import cached_run
            cached_run(data,lambda:run_python([str(python),str(script),'predict','--data',str(data)]))
            import_predictions(data/'personal.sqlite',workspace)
            write_benchmark(data/'personal.sqlite',workspace)
        except Exception:logging.exception('Shadow refresh failed; will retry')
        if comparison is None or not comparison.is_alive():
            comparison=threading.Thread(target=compare,name="shadow-comparison")
            comparison.start()
        if training is None or not training.is_alive():
            training=threading.Thread(target=refresh,name="shadow-training")
            training.start()
        changed.wait(interval)
        changed.clear()


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('action',choices=['record','watch','report','sample']);parser.add_argument('--data',type=Path,default=Path('data'));parser.add_argument('--interval',type=int,default=180);parser.add_argument('--size',type=int,default=20)
    args=parser.parse_args();data=args.data.resolve()
    if args.action=='record':import_predictions(data/'personal.sqlite',data/'nsfw-vision')
    elif args.action=='report':write_benchmark(data/'personal.sqlite',data/'nsfw-vision')
    elif args.action=='sample':save_consensus_sample(data/'personal.sqlite',data/'nsfw-vision',args.size)
    else:
        # A Windows file lock prevents duplicate background predictors.
        import msvcrt
        with (data/'nsfw-vision'/'watch.lock').open('a+b') as lock:
            lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            watch(data,max(60,args.interval))
