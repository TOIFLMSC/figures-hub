"""Durable checkpoints for an interest's first search in its current revision."""
import hashlib
import json
import sqlite3
import time
from uuid import uuid4

import budget
import codex_bridge
import collection_sources
import storage as s
from domain import now


MAX_ATTEMPTS = 3
FAILURES = ('Ошибка', 'Прервано')
ACTIVE = ('В очереди', 'В работе')
MESSAGES = {
    'interrupted': 'Исход прошлого вызова неизвестен. Проверьте задание перед повтором.',
    'call_failed': 'Внешняя проверка не завершилась подтверждённым ответом.',
    'missing_result': 'Сохранённый результат недоступен. Перед повтором проверьте задание.',
    'limit': 'Исчерпан лимит вызовов Codex.',
    'busy': 'База занята. Назначен повтор.',
    'busy_exhausted': 'База занята. Автоматические попытки исчерпаны.',
    'prepare_failed': 'Не удалось подготовить поиск.',
    'apply_failed': 'Не удалось сохранить результат поиска.',
    'changed': 'Условия поиска изменились. Проверьте их перед повтором.',
    'duplicate': 'Для этой редакции уже есть первичный поиск.',
    'stale': 'Интерес изменён, приостановлен или удалён.',
}


def applies(job):
    return job.get('kind') == 'interests' and job.get('mode') == 'initial'


def _same(job, q):
    return applies(job) and job['target'] == q['id'] and job.get('revision') == q['revision']


def blocked(c, q, jobs=None):
    """Return the unresolved first search, including those outside the journal page."""
    if q.get('paused'):
        return None
    for job in jobs if jobs is not None else s.rows(c, 'jobs'):
        if _same(job, q) and job['state'] in FAILURES:
            return job
    return None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _key(job):
    return 'initial-search:' + str(job['id'])


def _current(c, job):
    try:
        q = s.get(c, 'interests', job['target'])
    except LookupError:
        return None
    if not _same(job, q) or q.get('paused'):
        return None
    return q


def _diagnosis(job):
    if job.get('initial_search'):
        return dict(job['initial_search'])
    failed = job['state'] in FAILURES
    return dict(stage='prepare', code='interrupted' if failed else None,
                at=job.get('ended') or job.get('created'), attempt=0,
                revision=job['revision'], external_success=None,
                version=_digest([job['id'], job['revision'], job['state']]))


def public_job(c, job):
    if not applies(job):
        return job
    info = _diagnosis(job)
    if (job['state'] in FAILURES and not job.get('initial_search')
            and c.execute("SELECT 1 FROM calls WHERE job=? AND state='Готово'", (job['id'],)).fetchone()
            and not s.meta(c, _key(job))):
        # A legacy success in the call log proves a response, not its application.
        info.update(code='missing_result', external_success=True)
    info['manual_retry'] = job['state'] in FAILURES and _current(c, job) is not None
    info['may_charge'] = info['manual_retry'] and (info['stage'] != 'apply' or info['code'] == 'changed')
    visible = dict(job, initial_search=info)
    if info['code'] == 'missing_result':
        visible['gaps'] = [MESSAGES[info['code']]]
    if job['state'] != 'В очереди':
        visible['retry'] = 0
    return visible


def _update(c, job, stage, *, code=None, state='В работе', retry=0, **changes):
    info = dict(_diagnosis(job), stage=stage, code=code, at=now(), version=uuid4().hex)
    info.update(changes)
    job.update(initial_search=info, state=state, retry=retry,
               gaps=[MESSAGES[code]] if code else [])
    if state in FAILURES or state == 'Отменено':
        job['ended'] = info['at']
    elif state in ACTIVE:
        job.pop('ended', None)
    s.save(c, 'jobs', job)


def _discard(c, job):
    c.execute('DELETE FROM metadata WHERE key=?', (_key(job),))


def cancel(c, job, code='stale'):
    _discard(c, job)
    _update(c, job, _diagnosis(job)['stage'], state='Отменено', code=code)


def retry(c, job_id, revision, version, *, confirm_charge=False):
    """Called under the owner's queue permission in the same write transaction."""
    try:
        job = s.get(c, 'jobs', job_id)
    except LookupError:
        raise ValueError('Задание уже недоступно.') from None
    info = public_job(c, job).get('initial_search', {})
    if not info.get('manual_retry') or info['revision'] != revision or info['version'] != version:
        raise ValueError('Задание изменилось. Обновите страницу.')
    if info['may_charge'] and not confirm_charge:
        raise ValueError('Подтвердите возможный повторный расход.')
    if any(other['id'] != job_id and other['kind'] == 'interests'
           and other['target'] == job['target'] and other.get('revision') == revision
           and other['mode'] != 'feed' and other['state'] in ACTIVE
           for other in s.rows(c, 'jobs')):
        raise ValueError('Для этой редакции уже выполняется поиск.')
    fresh_start = info['code'] in ('changed', 'missing_result')
    if fresh_start:
        _discard(c, job)
    _update(c, job, 'prepare' if fresh_start else info['stage'],
            state='В очереди', attempt=0, external_success=False if fresh_start else info['external_success'])
    return job_id


