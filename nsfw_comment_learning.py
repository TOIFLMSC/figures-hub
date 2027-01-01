"""Owner-comment supervision and source-prior ablation, evaluated on owner labels."""
from collections import Counter
from pathlib import Path
import json

import nsfw_visual_learning as visual


MODES=(('text','text'),('clip','image'),('dinov2','image'),('dinov2','fusion'))
VARIANTS={'owner':(False,False),'comments':(True,False),'source':(False,True),'comments-source':(True,True)}


def comment_targets(comments):
    from sklearn.decomposition import TruncatedSVD
    from sklearn.feature_extraction.text import TfidfVectorizer
    target=TfidfVectorizer(analyzer='char_wb',ngram_range=(3,5),sublinear_tf=True).fit_transform(comments)
    components=min(8,len(comments)-1,target.shape[1]-1)
    if components<1:return None
    return TruncatedSVD(n_components=components,random_state=47).fit_transform(target)


def comment_projection(matrix,rows,indices,*,targets=comment_targets):
    """Predict latent comment descriptors from model inputs; comments are training targets."""
    import numpy as np
    from sklearn.linear_model import Ridge
    positions={}
    held={}
    annotated=[]
    comments=[]
    for i,index in enumerate(indices):
        row=rows[index]
        positions.setdefault(row['group'],[]).append(i)
        if row['origin']=='owner' and row.get('owner_comment'):
            held.setdefault(row['group'],[]).append(len(annotated))
            annotated.append(i)
            comments.append(row['owner_comment'])
    if len(annotated)<4 or len(held)<3:return None,None
    values=targets(tuple(comments))
    if values is None:return None,None
    # Each fit receives private rows. Sparse Ridge centers implicitly, without
    # mutating X. Its target is copied by sklearn before centering.
    examples=matrix[annotated]
    projector=Ridge(alpha=2,solver='lsqr',copy_X=False).fit(examples,values)
    projected=projector.predict(matrix)
    # Cross-fit annotations within the training set, so a card's own comment
    # never becomes a direct feature of its category classifier.
    remaining=np.ones(len(annotated),dtype=bool)
    for group,excluded in held.items():
        selected=positions[group]
        if len(annotated)-len(excluded)<2:projected[selected]=0;continue
        remaining[excluded]=False
        model=Ridge(alpha=2,solver='lsqr',copy_X=False).fit(examples[remaining],values[remaining])
        projected[selected]=model.predict(matrix[selected])
        remaining[excluded]=True
    return projector,projected


def fit_model(mode,rows,train,test,images,variant,*,targets=comment_targets,text_cache=None):
    import numpy as np
    from scipy.sparse import csr_matrix,hstack
    from scipy.special import expit
    from sklearn.linear_model import LogisticRegression
    annotate,include_weak=VARIANTS[variant]
    held={rows[i]['group'] for i in test};train=list(train)
    if include_weak:train.extend(i for i,row in enumerate(rows) if row['origin'] in ('seller-18plus','seller-channel') and not row.get('pilot_held') and row['group'] not in held)
    x,vectorizer=visual.features(mode,rows,train,images,text_cache=text_cache);width=x.shape[1];projector=None
    if annotate:
        projector,projected=comment_projection(x,rows,train,targets=targets)
        if projector is not None:x=hstack([x,csr_matrix(projected*.5)],format='csr')
    direct_adult=sum(rows[i]['origin']=='owner' and rows[i]['label']=='adult' for i in train)
    weak_channels=sum(rows[i]['origin']=='seller-channel' for i in train)
    channel_weight=min(.25,.5*direct_adult/max(1,weak_channels))
    weights=[1.0 if rows[i]['origin']=='owner' else .5 if rows[i]['origin']=='seller-18plus' else channel_weight for i in train]
    model=LogisticRegression(C=10,class_weight='balanced',max_iter=1000).fit(x,[visual.LABELS[rows[i]['label']] for i in train],sample_weight=weights)
    coef=model.coef_[:,:width].copy();intercept=model.intercept_.copy()
    if projector is not None:
        aux=model.coef_[:,width:]*.5
        coef+=aux@projector.coef_;intercept+=aux@projector.intercept_
    probability=None
    if test:
        matrix,_=visual.features(mode,rows,test,images,vectorizer);probability=expit((matrix@coef.T+intercept).ravel())
    return probability,dict(coef=coef,intercept=intercept,vectorizer=vectorizer,train=train,comment_projection=projector is not None)


def evaluate(mode,rows,images,variant,*,targets=comment_targets,text_cache=None):
    import numpy as np
    from sklearn.model_selection import StratifiedGroupKFold
    owners=[i for i,r in enumerate(rows) if r['origin']=='owner'];y=np.array([visual.LABELS[rows[i]['label']] for i in owners]);groups=np.array([rows[i]['group'] for i in owners])
    folds=StratifiedGroupKFold(n_splits=5,shuffle=True,random_state=47);probability=np.full(len(owners),np.nan);comment_folds=0
    for train,test in folds.split(np.zeros(len(owners)),y,groups):
        if len(set(y[train]))<2:continue
        scores,head=fit_model(mode,rows,[owners[i] for i in train],[owners[i] for i in test],images,variant,targets=targets,text_cache=text_cache);probability[test]=scores;comment_folds+=head['comment_projection']
    valid=~np.isnan(probability);report=dict(grouped=visual.score_predictions(y[valid],probability[valid]),comment_folds=comment_folds,temporal={})
    report['grouped']['outcomes']=[dict(id=rows[i]['id'],label=rows[i]['label'],score=float(value)) for i,value in zip(owners,probability) if not np.isnan(value)]
    if VARIANTS[variant][1]:
        report['temporal']['unavailable']='Weak source labels have no reliable historical observation timestamp.'
        return report
    ordered=sorted((i for i in owners if rows[i]['answered_at']),key=lambda i:rows[i]['answered_at'])
    boundaries=[i for i in range(1,len(ordered)) if rows[ordered[i-1]]['answered_at']<rows[ordered[i]]['answered_at']]
    for name,target in [('earlier-60%',int(len(ordered)*.6)),('last-20',max(1,len(ordered)-20))]:
        if not boundaries:continue
        boundary=min(boundaries,key=lambda i:abs(i-target));test=ordered[boundary:];held={rows[i]['group'] for i in test};train=[i for i in ordered[:boundary] if rows[i]['group'] not in held]
        if len(train)<10 or len({rows[i]['label'] for i in train})<2:continue
        scores,head=fit_model(mode,rows,train,test,images,variant,targets=targets,text_cache=text_cache)
        report['temporal'][name]=dict(train=len(train),comments_used=head['comment_projection'],**visual.score_predictions([visual.LABELS[rows[i]['label']] for i in test],scores))
    return report


