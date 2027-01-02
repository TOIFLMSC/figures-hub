"""Local-only, durable owner review of a fixed catalogue snapshot."""
from argparse import ArgumentParser
from collections import defaultdict
from contextlib import asynccontextmanager, closing
from itertools import combinations
from pathlib import Path
from threading import Event, RLock, Thread
from time import monotonic
import json
import logging
import secrets
import sqlite3

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
import uvicorn

import albums
import category_recheck
from domain import now
import historical_photos
import identity_merge
import duplicate_review_learning as learning
import duplicate_review_pilot as pilot
import duplicate_review_queue as queue
import nsfw_policy
import nsfw_shadow
import photo_clarification
import pilot_answers
import storage


CHOICES = {'same', 'variants', 'distinct', 'uncertain', 'choice'}
STALE_PHOTOS = 'Состав публикации или привязка фото изменились после сохранения ответа. Нужна повторная сверка.'
log = logging.getLogger(__name__)
SCHEMA = '''CREATE TABLE IF NOT EXISTS duplicate_review_answers(
    case_id TEXT PRIMARY KEY, keys_json TEXT NOT NULL, decision TEXT NOT NULL,
    note TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL, updated TEXT NOT NULL)'''


def shadow_summary(predictions, choice):
    """Historical benchmarks can contain many versions of the same classifier."""
    if not predictions:return ''
    text=[p for p in predictions if p['model'].startswith('text-')]
    visual=[p for p in predictions if not p['model'].startswith('text-')]
    def count(rows):
        return f"{sum(p['prediction']==choice for p in rows)} из {len(rows)}"
    parts=[]
    if text:parts.append('по тексту совпало '+count(text))
    parts.append('с учётом фото совпало '+count(visual) if visual else 'прогнозов по фото нет')
    return ' Сравнение с прошлыми версиями моделей — '+', '.join(parts)+'.'