def recover(c, jobs):
    """storage.setup marks interrupted work before starting the serial worker."""
    for job in jobs:
        if not applies(job) or job['state'] != 'Прервано' or not job.get('initial_search'):
            continue
        info = _diagnosis(job)
        if not _current(c, job):
            cancel(c, job)
        elif info['stage'] in ('expand', 'extract', 'discover'):
            _update(c, job, info['stage'], state='Ошибка', code='interrupted')
        else:
            _update(c, job, info['stage'], state='В очереди')


class Changed(Exception):
    pass


class Search:
    def __init__(self, c, job, q, jobs):
        self.job = job
        self.index = 0
        self.snapshot = s.meta(c, _key(job), {})
        self.signature = self._signature(c, q)
        info = _diagnosis(job)
        self.attempt = info['attempt'] + 1
        self.stage = 'apply' if 'result' in self.snapshot else 'prepare'
        self.external_success = bool(self.snapshot.get('calls') or info['external_success']) if self.snapshot else False
        self.pending = False
        self.limit = False
        duplicate = any(
            other['id'] != job['id'] and _same(other, q) and
            (other['state'] in (*FAILURES, 'В работе', 'Готово', 'Частично') or
             other['state'] == 'В очереди' and other['id'] < job['id'])
            for other in jobs
        )
        if duplicate:
            cancel(c, job, 'duplicate')
            return
        if ((info['stage'] == 'apply' and 'result' not in self.snapshot) or
            (info['stage'] == 'prepare' and info['external_success'] and not self.snapshot.get('calls'))):
            _update(c, job, 'prepare', state='Ошибка', code='missing_result')
            return
        _update(c, job, self.stage, attempt=self.attempt, external_success=self.external_success)

    @staticmethod
    def _signature(c, q):
        # Notification and journal updates can legitimately change while preparing.
        terms = {k: v for k, v in q.items() if k not in ('last_day', 'daily_attempt', 'checked', 'gaps', 'notify', 'alerts')}
        shops = collection_sources.shops(c)
        if q.get('shop_ids'):
            shops = [shop for shop in shops if shop['id'] in q['shop_ids']]
        return _digest([terms, collection_sources.policy(c), shops])

    def guard(self, c):
        saved = s.get(c, 'jobs', self.job['id'])
        q = _current(c, saved)
        if not q or saved['state'] != 'В работе' or _diagnosis(saved)['version'] != _diagnosis(self.job)['version']:
            raise LookupError()
        if self.signature != self._signature(c, q) or self.snapshot.get('signature', self.signature) != self.signature:
            raise Changed()
        return q

    def invoke(self, path, task, body, thread):
        calls = self.snapshot.setdefault('calls', [])
        request = _digest([task, body, thread, codex_bridge.profile(task)])
        if self.index < len(calls):
            if calls[self.index]['request'] != request:
                raise Changed()
            reply = calls[self.index]['reply']
            self.index += 1
            return reply
        with s.db(path) as c:
            self.guard(c)
            if budget.remaining(c) <= 0:
                self.limit = True
                raise RuntimeError()
            _update(c, self.job, task, external_success=None)
        self.pending = True
        reply = budget.invoke(path, self.job, task, body, thread)
        self.external_success = True
        with s.db(path, timeout=45) as c:
            self.guard(c)
            calls.append(dict(request=request, reply=reply))
            self.snapshot['signature'] = self.signature
            s.remember(c, _key(self.job), self.snapshot)
            _update(c, self.job, 'prepare', external_success=True)
        self.pending = False
        self.index += 1
        return reply

    def checkpoint(self, path, result):
        if self.index != len(self.snapshot.get('calls', [])):
            raise Changed()
        with s.db(path, timeout=45) as c:
            self.guard(c)
            self.snapshot = dict(signature=self.signature, result=result)
            s.remember(c, _key(self.job), self.snapshot)
            _update(c, self.job, 'apply')
        self.stage = 'apply'

    def complete(self, c, state, count):
        _discard(c, self.job)
        self.job.update(count=count, ended=now())
        _update(c, self.job, 'complete', state=state)
        if state == 'Частично':
            self.job['gaps'] = ['Часть источников или предложений требует проверки.']
            s.save(c, 'jobs', self.job)

    def fail(self, path, exc):
        with s.db(path, timeout=45) as c:
            saved = s.get(c, 'jobs', self.job['id'])
            if saved['state'] != 'В работе' or _diagnosis(saved)['attempt'] != self.attempt:
                return
            if not _current(c, saved) or type(exc) is LookupError:
                cancel(c, saved)
                return
            info = _diagnosis(saved)
            state, retry = 'Ошибка', 0
            if isinstance(exc, Changed):
                code = 'changed'
                if self.pending and self.external_success:
                    info['external_success'] = True
            elif self.pending:
                code = 'call_failed'
                info['external_success'] = True if self.external_success else None
            elif self.limit:
                code = 'limit'
            elif _busy(exc):
                code = 'busy_exhausted'
                if self.attempt < MAX_ATTEMPTS:
                    code, state, retry = 'busy', 'В очереди', time.time() + 30
            else:
                code = 'apply_failed' if info['stage'] == 'apply' else 'prepare_failed'
            _update(c, saved, info['stage'], code=code, state=state, retry=retry,
                    external_success=info['external_success'])


def _busy(exc):
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        return code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc) in ('database is locked', 'database table is locked', 'database is busy')
