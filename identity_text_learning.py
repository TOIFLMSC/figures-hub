"""Local challenger for seller descriptions. It only ranks pairs for review."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
from pathlib import Path
import json
import re
import sqlite3

from nsfw_visual_learning import atomic_json


def description(item):
    from domain import norm
    # Keep product language, discard contact links and publication identifiers.
    parts = [item.get(field) or '' for field in ('name', 'variant', 'model_family', 'evidence')]
    return norm(re.sub(r'https?://\S+|@\w+', ' ', ' '.join(parts)))


def load_catalogue(data):
    import sale_policy
    db = (data/'personal.sqlite').resolve()
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute('BEGIN')
        offers = {}
        for row in c.execute('''SELECT l.value,m.family,m.variant FROM listings l
                                JOIN family_members m ON m.edition=l.edition'''):
            item = json.loads(row['value'])
            if sale_policy.supported(item) and not item.get('identity_ambiguous') and not item.get('source_superseded'):
                offers[item['lot']] = (item, row['family'], row['variant'])
        feedback = {(r[0],r[1]):r[2] for r in c.execute('SELECT left_key,right_key,decision FROM duplicate_feedback')}
        import publication_gallery
        import same_post_quotes
        from itertools import chain
        for publication in chain(publication_gallery.records(c), same_post_quotes.records(c)):
            for pair in combinations(sorted(publication['keys']), 2):
                feedback.setdefault(pair, 'choice')
        owner = {}
        for row in c.execute('''SELECT a.keys_json,a.decision FROM duplicate_review_answers a
                LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id
                WHERE a.status='applied' AND d.case_id IS NULL AND a.decision IN ('same','variants','distinct','choice')'''):
            keys = tuple(sorted(json.loads(row['keys_json'])))
            if row['decision'] == 'choice':
                # In-memory veto only. A common card does not imply a common character.
                feedback.setdefault(keys, 'choice')
                continue
            if len(keys) == 2 and feedback.get(keys) == row['decision']:
                owner[keys] = row['decision']
        return offers, owner, feedback


def pair_examples(offers, owner, feedback):
    by_family, by_edition = defaultdict(list), defaultdict(list)
    for lot,(item,family,_) in offers.items():
        by_family[family].append(lot)
        by_edition[item['key']].append(lot)
    pairs = {}
    for lots in by_family.values():
        for left, right in combinations(sorted(lots), 2):
            a, _, va = offers[left]
            b, _, vb = offers[right]
            keys = tuple(sorted((a['key'], b['key'])))
            label = 'same' if va == vb else 'variants'
            if feedback.get(keys, label) == label:
                pairs[left,right] = (label, 'catalogue')
    # Explicit separation decisions may predate the current review journal.
    # They can help with training but must not enter the owner test set.
    separated = {pair:label for pair,label in feedback.items() if label=='distinct'}
    for keys, label in {**separated, **owner}.items():
        choices = [(a,b) for a in by_edition[keys[0]] for b in by_edition[keys[1]]]
        if not choices:
            continue
        left, right = min(choices, key=lambda pair: (offers[pair[0]][0]['url'] != offers[pair[1]][0]['url'], pair))
        left, right = sorted((left, right))
        _, fa, va = offers[left]
        _, fb, vb = offers[right]
        current = 'distinct' if fa != fb else 'same' if va == vb else 'variants'
        if current == label:
            pairs[left,right] = (label, 'owner' if keys in owner else 'separation')
    return pairs


def comparison_blocks(offers, pairs):
    """Keep a character, its translated aliases and its linked offers in one fold."""
    import identity_merge
    parent = {}
    def find(value):
        parent.setdefault(value, value)
        while value != parent[value]:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value
    def join(left, right):
        parent[find(left)] = find(right)
    for lot, (item, family, _) in offers.items():
        join(lot, 'family:'+family)
        join(lot, 'source:'+item['url'])
        for character in identity_merge.characters(item):
            join(lot, 'character:'+character)
    for left,right in pairs:
        join(left,right)
    return {lot:find(lot) for lot in offers}


def relation(a,b):
    return 'missing' if not a or not b else 'equal' if a == b else 'different'


def pair_features(a,b):
    import families
    import identity_merge
    from domain import norm, canonical_scale
    fa, fb = norm(a.get('variant') or ''), norm(b.get('variant') or '')
    na, nb = norm(a['name']), norm(b['name'])
    return dict(name=relation(na,nb), option=relation(fa,fb),
                option_in_name=bool(fa and fb and (fa in fb or fb in fa)),
                maker=relation(families.producer_identity(a), families.producer_identity(b)),
                character=bool(identity_merge.characters(a) & identity_merge.characters(b)),
                scale=relation(canonical_scale(a.get('scale') or ''),canonical_scale(b.get('scale') or '')),
                height=relation(a.get('height_cm'),b.get('height_cm')),
                same_source=a['url']==b['url'], seller=relation(a.get('shop_id'),b.get('shop_id')),
                price=relation(a.get('price'),b.get('price')), currency=relation(a.get('currency'),b.get('currency')),
                advance=relation(a.get('deposit'),b.get('deposit')), date=relation(a.get('date'),b.get('date')))


def vectorize(offers, pairs, model=None):
    import numpy as np
    from sklearn.feature_extraction import DictVectorizer
    from sklearn.feature_extraction.text import TfidfVectorizer
    lots = sorted({key for pair in pairs for key in pair})
    index = {key:i for i,key in enumerate(lots)}
    texts = [offers[k]['text'] for k in lots]
    names = [offers[k]['title'] for k in lots]
    if model is None:
        model = dict(text=TfidfVectorizer(analyzer='char_wb',ngram_range=(3,5),sublinear_tf=True),
                     name=TfidfVectorizer(analyzer='char_wb',ngram_range=(2,4),sublinear_tf=True),
                     fields=DictVectorizer(sparse=False))
        model['text'].fit(texts)
        model['name'].fit(names)
    vectors = model['text'].transform(texts)
    titles = model['name'].transform(names)
    left = [index[a] for a,b in pairs]
    right = [index[b] for a,b in pairs]
    similarities = np.column_stack([matrix[left].multiply(matrix[right]).sum(axis=1).A1
                                    for matrix in (vectors, titles)])
    values = [offers[a]['pair'][b]['features'] for a,b in pairs]
    if 'classifier' not in model:
        model['fields'].fit(values)
    return np.column_stack([model['fields'].transform(values), similarities]),model


def fit(offers, examples):
    from sklearn.linear_model import LogisticRegression
    features, model = vectorize(offers, list(examples))
    labels = [v[0] for v in examples.values()]
    weights = [1.0 if v[1]!='catalogue' else .25 for v in examples.values()]
    model['classifier'] = LogisticRegression(max_iter=1500, random_state=47,
                                             class_weight='balanced').fit(features,labels,sample_weight=weights)
    return model


def score(offers, pairs, model):
    if not pairs:
        return []
    features, _ = vectorize(offers,pairs,model)
    classifier = model['classifier']
    return [(str(classifier.classes_[i]),float(scores[i])) for scores in classifier.predict_proba(features)
            for i in [int(scores.argmax())]]


def candidates(offers, feedback):
    import families
    import identity_merge
    from domain import norm, canonical_scale
    by_character = defaultdict(set)
    for lot,(item,_,_) in offers.items():
        maker = families.producer_identity(item)
        if maker:
            for name in identity_merge.characters(item):
                by_character[maker,name].add(lot)
    checked = set()
    for lots in by_character.values():
        for left,right in combinations(sorted(lots),2):
            a,fa,_ = offers[left]
            b,fb,_ = offers[right]
            keys = tuple(sorted((a['key'],b['key'])))
            if fa == fb or keys in feedback or keys in checked:
                continue
            if a.get('scale') and b.get('scale') and canonical_scale(a['scale'])!=canonical_scale(b['scale']):
                continue
            if a.get('height_cm') and b.get('height_cm') and abs(a['height_cm']-b['height_cm'])>.5:
                continue
            if a.get('franchise') and b.get('franchise') and norm(a['franchise'])!=norm(b['franchise']):
                continue
            if a.get('jan') and b.get('jan') and a['jan']!=b['jan']:
                continue
            checked.add(keys)
            yield left,right


def capture(data):
    from domain import norm, digest, now
    offers,owner,feedback = load_catalogue(data)
    examples = pair_examples(offers,owner,feedback)
    blocks = comparison_blocks(offers,examples)
    pending = sorted(candidates(offers, feedback))
    open_pairs = {tuple(sorted(r['keys'])) for r in json.loads((data/'duplicate-review-current.json').read_text('utf-8'))['cases']
                  if len(r.get('keys',[]))==2 and not r.get('superseded')}
    rows = {}
    for left, right in [*examples, *pending]:
        a,b = offers[left][0], offers[right][0]
        for lot,item in ((left,a),(right,b)):
            if lot not in rows:
                rows[lot] = dict(text=description(item), title=norm(item['name']+' '+(item.get('variant') or '')),
                                 key=item['key'], block=blocks[lot], pair={})
        rows[left]['pair'][right] = dict(features=pair_features(a,b), in_queue=tuple(sorted((a['key'],b['key']))) in open_pairs,
                                         revision=digest(description(a),description(b)))
    snapshot = dict(captured=now(),offers=rows,examples=[[a,b,*v] for (a,b),v in examples.items()],pending=pending)
    atomic_json(data/'nsfw-vision'/'identity-text-input.json',snapshot)
    return snapshot


def train(data):
    import joblib
    from sklearn.model_selection import GroupKFold
    from datetime import datetime
    workspace = data/'nsfw-vision'
    snapshot = json.loads((workspace/'identity-text-input.json').read_text('utf-8'))
    offers = snapshot['offers']
    examples = {(a,b):(label,origin) for a,b,label,origin in snapshot['examples']}
    pairs = list(examples)
    blocks = {lot:row['block'] for lot,row in offers.items()}
    groups = [blocks[a] for a,b in pairs]
    test_results = []
    for train_idx,test_idx in GroupKFold(n_splits=5).split(pairs,groups=groups):
        training = {pairs[i]:examples[pairs[i]] for i in train_idx}
        testing = [pairs[i] for i in test_idx if examples[pairs[i]][1]=='owner']
        if not testing:
            continue
        model = fit(offers,training)
        for pair, (label, confidence) in zip(testing,score(offers,testing,model)):
            test_results.append(dict(actual=examples[pair][0],decision=label,confidence=confidence))
    model = fit(offers,examples)
    pending = snapshot['pending']
    predictions = []
    for (left,right),(decision,confidence) in zip(pending,score(offers,pending,model)):
        a,b = offers[left], offers[right]
        keys = sorted((a['key'], b['key']))
        pair = a['pair'][right]
        predictions.append(dict(keys=keys, lots=[left,right],decision=decision,confidence=confidence,
                                in_queue=pair['in_queue'],revision=pair['revision']))
    report = dict(captured=snapshot['captured'],created=datetime.now().astimezone().isoformat(timespec='seconds'),
                  training_labels=dict(Counter(v[0] for v in examples.values())),
                  training_sources=dict(Counter(v[1] for v in examples.values())),
                  review_only=True,owner=len(test_results),examples=len(examples),
                  groups=len(set(groups)),labels=dict(Counter(r['actual'] for r in test_results)),
                  correct=sum(r['decision']==r['actual'] for r in test_results),
                  outcomes=test_results,predictions=predictions)
    artifact = workspace/'identity-text.joblib'
    temporary = artifact.with_suffix('.tmp')
    joblib.dump(model,temporary)
    temporary.replace(artifact)
    atomic_json(workspace/'identity-text-report.json',report)
    return report


if __name__ == '__main__':
    parser=ArgumentParser()
    parser.add_argument('action',choices=['capture','train'])
    parser.add_argument('--data',type=Path,default=Path('data'))
    args=parser.parse_args()
    if args.action=='capture':
        snapshot=capture(args.data.resolve())
        print('Examples',len(snapshot['examples']),'candidates',len(snapshot['pending']))
    else:
        from mlhub_link import gate
        with gate("figures.text", "train", until_exit=True) as metrics:
            result=train(args.data.resolve())
            metrics.update(examples=result["examples"],correct=result["correct"])
        print('Text pairs',result['examples'],'owner',result['owner'],'correct',result['correct'],
              'groups',result['groups'],'open',len(result['predictions']))
