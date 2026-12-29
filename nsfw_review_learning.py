"""Local, grouped evaluation of category-review suggestions. No automatic category changes."""
from collections import Counter,defaultdict
from math import log,sqrt
import re

from domain import norm
import nsfw_policy
import storage as s


LABELS=('adult','excluded')
FIELDS=('name','character','franchise','maker','variant','tags')


def text_vector(row,include_context=False):
    """Sparse character-ngram embedding; the owner's answer is never an input."""
    fields=FIELDS+('evidence','nsfw_reason') if include_context else FIELDS
    tokens=Counter()
    for item in row.get('items',[row['item']]):
        for field in fields:
            value=item.get(field) or ''
            text=norm(' '.join(value) if isinstance(value,list) else str(value))
            for word in set(text.split()):
                for size in (3,4,5):
                    for index in range(len(word)-size+1):tokens[field+':'+word[index:index+size]]+=1
    return tokens


def groups(rows):
    """Hold related releases, variants and source posts out together."""
    parents={row['id']:row['id'] for row in rows};seen={}
    def find(key):
        while parents[key]!=key:
            parents[key]=parents[parents[key]];key=parents[key]
        return key
    for row in rows:
        keys=set()
        for item in row.get('items',[row['item']]):
            keys.add('source:'+item['url'])
            franchise=norm(item.get('franchise',''))
            for character in re.split(r'\s*(?:&|\s/\s|\sи\s|\sand\s)\s*',item.get('character','')):
                if franchise and norm(character):keys.add('character:'+franchise+'|'+norm(character))
            maker=norm(item.get('maker',''))
            if franchise and maker:keys.add('studio-franchise:'+maker+'|'+franchise)
        for key in keys:
            if key in seen:parents[find(row['id'])]=find(seen[key])
            else:seen[key]=row['id']
    return {row['id']:find(row['id']) for row in rows}


def idf(vectors):
    df=Counter(term for vector in vectors for term in vector)
    return {term:log((1+len(vectors))/(1+count))+1 for term,count in df.items()}


def embed(vector,weights):
    values={term:(1+log(count))*weights[term] for term,count in vector.items() if term in weights}
    length=sqrt(sum(value*value for value in values.values()))
    return {term:value/length for term,value in values.items()} if length else {}


def cosine(a,b):
    if len(a)>len(b):a,b=b,a
    return sum(value*b.get(term,0) for term,value in a.items())


def neighbours(query,training,group_ids,vectors,include_context=False):
    weights=idf([vectors[row['id']] for row in training]);one=embed(text_vector(query,include_context),weights)
    distinct={}
    for row in training:
        group=group_ids[row['id']];score=cosine(one,embed(vectors[row['id']],weights))
        current=distinct.get(group)
        if current is None or score>current['score']:
            distinct[group]=dict(id=row['id'],label=row['state'],score=score)
    return sorted(distinct.values(),key=lambda value:-value['score'])


def suggestion(nearest):
    """Require independent agreement; any inference is only a review hint."""
    useful=[row for row in nearest[:3] if row['score']>=.35]
    if len(useful)<2 or len({row['label'] for row in useful})!=1:return 'uncertain'
    return useful[0]['label']


def evaluate(rows,include_context=False):
    labeled=[row for row in rows if row['state'] in LABELS and row.get('decision_origin') not in ('source-rule','model-rule')]
    group_ids=groups(labeled);vectors={row['id']:text_vector(row,include_context) for row in labeled}
    outcomes=[]
    for row in labeled:
        training=[other for other in labeled if group_ids[other['id']]!=group_ids[row['id']]]
        if not training:continue
        nearest=neighbours(row,training,group_ids,vectors,include_context)
        outcomes.append(dict(id=row['id'],actual=row['state'],nearest=nearest[0] if nearest else None,
                             suggestion=suggestion(nearest)))
    def metrics(field):
        result=Counter((row['actual'],row[field] if field!='nearest' else (row[field] or {}).get('label','uncertain')) for row in outcomes)
        predicted=sum(n for (actual,label),n in result.items() if label!='uncertain')
        correct=sum(n for (actual,label),n in result.items() if actual==label)
        recall={label:result[label,label]/max(1,sum(n for (actual,_),n in result.items() if actual==label)) for label in LABELS}
        return dict(total=len(outcomes),covered=predicted,correct=correct,wrong=predicted-correct,recall=recall,
                    confusion={f'{a}:{b}':n for (a,b),n in result.items()})
    return dict(labels=dict(Counter(row['state'] for row in labeled)),groups=len(set(group_ids.values())),nearest=metrics('nearest'),
                conservative=metrics('suggestion'),outcomes=outcomes)


def review_rows(c):
    return s.rows(c,nsfw_policy.REVIEW_KIND)


def relevant_examples(rows,posts,limit=12):
    """Select related, independent and label-balanced examples for existing extraction."""
    labeled=[row for row in rows if row['state'] in LABELS]
    if not labeled or limit<1:return []
    group_ids=groups(labeled)
    vectors={}
    for row in labeled:
        vector=Counter()
        for term,count in text_vector(row,True).items():vector[term.split(':',1)[1]]+=count
        vectors[row['id']]=vector
    weights=idf(list(vectors.values()));query=Counter()
    for post in posts:
        for word in set(norm(post.get('text','')[:3000]).split()):
            for size in (3,4,5):
                for index in range(len(word)-size+1):query[word[index:index+size]]+=1
    encoded=embed(query,weights);ranked={}
    for row in labeled:
        key=(group_ids[row['id']],row['state']);score=cosine(encoded,embed(vectors[row['id']],weights))
        current=ranked.get(key)
        if current is None or score>current[0]:ranked[key]=(score,row)
    ordered=sorted(ranked.values(),key=lambda entry:(entry[0],entry[1]['id']),reverse=True)
    selected=[]
    if limit>1:
        for label in LABELS:
            selected.extend(row for _,row in [entry for entry in ordered if entry[1]['state']==label][:max(1,limit//3)])
    used={row['id'] for row in selected}
    selected.extend(row for _,row in ordered if row['id'] not in used)
    return selected[:limit]
