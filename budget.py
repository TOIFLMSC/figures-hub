"""Charge each CLI attempt before launch, including timeouts and invalid responses."""
import json
import os
from time import monotonic
from domain import now
import storage as s
import codex_bridge as ai
import schedule


def daily_cap(c):
    limits=[v for v in (caps()[0],schedule.read(c)['daily_limit']) if v is not None]
    return min(limits) if limits else None


def caps():
    def cap(key):
        value=os.getenv(key,"unlimited")
        return None if value.lower()=="unlimited" else int(value)
    return cap("TIRAZH_CALLS_PER_DAY"),cap("FIGURES_HUB_CALL_CAP")


def ensure(c):
    c.execute("""CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, created TEXT,
              label TEXT, kind TEXT, job INT, model TEXT, state TEXT, seconds REAL, usage TEXT, effort TEXT)""")
    if "effort" not in {r[1] for r in c.execute("PRAGMA table_info(calls)")}:
        c.execute("ALTER TABLE calls ADD COLUMN effort TEXT")


def report(c):
    ensure(c)
    rows=[dict(r) for r in c.execute("SELECT * FROM calls ORDER BY id DESC")]
    sums={}
    days={}
    models={}
    for row in rows:
        row['usage']=json.loads(row['usage']) if row['usage'] else None
        day=days.setdefault(row['created'][:10],dict(date=row['created'][:10],count=0,withoutUsage=0,usage={},states={},models={}))
        key=(row['model'],row.get('effort'))
        model=models.setdefault(key,dict(model=key[0],effort=key[1],count=0,withoutUsage=0,usage={}))
        daily_model=day['models'].setdefault(key,dict(model=key[0],effort=key[1],count=0,withoutUsage=0,usage={}))
        model['count']+=1
        daily_model['count']+=1
        day['count']+=1
        day['states'][row['state']]=day['states'].get(row['state'],0)+1
        if not row['usage']:
            day['withoutUsage']+=1
            model['withoutUsage']+=1
            daily_model['withoutUsage']+=1
        for k,v in (row['usage'] or {}).items():
            sums[k]=sums.get(k,0)+v
            day['usage'][k]=day['usage'].get(k,0)+v
            model['usage'][k]=model['usage'].get(k,0)+v
            daily_model['usage'][k]=daily_model['usage'].get(k,0)+v
    for day in days.values():
        day['models']=list(day['models'].values())
    today=now()[:10]
    recorded=days.get(today,{}).get('count',0)
    charged=max(recorded,s.meta(c,'calls:'+today,0))
    return dict(count=len(rows),cap=caps()[1],dayLimit=daily_cap(c),usage=sums,
                dailyCharged=charged,dailyRecorded=recorded,unloggedToday=charged-recorded,
                withoutUsage=sum(not r['usage'] for r in rows),calls=rows[:100],
                today=today,days=sorted(days.values(),key=lambda d:d['date']),models=list(models.values()))


def invoke(path,job,task,payload,thread=None,*,model=None,effort=None):
    selected_model,selected_effort=ai.profile(task)
    selected_model=model or selected_model
    selected_effort=effort or selected_effort
    with s.db(path) as c:
        ensure(c)
        day="calls:"+now()[:10]
        used=max(s.meta(c,day,0),c.execute('SELECT count(*) FROM calls WHERE substr(created,1,10)=?',(day.removeprefix('calls:'),)).fetchone()[0])
        daily,limit=daily_cap(c),caps()[1]
        if daily is not None and used>=daily:
            raise RuntimeError("Исчерпан дневной лимит вызовов Codex.")
        if limit is not None and c.execute("SELECT count(*) FROM calls").fetchone()[0]>=limit:
            raise RuntimeError("Исчерпан общий лимит вызовов Codex.")
        s.remember(c,day,used+1)
        call=c.execute("INSERT INTO calls(created,label,kind,job,model,state,effort) VALUES (?,?,?,?,?,?,?)",
            (now(),job['label'],task,job.get('id'),selected_model,'В работе',selected_effort)).lastrowid
    started=monotonic()
    state='Ошибка'
    usage=None
    try:
        response=ai.run(task,payload,thread,model=selected_model,effort=selected_effort) if model or effort else ai.run(task,payload,thread)
        usage=response.get("usage")
        state='Готово'
        return response
    except RuntimeError as e:
        usage=getattr(e,'usage',None)
        raise
    finally:
        with s.db(path) as c:
            c.execute("UPDATE calls SET state=?,seconds=?,usage=? WHERE id=?",
                      (state,round(monotonic()-started,2),s.dump(usage),call))


def remaining(c):
    daily,limit=daily_cap(c),caps()[1]
    if daily is None and limit is None:
        return float('inf')
    ensure(c)
    day=now()[:10]
    limits=[]
    if limit is not None:
        limits.append(limit-c.execute('SELECT count(*) FROM calls').fetchone()[0])
    if daily is not None:
        used=max(s.meta(c,'calls:'+day,0),c.execute('SELECT count(*) FROM calls WHERE substr(created,1,10)=?',(day,)).fetchone()[0])
        limits.append(daily-used)
    return max(0,min(limits)) if limits else float('inf')

