"""Local, incremental evidence learning from the owner's reviewed pairs."""
from collections import Counter, defaultdict
from itertools import combinations
import json

import edition_checks
import families
import identity_merge as im
from domain import _words, digest, norm, now, canonical_scale


SCHEMA = '''CREATE TABLE IF NOT EXISTS duplicate_review_features(
    case_id TEXT NOT NULL, left_key TEXT NOT NULL, right_key TEXT NOT NULL,
    scope TEXT NOT NULL, features TEXT NOT NULL, captured TEXT NOT NULL,
    reconstructed INTEGER NOT NULL DEFAULT 0, prediction TEXT NOT NULL DEFAULT '',
    predicted_eligible INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(case_id,left_key,right_key))'''
LABELS = {'same', 'variants', 'distinct'}
# Fixed, prospective gate. Independent correct predictions must precede generalized auto-merges.
MIN_VERIFIED = 149


def setup(c):
    c.execute(SCHEMA)
    c.execute('''CREATE TABLE IF NOT EXISTS duplicate_learning_merges(
        id INTEGER PRIMARY KEY AUTOINCREMENT, keys_json TEXT NOT NULL, family TEXT NOT NULL, created TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS duplicate_review_derived(
        case_id TEXT PRIMARY KEY, evidence TEXT NOT NULL, created TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'verified')''')
    if 'kind' not in {r[1] for r in c.execute('PRAGMA table_info(duplicate_review_derived)')}:
        c.execute("ALTER TABLE duplicate_review_derived ADD COLUMN kind TEXT NOT NULL DEFAULT 'verified'")
        c.execute("UPDATE duplicate_review_derived SET kind='transitive' WHERE evidence LIKE 'Совпадение подтверждено решениями %'")


def relation(left, right):
    if not left or not right:
        return 'missing'
    return 'same' if left == right else 'different'


def pair_features(a, b, evidence=None):
    left, right = a.offers, b.offers
    pairs = [(x, y) for x in left for y in right]
    first, second = left[0], right[0]
    if evidence is None:
        evidence = im.pair_evidence(a, b)
    common = evidence['photos'] if evidence else len(im.overlap(a.photos, b.photos))
    trusted = evidence['trusted'] if evidence else len(im.overlap(a.trusted, b.trusted))
    warnings = sorted(set(evidence['warnings'] if evidence else [])|{w for x, y in pairs for w in im.conflicts(x, y)})
    names = [_words(d['name']) for d in left + right]
    one, two = set(names[0].split()), set(_words(second['name']).split())
    similarity = len(one & two) / max(1, len(one | two))
    jan = relation(edition_checks.barcode(first), edition_checks.barcode(second))
    part_a, part_b = families.catalog_parts(first), families.catalog_parts(second)
    scale = relation(canonical_scale(first.get('scale') or ''), canonical_scale(second.get('scale') or ''))
    height = 'missing' if not first.get('height_cm') or not second.get('height_cm') else ('same' if abs(first['height_cm']-second['height_cm']) <= .5 else 'different')
    scope = digest('review-scope-v1', *sorted({str(families.producer_identity(d))+'|'+norm(d.get('character',''))+'|'+norm(d.get('franchise','')) for d in left+right}))
    features = dict(
        maker=all(families.producer_identity(x)==families.producer_identity(y) for x,y in pairs),
        character=all(im.same_character(x,y) for x,y in pairs),
        complete_details=all(d.get('franchise') and d.get('scale') and d.get('height_cm') and d.get('character') for d in left+right),
        strict_name=len(set(names))==1 and bool(names[0]),
        name_similarity=min(4,int(similarity*5)),
        scale=scale, height=height, jan=jan,
        option=relation(families.option(first),families.option(second)),
        appearance=relation(im.appearance_hint(first),im.appearance_hint(second)),
        catalog=relation(part_a[0] if part_a else '',part_b[0] if part_b else ''),
        same_url=bool({d['url'] for d in left}&{d['url'] for d in right}),
        photos=min(3,common),trusted=min(3,trusted),
        coverage=min(4,int(4*common/max(1,min(len(a.photos),len(b.photos))))),
        warnings=warnings, strong=bool(evidence and evidence['strong']))
    return scope,features


def review_pair_features(a, b):
    """Use the same evidence for a frozen review and its freshness check."""
    scope,features=pair_features(a,b)
    if features['same_url'] and features['photos']>=2:
        from duplicate_review_pilot import dispatch_pair
        if dispatch_pair(a.offers,b.offers):
            features['dispatch_pair']=True
    return scope,features


def eligible_same(features):
    return (features.get('complete_details',False) and features['maker'] and features['character'] and features['strict_name']
            and features['scale']=='same' and features['height']=='same'
            and features['jan']!='different' and features['trusted']>=1
            and not features['warnings'])


def prepare_capture(c, groups, cases):
    """Freeze evidence before any decision can modify catalogue membership."""
    prepared=[]
    existing={(r[0],r[1],r[2]) for r in c.execute('SELECT case_id,left_key,right_key FROM duplicate_review_features')} if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_features'").fetchone() else set()
    answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')} if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_answers'").fetchone() else set()
    for case in cases:
        for left,right in combinations(sorted(set(case.get('keys',[]))),2):
            if (case['id'],left,right) in existing or left not in groups or right not in groups:
                continue
            scope,features=review_pair_features(groups[left],groups[right])
            prepared.append((case['id'],left,right,scope,json.dumps(features,sort_keys=True),now(),int(case['id'] in answered)))
    return prepared


def save_capture(c,prepared):
    setup(c)
    c.executemany('INSERT OR IGNORE INTO duplicate_review_features(case_id,left_key,right_key,scope,features,captured,reconstructed) VALUES(?,?,?,?,?,?,?)',prepared)


