"""Scheduling only. Never use priority as evidence, permission or a model feature."""
import json


def ranks(c):
    """A family shares its highest priority, including separately sold options."""
    import reposts
    result={r[0]:2 for r in c.execute("""SELECT DISTINCT l.edition FROM matches m
        JOIN listings l ON m.lot=l.lot JOIN records r ON r.id=m.interest AND r.kind='interests'
        WHERE coalesce(json_extract(r.value,'$.paused'),0)=0""")}
    result.update({r[0]:1 for r in c.execute('SELECT key FROM editions WHERE favorite=1')})
    result.update(dict.fromkeys(reposts.priority_keys(c),0))
    families={}
    members=c.execute('SELECT edition,family FROM family_members').fetchall()
    for edition,family in members:
        if edition in result:
            families[family]=min(families.get(family,3),result[edition])
    for edition,family in members:
        if family in families:result[edition]=families[family]
    return result


def rank(priorities,keys):
    if isinstance(keys,str):return priorities.get(keys,3)
    return min((priorities.get(key,3) for key in keys or ()),default=3)


def sql_order(c):
    # Empty polls should not scan the library. Register again for each selection.
    priorities=None
    def priority(key):
        nonlocal priorities
        if priorities is None:priorities=ranks(c)
        return priorities.get(key,3)
    c.create_function('fh_priority',1,priority,deterministic=True)


def url_ranks(c,priorities,targets=None):
    """Pre-catalogue tasks know the original URL, sometimes no edition yet."""
    import reposts
    urls=dict.fromkeys((url.lower() for url in reposts.priority_urls(c)),0)
    if priorities:
        query="SELECT edition,json_extract(value,'$.url') FROM listings"
        args=()
        if targets is not None:
            query+=" WHERE json_extract(value,'$.url') COLLATE NOCASE IN (SELECT value FROM json_each(?))"
            args=(json.dumps(list(targets)),)
        for key,url in c.execute(query,args):
            if url and key in priorities:
                url=url.lower()
                urls[url]=min(urls.get(url,3),priorities[key])
    return urls


def review_rank(priorities,urls,row):
    result=3
    for item in row.get('items') or [row.get('item',row)]:
        result=min(result,rank(priorities,item.get('key')),urls.get((item.get('url') or '').lower(),3))
    return result


def review_ranks(c,priorities=None,rows=None):
    if rows is None:
        rows=[dict(json.loads(value),id=number) for number,value in c.execute(
            "SELECT id,value FROM records WHERE kind='nsfw_reviews' AND json_extract(value,'$.state')='pending'")]
    if not rows:return {}
    if priorities is None:priorities=ranks(c)
    targets={item['url'] for row in rows for item in row.get('items') or [row.get('item',row)] if item.get('url')}
    urls=url_ranks(c,priorities,targets)
    return {row['id']:review_rank(priorities,urls,row) for row in rows}


def job_order(c,jobs):
    """Only rank runnable work. Keep FIFO and live-before-history within a tier."""
    if len(jobs)<2:return jobs
    targets={p['url'] for j in jobs for p in j.get('posts') or ()}
    urls=url_ranks(c,ranks(c),targets) if targets else {}
    def order(job):
        priority=0 if job.get('repost') else 2 if job.get('kind')=='interests' else 3
        for post in job.get('posts') or ():
            priority=min(priority,urls.get(post['url'].lower(),3),2 if post.get('targets') else 3)
        return priority,bool(job.get('historical'))
    return sorted(jobs,key=order)
