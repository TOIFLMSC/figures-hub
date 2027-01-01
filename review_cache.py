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
            if (self.index is None or specs is not self.specs or versions != self.versions
                    or media is None or media != self.media or monotonic() >= self.expires):
                self.index = None
                index = unified_review.snapshot(c, audit, specs, None)
                if media is not None and media == _media(self.paths[0].parent/'media'):
                    self.index, self.specs, self.versions, self.media = index, specs, versions, media
                    self.expires = monotonic() + 60
            else:
                index = self.index
            return unified_review.select_controls(c, specs, index, known, versioned=True)