def run(workspace,dataset=None,report_path=None,*,fixed_variants=None,data_root=None,labelled=None,check=None):
    from functools import lru_cache
    import numpy as np
    # Share only deterministic text features for an exact ordered training
    # sequence. Every projection and classifier keeps its original folds.
    @lru_cache(maxsize=16)
    def text_cache(descriptions):
        rows = [dict(text=text) for text in descriptions]
        return visual.features('text', rows, range(len(rows)), {})
    cached_targets=lru_cache(maxsize=32)(comment_targets)
    def targets(text):
        if check:
            check()
        return cached_targets(text)
    snapshot=json.loads((dataset or workspace/'comment-experiment-dataset.json').read_text('utf-8'))
    if labelled is None:
        labelled=visual.model_rows(data_root or workspace.parent,[r for r in snapshot['rows'] if r['label'] in visual.LABELS],build=True)
    all_images={}
    for encoder,cfg in visual.ENCODERS.items():
        with np.load(workspace/(encoder+'-embeddings.npz'),allow_pickle=False) as stored:
            if str(stored['model'])!=cfg['sha']:raise ValueError('Unexpected encoder cache')
            vectors=dict(zip(stored['names'].tolist(),stored['vectors']))
        all_images[encoder]=visual.card_embeddings(labelled,vectors)
    manifest=workspace/'trained-models.json';models=json.loads(manifest.read_text('utf-8'));report=dict(captured=snapshot['captured'],coverage=snapshot['coverage'],models={},candidates=[])
    for encoder,mode in MODES:
        if check:check()
        images={} if mode=='text' else all_images[encoder];rows=labelled if mode=='text' else [r for r in labelled if r['id'] in images]
        name=encoder if mode=='text' else encoder+'-'+mode;results={}
        variants=tuple(VARIANTS) if fixed_variants is None else (fixed_variants[name],)
        for variant in variants:
            result=evaluate(mode,rows,images,variant,targets=targets,text_cache=text_cache);results[variant]=result;g=result['grouped'];print(name,variant,g['correct'],'/',g['total'],'comment folds',result['comment_folds'],flush=True)
        # Keep all owner cases in the retrospective report, but choose the
        # forward model using only groups outside the frozen pilot.
        selection_rows=[r for r in rows if not r.get('pilot_held')]
        selection_variants=('comments','comments-source') if fixed_variants is None else variants
        selection={variant:results[variant] if len(selection_rows)==len(rows) else evaluate(mode,selection_rows,images,variant,targets=targets,text_cache=text_cache)
                   for variant in selection_variants}
        report['models'][name]=dict(owner_labels=dict(Counter(r['label'] for r in rows if r['origin']=='owner')),comments=sum(bool(r.get('owner_comment')) for r in rows if r['origin']=='owner'),experiments=results,selection_without_pilot_groups=selection)
        chosen=max(selection,key=lambda k:(selection[k]['grouped'].get('balanced_accuracy',0),selection[k]['comment_folds']))
        owners=[i for i,r in enumerate(rows) if r['origin']=='owner' and not r.get('pilot_held')]
        _,head=fit_model(mode,rows,owners,[],images,chosen,targets=targets,text_cache=text_cache);vectorizer=head['vectorizer'];scope=visual.training_scope([rows[i] for i in head['train']]);vocabulary={word:int(index) for word,index in vectorizer.vocabulary_.items()} if vectorizer else None;idf=vectorizer.idf_.tolist() if vectorizer else None
        version=visual.head_version(encoder,head['coef'],head['intercept'],scope,vocabulary,idf);identifier=name+'-'+chosen+'@'+version;filename=identifier+'-head.npz';np.savez_compressed(workspace/filename,coef=head['coef'],intercept=head['intercept'],encoder=encoder)
        model=dict(model=identifier,encoder=encoder,file=filename,scope=scope,training=len(head['train']))
        if vocabulary is not None:model.update(vocabulary=vocabulary,idf=idf)
        models=[m for m in models if m['model']!=identifier];models.append(model)
        report['candidates'].append(dict(model=identifier,mode=name,variant=chosen,training=len(head['train']),comment_projection=head['comment_projection'],training_origins=dict(Counter(rows[i]['origin'] for i in head['train']))))
    if fixed_variants is not None:report['fixed_variants']=dict(fixed_variants)
    visual.atomic_json(report_path or workspace/'comment-source-evaluation.json',report);visual.atomic_json(manifest,models)
    print('Frozen challenger heads',len(report['candidates']),flush=True)


if __name__=='__main__':
    from mlhub_link import gate
    with gate("figures.category", "train", until_exit=True):
        run(Path('data/nsfw-vision'))
