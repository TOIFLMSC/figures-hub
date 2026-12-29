"""Personal purchase lifecycle and shared idempotent favorite mutations."""
import families
import comparisons
from domain import now

STATUSES={'want':'К покупке','ordered':'Заказана','owned':'В коллекции'}


def setup(c):
    c.execute("""CREATE TABLE IF NOT EXISTS collection_items(
        family TEXT PRIMARY KEY,status TEXT NOT NULL CHECK(status IN ('want','ordered','owned')),
        edition TEXT DEFAULT '',created TEXT NOT NULL,updated TEXT NOT NULL)""")


def family_key(c,key,*,edition=False):
    row=c.execute('SELECT family FROM family_members WHERE edition=?',(key,)).fetchone() if edition else None
    family=families.resolve(c,row['family'] if row else key)
    if not c.execute('SELECT 1 FROM family_members WHERE family=?',(family,)).fetchone():
        raise LookupError('Фигурка не найдена.')
    return family


def _rows(c,family):
    return [dict(row) for row in c.execute('SELECT * FROM collection_items') if families.resolve(c,row['family'])==family]


def _best(rows):
    return max(rows,key=lambda row:(list(STATUSES).index(row['status']),row['updated'])) if rows else None


def report(c):
    groups={}
    for row in c.execute('SELECT * FROM collection_items'):
        family=families.resolve(c,row['family'])
        groups.setdefault(family,[]).append(dict(row))
    return {k:{**_best(v),'family':k} for k,v in groups.items()}


def set_status(c,key,status,edition=''):
    family=family_key(c,key)
    rows=_rows(c,family)
    previous=_best(rows)
    if status=='remove':
        c.executemany('DELETE FROM collection_items WHERE family=?',[(r['family'],) for r in rows])
        return None
    if status not in (*STATUSES,'add'):
        raise ValueError('Недопустимый статус коллекции.')
    if edition and not c.execute('SELECT 1 FROM family_members WHERE family=? AND edition=?',(family,edition)).fetchone():
        raise ValueError('Выбранная комплектация не принадлежит фигурке.')
    target=previous['status'] if status=='add' and previous else 'want' if status=='add' else status
    selected=previous.get('edition','') if previous else ''
    if edition and (not previous or status!='add' or not selected):
        selected=edition
    if previous and previous['status']==target and selected==previous.get('edition','') and previous['family']==family and len(rows)==1:
        return previous
    c.executemany('DELETE FROM collection_items WHERE family=?',[(r['family'],) for r in rows])
    created=previous['created'] if previous else now()
    c.execute('INSERT INTO collection_items VALUES(?,?,?,?,?)',(family,target,selected,created,now()))
    return dict(family=family,status=target,edition=selected,created=created,updated=now())


def favorite(c,key,desired=None,*,enqueue=True,edition=False):
    family=family_key(c,key,edition=edition)
    members=[r[0] for r in c.execute('SELECT edition FROM family_members WHERE family=? ORDER BY edition',(family,))]
    favored=[k for k in members if c.execute('SELECT favorite FROM editions WHERE key=?',(k,)).fetchone()[0]]
    target=not bool(favored) if desired is None else bool(desired)
    if target==bool(favored):
        return target
    if target:
        edition=key if key in members else members[0]
        c.execute('UPDATE editions SET favorite=1 WHERE key=?',(edition,))
        if enqueue:comparisons.enqueue(c,edition)
    else:
        import reposts
        reposts.deactivate(c,members)
        for edition in favored:
            c.execute('UPDATE editions SET favorite=0 WHERE key=?',(edition,))
            if enqueue:comparisons.cancel(c,edition)
    return target


def move_selected(c,source,target,editions):
    if source==target:return
    selected=[row for row in _rows(c,source) if row['edition'] in editions]
    if not selected:return
    combined=selected+_rows(c,target)
    best=_best(combined)
    c.executemany('DELETE FROM collection_items WHERE family=?',[(row['family'],) for row in combined])
    c.execute('INSERT INTO collection_items VALUES(?,?,?,?,?)',(target,best['status'],best['edition'],best['created'],now()))