def capture(c,groups,cases):
    prepared=prepare_capture(c,groups,cases)
    save_capture(c,prepared)
    return len(prepared)


def components(rows):
    """Treat overlapping editions, review groups and product scope as one vote."""
    parents={}
    def root(key):
        parents.setdefault(key,key)
        while parents[key]!=key:
            parents[key]=parents[parents[key]]
            key=parents[key]
        return key
    for row in rows:
        keys=['case:'+row['case_id'],'edition:'+row['left_key'],'edition:'+row['right_key'],'scope:'+row['scope']]
        target=root(keys[0])
        for key in keys[1:]:parents[root(key)]=target
    return {row['case_id']:root('case:'+row['case_id']) for row in rows}


class Model:
    def __init__(self, rows, validation=None, automatic_count=0):
        self.rows=rows
        self.automatic_count=automatic_count
        validation=rows if validation is None else validation
        self.components=components([*rows,*validation])
        checked=defaultdict(list)
        for row in validation:
            if not row['reconstructed'] and row['predicted_eligible']:
                checked[self.components[row['case_id']]].append(row['decision']=='same' and row.get('feedback','same')=='same')
        self.correct=sum(all(v) for v in checked.values())
        self.wrong=sum(not all(v) for v in checked.values())
        self.ready=self.correct>=MIN_VERIFIED and self.wrong==0

    def predict(self, scope, features, left='', right=''):
        votes={}
        # Vote once per independent group, regardless of number of sellers or pairs.
        excluded={self.components[row['case_id']] for row in self.rows
                  if row['scope']==scope or left in (row['left_key'],row['right_key']) or right in (row['left_key'],row['right_key'])}
        for row in self.rows:
            group=self.components[row['case_id']]
            if group in excluded:continue
            value=row['features']
            distance=sum((2 if key in ('warnings','jan','option','strict_name','trusted') else 1) for key in features if features[key]!=value.get(key))
            if distance>2:continue
            previous=votes.get(group)
            if previous is None or distance<previous[0]:votes[group]=(distance,{row['decision']})
            elif distance==previous[0]:previous[1].add(row['decision'])
        if not votes:return '',0,None
        best=min(v[0] for v in votes.values())
        nearest=[v[1] for v in votes.values() if v[0]==best]
        choices=set().union(*nearest)
        return (next(iter(choices)),len(nearest),best) if len(choices)==1 else ('',len(nearest),best)

    def confirmed_anchors(self, groups):
        result=set()
        for row in self.rows:
            if row['decision']!='same':continue
            a,b=groups.get(row['left_key']),groups.get(row['right_key'])
            if a and b and (a.family,a.variant)==(b.family,b.variant):result.update((a.key,b.key))
        return result

    def automatic(self, a, b, evidence, anchors=()):
        """Retain baseline proof; learn caution and use direct confirmed anchors."""
        if not self.rows:return evidence['strong']
        scope,features=pair_features(a,b,evidence)
        label,support,distance=self.predict(scope,features,a.key,b.key)
        if label in ('variants','distinct') and distance==0 and support>=1 and not evidence['jan']:
            return False
        if evidence['strong']:return True
        if evidence['warnings'] or not eligible_same(features):return False
        if a.key in anchors or b.key in anchors:return True
        return self.ready and label=='same' and support>=2 and distance==0

    def stats(self):
        return dict(pairs=len(self.rows),groups=len({self.components[r['case_id']] for r in self.rows}),labels=dict(Counter(r['decision'] for r in self.rows)),
                    verified_correct=self.correct,verified_wrong=self.wrong,required=MIN_VERIFIED,auto_generalization=self.ready,automatic_count=self.automatic_count)


def load(c):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_features'").fetchone():return Model([])
    rows=[];validation=[]
    retired={r[0] for r in c.execute("SELECT DISTINCT edition FROM listings WHERE json_extract(value,'$.source_disabled')=1")}
    derived={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_derived')} if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_review_derived'").fetchone() else set()
    for row in c.execute('''SELECT f.*,a.decision,a.status,d.decision AS feedback FROM duplicate_review_features f
        JOIN duplicate_review_answers a ON a.case_id=f.case_id LEFT JOIN duplicate_feedback d
        ON d.left_key=f.left_key AND d.right_key=f.right_key'''):
        if row['case_id'] in derived:continue
        if retired.intersection((row['left_key'],row['right_key'])):continue
        value=dict(row);value['features']=json.loads(value['features']);validation.append(value)
        if value['status']=='applied' and value['decision'] in LABELS and value['feedback']==value['decision']:rows.append(value)
    count=c.execute('SELECT count(*) FROM duplicate_learning_merges').fetchone()[0] if c.execute("SELECT 1 FROM sqlite_master WHERE name='duplicate_learning_merges'").fetchone() else 0
    return Model(rows,validation,count)


def predict_before_answer(c,case_id,model):
    from mlhub_link import gate, Deferred
    try:
        with gate("figures.neighbors",wait=False):
            return _predict_admitted(c,case_id,model)
    except Deferred:
        return None


def _predict_admitted(c,case_id,model):
    for row in c.execute('SELECT * FROM duplicate_review_features WHERE case_id=? AND reconstructed=0',(case_id,)).fetchall():
        features=json.loads(row['features'])
        label,support,distance=model.predict(row['scope'],features,row['left_key'],row['right_key'])
        eligible=label=='same' and support>=2 and distance==0 and eligible_same(features) and not features['strong']
        c.execute('UPDATE duplicate_review_features SET prediction=?,predicted_eligible=? WHERE case_id=? AND left_key=? AND right_key=?',
                  (label,int(eligible),case_id,row['left_key'],row['right_key']))
