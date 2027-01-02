"""One read-only projection for concurrent and repeated opens of the local queue."""
from contextlib import ExitStack
import os
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic


def _media(root):
    # Content-addressed files can be replaced without a database write.
    result = {}
    for directory in (root, root / '.promotional'):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    stat = entry.stat(follow_symlinks=False)
                    result[entry.path] = (stat.st_mode, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except FileNotFoundError:
            if directory.exists():
                return None
    return result


# Writes to Telegram polling clocks and the extension heartbeat do not change
# questions. Compare the actual inputs on a version change, not elapsed time.
_CLOCKS = "('forum:callback-next','forum:inbox-next','forum:buttons-error','forum:inbox-error','vk:browser-monitor')"


class Inputs:
    """Exact memory-only rows from tables used by a single main DB snapshot."""

    def __init__(self):
        self.tables = {'metadata'}
        self.checks = []

    def observe(self, operation, table, column, database, trigger):
        if operation == sqlite3.SQLITE_READ and database == 'main':
            if table not in ('json_each','sqlite_master'):
                self.tables.add(table)
        return sqlite3.SQLITE_OK

    def remember(self, c):
        self.schema = c.execute('PRAGMA main.schema_version').fetchone()[0]
        for i, table in enumerate(sorted(self.tables)):
            # Only regular rowid tables. An unfamiliar source disables reuse
            # after a write rather than making an incomplete comparison.
            if not table.isidentifier():
                return False
            columns = [r[1] for r in c.execute(f'PRAGMA main.table_xinfo("{table}")')]
            if not columns or any(not col.isidentifier() or col.lower() in ('rowid','_id_') for col in columns):
                return False
            temp = f'temp.review_copy_{i}'
            source = f'main."{table}"'
            where = f'a.key NOT IN {_CLOCKS}' if table == 'metadata' else '1'
            fields = ','.join(f'"{col}"' for col in columns)
            c.execute(f'DROP TABLE IF EXISTS {temp}')
            c.execute(f'CREATE TABLE {temp} (_id_ INTEGER PRIMARY KEY,{fields})')
            c.execute(f'INSERT INTO {temp} SELECT a.rowid,a.* FROM {source} a WHERE {where}')
            size = c.execute(f'SELECT count(*) FROM {temp}').fetchone()[0]
            diff = ' OR '.join(f'a."{k}" COLLATE BINARY IS NOT b."{k}" OR '
                               f'typeof(a."{k}")<>typeof(b."{k}")' for k in columns)
            self.checks.append((size, f'SELECT count(*) FROM {source} a WHERE {where}',
                f'SELECT 1 FROM {source} a LEFT JOIN {temp} b ON b._id_=a.rowid '
                f'WHERE {where} AND (b._id_ IS NULL OR {diff}) LIMIT 1'))
        return True

    def same(self, c):
        if self.schema != c.execute('PRAGMA main.schema_version').fetchone()[0]:
            return False
        return all(c.execute(count).fetchone()[0] == size and not c.execute(diff).fetchone()
                   for size, count, diff in self.checks)


class Controls:
    """Never cache owner decisions, write validation, or authorization of media."""
    def __init__(self, database):
        path = Path(database).resolve()
        self.paths = (path, path.with_name('nsfw-retrained-audit.sqlite'))
        self.lock = Lock()
        self.connections = []
        self.files = None
        self.index = None

    def _reset(self):
        self.index = self.files = None
        for db in self.connections:
            db.close()
        self.connections.clear()

    def close(self):
        with self.lock:
            self._reset()

    def select(self, specs, known):
        import unified_review
        # Coalesce simultaneous cold reads without holding Review.lock. Never
        # retain a read transaction between requests (in particular under WAL).
        with self.lock, ExitStack() as stack:
            files = tuple((s.st_dev, s.st_ino) for s in (path.stat() for path in self.paths))
            if files != self.files:
                self._reset()
                for path in self.paths:
                    db = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, check_same_thread=False)
                    db.execute('PRAGMA temp_store=MEMORY')
                    self.connections.append(db)
                    db.row_factory = sqlite3.Row
                self.files = files
            # data_version only has meaning on the same open connections.
            for db in self.connections:
                db.execute('BEGIN')
                stack.callback(db.rollback)
            versions = tuple(db.execute('PRAGMA data_version').fetchone()[0] for db in self.connections)
            c, audit = self.connections
            media = _media(self.paths[0].parent/'media')
            if (self.index is None or specs is not self.specs or versions[1] != self.versions[1]
                    or media is None or media != self.media or monotonic() >= self.expires
                    or (versions[0] != self.versions[0] and
                        (self.inputs is None or not self.inputs.same(c)))):
                self.index = None
                inputs = Inputs()
                c.set_authorizer(inputs.observe)
                try:
                    index = unified_review.snapshot(c, audit, specs, None)
                finally:
                    c.set_authorizer(None)
                if media is not None and media == _media(self.paths[0].parent/'media'):
                    result = unified_review.select_controls(c, specs, index, known, versioned=True)
                    try:
                        valid = inputs.remember(c)
                        c.commit()  # Only TEMP writes. Both databases are opened mode=ro.
                    except sqlite3.OperationalError:
                        valid = False
                    self.inputs = inputs if valid else None
                    self.index, self.specs, self.versions, self.media = index, specs, versions, media
                    self.expires = monotonic() + 60
                    return result
            else:
                index = self.index
                self.versions = versions
            return unified_review.select_controls(c, specs, index, known, versioned=True)
