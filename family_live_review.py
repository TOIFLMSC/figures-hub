"""Persistent family-level decisions for a frozen shared-gallery review."""
import json
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse

import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import storage
from domain import now


PAGE = 'shared-gallery-family-live.html'
DECISIONS = {'adult', 'excluded', 'split', 'uncertain'}


def frozen_family_plan(connection):
    stored=connection.execute('SELECT signature,plan_json FROM family_review_plan').fetchone()
    plan=json.loads(stored['plan_json'])
    if stored['signature']!=pilot.pilot_signature(plan):raise ValueError('Frozen family review was modified')
    rows=list(plan['rows'])
    for stored in connection.execute('SELECT signature,plan_json FROM family_review_followups ORDER BY rowid'):
        followup=json.loads(stored['plan_json'])
        if stored['signature']!=pilot.pilot_signature(followup):raise ValueError('Frozen family follow-up was modified')
        rows.extend(followup['rows'])
    if len({row['id'] for row in rows})!=len(rows) or [row['number'] for row in rows]!=list(range(1,len(rows)+1)):
        raise ValueError('Family review numbering or identities changed')
    return dict(plan,rows=rows)


class FamilyReview:
    @staticmethod
    def available(audit):
        if (Path(audit.folder)/'shared-gallery-family-results.json').is_file():
            return True
        with audit.connect() as connection:
            return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_review_plan'").fetchone()
                        and connection.execute('SELECT 1 FROM family_review_plan').fetchone())

    def __init__(self, audit):
        self.audit = audit
        self.folder = Path(audit.folder)
        with audit.lock, audit.connect() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS family_review_plan (signature TEXT PRIMARY KEY, plan_json TEXT NOT NULL)')
            connection.execute('''CREATE TABLE IF NOT EXISTS family_review_answers (
                case_id TEXT PRIMARY KEY, decision TEXT NOT NULL, note TEXT NOT NULL, updated TEXT NOT NULL)''')
            connection.execute('CREATE TABLE IF NOT EXISTS family_review_followups (signature TEXT PRIMARY KEY, plan_json TEXT NOT NULL)')
            stored = connection.execute('SELECT signature,plan_json FROM family_review_plan').fetchone()
            if not stored:
                report = json.loads((self.folder / 'shared-gallery-family-results.json').read_text('utf-8'))
                rows = [row for row in report['rows'] if row['needs_review']]
                self.plan = dict(created=report['created'], dataset_captured=report['dataset_captured'],
                                 rows=[dict(row, number=i) for i, row in enumerate(rows, 1)])
                if len(rows) != report['summary']['needs_review'] or len({row['id'] for row in rows}) != len(rows):
                    raise ValueError('Incomplete or duplicated family review')
                connection.execute('INSERT INTO family_review_plan VALUES (?,?)',
                                   (pilot.pilot_signature(self.plan), json.dumps(self.plan,ensure_ascii=False)))
            self.plan=frozen_family_plan(connection)
        self.cases = {row['id']: row for row in self.plan['rows']}

    def append_followup(self, report, verified_ids):
        """Freeze unseen families from a verified new model report without reopening old answers."""
        self.refresh()
        rows=[row for row in report['rows'] if row['needs_review'] and row['id'] in verified_ids and row['id'] not in self.cases]
        if not rows:return 0
        if len({row['id'] for row in rows})!=len(rows):raise ValueError('Duplicate family in follow-up')
        with self.audit.lock, self.audit.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            existing=frozen_family_plan(connection)
            if {row['id'] for row in existing['rows']}!=set(self.cases):raise ValueError('Family review changed during follow-up preparation')
            added=[dict(row,number=len(existing['rows'])+i) for i,row in enumerate(rows,1)]
            followup=dict(created=report['created'],dataset_captured=report['dataset_captured'],rows=added)
            connection.execute('INSERT INTO family_review_followups VALUES (?,?)',
                               (pilot.pilot_signature(followup),json.dumps(followup,ensure_ascii=False)))
        self.plan=dict(self.plan,rows=[*self.plan['rows'],*added]);self.cases={row['id']:row for row in self.plan['rows']}
        return len(added)

    def refresh(self):
        """Read follow-ups appended by the catalogue worker while the page is open."""
        with self.audit.lock, self.audit.connect() as connection:
            count=connection.execute('SELECT count(*) FROM family_review_followups').fetchone()[0]
            if getattr(self,'followup_count',None)!=count:
                self.plan=frozen_family_plan(connection)
                self.cases={row['id']:row for row in self.plan['rows']}
                self.followup_count=count

    def state(self):
        with self.audit.connect() as connection:
            return {row['case_id']: dict(decision=row['decision'], note=row['note'], updated=row['updated'],
                                        status='applied' if row['decision'] in ('adult','excluded') else 'review',
                                        detail='Ответ по семейству сохранён для сверки.')
                    for row in connection.execute('SELECT * FROM family_review_answers')}

    def submit(self, answers):
        self.refresh()
        if not isinstance(answers, dict) or any(case_id not in self.cases for case_id in answers):
            raise ValueError('Неизвестное семейство')
        with self.audit.lock, self.audit.connect() as connection:
            for case_id, answer in answers.items():
                if (not isinstance(answer, dict) or not isinstance(answer.get('decision'),str) or
                        answer['decision'] not in DECISIONS or not isinstance(answer.get('note',''),str)):
                    raise ValueError('Неверное решение по семейству')
                decision, note = answer['decision'], answer.get('note','')
                existing = connection.execute('SELECT decision,note FROM family_review_answers WHERE case_id=?',(case_id,)).fetchone()
                if existing and (existing['decision'],existing['note']) != (decision,note):
                    raise ValueError('Ответ уже сохранён')
                connection.execute('INSERT OR IGNORE INTO family_review_answers VALUES (?,?,?,?)',(case_id,decision,note,now()))
        state = self.state()
        return {case_id:state[case_id] for case_id in answers}

    def specs(self,rows):
        return self.render_specs(rows,len(self.cases),self.folder)

    def priorities(self):
        database=self.folder/'personal.sqlite'
        if not database.is_file():return {}
        with storage.db(database,read_only=True) as c:
            priorities=queue.ReviewPriorities(c)
            return {cid:priorities.family(row) for cid,row in self.cases.items()}

    @staticmethod
    def render_specs(rows,total,folder=None,*,blind_ids=None):
        cases = []
        if blind_ids is None:
            blind_ids = set()
            if folder is not None and (Path(folder)/'personal.sqlite').is_file():
                import calibrated_review
                with storage.db(Path(folder)/'personal.sqlite',read_only=True) as c:
                    blind_ids = calibrated_review.family_controls(c)
        labels = {'adult':'Взрослая категория','excluded':'Обычная категория','uncertain':'Нужна дополнительная проверка',
                  'pending':'Ожидает классификации'}
        for row in rows:
            blind = row.get('blind_control') or row['id'] in blind_ids
            if blind:
                reason='Контрольная выборка по общей галерее.'
            elif row.get('scope')=='existing-family':
                reason='Проверь категорию по общей галерее всех продавцов.'
            elif row['previous']=='pending' and row['decision']=='uncertain':
                reason='Модели не дали уверенного ответа. Выбери категорию для всего семейства.'
            elif row['previous']=='pending':
                reason='Контрольная выборка по общей галерее.'
            else:
                reason=('Модели расходятся.' if row['method'] in ('mixed','needs-review') else 'Прогноз отличается от сохранённой категории.')
            spec = dict(id=row['id'],kind='nsfw',reason=reason,warnings=[])
            title = queue.esc(row.get('title',''))
            package=(f'Пакет {row["pilot_group"]} · Карточка {row["pilot_position"]} из {row["pilot_total"]}<br>'
                     if row.get('pilot_group') else '')
            detail = ''
            if not blind:
                predicted=row.get('actual_decision',row['decision'])
                previous='Взрослая версия отмечена при разборе объявления' if row.get('provisional_adult') else labels[row['previous']]
                detail = f'Ранее: {previous}. Новый прогноз: {labels[predicted]}. '
            banner = (f'<div class="pilot-proposal"><strong>Семейство {row["number"]} из {total} · '
                      f'{row["variants"]} комплектаций</strong><br>{package}{title}<br>'
                      f'{detail}Оцени все комплектации вместе.</div>')
            html=queue.distinct_galleries(row['card_html'],folder) if folder is not None else row['card_html']
            spec['html'] = queue.section(spec,[html]).replace(
                '<div class="cards">',banner+'<div class="cards">',1).replace(
                '</select>','<option value="split">Неверное объединение фигурок</option></select>',1)
            cases.append(spec)
        return cases

    def render(self, port):
        self.refresh()
        cases=self.specs(self.plan['rows'])
        priorities=self.priorities()
        for case in cases:case['display_priority']=priorities.get(case['id'],3)
        path = self.folder / PAGE
        queue.assemble(path,dict(cases=cases),self.audit.token,port,set(),api_namespace='family')
        html = path.read_text('utf-8').replace('Сверка совпадений и интересов','Сверка семейств',1)
        html = html.replace(' · применено ${applied}',' · проверено ${applied}')
        html = html.replace('</p></header>','</p><p class="review-links"><a href="nsfw-retrained-audit.html">Контрольный пилот моделей ↗</a></p></header>',1)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(html,'utf-8')
        temporary.replace(path)


def add_routes(app, review):
    @app.get('/'+PAGE)
    def family_page():
        return FileResponse(review.folder/PAGE,media_type='text/html')

    @app.get('/api/family/state')
    def family_state():
        return review.state()

    @app.get('/api/family/queue')
    def family_queue(offset:int=0):
        review.refresh()
        return dict(cases=review.specs(review.plan['rows'][max(0,offset):]),priorities=review.priorities(),
                    archived=[],replacements={})

    @app.post('/api/family/decisions')
    def family_decisions(data:dict,ack:bool=False):
        try:
            return review.submit(data)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