class Review:
    def __init__(self, database, manifest):
        self.database = database
        self.lock=RLock()
        self.wake=Event()
        self.benchmark_lock=RLock()
        self.benchmark_cache=None
        self.benchmark_updated=0
        self.benchmark_running=False
        self.history_warnings=None
        self.history_lock=RLock()
        self.history_observer=None
        self.history_version=None
        self.control_cache=None
        self.photo_manifest=None
        self.replace_manifest(manifest)
        with storage.db(database) as c:
            c.execute(SCHEMA)
            learning.setup(c)
            nsfw_shadow.setup(c)

    def replace_manifest(self, manifest):
        with self.lock:
            self.manifest=manifest
            self.specs={case['id']:case for case in manifest['cases']}
            self.cases={case['id']:sorted(set(case.get('keys',[]))) for case in manifest['cases']}
            self.pairs=defaultdict(set)
            for case_id,keys in self.cases.items():
                for pair in combinations(keys,2):self.pairs[pair].add(case_id)

    def _refresh_benchmark(self,specs):
        try:
            with self.read_only() as c:
                result=nsfw_shadow.stats(c,specs)
            with self.benchmark_lock:
                self.benchmark_cache=result
        except Exception:
            log.exception('Could not refresh review model statistics')
        finally:
            with self.benchmark_lock:
                self.benchmark_updated=monotonic()
                self.benchmark_running=False

    def _cached_benchmark(self,specs):
        with self.benchmark_lock:
            if not self.benchmark_running and (self.benchmark_updated==0 or monotonic()-self.benchmark_updated>=60):
                self.benchmark_running=True
                Thread(target=self._refresh_benchmark,args=(specs,),daemon=True).start()
            return self.benchmark_cache

    def additions(self,offset,*,background_metrics=False):
        # Polling and slow model statistics must not hold the owner's decision lock.
        with self.lock:
            manifest=self.manifest
            specs=tuple(self.specs.values())
        with self.read_only() as c:
            c.execute('BEGIN')
            warnings=self.refresh_history(c)
            benchmark=self._cached_benchmark(specs) if background_metrics else nsfw_shadow.stats(c,specs)
            index=self.questions(c,manifest,warnings=warnings)
            deferred=queue.unavailable_questions(index)
            # Ordinary categories can use the manifest directly, without a nightly card.
            available={cid for cid,q in index.questions.items() if q['state']=='open'}
            saved={cid for cid,q in index.questions.items() if q['state'] in ('waiting','answered','applied')}
            cards=[index.cards.get(spec['id'],spec) for spec in manifest['cases'][offset:]
                   if spec['id'] in available]
            return dict(cases=queue.live_offer_rows(c,cards),
                        priorities={cid:q['priority'] for cid,q in index.questions.items()},
                        total=len(available | saved),archived=sorted(index.archived | deferred),
                        deferred=sorted(deferred),
                        replacements={spec['supersedes']:spec['id'] for spec in specs if spec.get('supersedes')},learning=learning.load(c).stats(),nsfw_benchmark=benchmark)

    def questions(self, c, manifest, *, warnings=None, photo_case=None):
        import review_questions
        folder=Path(self.database).resolve().parent
        family_reserved=set()
        if (folder/'nsfw-retrained-audit.sqlite').is_file():
            from nightly_family_forecasts import reserved_family_reviews
            family_reserved=reserved_family_reviews(folder)[1]
        return review_questions.build(c,manifest,family_reserved=family_reserved,warnings=warnings,
                                      photo_case=photo_case)

    def live_questions(self, known):
        """Refresh ordinary and control cards using their evidence, independent of page offsets."""
        with self.lock:
            manifest=self.manifest
        with self.read_only() as c:
            c.execute('BEGIN')
            index=self.questions(c,manifest,warnings=self.refresh_history(c))
            revisions={cid:q['revision'] for cid,q in index.questions.items() if q['state']=='open'}
            cards=[index.cards.get(spec['id'],spec) for spec in manifest['cases']
                   if spec['id'] in revisions and spec['id']+'#'+revisions[spec['id']] not in known]
            deferred=queue.unavailable_questions(index)
            return dict(cases=queue.live_offer_rows(c,cards),question_revisions=revisions,
                        priorities={cid:q['priority'] for cid,q in index.questions.items()},
                        controls=[cid for cid in revisions if index.questions[cid]['route']=='control'],
                        archived=sorted(index.archived | deferred),deferred=sorted(deferred),
                        replacements={s['supersedes']:s['id'] for s in manifest['cases'] if s.get('supersedes')})

    def live_controls(self,known,*,versioned=False):
        import unified_review
        audit=Path(self.database).resolve().with_name('nsfw-retrained-audit.sqlite')
        with self.lock:
            specs=self.specs
        cache = self.control_cache
        if cache is not None and versioned:
            return cache.select(specs, known)
        with self.read_only() as c, closing(sqlite3.connect(audit.as_uri()+'?mode=ro',uri=True)) as family:
            c.execute('BEGIN')
            return unified_review.live_controls(c,family,specs,known,versioned=versioned,
                                                warnings=self.refresh_history(c))

    def open_history(self):
        """SQLite data_version is comparable only on the same connection."""
        with self.history_lock:
            if self.history_observer is None:
                uri=Path(self.database).resolve().as_uri()+'?mode=ro'
                self.history_observer=sqlite3.connect(uri,uri=True,check_same_thread=False)

    def close_history(self):
        with self.history_lock:
            if self.history_observer is not None:
                self.history_observer.close()
                self.history_observer=None
                self.history_version=None
                self.history_warnings=None

    def refresh_history(self,c):
        with self.history_lock:
            if self.history_observer is None:
                return frozenset(historical_photos.warnings_by_url(c))
            observer=self.history_observer
            version=observer.execute('PRAGMA data_version').fetchone()[0]
            if self.history_version!=version:
                self.history_warnings=frozenset(historical_photos.warnings_by_url(observer))
                self.history_version=version
            return self.history_warnings

    def media_allowed(self,c,name):
        self.open_history()
        return photo_clarification.media_allowed(c,name,warnings=self.refresh_history(c))

    def state(self, c=None, case_ids=None):
        if c is None:
            with self.lock,self.read_only() as connection:
                return self.state(connection,case_ids)
        selected=self.cases if case_ids is None else case_ids
        if not selected:
            return {}
        restrict = '' if case_ids is None else ' AND a.case_id IN (SELECT value FROM json_each(?))'
        args = () if case_ids is None else (json.dumps(list(selected)),)
        result={r['case_id']: {k: r[k] for k in ('decision', 'note', 'status', 'detail', 'updated')}
                for r in c.execute('''SELECT a.* FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id
                    WHERE (d.kind IS NULL OR d.kind!='transitive' OR a.status='applied') ''' + restrict, args)
                if r['case_id'] in selected}
        for case_id in selected:
            spec=self.specs.get(case_id,{})
            if spec.get('kind')!='nsfw' or case_id in result:continue
            try:current=storage.get(c,nsfw_policy.REVIEW_KIND,spec['review_id'])
            except LookupError:current=None
            if current and current['state']=='pending' and queue.matches_category(c,current,spec):continue
            decision=current['state'] if current and current['state'] in ('adult','excluded') else 'uncertain'
            result[case_id]=dict(decision=decision,note=current.get('reason','') if current else '',status='applied',detail='Обработано в основном приложении или появились новые сведения.',updated=current.get('updated','') if current else '')
        return result

    def read_only(self):
        c=sqlite3.connect(Path(self.database).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
        c.row_factory=sqlite3.Row
        return closing(c)

    def submit_category(self,c,spec,choice,note,*,blind=False):
        try:current=storage.get(c,nsfw_policy.REVIEW_KIND,spec['review_id'])
        except LookupError:return None
        if not current or current['state']!='pending' or not queue.matches_category(c,current,spec):
            return None
        if choice=='uncertain':return 'review','Отмечено для дополнительной проверки.'
        if spec.get('media_revision'):
            _,_,revision=queue.category_media(c,current,Path(self.database).resolve().parent)
            if revision!=spec['media_revision']:return 'review','Фотографии обновились. Появится новая карточка для сверки.'
        c.execute('SAVEPOINT category_review')
        try:
            result=nsfw_policy.decide(c,spec['review_id'],choice,note)
        except ValueError as exc:
            c.execute('ROLLBACK TO category_review')
            return 'review',str(exc)
        finally:
            c.execute('RELEASE category_review')
        detail='Категория подтверждена.' if choice=='adult' else 'Исключено из категории.'
        if not blind:
            detail+=shadow_summary(result.get('shadow'),choice)
        return 'applied',detail

    def submit(self, decisions, acknowledge=False):
        with self.lock:
            return self._submit(decisions,acknowledge)

    def current_questions(self,c):
        _,_,latest=self._photo_manifest()
        return self.questions(c,latest),{spec['id']:spec for spec in latest['cases']}

    def _photo_manifest(self):
        # replace_report atomically replaces the file. Cache only parsed source
        # specs, never a permission, an answer, or a decision about a photograph.
        path=Path(self.database).resolve().with_name('duplicate-review-current.json')
        stamp=self._file_stamp(path)
        if stamp is None:
            return path,stamp,self.manifest
        cached=self.photo_manifest
        if not cached or cached[0]!=stamp:
            latest=json.loads(path.read_bytes())
            if stamp!=self._file_stamp(path):
                raise ValueError(photo_clarification.CHANGED)
            cached=(stamp,latest)
            self.photo_manifest=cached
        return path,stamp,cached[1]

    @staticmethod
    def _file_stamp(path):
        try:
            info=path.stat()
        except FileNotFoundError:
            return None
        return info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns,info.st_size

    def clarify_photos(self, payload):
        cid=payload.get('case_id') if isinstance(payload,dict) else None
        if not isinstance(cid,str):
            raise ValueError(photo_clarification.CHANGED)
        with self.lock:
            if cid not in self.cases:
                raise ValueError(photo_clarification.CHANGED)
            path,stamp,latest=self._photo_manifest()
            spec=next((s for s in latest['cases'] if s['id']==cid),None)
            if (not spec or spec.get('kind')=='nsfw' or sorted(spec.get('keys',[]))!=self.cases[cid]
                    or spec.get('identity_revision')!=self.specs[cid].get('identity_revision')):
                raise ValueError(photo_clarification.CHANGED)
            with storage.db(self.database) as c:
                index=self.questions(c,latest,photo_case=cid)
                self.check_control(c,index.questions[cid],None)
                reply=photo_clarification.save(c,index,payload)
                import photo_quality
                photo_quality.record(c,index.photos[cid],payload)
                if stamp!=self._file_stamp(path):
                    raise ValueError(photo_clarification.CHANGED)
                return dict(reply,affected_ids=sorted(index.affected_ids | {cid}))

    def check_control(self,c,question,groups):
        if question['kind']=='identity' and question.get('control_revision'):
            import batch_review
            if groups is None:groups,_=identity_merge.read_snapshot(self.database)
            keys=question['keys']
            if (not set(keys)<=groups.keys() or batch_review.identity_revision(groups,keys)!=question['control_revision']
                    or queue.current_identity_keys(c,groups,keys)!=set(keys)):
                raise ValueError('Состав контрольной выборки изменился. Обновите страницу.')
        return groups

    def check_question_revisions(self,c,decisions,archived):
        import review_questions
        # The journal wins over an obsolete page, including a lost acknowledgement.
        pending=decisions.keys()-review_questions.answers(c).keys()
        if not pending:return
        folder=Path(self.database).resolve().parent
        index,current=self.current_questions(c)
        groups=None
        for cid in pending:
            question=index.questions.get(cid,{})
            answer=decisions[cid]
            spec=self.specs[cid]
            if answer['decision']=='choice' and (not question.get('choice_revision')
                    or answer.get('question_revision')!=question['revision'] or len(decisions)!=1):
                raise ValueError('Предложения на выбор изменились. Обновите сверку.')
            legacy='question_revision' not in answer and 'manual_revision' not in answer
            if legacy and question.get('state')=='archived' and cid in archived:
                continue
            # Older direct callers may supply a comparison without any rendered HTML.
            direct=(legacy and question.get('state')=='recovery' and not question.get('step') and not spec.get('html')
                    and not current[cid].get('html') and current[cid].get('media_ready') is not False)
            if ((question.get('state')!='open' and not direct) or question['keys']!=self.cases[cid]
                    or (cid in index.photos and (question['step']!='comparison'
                                                 or answer.get('question_revision')!=question['revision']))
                    or (question['route']=='control' and 'question_revision' not in answer)
                    or ('question_revision' in answer and answer['question_revision']!=question['revision'])
                    or ('manual_revision' in answer and answer['manual_revision']!=index.manual_revisions.get(cid))):
                raise ValueError('Сверка изменилась. Обновите страницу и проверьте карточку ещё раз.')
            if any(spec.get(field)!=current[cid].get(field) for field in
                   ('identity_revision','review_id','review_key','cycle','evidence_revision','media_revision')):
                raise ValueError('Данные карточки изменились. Обновите страницу.')
            if question['kind']=='nsfw' and spec.get('media_revision'):
                row=storage.get(c,nsfw_policy.REVIEW_KIND,spec['review_id'])
                if queue.category_media(c,row,folder)[2]!=spec['media_revision']:
                    raise ValueError('Фотографии изменились. Обновите страницу.')
            groups=self.check_control(c,question,groups)
        return index

    def _submit(self, decisions, acknowledge=False):
        if not isinstance(decisions, dict) or len(decisions) > len(self.cases):
            raise ValueError('Неверный формат решений')
        prepared = []
        for case_id, answer in decisions.items():
            choices=({'adult','excluded','uncertain'} if self.specs.get(case_id,{}).get('kind')=='nsfw' else CHOICES)
            if case_id not in self.cases or not isinstance(answer, dict) or answer.get('decision') not in choices:
                raise ValueError('Неизвестное решение')
            note = answer.get('note', '')
            if not isinstance(note, str):
                raise ValueError('Неверный формат комментария')
            prepared.append((case_id, answer['decision'], note))

        with storage.db(self.database) as c:
            model=learning.load(c) if any(self.specs[case_id].get('kind')!='nsfw' for case_id,_,_ in prepared) else None
            priorities=queue.ReviewPriorities(c)
            archived=queue.archived_cases(c,[self.specs[case_id] for case_id,_,_ in prepared],priorities)
            from nightly_review import registry,reserved
            import manual_review
            manual=registry(c).get('manual_queue',{})
            if any(choice=='choice' for _,choice,_ in prepared):
                manifest_path=Path(self.database).resolve().with_name('duplicate-review-current.json')
                manifest_stamp=self._file_stamp(manifest_path)
            index=self.check_question_revisions(c,decisions,archived)
            if any(cid in manual or decisions[cid].get('manual_revision') for cid,_,_ in prepared):
                reserved_cases,reserved_reviews,_=reserved(c)
                folder=Path(self.database).resolve().parent
                if (folder/'nsfw-retrained-audit.sqlite').is_file():
                    from nightly_family_forecasts import reserved_family_reviews
                    reserved_reviews.update(reserved_family_reviews(folder)[1])
                latest=None
                for cid,_,_ in prepared:
                    if c.execute('SELECT 1 FROM duplicate_review_answers WHERE case_id=?',(cid,)).fetchone():continue
                    revision=decisions[cid].get('manual_revision')
                    if isinstance(revision,str) and revision.startswith('ordinary-'):
                        continue
                    if revision and (cid not in manual or cid in archived or cid in reserved_cases
                                     or revision!=manual_review.revision(manual[cid])):
                        raise ValueError('Сверка изменилась. Обновите страницу и проверьте карточку ещё раз.')
                    if manual.get(cid,{}).get('shared'):
                        if latest is None:
                            from nightly_review import read_json
                            latest={x['id']:x for x in read_json(folder/'duplicate-review-current.json')['cases']}
                        if (not revision or latest.get(cid)!=self.specs[cid] or cid in queue.archived_cases(c,[latest[cid]])
                                or cid not in manual_review.current(c,latest,reserved_cases,reserved_reviews)):
                            raise ValueError('Общая публикация или её связи изменились. Обновите сверку.')
                    if cid not in manual or cid in archived or cid in reserved_cases:continue
                    if (manual[cid].get('review_id') in reserved_reviews
                            or (manual[cid]['kind']=='identity' and cid not in manual_review.current(
                                c,self.specs,reserved_cases,reserved_reviews))
                            or not manual_review.recheck(c,folder,self.specs[cid],manual[cid])):
                        raise ValueError('Карточка изменилась или вошла в сверку семейства. Обновите страницу.')
            for case_id, choice, note in prepared:
                old = c.execute('SELECT * FROM duplicate_review_answers WHERE case_id=?', (case_id,)).fetchone()
                if old and old['status'] in ('waiting','review') and c.execute("SELECT 1 FROM duplicate_review_derived WHERE case_id=? AND kind='transitive'",(case_id,)).fetchone():
                    self.discard_transitive(c,case_id)
                    old=None
                if old and (old['decision'], old['note'], json.loads(old['keys_json'])) != (choice, note, self.cases[case_id]):
                    raise ValueError('Решение уже сохранено. Обновите страницу.')
                if old:
                    continue
                if case_id in archived:continue
                if self.specs[case_id].get('kind')=='nsfw':
                    blind=bool(index and index.questions[case_id]['route']=='control')
                    independent=bool(index and index.questions[case_id].get('independent_sample'))
                    result=self.submit_category(c,self.specs[case_id],choice,note,blind=blind)
                    if independent and choice!='uncertain' and (not result or result[0]!='applied'):
                        raise ValueError(result[1] if result else 'Сверка изменилась. Обновите страницу.')
                    if result is not None:
                        status,detail=result
                        updated=now()
                        c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',(case_id,'[]',choice,note,status,detail,updated))
                        if independent:
                            import category_sample
                            category_sample.record(c,case_id,choice,updated)
                    continue
                if choice=='choice':
                    import choice_review
                    choice_review.apply(c,self.cases[case_id],index.questions[case_id]['choice_revision'])
                    if manifest_stamp!=self._file_stamp(manifest_path):
                        raise ValueError(photo_clarification.CHANGED)
                    c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                              (case_id,json.dumps(self.cases[case_id]),choice,note,'applied',
                               'Одна карточка, отдельные варианты и цены продавцов.',now()))
                    continue
                learning.predict_before_answer(c,case_id,model)
                c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                          (case_id, json.dumps(self.cases[case_id]), choice, note, 'waiting', '', now()))
                if index and case_id in index.photos:
                    proof=photo_clarification.comparison_proof(self.specs[case_id], index.photos[case_id])
                    storage.remember(c,'review-photo-proof:'+case_id,proof)
                # Keep the case answer independently. A conflicting pair becomes a
                # veto for the automatic catalogue sweep until the owner resolves it.
                for left, right in combinations(self.cases[case_id], 2):
                    prior = c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',
                                      (left, right)).fetchone()
                    label = choice if not prior or prior[0] == choice else 'uncertain'
                    c.execute('INSERT OR REPLACE INTO duplicate_feedback VALUES(?,?,?,?,?)',
                              (left, right, label, note[:2000], now()))
        # The acknowledgement only needs answers already committed to SQLite.
        # Family application can be retried independently by the live worker.
        if acknowledge:
            self.wake.set()
            return self.state(case_ids=set(decisions))
        # A saved answer must survive a failure to update catalogue identities.
        self.retry()
        return self.state()

    def retry(self):
        try:
            with self.lock:
                with self.read_only() as c:
                    pending=c.execute("SELECT 1 FROM duplicate_review_answers WHERE status='waiting' LIMIT 1").fetchone()
                    saved_categories={row[0] for row in c.execute('''SELECT a.case_id FROM duplicate_review_answers a
                        LEFT JOIN duplicate_review_derived d USING(case_id)
                        WHERE a.status='review' AND a.decision='excluded' AND a.keys_json='[]'
                          AND d.case_id IS NULL AND (a.detail=? OR a.detail LIKE ?)''',
                        (category_recheck.BLOCKED, category_recheck.BLOCKED+' %'))}
                if pending:
                    with storage.db(self.database) as c:self.apply_waiting(c)
                if any(self.specs.get(cid,{}).get('kind')=='nsfw' for cid in saved_categories):
                    self.retry_categories()
        except Exception:
            log.exception('Catalogue review update failed; saved replies can be retried')

    def retry_categories(self):
        """Read reservations after the write lock. Keep superseded cycles for conflict checks."""
        import nightly_review
        with storage.db(self.database) as c:
            reserved_cases,reserved_reviews,_=nightly_review.reserved(c)
            folder=Path(self.database).resolve().parent
            if (folder/'nsfw-retrained-audit.sqlite').is_file():
                from nightly_family_forecasts import reserved_family_reviews
                family_cases,family_reviews=reserved_family_reviews(folder)
                reserved_cases.update(family_cases)
                reserved_reviews.update(family_reviews)
            path=folder/'duplicate-review-current.json'
            if path.is_file():
                latest=json.loads(path.read_text('utf-8'))['cases']
                if {spec['id']:spec for spec in latest}!=self.specs:
                    return
            category_recheck.retry(c,self.specs,reserved_reviews=reserved_reviews,reserved_cases=reserved_cases)

    def resolve_derived(self, proofs):
        """Record independently verified equivalent offers without fabricating owner labels."""
        with self.lock,storage.db(self.database) as c:
            archived=queue.archived_cases(c,self.specs.values())
            for case_id, evidence in proofs.items():
                spec=self.specs.get(case_id,{})
                keys=self.cases.get(case_id,[])
                if len(keys)!=2 or spec.get('warnings') or case_id in archived or not evidence:
                    raise ValueError('Случай требует ручной сверки: '+case_id)
                existing=c.execute('SELECT decision FROM duplicate_review_answers WHERE case_id=?',(case_id,)).fetchone()
                if existing:
                    if existing[0]!='same':raise ValueError('Есть противоречащее решение: '+case_id)
                    continue
                prior=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',keys).fetchone()
                if prior and prior[0]!='same':
                    raise ValueError('Есть противоречащее решение: '+case_id)
                self.save_derived(c,case_id,keys,evidence)
        self.retry()
        return self.state()

    def save_derived(self,c,case_id,keys,evidence,kind='verified',decision='same'):
        c.execute('INSERT INTO duplicate_review_derived(case_id,evidence,created,kind) VALUES(?,?,?,?)',(case_id,evidence,now(),kind))
        c.execute('INSERT INTO duplicate_review_answers VALUES(?,?,?,?,?,?,?)',
                  (case_id,json.dumps(keys),decision,evidence,'waiting','',now()))

    def apply_validated_pilot(self,proposals,*,report_id='',approved=False):
        """Apply the owner-approved pilot rules only to fully supported model families."""
        if approved is not True:raise ValueError('Нужно подтверждение результатов пилота владельцем.')
        applied=[];skipped={}
        with self.lock:
            with self.read_only() as c:pilot.require_frozen_pilot(c,report_id,proposals)
            while True:
                groups,_=identity_merge.read_snapshot(self.database)
                with self.read_only() as c:
                    plan=pilot.validated_proposals(c,proposals,self.specs.values(),groups)
                progress=False
                for component,batch in pilot.proposal_components(plan,groups):
                    affected=[g for g in groups.values() if g.family in component]
                    with storage.db(self.database) as c:
                        reason=self.apply_pilot_component(c,proposals,groups,affected,batch)
                    if reason:
                        skipped.update({row['case_id']:reason for row in batch})
                    else:
                        progress=True
                        for row in batch:
                            applied.append(row['case_id']);skipped.pop(row['case_id'],None)
                if not progress:break
        return dict(applied=applied,skipped=skipped)

    def apply_catalog_siblings(self,c,groups,article):
        """Preserve the full set of separate options sold by the same shop."""
        from nightly_review import reserved
        items=[d for group in groups.values() for d in group.offers if pilot.root(pilot.catalog_offer(d))==article]
        if not pilot.catalogue_siblings(items):raise ValueError('Комплектации каталога требуют сверки.')
        keys={d['key'] for d in items}
        affected=[groups[k] for k in keys]
        families={g.family for g in affected}
        if len(keys)!=len(items) or len(families)<2:return []
        if any(pilot.protected_model(c,g) or storage.meta(c,'owner-variant-label:'+g.key) for g in affected):
            raise ValueError('Есть другие предложения или ручное решение.')
        if any(len(g.offers)>1 for g in affected):
            import edition_checks
            sources=[d for g in affected for d in g.offers if d not in items]
            if len(sources)!=len(items) or len({d['url'] for d in sources})!=1 or len({d.get('source_fingerprint') for d in sources})!=1:
                raise ValueError('Не все позиции подтверждены одним объявлением.')
            for d in items:
                peers=[p for p in sources if p['key']==d['key']]
                if (len(peers)!=1 or not peers[0].get('source_fingerprint') or not pilot.social_source(peers[0])
                        or pilot.post_article(peers[0])!=article or d.get('shop_id')!=peers[0].get('shop_id')
                        or not d.get('scale') or d['scale']!=peers[0].get('scale')
                        or d.get('height_cm')!=peers[0].get('height_cm')
                        or not edition_checks.same_post_characters(d.get('character'),peers[0].get('character'))):
                    raise ValueError('Есть другое предложение или комплектация.')
        if any(storage.meta(c,'family-category-owner:'+family) or storage.meta(c,'owner-family-presentation:'+family)
               for family in families):raise ValueError('Семейство уже проверено владельцем.')
        if any(g.family in families and g.key not in keys for g in groups.values()) or not identity_merge.snapshot_unchanged(c,groups,affected):
            raise ValueError('Состав семейства изменился.')
        if len({(g.family,g.variant) for g in affected})!=len(keys):raise ValueError('Есть уже объединённые версии.')
        if any(not queue.valid_files(Path(self.database).parent,g.photos) for g in affected):
            raise ValueError('Нет фотографий одной из комплектаций.')
        active,_,pairs=reserved(c)
        archived=queue.archived_cases(c,self.specs.values())
        work=[]
        for left,right in combinations(sorted(keys),2):
            pair=(left,right)
            if pair in pairs:raise ValueError('Сравнение в открытом пакете.')
            feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',pair).fetchone()
            if feedback and feedback[0]!='variants':raise ValueError('Противоречие в комплектациях.')
            for cid in self.pairs[pair]-archived:
                if cid in active or self.cases[cid]!=list(pair):raise ValueError('Связанные сравнения требуют проверки.')
                answer=c.execute('SELECT decision,status FROM duplicate_review_answers WHERE case_id=?',(cid,)).fetchone()
                if not answer:work.append((cid,list(pair)))
                elif tuple(answer)!=('variants','applied'):raise ValueError('Сохранено другое решение.')
        if not work:return []
        identity_merge.merge(c,keys,preserve_variants=True)
        for cid,pair in work:
            self.save_derived(c,cid,pair,'Одна модель в каталоге магазина, разные явно указанные комплектации.', 'verified-catalogue','variants')
            c.execute("UPDATE duplicate_review_answers SET status='applied',detail='Проверены версии каталога.' WHERE case_id=?",(cid,))
        return [cid for cid,_ in work]

    def apply_explicit_set(self,c,source):
        """Join the complete set and its separately priced members from one post."""
        import shared_gallery_resolution as shared
        import nightly_review
        from verified_source_family_link import _complete_gallery
        from domain import digest
        reviews,related,_,inventory=shared.inventory(c)
        entries=inventory[source]
        items=[entry['item'] for entry in entries]
        keys={entry['edition'] for entry in entries}
        families={entry['family'] for entry in entries}
        coded=shared.coded_article_set(items)
        if len(entries)!=3 or len(keys)!=3 or len(families)!=3 or not (coded or shared.complete_character_set(items)):
            raise ValueError('Нужны две отдельные фигурки и их общий набор.')
        if not (coded or shared.verified_source_options(items)) or not all(d.get('photo_scope')=='shared' for d in items):
            raise ValueError('Состав набора не подтверждён.')
        # An article can establish identity before classification. Leave all category fields intact.
        unclassified=bool(coded and not related[source] and all(d.get('nsfw_status')=='' and not d.get('nsfw') for d in items))
        if coded:
            from verified_source_family_link import _source_owner
            if not unclassified or any(d.get('url')==source for row in reviews.values()
                    for d in [*row.get('items',[row['item']]),*row.get('non_sale_items',[])]):
                raise ValueError('Комплект уже участвует в сверке категории.')
            shops=storage.rows(c,'shops')
            if any(_source_owner(d,shops)!=d['shop_id'] or storage.source_quote(c,d)!=d or
                   d.get('source_disabled') or (d.get('source_photo_count') or 0)<5 for d in items):
                raise ValueError('Нужно проверить источник, цену или фотографии набора.')
        if any(not items[0].get(k) or len({d.get(k) for d in items})!=1
               for k in ('shop_id','maker','franchise','date','currency','status','source_fingerprint','nsfw_status')
               if k!='nsfw_status' or not unclassified):
            raise ValueError('Различаются сведения о публикации или категории.')
        if any(storage.meta(c,prefix+family) for family in families
               for prefix in ('family-category-owner:','owner-family-presentation:')) or storage.meta(c,'shared-gallery-owner:'+digest(source)):
            raise ValueError('Есть отдельное решение по семейству или галерее.')
        if any(entry['manual'] or storage.meta(c,'owner-variant-label:'+entry['edition']) for entry in entries):
            raise ValueError('Комплектация уже проверена вручную.')
        if any(row['edition'] not in keys for row in c.execute('SELECT edition,family FROM family_members') if row['family'] in families):
            raise ValueError('В семействе есть другие комплектации.')
        if any(json.loads(row['value'])['url']!=source for row in c.execute('SELECT edition,value FROM listings') if row['edition'] in keys):
            raise ValueError('Есть дополнительные предложения.')
        if any(row['state']=='pending' for row in reviews.values() if any(d['url']==source for d in row.get('items',[row['item']]))):
            raise ValueError('Есть незавершённая сверка категорий.')
        if any(d.get('identity_ambiguous') or d.get('source_superseded') or d.get('source_replaced')
               or not unclassified and d.get('nsfw_status') not in ('adult','excluded') for d in items):
            raise ValueError('Есть непроверенные сведения о предложении.')
        for item in items:
            key=nsfw_policy.identity(item)
            feedback=storage.meta(c,'nsfw:feedback:'+key,{})
            if (nsfw_policy.explicit_age_conflict(item) or feedback and feedback.get('decision')!=item['nsfw_status']
                    or any(storage.meta(c,prefix+key) for prefix in ('nsfw:conflict:','nsfw:veto:'))
                    or any(storage.meta(c,prefix+item['lot']) for prefix in
                           ('manual-edition:','owner-photo-scope:','photo-assignment:','owner-gallery-order:'))):
                raise ValueError('Есть отдельное решение по категории или галерее.')
        files=entries[0]['files']
        if len(files)<3 or any(set(entry['files'])!=set(files) or not _complete_gallery(self.database.parent,entry['item'],files)
                               for entry in entries):
            raise ValueError('Галерея набора неполная.')
        # Review records can precede shop and category enrichment. Require the
        # same commercial terms and the same original publication.
        by_identity={nsfw_policy.identity(d):d for d in items}
        if len(by_identity)!=len(items):raise ValueError('Неоднозначный состав набора.')
        for d in related[source]:
            listed=by_identity.get(nsfw_policy.identity(d),{})
            if (not listed or nsfw_policy.explicit_age_conflict(d)
                    or any(d.get(k)!=listed.get(k) for k in ('source_fingerprint','maker','character','franchise','scale','height_cm','price','deposit','currency','date','vendor','status','variant','source_photo_count'))
                    or d.get('nsfw_status') in ('adult','excluded') and d['nsfw_status']!=listed['nsfw_status']):
                raise ValueError('Есть другие сведения о составе объявления.')
        _,_,reserved=nightly_review.reserved(c)
        if any(pair in reserved for pair in combinations(sorted(keys),2)):
            raise ValueError('Сравнение входит в контрольный пакет.')
        bundle=next(e for e in entries if e['item'] is coded or pilot.explicit_figure_bundle(e['item']))
        def verify_result():
            _,new_related,_,new_inventory=shared.inventory(c)
            if shared.source_scope(c,source,new_inventory[source],new_related[source],{})!=('family-gallery',bundle['family']):
                raise ValueError('Галерея не подтверждена для объединённого набора.')
        return self._apply_partition(c,[[key] for key in sorted(keys)],bundle['family'],{},verify_result,
                                     'verified-set','В одном объявлении продаются две отдельные статуи и их общий набор.')

    def apply_source_separation(self,c,source):
        """Close comparisons between two complete product lines in one seller post."""
        import families
        import shared_gallery_resolution as shared
        from domain import digest
        from itertools import product
        from nightly_review import reserved

        _,related,_,inventory=shared.inventory(c)
        entries=inventory[source]
        by_family=defaultdict(list)
        for entry in entries:
            by_family[entry['family']].append(entry)
        if len(by_family)!=2 or related[source] or nsfw_shadow.source_items(c)[source]:
            raise ValueError('Состав публикации требует сверки.')
        owner=storage.meta(c,'shared-gallery-owner:'+digest(source),{})
        if owner or shared.source_scope(c,source,entries,[],{})!=('separate-models',None):
            raise ValueError('Раздельные модели не подтверждены.')
        keys={e['edition'] for e in entries}
        members={r['edition'] for r in c.execute('SELECT edition,family FROM family_members')
                 if r['family'] in by_family}
        items=[e['item'] for e in entries]
        if keys!=members or len(keys)!=len(entries) or len({e['variant'] for e in entries})!=len(entries):
            raise ValueError('Состав семейств изменился.')
        if any(json.loads(row['value'])['url']!=source or row['edition'] not in keys
               for row in c.execute('SELECT edition,value FROM listings')
               if row['edition'] in keys or json.loads(row['value'])['url']==source):
            raise ValueError('Есть дополнительные позиции или источники.')
        if any(storage.meta(c,prefix+family) for family in by_family
               for prefix in ('family-category-owner:','owner-family-presentation:')):
            raise ValueError('Семейство проверено владельцем.')
        for field in ('shop_id','maker','franchise','source_fingerprint'):
            if not items[0].get(field) or len({d.get(field) for d in items})!=1:
                raise ValueError('Не совпадают сведения о публикации.')
        article=pilot.post_article(items[0])
        if not article or any(pilot.post_article(d)!=article for d in items):
            raise ValueError('Не подтверждён общий артикул.')
        for entry in entries:
            d=entry['item']
            key=nsfw_policy.identity(d)
            if (entry['manual'] or d.get('source_superseded') or d.get('identity_ambiguous')
                    or not d.get('price') or not d.get('model_family') or not pilot.social_source(d)
                    or d.get('photo_scope')!='shared' or d.get('nsfw_status')
                    or nsfw_policy.explicit_age_conflict(d) or storage.meta(c,'nsfw:veto:'+key)
                    or storage.meta(c,'nsfw:conflict:'+key) or storage.meta(c,'nsfw:feedback:'+key)
                    or storage.meta(c,'photo-assignment:'+d['lot'])
                    or not entry['files'] or len(queue.valid_files(Path(self.database).parent,entry['files']))!=len(entry['files'])):
                raise ValueError('Есть защищённое или неполное предложение.')
        groups=[[entry['item'] for entry in group] for group in by_family.values()]
        if not all(len(group)>1 and shared.verified_source_options(group) for group in groups):
            raise ValueError('Не подтверждены все комплектации.')
        if not shared.bust_and_statues(*groups):
            raise ValueError('Не подтверждены отдельные бюсты и статуи.')
        active,_,pairs=reserved(c)
        archived=queue.archived_cases(c,self.specs.values())
        work=[]
        for left,right in product(*groups):
            pair=tuple(sorted((left['key'],right['key'])))
            cases=self.pairs[pair]-archived
            if len(cases)!=1 or pair in pairs:
                raise ValueError('Сравнение отсутствует или занято.')
            cid=next(iter(cases))
            if cid in active or self.cases[cid]!=list(pair):
                raise ValueError('Есть связанная сверка.')
            feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',pair).fetchone()
            answer=c.execute('SELECT decision,status FROM duplicate_review_answers WHERE case_id=?',(cid,)).fetchone()
            if (feedback and feedback[0]!='distinct') or (answer and tuple(answer)!=('distinct','applied')):
                raise ValueError('Сохранено другое решение.')
            if not answer:work.append((cid,list(pair)))
        if not work:return []
        ids=sorted(by_family)
        titles=[group[0]['model_family'] for group in groups]
        evidence=f'Разные модели в одном объявлении {source}, артикул {article}. '+ ' / '.join(titles)
        storage.remember(c,'verified-separated-families:'+digest(*ids),
                         dict(families=ids,source=source,fingerprint=items[0]['source_fingerprint'],evidence=evidence))
        for cid,pair in work:
            self.save_derived(c,cid,pair,evidence,'verified-source-separation','distinct')
            c.execute("UPDATE duplicate_review_answers SET status='applied',detail=? WHERE case_id=?",(evidence,cid))
        return [cid for cid,_ in work]

    def apply_repost(self,c,target,other):
        """Link a seller's repeat post only with a complete, matching reviewed gallery."""
        import family_category as category
        import verified_source_family_link as links
        from domain import digest
        from hashlib import sha256
        from itertools import permutations

        inventory=category._source_inventory(c)
        left,right=[category._current(c,family,inventory) for family in (target,other)]
        partition=pilot.repost_partition([item for item,_ in left],[item for item,_ in right])
        if not partition:raise ValueError('Различаются комплектации повторной публикации.')
        keys={key for pair in partition for key in pair}
        members=[r for r in c.execute('SELECT * FROM family_members WHERE family IN (?,?)',(target,other))]
        if {r['edition'] for r in members}!=keys or any(r['manual'] for r in members):
            raise ValueError('Изменился состав семейств.')
        if any(storage.meta(c,'owner-family-presentation:'+family) for family in (target,other)):
            raise ValueError('Есть ручное оформление модели.')
        owner=storage.meta(c,'family-category-owner:'+target,{})
        if (owner.get('source')!='family-review' or owner.get('category')!='adult' or owner.get('review_invalidated')
                or storage.meta(c,'family-category-owner:'+other)):
            raise ValueError('Требуется проверка существующих категорий.')
        proof=category._evidence(left)
        if any(owner.get(k)!=v for k,v in proof.items() if k!='text_input'):
            raise ValueError('Изменились условия прежней сверки.')
        if owner.get('text_input')!=proof['text_input']:
            # Legacy snapshots used the order of the displayed offers, not the lot order.
            texts=(nsfw_shadow.classifier_text(items) for items in permutations([item for item,_ in left]))
            if not any('text:'+sha256(text.encode('utf-8')).hexdigest()==owner.get('text_input') for text in texts):
                raise ValueError('Изменился текст подтверждённых предложений.')
        if owner.get('catalog_snapshot') and owner['catalog_snapshot']!=[row for _,row in left]:
            raise ValueError('Изменился состав подтверждённой модели.')
        folder=Path(self.database).parent
        shops=storage.rows(c,'shops')
        sources={item['url'] for item,_ in left+right}
        if any(len(inventory[1][url])!=3 for url in sources):
            raise ValueError('Изменилось число предложений в публикации.')
        for item,row in left+right:
            if (row['protected'] or row['assignment'] or item.get('identity_ambiguous')
                    or not category.approved_adult(c,item)
                    or links._source_owner(item,shops)!=item.get('shop_id')
                    or not links._complete_gallery(folder,item,row['files'])
                    or storage.meta(c,'owner-variant-label:'+item['key'])
                    or storage.meta(c,'owner-gallery-order:'+item['lot'])
                    or storage.meta(c,'shared-gallery-owner:'+digest(item['url']))):
                raise ValueError('Есть ограничения публикации или неполная галерея.')
        galleries=[{tuple(row['files']) for _,row in group} for group in (left,right)]
        if any(len(group)!=1 for group in galleries):
            raise ValueError('Галереи комплектаций различаются.')
        a,b=[next(iter(group)) for group in galleries]
        if len(a)<5 or not links.gallery_equivalent(folder,a,b):
            raise ValueError('Галереи совпадают не полностью.')
        snapshots={row['lot']:row for _,row in left+right}
        def preserve():
            current=category._current(c,target)
            if len(current)!=len(snapshots) or any(
                    row['lot'] not in snapshots or snapshots[row['lot']]!=dict(row,variant=snapshots[row['lot']]['variant'])
                    for _,row in current):
                raise ValueError('Изменились подтверждённые предложения.')
            storage.remember(c,'verified-repost-owner:'+digest(target,other),owner)
            training=owner.get('reviewed_training') or {k:owner[k] for k in proof}
            updated=dict(owner,reviewed_training=training,**category._evidence(current))
            storage.remember(c,'family-category-owner:'+target,updated)
            category.attach_confirmed_snapshot(c,target,[row for _,row in current])
        return self._apply_partition(c,partition,target,owner,preserve,'verified-repost',
                                     'Повторный пост продавца. Совпадают модель, все комплектации и галерея.')

    def apply_catalog_family(self,c,groups,article):
        """Apply one complete seller catalogue and its direct commercial post atomically."""
        import family_category
        from itertools import combinations
        site=[];post=[]
        for group in groups.values():
            for d in group.offers:
                if pilot.root(pilot.catalog_offer(d))==article:site.append(d)
                elif pilot.post_article(d)==article and pilot.social_source(d):post.append(d)
        partition=pilot.catalog_partition(site,post)
        if not partition:raise ValueError('Нет однозначного соответствия всех комплектаций.')
        keys={key for pair in partition for key in pair}
        affected=[groups[k] for k in keys]
        families={g.family for g in affected}
        if any(pilot.protected_model(c,g) for g in affected) or not identity_merge.snapshot_unchanged(c,groups,affected):
            raise ValueError('Изменился состав или есть ручные ограничения.')
        if any(g.key not in keys for g in groups.values() if g.family in families):
            raise ValueError('Есть другие комплектации в этих семействах.')
        if storage.meta(c,'owner-separated-catalog-parent:'+article):
            raise ValueError('Ранее подтверждено разделение.')
        target={groups[d['key']].family for d in post}
        if len(target)!=1:raise ValueError('Публикация содержит несколько семейств.')
        target=next(iter(target))
        owner=family_category.confirmed_owner(c,target)
        if not owner or any(storage.meta(c,'family-category-owner:'+f) for f in families-{target}):
            raise ValueError('Требуется проверка существующих категорий.')
        for d in site:
            if storage.meta(c,'owner-variant-label:'+d['key']) or storage.meta(c,'nsfw:feedback:'+nsfw_policy.identity(d)):
                raise ValueError('Есть ручное решение о версии.')
        return self._apply_partition(c,partition,target,owner,
                                     lambda:family_category.extend_covered_catalog(c,target,owner),
                                     'verified-catalogue','Совпадают артикул, версия, масштаб, модель и галерея.')

    def _apply_partition(self,c,partition,target,owner,preserve,kind,evidence):
        import families
        from nightly_review import reserved
        active,reserved_reviews,reserved_pairs=reserved(c)
        if reserved_reviews.intersection(owner.get('original_review',{}).get('review_ids',[])):
            raise ValueError('Модель участвует в текущей сверке.')
        aliases={key:i for i,pair in enumerate(partition) for key in pair}
        keys=set(aliases)
        groups={key:families.membership(c,key) for key in keys}
        work=[]
        archived=queue.archived_cases(c,self.specs.values())
        unpublished=queue.unpublished_identity_replacements(c,self.cases)
        for left,right in combinations(sorted(keys),2):
            expected='same' if aliases[left]==aliases[right] else 'variants'
            if (groups[left]['family']==groups[right]['family'] and
                    (groups[left]['variant']==groups[right]['variant'])!=(expected=='same')):
                raise ValueError('Нарушается существующая группировка.')
            pair=(left,right)
            if pair in reserved_pairs or self.pairs[pair]&unpublished:
                raise ValueError('Сравнение в открытом пакете или ожидает обновления.')
            feedback=c.execute('SELECT decision FROM duplicate_feedback WHERE left_key=? AND right_key=?',pair).fetchone()
            if feedback and feedback[0]!=expected:raise ValueError('Противоречие с ручной сверкой.')
            for cid in self.pairs[pair]-archived:
                if cid in active or self.cases[cid]!=list(pair):raise ValueError('Нужна проверка связанных сравнений.')
                answer=c.execute('SELECT decision,status FROM duplicate_review_answers WHERE case_id=?',(cid,)).fetchone()
                if not answer:work.append((cid,list(pair),expected))
                elif tuple(answer)!=(expected,'applied'):raise ValueError('Есть другое решение по этой паре.')
        if not work:return []
        c.execute('SAVEPOINT verified_partition')
        try:
            identity_merge.merge(c,keys,target=target,preserve_variants=True,owner_confirmed=True,confirmed_variants=partition)
            preserve()
            for cid,pair,decision in work:
                self.save_derived(c,cid,pair,evidence,kind,decision)
                c.execute("UPDATE duplicate_review_answers SET status='applied',detail=? WHERE case_id=?",(evidence,cid))
        except Exception:
            c.execute('ROLLBACK TO verified_partition')
            raise
        finally:
            c.execute('RELEASE verified_partition')
        return [cid for cid,_,_ in work]

    def apply_pilot_component(self,c,proposals,groups,affected,batch):
        if any(pilot.protected_model(c,g) for g in affected) or not identity_merge.snapshot_unchanged(c,groups,affected):
            return 'Карточки изменились или уже группировались вручную.'
        keys={g.key for g in affected}
        case_ids={r['case_id'] for r in batch}
        validated=pilot.validated_rules(c,proposals)
        if any((r['algorithm']['rule'],r['algorithm']['decision']) not in validated for r in batch):
            return 'Подтверждение правила изменилось.'
        archived=queue.archived_cases(c,self.specs.values())
        existing={r[0]:r[1] for r in c.execute('SELECT case_id,status FROM duplicate_review_answers')}
        if case_ids.intersection(archived|set(existing)):
            return 'Появились новые решения или архивные карточки.'
        answered={cid for cid,status in existing.items() if status=='applied'}|(archived-queue.unpublished_identity_replacements(c,self.cases))|case_ids
        feedback={(r[0],r[1]):r[2] for r in c.execute('SELECT left_key,right_key,decision FROM duplicate_feedback') if r[0] in keys and r[1] in keys}
        relations={}
        for answer in c.execute('''SELECT a.keys_json,a.decision FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id
                WHERE a.status='applied' AND d.case_id IS NULL'''):
            for pair in combinations(sorted(json.loads(answer[0])),2):
                if feedback.get(pair)==answer[1]:relations[pair]=answer[1]
        for row in batch:
            pair=tuple(row['keys']);decision=row['algorithm']['decision']
            if pair in feedback:return 'Появилась ручная разметка пары.'
            if pair in relations and relations[pair]!=decision:return 'Противоречащая разметка.'
            relations[pair]=decision
        same_links=defaultdict(set)
        for a,b in combinations(affected,2):
            pair=tuple(sorted((a.key,b.key)))
            if (a.family,a.variant)==(b.family,b.variant) or relations.get(pair)=='same':
                same_links[a.key].add(b.key);same_links[b.key].add(a.key)
        extra=[]
        for a,b in combinations(affected,2):
            pair=tuple(sorted((a.key,b.key)))
            if a.family==b.family or pair in relations or pair in feedback:continue
            seen=set();pending=[a.key]
            while pending:
                k=pending.pop()
                if k in seen:continue
                seen.add(k);pending.extend(same_links[k]-seen)
            if b.key not in seen:continue
            proof=pilot.corroborating_same(a,b)
            if not proof:continue
            related=self.pairs[pair]-answered
            if any(self.cases[cid]!=list(pair) or cid in existing for cid in related):continue
            relations[pair]='same'
            for cid in sorted(related):
                extra.append(dict(case_id=cid,keys=list(pair),algorithm=dict(rule='verified-transitive',decision='same',reason=proof)))
            answered.update(related)
        for a,b in combinations(affected,2):
            if a.family!=b.family and self.pairs[tuple(sorted((a.key,b.key)))]-answered:
                return 'В связанных карточках остались непринятые решения.'
        partition=pilot.proven_partition(affected,relations)
        if not partition:return 'Не подтверждены все связи и комплектации семейств.'
        c.execute('SAVEPOINT pilot_family')
        try:
            identity_merge.merge(c,keys,preserve_variants=True,owner_confirmed=True,confirmed_variants=partition)
            for row in batch+extra:
                decision=row['algorithm']['decision']
                proof=('Связь подтверждена внутри проверенной группы. ' if row in extra else 'Проверенное владельцем правило '+row['algorithm']['rule']+'. ')+row['algorithm']['reason']
                self.save_derived(c,row['case_id'],row['keys'],proof,'pilot-validated',decision)
                c.execute('UPDATE duplicate_review_answers SET status=?,detail=? WHERE case_id=?',('applied',proof,row['case_id']))
        except ValueError as exc:
            c.execute('ROLLBACK TO pilot_family')
            return str(exc)
        finally:c.execute('RELEASE pilot_family')
        batch.extend(extra)
        return None

    def discard_transitive(self,c,case_id):
        c.execute("DELETE FROM duplicate_review_answers WHERE case_id=? AND status IN ('waiting','review')",(case_id,))
        c.execute("DELETE FROM duplicate_review_derived WHERE case_id=? AND kind='transitive'",(case_id,))

    def derive_transitive(self,c,archived):
        """Close a redundant strong comparison when the owner confirmed both sides."""
        links=defaultdict(set)
        provenance=defaultdict(set)
        feedback={(r[0],r[1]):r[2] for r in c.execute('SELECT left_key,right_key,decision FROM duplicate_feedback')}
        answers={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        for answer in c.execute('''SELECT a.case_id, a.keys_json FROM duplicate_review_answers a
            LEFT JOIN duplicate_review_derived d ON d.case_id=a.case_id
            WHERE a.decision='same' AND a.status IN ('applied','waiting') AND d.case_id IS NULL'''):
            if answer['case_id'] in archived:continue
            keys=json.loads(answer['keys_json'])
            for left,right in combinations(keys,2):
                if feedback.get((left,right))=='same':
                    links[left].add(right); links[right].add(left)
                    provenance[left].add(answer['case_id']); provenance[right].add(answer['case_id'])
        components={}
        for key in links:
            if key in components:continue
            visited=set(); todo=[key]
            while todo:
                node=todo.pop()
                if node in visited:continue
                visited.add(node); todo.extend(links[node]-visited)
            if any(feedback.get(pair) not in (None,'same') for pair in combinations(sorted(visited),2)):
                continue
            for node in visited:components[node]=visited
        proofs={}
        for row in c.execute('''SELECT case_id,left_key,right_key,features FROM duplicate_review_features
            WHERE reconstructed=0'''):
            case_id=row['case_id']; left=row['left_key']; right=row['right_key']
            if case_id in archived or right not in components.get(left,set()):continue
            if self.cases.get(case_id)!=[left,right]:continue
            features=json.loads(row['features'])
            warnings=set(features.get('warnings',[]))|set(self.specs[case_id].get('warnings',[]))
            exact=features.get('strong') and not warnings and features.get('trusted',0)>=2
            # Two direct owner confirmations already establish the relation.
            # Multiple attributed matching frames may corroborate it despite
            # common seller discrepancies in reported height or translated title.
            metadata_conflict=(bool(links[left]&links[right]) and bool(warnings) and warnings<={'Высота различается','Проверить перевод тайтла'}
                               and features.get('maker') and features.get('character') and features.get('trusted',0)>=3
                               and features.get('scale')!='different' and features.get('jan')!='different' and features.get('option')!='different')
            if not (exact or metadata_conflict):continue
            sources=set().union(*(provenance[k] for k in components[left]))
            proofs[case_id]=([left,right],'Совпадение подтверждено решениями '+', '.join(sorted(sources))+' и фотографиями.')
        removed={row[0] for row in c.execute('''SELECT a.case_id FROM duplicate_review_answers a JOIN duplicate_review_derived d
            ON a.case_id=d.case_id WHERE a.status IN ('waiting','review') AND d.kind='transitive' ''') if row[0] not in proofs}
        for case_id in removed:self.discard_transitive(c,case_id)
        added=set(proofs)-answers
        for case_id in added:
            keys,evidence=proofs[case_id]
            self.save_derived(c,case_id,keys,evidence,'transitive')
        return added,removed

    def derive_bundle_members(self,c,archived):
        """Two owner-confirmed constituent offers prove a third variant relation in an explicit set."""
        links=defaultdict(dict)
        feedback={(r[0],r[1]):r[2] for r in c.execute('SELECT left_key,right_key,decision FROM duplicate_feedback')}
        answered={r[0] for r in c.execute('SELECT case_id FROM duplicate_review_answers')}
        for answer in c.execute('''SELECT a.case_id,a.keys_json FROM duplicate_review_answers a
                LEFT JOIN duplicate_review_derived d ON a.case_id=d.case_id
                WHERE a.decision='variants' AND a.status IN ('applied','waiting') AND d.case_id IS NULL'''):
            if answer['case_id'] in archived:continue
            keys=sorted(json.loads(answer['keys_json']))
            if len(keys)!=2 or feedback.get(tuple(keys))!='variants':continue
            left,right=keys;links[left][right]=answer['case_id'];links[right][left]=answer['case_id']
        offers={}
        def single_offer(key):
            if key not in offers:
                rows=c.execute('SELECT value FROM listings WHERE edition=?',(key,)).fetchall()
                offers[key]=json.loads(rows[0][0]) if len(rows)==1 else None
            return offers[key]
        for bundle_key,neighbors in links.items():
            if len(neighbors)<2:continue
            bundle=single_offer(bundle_key)
            if not bundle or not pilot.explicit_figure_bundle(bundle):continue
            for left,right in combinations(sorted(neighbors),2):
                pair=(left,right)
                if feedback.get(pair) not in (None,'variants'):continue
                a,b=single_offer(left),single_offer(right)
                if not a or not b or identity_merge.same_character(a,b):continue
                if not pilot.bundle_contains_single(bundle,a) or not pilot.bundle_contains_single(bundle,b):continue
                proof='Обе отдельные фигурки входят в явно продаваемый комплект. Владелец подтвердил связи '+neighbors[left]+' и '+neighbors[right]+'.'
                for case_id in self.pairs[pair]-answered-archived:
                    if self.cases[case_id]!=list(pair):continue
                    self.save_derived(c,case_id,list(pair),proof,'verified-bundle','variants');answered.add(case_id)

    def recheck_waiting_photos(self,c):
        """Quarantine stale owner links before deriving or applying a partition."""
        rows=c.execute('''SELECT a.* FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d
            USING(case_id) WHERE d.case_id IS NULL AND (a.status='waiting' OR
            (a.status='review' AND a.detail=?))''',(STALE_PHOTOS,)).fetchall()
        keys={key for row in rows for key in json.loads(row['keys_json'])}
        projection=photo_clarification.Projection(c,keys)
        blocked=set()
        for row in rows:
            cid=row['case_id']
            selected=json.loads(row['keys_json'])
            spec=self.specs.get(cid)
            if not spec or not selected:continue
            if row['status']=='waiting':
                step=photo_clarification.project(projection,spec)
                previous=storage.meta(c,'review-photo-proof:'+cid)
                if not previous and (not step or (not spec.get('html') and step['basis'])):continue
                if (previous and previous==photo_clarification.comparison_proof(spec,step)
                        and selected==self.cases[cid]):continue
                c.execute("UPDATE duplicate_review_answers SET status='review',detail=? WHERE case_id=?",
                          (STALE_PHOTOS,cid))
                if row['decision'] in ('same','variants'):
                    for left,right in combinations(selected,2):
                        c.execute("""UPDATE duplicate_feedback SET decision='uncertain'
                            WHERE left_key=? AND right_key=? AND decision=? AND note=?""",
                            (left,right,row['decision'],row['note'][:2000]))
            blocked.update(selected)
        return {cid for cid,side in self.cases.items() if blocked.intersection(side)}

    def apply_waiting(self, c):
        # First persist every submitted answer. Then perform catalogue changes
        # transactionally, with a separate savepoint for each candidate.
        held=self.recheck_waiting_photos(c)
        while True:
            progress = False
            priorities=queue.ReviewPriorities(c)
            archived=queue.archived_cases(c,self.specs.values(),priorities)
            self.derive_transitive(c,archived|held)
            self.derive_bundle_members(c,archived|held)
            pending = c.execute("""SELECT * FROM duplicate_review_answers
                WHERE status='waiting' ORDER BY CASE decision WHEN 'same' THEN 0 ELSE 1 END, updated, case_id""").fetchall()
            pending.sort(key=lambda row:priorities.case(self.specs.get(row['case_id'],{})))
            answered = {r[0] for r in c.execute('''SELECT a.case_id FROM duplicate_review_answers a LEFT JOIN duplicate_review_derived d
                ON a.case_id=d.case_id WHERE d.kind IS NULL OR d.kind!='transitive' OR a.status!='review' ''')} | (archived-queue.unpublished_identity_replacements(c,self.cases))
            answered.difference_update(held)
            for row in pending:
                if row['case_id'] not in self.cases or row['case_id'] in archived or row['case_id'] not in answered:
                    continue
                c.execute('SAVEPOINT review_case')
                try:
                    status, detail = self.apply_one(c, row, answered)
                except ValueError as exc:
                    c.execute('ROLLBACK TO review_case')
                    status, detail = 'waiting', str(exc)
                finally:
                    c.execute('RELEASE review_case')
                if c.execute('SELECT 1 FROM duplicate_review_derived WHERE case_id=?',(row['case_id'],)).fetchone():
                    detail='Автоматически по подтверждённой связи. '+detail
                c.execute('UPDATE duplicate_review_answers SET status=?,detail=? WHERE case_id=?',
                          (status, detail, row['case_id']))
                progress |= status == 'applied'
                if status=='review':
                    if c.execute("SELECT 1 FROM duplicate_review_derived WHERE case_id=? AND kind='transitive'",(row['case_id'],)).fetchone():
                        answered.discard(row['case_id'])
                    added,removed=self.derive_transitive(c,archived|held)
                    answered.difference_update(removed)
                    answered.update(added)
                    progress |= bool(added or removed)
            if not progress:
                return

    def apply_one(self, c, answer, answered):
        keys, choice = json.loads(answer['keys_json']), answer['decision']
        if choice == 'uncertain':
            return 'review', 'Отмечено для дополнительной проверки.'
        members = {r['edition']: dict(r) for r in c.execute('SELECT * FROM family_members')}
        if not all(key in members for key in keys):
            return 'review', 'Состав карточек изменился.'
        selected = [members[key] for key in keys]
        families = {m['family'] for m in selected}
        variants = {(m['family'], m['variant']) for m in selected}
        feedback = {(r[0], r[1]): r[2] for r in c.execute('SELECT left_key,right_key,decision FROM duplicate_feedback')}
        if any(feedback.get(pair) not in (None, choice) for pair in combinations(keys, 2)):
            return 'review', 'Есть противоречащее решение по этим карточкам.'
        if choice == 'distinct':
            if len(families) == len(keys):
                return 'applied', 'Фигурки остаются отдельными; связь запрещена.'
            return 'review', 'Часть карточек уже объединена; требуется проверка разделения.'
        if choice == 'same' and len(variants) == 1:
            return 'applied', 'Уже одна комплектация.'
        if choice == 'variants' and len(variants) != len(keys):
            return 'review', 'Часть карточек уже относится к одной комплектации.'
        if choice == 'variants' and len(families) == 1:
            return 'applied', 'Уже одно семейство с отдельными комплектациями.'
        complete = {k: m for k, m in members.items() if m['family'] in families}
        # A mixture of same/variants decisions can completely describe the
        # partition of existing families. Missing relations still require review.
        partition=self.confirmed_partition(complete,feedback,answered)
        if partition:
            identity_merge.merge(c,set(complete),preserve_variants=True,owner_confirmed=True,confirmed_variants=partition)
            self.finish_partition_answers(c,complete,partition)
            return 'applied','Объединено по подтверждённой разбивке всех комплектаций.'
        # Same-configuration merges may expand over an already confirmed
        # configuration, but must never consume other variants of a family.
        if choice == 'same' and len({(m['family'], m['variant']) for m in complete.values()}) != len(families):
            partition=self.selected_configuration_partition(complete,selected,feedback,answered)
            if partition:
                identity_merge.merge(c,set(complete),preserve_variants=True,owner_confirmed=True,confirmed_variants=partition)
                self.finish_partition_answers(c,complete,partition)
                return 'applied','Предложения одной комплектации объединены; остальные комплектации сохранены отдельно.'
            return 'review', 'В одном из семейств есть другие комплектации; нужна выборочная сверка.'
        for left, right in combinations(sorted(complete), 2):
            if complete[left]['family'] == complete[right]['family']:
                continue
            pair = (left, right)
            pending = self.pairs[pair] - answered
            if pending:
                return 'waiting', 'Ожидается решение в пересекающемся случае '+min(pending)+'.'
            label = feedback.get(pair)
            if label and label != choice:
                return 'waiting', 'Есть пересекающееся решение; требуется сверка связей.'
        identity_merge.merge(c, set(complete), preserve_variants=choice == 'variants',owner_confirmed=True)
        return 'applied', ('Объединено в одну комплектацию.' if choice == 'same'
                           else 'Комплектации собраны в одно семейство.')

    def confirmed_partition(self,complete,feedback,answered):
        relations={}
        for left,right in combinations(sorted(complete),2):
            if complete[left]['family']==complete[right]['family']:continue
            pair=(left,right);decision=feedback.get(pair)
            if decision not in ('same','variants') or self.pairs[pair]-answered:return None
            relations[pair]=decision
        if set(relations.values())!={'same','variants'}:return None
        members=[identity_merge.Edition(key,m['family'],m['variant'],m['manual']) for key,m in complete.items()]
        return pilot.proven_partition(members,relations)

    def selected_configuration_partition(self,complete,selected,feedback,answered):
        """Attach a singleton family to the owner-confirmed variant of an existing multi-option family."""
        selected_variants={(member['family'],member['variant']) for member in selected}
        families=defaultdict(set)
        variants=defaultdict(list)
        for key,member in complete.items():
            group=(member['family'],member['variant']);families[group[0]].add(group[1]);variants[group].append(key)
        if len(families)!=2 or len(selected_variants)!=2 or sum(len(options)>1 for options in families.values())!=1:return None
        selected_keys=sorted(member['edition'] for member in selected)
        if len(selected_keys)!=2 or feedback.get(tuple(selected_keys))!='same':return None
        combined=sorted(key for group in selected_variants for key in variants[group])
        partition=[combined,*[sorted(keys) for group,keys in sorted(variants.items()) if group not in selected_variants]]
        membership={key:index for index,keys in enumerate(partition) for key in keys}
        for left,right in combinations(sorted(complete),2):
            if complete[left]['family']==complete[right]['family']:continue
            pair=(left,right);expected='same' if membership[left]==membership[right] else 'variants'
            if feedback.get(pair) not in (None,expected) or self.pairs[pair]-answered:return None
        return partition

    def finish_partition_answers(self,c,complete,partition):
        membership={key:index for index,group in enumerate(partition) for key in group}
        for row in c.execute('''SELECT a.case_id,a.keys_json,a.decision FROM duplicate_review_answers a
            LEFT JOIN duplicate_review_derived d ON d.case_id=a.case_id
            WHERE a.status IN ('waiting','review') AND d.case_id IS NULL AND a.decision IN ('same','variants')
              AND a.detail!=?''',(STALE_PHOTOS,)).fetchall():
            keys=json.loads(row['keys_json'])
            if len(keys)<2 or not set(keys)<=complete.keys():continue
            variants=len({membership[key] for key in keys})
            expected='same' if variants==1 else 'variants' if variants==len(keys) else ''
            if row['decision']==expected:
                c.execute('UPDATE duplicate_review_answers SET status=?,detail=? WHERE case_id=?',
                          ('applied','Объединено по подтверждённой разбивке всех комплектаций.',row['case_id']))


def create_app(review, report, token, port, *, advice=False):
    if not token:
        raise ValueError('Не задан ключ локального отчёта')
    @asynccontextmanager
    async def lifespan(app):
        from review_cache import Controls
        review.open_history()
        review.control_cache = Controls(review.database)
        stop = Event()
        def retry_loop():
            from review_inference_cache import neighbor_inputs
            refreshed=monotonic()-60
            prior=None;checked=0
            while not stop.is_set():
                review.retry()
                if monotonic()-refreshed>=60:
                    try:
                        signature=neighbor_inputs(review.database)
                        if signature!=prior or monotonic()-checked>=600:
                            import publication_review
                            import same_post_review
                            same_post_review.sweep(review.database,review.manifest)
                            publication_review.sweep(review.database,review.manifest)
                            changed=identity_merge.auto_sweep(review.database,report_deferred=True)
                            prior=signature if changed is False else None
                            checked=monotonic()
                        updated=queue.refresh(review.database,report,review.manifest,token,port)
                        review.replace_manifest(updated)
                    except Exception:
                        log.exception('Could not refresh catalogue review queue')
                    refreshed=monotonic()
                review.wake.wait(20)
                review.wake.clear()
        thread = Thread(target=retry_loop, daemon=True)
        thread.start()
        if advice:
            import photo_advice
            advisor = Thread(target=photo_advice.watch, args=(review, stop), daemon=True)
            advisor.start()
        try:
            yield
        finally:
            stop.set()
            review.wake.set()
            thread.join(1)
            if advice:
                advisor.join(65)
            cache, review.control_cache = review.control_cache, None
            cache.close()
            review.close_history()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    origin = f'http://127.0.0.1:{port}'
    pilot_route = '/api/pilot-answers'
    data_dir = Path(review.database).resolve().parent

    async def authorized(request):
        keys = request.headers.getlist('x-review-token')
        if len(keys) != 1:
            return False
        if request.url.path == pilot_route:
            return await run_in_threadpool(pilot_answers.authorized, data_dir, keys[0], token)
        return secrets.compare_digest(keys[0].encode('utf-8'), token.encode('utf-8'))

    @app.middleware('http')
    async def local(request: Request, call_next):
        if request.headers.get('host') != f'127.0.0.1:{port}':
            return JSONResponse({'detail': 'Локальный адрес недоступен'}, status_code=403)
        cors_origin = request.headers.get('origin')
        if request.url.path.startswith('/api/'):
            if cors_origin not in (None, 'null', origin):
                return JSONResponse({'detail': 'Недопустимый источник запроса'}, status_code=403)
            if request.method == 'OPTIONS':
                response = JSONResponse({})
            elif not await authorized(request):
                response = JSONResponse({'detail': 'Неверный ключ локального отчёта'}, status_code=403)
            else:
                response = await call_next(request)
            if cors_origin == 'null':
                response.headers['Access-Control-Allow-Origin'] = 'null'
                response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
                response.headers['Access-Control-Allow-Headers'] = 'Content-Type, X-Review-Token'
                response.headers['Access-Control-Allow-Private-Network'] = 'true'
        else:
            response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.get('/')
    def page():
        return FileResponse(report, media_type='text/html')

    @app.get('/media/{name}')
    def media(name: str):
        path = report.parent / 'media' / name
        if not albums.FILE.fullmatch(name) or not path.is_file() or path.is_symlink():
            raise HTTPException(404)
        with review.read_only() as c:
            c.execute('BEGIN')
            if not review.media_allowed(c, name):
                raise HTTPException(404)
        return FileResponse(path)

    @app.get('/api/state')
    def state(ids: str | None = None):
        if ids is None:
            return review.state()
        with review.lock:
            selected = review.cases.keys() & set(ids.split(','))
            return review.state(case_ids=selected)

    @app.get('/api/photo-quality')
    def photo_quality_summary():
        import photo_quality
        with review.read_only() as c:
            c.execute('BEGIN')
            return photo_quality.summary(c)

    @app.get('/api/queue')
    def queue_data(offset:int=0,controls:str='',known:str='',versioned:bool=False):
        if controls=='nightly':
            return review.live_controls(set(known.split(',')),versioned=versioned)
        if controls=='questions':
            return review.live_questions(set(known.split(',')))
        return review.additions(max(0,offset),background_metrics=True)

    @app.post(pilot_route)
    async def pilot_exchange(request: Request):
        try:
            body = bytearray()
            async for part in request.stream():
                if len(body) + len(part) > 64 * 1024:
                    raise ValueError
                body.extend(part)
            payload = pilot_answers.decode(body)
            return await run_in_threadpool(pilot_answers.exchange, data_dir, payload)
        except pilot_answers.UnknownTrial as exc:
            raise HTTPException(403, 'Партия недоступна.') from exc
        except pilot_answers.Conflict as exc:
            raise HTTPException(409, 'Ответы или состав партии изменились. Обновите страницу.') from exc
        except ValueError as exc:
            raise HTTPException(400, 'Проверьте номер партии и ответы.') from exc
        except OSError as exc:
            raise HTTPException(503, 'Журнал ответов временно недоступен.') from exc

    @app.post('/api/photos')
    def photos(data: dict):
        try:
            return review.clarify_photos(data)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post('/api/decisions')
    def decisions(data: dict,ack:bool=False):
        try:
            return review.submit(data,acknowledge=ack)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    return app


if __name__ == '__main__':
    # Give latency-sensitive SQLite readers a turn between CPU-bound scans
    # by the background refresh thread. Only changes this standalone server.
    import sys
    sys.setswitchinterval(min(sys.getswitchinterval(), 0.0002))
    parser = ArgumentParser()
    parser.add_argument('database', type=Path)
    parser.add_argument('report', type=Path)
    parser.add_argument('token', type=Path)
    parser.add_argument('--port', type=int, default=8792)
    args = parser.parse_args()
    manifest_path = args.report.with_suffix('.json')
    stamp = Review._file_stamp(manifest_path)
    manifest = json.loads(manifest_path.read_bytes())
    review = Review(args.database, manifest)
    if manifest_path.resolve() == args.database.resolve().with_name('duplicate-review-current.json'):
        review.photo_manifest = stamp, manifest
    token=args.token.read_text('ascii').strip()
    if not token:raise ValueError('Не задан ключ локального отчёта')
    if not args.report.is_file() or any('html' not in spec for spec in manifest['cases']):
        review.replace_manifest(queue.refresh(args.database,args.report,manifest,token,args.port))
    app = create_app(review, args.report, token, args.port, advice=True)
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False)
