"""Charge each CLI attempt before launch, including timeouts and invalid responses."""
import json
import os
from time import monotonic
from domain import now
import storage as s
import codex_bridge as ai
import schedule


def daily_cap(c):
    return min(caps()[0],schedule.read(c)['daily_limit'])


def caps():
    return int(os.getenv("TIRAZH_CALLS_PER_DAY","12")),int(os.getenv("FIGURES_HUB_CALL_CAP","25"))


def ensure(c):
    c.execute("""CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, created TEXT,
              label TEXT, kind TEXT, job INT, model TEXT, state TEXT, seconds REAL, usage TEXT)""")


def report(c):
    ensure(c)
    rows=[dict(r) for r in c.execute("SELECT * FROM calls ORDER BY id DESC")]
    sums={}
    for row in rows:
        row['usage']=json.loads(row['usage']) if row['usage'] else None
        for k,v in (row['usage'] or {}).items():
            sums[k]=sums.get(k,0)+v
    today=now()[:10]
    recorded=sum(row['created'][:10]==today for row in rows)
    charged=max(recorded,s.meta(c,'calls:'+today,0))
    return dict(count=len(rows),cap=caps()[1],dayLimit=daily_cap(c),usage=sums,
                dailyCharged=charged,dailyRecorded=recorded,unloggedToday=charged-recorded,
                withoutUsage=sum(not r['usage'] for r in rows),calls=rows[:100])


def invoke(path,job,task,payload,thread=None):
    with s.db(path) as c:
        ensure(c)
        day="calls:"+now()[:10]
        used=report(c)['dailyCharged']
        daily,limit=daily_cap(c),caps()[1]
        if used>=daily:
            raise RuntimeError("Исчерпан дневной лимит вызовов Codex.")
        if c.execute("SELECT count(*) FROM calls").fetchone()[0]>=limit:
            raise RuntimeError("Исчерпан общий лимит вызовов Codex.")
        s.remember(c,day,used+1)
        call=c.execute("INSERT INTO calls(created,label,kind,job,model,state) VALUES (?,?,?,?,?,?)",
            (now(),job['label'],task,job.get('id'),'gpt-6.3-astra','В работе')).lastrowid
    started=monotonic()
    state='Ошибка'
    usage=None
    try:
        response=ai.run(task,payload,thread)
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
    stats=report(c)
    return max(0,min(stats['cap']-stats['count'],stats['dayLimit']-stats['dailyCharged']))

