"""Numeric ML Hub 2.2 diagnostics for admitted Figures jobs."""
import asyncio
import http.client
import subprocess
from contextlib import contextmanager

from mlhub_link import Deferred


class Stopped(ValueError):
    """Admission was withdrawn before the commit point."""


def error_kind(exc):
    if type(exc).__name__ == 'OutOfMemoryError' and type(exc).__module__.startswith('torch'):
        return 3
    for errors, code in (
        ((TimeoutError, subprocess.TimeoutExpired), 1),
        ((ConnectionError, Deferred), 2),
        (MemoryError, 4),
        ((KeyboardInterrupt, asyncio.CancelledError, Stopped), 7),
        ((ValueError, KeyError), 5),
        (PermissionError, 6),
        (BlockingIOError, 8),
        (OSError, 9),
        (http.client.HTTPException, 11),
        ((RuntimeError, AssertionError), 10),
    ):
        if isinstance(exc, errors):
            return code
    return 12


class Diagnostics:
    def __init__(self, grant):
        self.grant = grant
        self.stage = 1

    @contextmanager
    def errors(self):
        try:
            yield
        except BaseException as exc:
            self.grant['err_stage'] = self.stage
            self.grant['err_kind'] = error_kind(exc)
            raise

    def stopped(self):
        if not getattr(self.grant, 'probe', None):
            return False
        stage = self.stage
        self.stage = 1
        stopped = self.grant.probe()['stop']
        if not stopped:
            self.stage = stage
        return stopped
