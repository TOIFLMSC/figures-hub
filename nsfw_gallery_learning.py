"""Evaluate per-frame evidence for a category assigned to an entire figure gallery."""
from argparse import ArgumentParser
from pathlib import Path
import json

import nsfw_visual_learning as visual


def bag_data(rows,vectors):
    import numpy as np
    bags=[np.stack([vectors[name] for name in row['files'] if name in vectors]).astype(np.float64) for row in rows]
    lengths=np.asarray([len(bag) for bag in bags]);starts=np.concatenate(([0],np.cumsum(lengths)[:-1]))
    return np.concatenate(bags),lengths,starts


def gallery_logits(matrix,lengths,starts,coef,intercept,temperature):
    import numpy as np
    scores=matrix@coef+intercept
    maximum=np.maximum.reduceat(scores,starts)
    exponent=np.exp((scores-np.repeat(maximum,lengths))/temperature)
    sums=np.add.reduceat(exponent,starts)
    pooled=maximum+temperature*np.log(sums/lengths)
    responsibility=exponent/np.repeat(sums,lengths)
    return pooled,responsibility


POOLING='per-frame-logit-030-v1'


def train_bags(train,vectors,temperature=.3):
    import numpy as np
    from scipy.optimize import minimize
    from scipy.special import expit
    matrix,lengths,starts=bag_data(train,vectors)
    labels=np.asarray([visual.LABELS[row['label']] for row in train]);counts=np.bincount(labels,minlength=2)
    weights=len(labels)/(2*counts[labels]);width=matrix.shape[1]
    regularization=.1
    def objective(parameters):
        coef=parameters[:-1];intercept=parameters[-1]
        score,responsibility=gallery_logits(matrix,lengths,starts,coef,intercept,temperature)
        error=weights*(expit(score)-labels)
        loss=np.sum(weights*(np.logaddexp(0,score)-labels*score))+.5*regularization*(coef@coef)
        gradient=matrix.T@(np.repeat(error,lengths)*responsibility)+regularization*coef
        return loss,np.append(gradient,error.sum())
    # Larger galleries can need more iterations on individual validation folds.
    # Keep the original stopping criteria and never publish an unconverged head.
    from threadpoolctl import threadpool_limits
    with threadpool_limits(limits=1,user_api='blas'):
        result=minimize(objective,np.zeros(width+1),jac=True,method='L-BFGS-B',options={'maxiter':1200})
    if not result.success or not np.all(np.isfinite(result.x)) or not np.isfinite(result.fun):
        raise RuntimeError('Gallery model did not converge: '+str(result.message))
    return result.x[:-1].reshape(1,-1),result.x[-1:].copy()


def predict_bags(rows,vectors,coef,intercept,temperature=.3):
    from scipy.special import expit
    score,_=gallery_logits(*bag_data(rows,vectors),coef.ravel(),float(intercept[0]),temperature)
    return expit(score)


def fit_bags(train,test,vectors,temperature=.3):
    coef,intercept=train_bags(train,vectors,temperature)
    return predict_bags(test,vectors,coef,intercept,temperature)


def mean_baseline(train,test,vectors):
    rows=[*train,*test];images=visual.card_embeddings(rows,vectors)
    scores,_=visual.train_head('image',rows,range(len(train)),range(len(train),len(rows)),images)
    return scores


