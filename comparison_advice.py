"""Subscription-only second opinion. Never authorises a merge or a category."""
from pathlib import Path
from hashlib import sha256
import json
import re
import subprocess
import time
from collections import Counter
import budget
import codex_bridge
import review_priority
import storage
from night_identity_forecasts import _write_json

MODEL='gpt-6.2-sol'
EFFORT='medium'


def signature(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def brief(offers,post=''):
    sources={}
    values=[]
    for o in offers:
        source=sources.setdefault(o['url'],len(sources)+1)
        values.append(dict(source=source,**{k:o[k] for k in (
            'name','character','maker','variant','scale','height_cm','price','currency','origin','bonus') if o.get(k)}))
    # Supplier text may contain a contact link even inside the bonus or title.
    for fields in values:
        for k,value in fields.items():
            if isinstance(value,str):
                fields[k]=re.sub(r'(?i)(?:[a-z]+://|www\.|(?:t\.me|vk\.(?:com|ru))/)\S+|@\w+','…',value)
            elif not isinstance(value,(int,float,bool)):
                raise ValueError('Unexpected commercial field')
    # No account names, external links or contact details in the model request.
    text=re.sub(r'https?://\S+|@\w+|\+?\d[\d ()-]{9,}\d','…',post)
    return dict(offers=values,post=text)


def inputs(plan,ledger,texts):
    for url,row in ledger['sources'].items():
        if row['state'] not in ('check-options','single-source'):continue
        offers=row['offers']
        if not offers:continue
        post=texts.get(url,'')
        if not post or any(storage.digest(post)!=o['source_fingerprint'] for o in offers):continue
        yield 'post',url,brief(offers,post),row
    for job in plan['groups']:
        if job['state'] not in ('independent','investigate','incomplete'):continue
        rows=[plan['editions'][key] for key in job['keys'] if key in plan['editions']]
        offers=[d for row in rows for d in row['offers']]
        if len(offers)<2:continue
        yield 'comparison',job['cases'],brief(offers),[job['keys'],rows]


def advice_key(group,evidence):
    return signature([MODEL,EFFORT,codex_bridge._TASKS['compare_offers'],group,evidence])


def read(path):
    return json.loads(path.read_text('utf8')) if path.is_file() else {}


def process(data,texts,*,limit=None,background=False):
    """Explicit job. Record attempts before starting; never resubmit an unknown outcome."""
    workspace=data/'nsfw-vision'
    cache=workspace/'comparison-advice'
    cache.mkdir(exist_ok=True)
    plan=read(workspace/'related-review-plan.json')
    ledger=read(workspace/'shared-gallery-ledger.json')
    priorities={};urls={}
    if (data/'personal.sqlite').is_file():
        with storage.db(data/'personal.sqlite',read_only=True) as c:
            priorities=review_priority.ranks(c)
            if not background:urls=review_priority.url_ranks(c,priorities)
    todo=[];results=[]
    for kind,ref,group,evidence in inputs(plan,ledger,{} if background else texts):
        key=advice_key(group,evidence)
        item=dict(kind=kind,ref=ref,key=key)
        results.append(item)
        answer=read(cache/(key+'.json'))
        if answer:item.update(answer)
        else:
            priority=review_priority.rank(priorities,evidence[0]) if kind=='comparison' else urls.get(ref.lower(),3)
            todo.append((priority,item,group))
    todo.sort(key=lambda row:row[0])
    index=workspace/('comparison-advice-live.json' if background else 'comparison-advice.json')
    if background and not todo:return Counter()
    _write_json(index,results)
    for start in range(0,len(todo),20):
        if limit is not None and start>=limit*20:break
        batch=todo[start:start+20]
        groups=[dict(g,index=i) for i,(_,_,g) in enumerate(batch)]
        payload=dict(groups=groups)
        codex_bridge._prompt('compare_offers',payload)
        auth=subprocess.run(['codex','login','status'],capture_output=True,timeout=15,
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if auth.returncode or (auth.stdout+auth.stderr).strip()!=b'Logged in using ChatGPT':
            raise RuntimeError('Для сверки нужен вход через подписку ChatGPT')
        if not codex_bridge.enabled():raise RuntimeError('Codex отключён')
        for _,item,_ in batch:
            with (cache/(item['key']+'.json')).open('x',encoding='utf8') as f:
                json.dump(dict(state='started',at=time.time()),f)
        response=budget.invoke(data/'personal.sqlite',{'label':'Сопоставление комплектаций'},
                               'compare_offers',payload,model=MODEL,effort=EFFORT)
        for answer in response['comparisons']:
            item=batch[answer['index']][1]
            result=dict(state='done',model=MODEL,answer=answer)
            _write_json(cache/(item['key']+'.json'),result)
            item.update(result)
        _write_json(index,results)
        print('Sol',start+len(batch),'/',len(todo),flush=True)
    return Counter(r.get('state','pending') for r in results)


def next_batch(data):
    # Explicit opt-in to the same subscription route. No raw post text on repeated scans.
    import private_config
    flag=data/'nsfw-vision'/'comparison-advice-enabled.json'
    if read(flag)!=dict(model=MODEL,effort=EFFORT,route='chatgpt'):return False
    private_config.load()
    if not codex_bridge.enabled() or not private_config.read('service.json').get('codex'):return False
    return bool(process(data,{},limit=1,background=True))


if __name__=='__main__':
    import private_config
    from argparse import ArgumentParser
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--data',type=Path,default=Path('data'))
    parser.add_argument('--verified',type=Path,nargs='*',default=[])
    parser.add_argument('--limit',type=int)
    args=parser.parse_args()
    private_config.load()
    posts={post['url']:post['text'] for source in args.verified for post in read(source)}
    print(process(args.data.resolve(),posts,limit=args.limit))
