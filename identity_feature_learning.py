"""Train local identity challengers on evidence captured before owner decisions."""
from argparse import ArgumentParser
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import json


LABELS=('distinct','same','variants')
THRESHOLDS=(.75,.85,.9,.95)


def features(row):
    raw=row['features']
    return {**{key:value for key,value in raw.items() if key!='warnings'},
            'dispatch_pair':bool(row.get('dispatch_pair')),
            **{'warning:'+warning:True for warning in raw['warnings']},
            'warning_count':len(raw['warnings'])}


def train(dataset,workspace,report_path):
    import joblib
    import numpy as np
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.feature_extraction import DictVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import balanced_accuracy_score,confusion_matrix
    from sklearn.model_selection import StratifiedGroupKFold

    snapshot=json.loads(dataset.read_text('utf-8'))
    owner=snapshot['owner'];candidates=snapshot['candidates']
    if not owner or any(row.get('reconstructed') or row['decision'] not in LABELS for row in owner):
        raise ValueError('Identity training requires frozen, independently observed owner labels')
    x=[features(row) for row in owner]
    y=np.asarray([row['decision'] for row in owner]);groups=np.asarray([row['group'] for row in owner])
    scope=sha256(json.dumps(owner,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()
    models={
        'logistic':lambda:LogisticRegression(max_iter=1000,random_state=47),
        'forest':lambda:RandomForestClassifier(n_estimators=200,min_samples_leaf=4,max_features='sqrt',random_state=47,n_jobs=2),
    }
    result=dict(created=datetime.now().astimezone().isoformat(timespec='seconds'),captured=snapshot['captured'],
                scope=scope,owner=len(owner),groups=len(set(groups)),labels=dict(Counter(y.tolist())),
                pilot=snapshot.get('pilot',{}),candidate_snapshot=snapshot.get('candidate_snapshot'),models={})
    for name,factory in models.items():
        probabilities=np.zeros((len(owner),len(LABELS)))
        folds=[]
        for fit,test in StratifiedGroupKFold(n_splits=3,shuffle=True,random_state=47).split(x,y,groups):
            if set(groups[fit])&set(groups[test]):raise ValueError('Related identity groups crossed validation folds')
            vectorizer=DictVectorizer(sparse=False)
            model=factory();model.fit(vectorizer.fit_transform([x[i] for i in fit]),y[fit])
            predicted=model.predict_proba(vectorizer.transform([x[i] for i in test]))
            for column,label in enumerate(model.classes_):probabilities[test,LABELS.index(label)]=predicted[:,column]
            folds.append(dict(train=len(fit),test=len(test),train_groups=len(set(groups[fit])),test_groups=len(set(groups[test]))))
        labels=np.asarray(LABELS)[probabilities.argmax(axis=1)];confidence=probabilities.max(axis=1)
        correct=labels==y
        metrics=dict(total=len(owner),correct=int(correct.sum()),balanced_accuracy=float(balanced_accuracy_score(y,labels)),
                     confusion=confusion_matrix(y,labels,labels=LABELS).tolist(),folds=folds,thresholds={},
                     outcomes=[dict(case_id=row['case_id'],group=row['group'],label=row['decision'],decision=str(label),confidence=float(score))
                               for row,label,score in zip(owner,labels,confidence)])
        for threshold in THRESHOLDS:
            accepted=confidence>=threshold
            metrics['thresholds'][str(threshold)]=dict(total=int(accepted.sum()),correct=int((accepted&correct).sum()),
                                                      labels=dict(Counter(labels[accepted].tolist())))
        vectorizer=DictVectorizer(sparse=False);model=factory();model.fit(vectorizer.fit_transform(x),y)
        filename=f'identity-{name}-{scope[:16]}.joblib';artifact=workspace/filename
        temporary=artifact.with_suffix('.tmp');joblib.dump(dict(vectorizer=vectorizer,model=model,scope=scope),temporary);temporary.replace(artifact)
        metrics['artifact']=filename;metrics['sha256']=sha256(artifact.read_bytes()).hexdigest()
        metrics['prospective']=[]
        if candidates:
            predictions=model.predict_proba(vectorizer.transform([features(row) for row in candidates]))
            metrics['prospective']=[dict(case_id=row['case_id'],decision=str(model.classes_[int(scores.argmax())]),confidence=float(scores.max()))
                                    for row,scores in zip(candidates,predictions)]
        result['models'][name]=metrics
        print(name,metrics['correct'],'/',metrics['total'],metrics['thresholds'],flush=True)
    temporary=report_path.with_suffix('.tmp');temporary.write_text(json.dumps(result,ensure_ascii=False,indent=2),'utf-8');temporary.replace(report_path)
    return result


if __name__=='__main__':
    parser=ArgumentParser();parser.add_argument('dataset',type=Path);parser.add_argument('report',type=Path)
    args=parser.parse_args()
    from mlhub_link import gate
    with gate("figures.identity", "train", until_exit=True):
        train(args.dataset,args.dataset.parent,args.report)