def evaluate(rows,vectors):
    import numpy as np
    from sklearn.model_selection import StratifiedGroupKFold
    labels=np.asarray([visual.LABELS[row['label']] for row in rows]);groups=[row['group'] for row in rows]
    models={'mean':mean_baseline,'per-frame':fit_bags};predictions={name:np.full(len(rows),np.nan) for name in models}
    for train,test in StratifiedGroupKFold(n_splits=5,shuffle=True,random_state=47).split(np.zeros(len(rows)),labels,groups):
        if len(set(labels[train]))<2:continue
        for name,fit in models.items():predictions[name][test]=fit([rows[i] for i in train],[rows[i] for i in test],vectors)
    report={}
    for name,scores in predictions.items():
        mask=~np.isnan(scores);report[name]=dict(grouped=visual.score_predictions(labels[mask],scores[mask]),
            outcomes=[dict(id=row['id'],label=row['label'],score=float(score)) for row,score in zip(rows,scores) if not np.isnan(score)])
    train=[row for row in rows if not row.get('pilot_held')];test=[row for row in rows if row.get('pilot_held')]
    if len(train)>=10 and len({row['label'] for row in train})==2 and test:
        for name,fit in models.items():
            predicted=fit(train,test,vectors)
            report[name]['pilot_retrospective']=dict(train=len(train),**visual.score_predictions([visual.LABELS[row['label']] for row in test],predicted),
                outcomes=[dict(id=row['id'],label=row['label'],score=float(score)) for row,score in zip(test,predicted)])
    return report


def prepare_dataset(data):
    dataset=data/'nsfw-vision'/'gallery-experiment-dataset.json'
    pilot=json.loads((data/'duplicate-review-comment-pilot.json').read_text('utf-8'))
    held={row['key'] for row in pilot['proposals'] if row['kind']=='nsfw'}
    visual.build_dataset(data/'personal.sqlite',dataset,held_keys=held)


def run(data,freeze=False,dataset=None,report_path=None,*,workspace=None,labelled=None):
    import numpy as np
    workspace=workspace or data/'nsfw-vision';dataset=dataset or workspace/'gallery-experiment-dataset.json'
    snapshot=json.loads(dataset.read_text('utf-8'))
    if labelled is None:
        owner=visual.model_rows(data,[row for row in snapshot['rows'] if row['origin']=='owner' and row['files']],build=True)
    else:
        owner=[row for row in labelled if row['origin']=='owner' and row['files']]
    report=dict(captured=snapshot['captured'],owner_gallery_labels=len(owner),models={})
    for encoder,config in visual.ENCODERS.items():
        with np.load(workspace/(encoder+'-embeddings.npz'),allow_pickle=False) as cached:
            if str(cached['model'])!=config['sha']:raise ValueError('Unexpected encoder cache')
            vectors=dict(zip(cached['names'].tolist(),cached['vectors']))
        rows=[row for row in owner if all(name in vectors for name in row['files'])]
        if len(rows)<15 or len({row['label'] for row in rows})<2:continue
        results=evaluate(rows,vectors);report['models'][encoder]=results
        for name,result in results.items():
            print(encoder,name,'grouped',result['grouped']['correct'],'/',result['grouped']['total'],
                  'pilot',result.get('pilot_retrospective',{}).get('correct'),'/',result.get('pilot_retrospective',{}).get('total'),flush=True)
        if encoder=='clip' and freeze:
            train=[row for row in rows if not row.get('pilot_held')]
            coef,intercept=train_bags(train,vectors);scope=visual.training_scope(train)
            version=visual.head_version(encoder,coef,intercept,scope,pooling=POOLING)
            identifier='clip-per-frame-gallery@'+version;filename=identifier+'-head.npz'
            np.savez_compressed(workspace/filename,coef=coef,intercept=intercept,encoder=encoder)
            manifest=workspace/'trained-models.json';models=json.loads(manifest.read_text('utf-8'))
            models=[model for model in models if model['model']!=identifier]
            models.append(dict(model=identifier,encoder=encoder,file=filename,scope=scope,training=len(train),pooling=POOLING))
            visual.atomic_json(manifest,models)
            report['shadow_candidate']=dict(model=identifier,training=len(train))
    visual.atomic_json(report_path or workspace/'gallery-evidence-experiment.json',report)


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('--data',type=Path,default=Path('data'));parser.add_argument('--prepare',action='store_true');parser.add_argument('--freeze',action='store_true');args=parser.parse_args()
    if args.prepare:prepare_dataset(args.data.resolve())
    else:
        from mlhub_link import gate
        with gate("figures.category", "train", until_exit=True):
            run(args.data.resolve(),freeze=args.freeze)
