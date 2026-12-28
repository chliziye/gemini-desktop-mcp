import fcntl
import hashlib
import os
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import Optional
from uuid import uuid4

_SECOND = 1_000_000_000
_COOLDOWN = 60 * _SECOND
_HOUR = 3600 * _SECOND
_HOURLY_LIMIT = 10
_DAILY_LIMIT = 30
_FOLLOWS = 1
_FINAL = ('complete', 'unknown', 'failed')
_SCHEMA = '''
CREATE TABLE turns (
    seq INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    digest BLOB NOT NULL CHECK(length(digest) = 32),
    marker TEXT NOT NULL UNIQUE,
    reserved_ns INTEGER NOT NULL CHECK(reserved_ns > 0),
    finished_ns INTEGER,
    state TEXT NOT NULL DEFAULT 'reserved',
    CHECK((state = 'reserved' AND finished_ns IS NULL) OR
          (state IN ('complete', 'unknown', 'failed') AND
           finished_ns IS NOT NULL AND finished_ns >= reserved_ns)),
    UNIQUE(task_id, digest)
)
'''


def _text(value, code):
    if type(value) is not str or not value.strip() or '\x00' in value:
        raise RuntimeError(code)
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise RuntimeError(code) from None


def _window(db, now, duration, limit):
    recent = db.execute(
        'SELECT reserved_ns FROM turns WHERE reserved_ns > ? ORDER BY reserved_ns DESC LIMIT ?',
        (now - duration, limit)
    ).fetchall()
    if len(recent) < limit:
        return limit - len(recent), 0
    return 0, recent[-1][0] + duration - now


def _usage(db, now):
    last = db.execute('SELECT MAX(reserved_ns) FROM turns').fetchone()[0]
    end = db.execute('SELECT MAX(finished_ns) FROM turns').fetchone()[0]
    latest = max(last or 0, end or 0)
    if now < latest:
        raise RuntimeError('clock_rollback')
    hourly, hour_wait = _window(db, now, _HOUR, _HOURLY_LIMIT)
    daily, day_wait = _window(db, now, 24 * _HOUR, _DAILY_LIMIT)
    cooldown = max(0, latest + _COOLDOWN - now) if latest else 0
    wait = max(cooldown, hour_wait, day_wait)
    return {
        'cooldown_seconds': (cooldown + _SECOND - 1) // _SECOND,
        'hourly_remaining': hourly,
        'retry_after_seconds': (wait + _SECOND - 1) // _SECOND,
        'daily_remaining': daily,
        'limit_per_hour': _HOURLY_LIMIT,
        'limit_per_24h': _DAILY_LIMIT,
        'followup_limit': _FOLLOWS,
        'cooldown_limit_seconds': _COOLDOWN // _SECOND,
    }


def _circuit(db):
    row = db.execute('SELECT reason, seen_reserved_seq FROM circuit WHERE id = 1').fetchone()
    if row is None:
        raise RuntimeError('corrupt')
    return row


def _set_reason(db, reason):
    if reason is not None and not re.fullmatch(r'[\w.:-]{1,64}', reason):
        reason = 'redacted'
    if db.execute('UPDATE circuit SET reason = ? WHERE id = 1', (reason,)).rowcount != 1:
        raise RuntimeError('corrupt')


def _initialize(db, fresh):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if fresh:
        db.execute(_SCHEMA)
        db.execute('CREATE INDEX reservations ON turns(reserved_ns)')
        db.execute('CREATE INDEX finishes ON turns(finished_ns)')
    elif version not in (1, 2):
        raise RuntimeError('corrupt')
    if fresh or version == 1:
        db.execute('CREATE TABLE circuit ('
                   'id INTEGER PRIMARY KEY CHECK(id = 1), reason TEXT, '
                   'seen_reserved_seq INTEGER NOT NULL DEFAULT 0)')
        db.execute('INSERT INTO circuit(id, reason) VALUES(1, '
                   "CASE WHEN EXISTS(SELECT 1 FROM turns WHERE state = 'unknown') "
                   "THEN 'unknown' END)")
        db.execute("CREATE INDEX pending ON turns(seq) WHERE state = 'reserved'")
        db.execute('PRAGMA user_version = 2')
    reason, seen = _circuit(db)
    pending = db.execute("SELECT MAX(seq) FROM turns WHERE state = 'reserved' AND seq > ?",
                         (seen,)).fetchone()[0]
    if pending is not None:
        db.execute('UPDATE circuit SET reason = ?, seen_reserved_seq = ? WHERE id = 1',
                   (reason or 'orphaned_reservation', pending))


@contextmanager
def _storage():
    try:
        yield
    except (OSError, sqlite3.OperationalError, OverflowError):
        raise RuntimeError('storage_error') from None
    except sqlite3.DatabaseError:
        raise RuntimeError('corrupt') from None


def _open_db(directory, lock_fd):
    path = directory / 'ledger.sqlite3'
    initialized = os.fstat(lock_fd).st_size != 0
    try:
        info = path.lstat()
    except FileNotFoundError:
        if initialized:
            raise RuntimeError('corrupt') from None
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        fresh = True
    else:
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise RuntimeError('corrupt')
        fresh = False
    db = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        db.execute('PRAGMA fullfsync = ON')
        db.execute('PRAGMA synchronous = EXTRA')
        if db.execute('PRAGMA journal_mode = PERSIST').fetchone()[0] != 'persist':
            raise RuntimeError('storage_error')
        with db:
            db.execute('BEGIN IMMEDIATE')
            _initialize(db, fresh)
        if not initialized:
            if os.write(lock_fd, b'1') != 1:
                raise RuntimeError('storage_error')
            os.fsync(lock_fd)
        return db
    except BaseException:
        db.close()
        raise


class Ledger:
    def __init__(self, directory: Path):
        self._directory = directory.absolute()
        self._owner = None
        self._db = None

    def _held(self):
        return self._owner == (os.getpid(), threading.get_ident())

    @contextmanager
    def locked(self):
        owner = (os.getpid(), threading.get_ident())
        if self._held():
            raise RuntimeError('busy')
        with _storage():
            fd = os.open(self._directory / 'ledger.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            with _storage():
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError('busy') from None
                db = _open_db(self._directory, fd)
            with closing(db):
                self._db = db
                self._owner = owner
                try:
                    yield self
                finally:
                    self._owner = None
                    self._db = None
        finally:
            os.close(fd)

    @contextmanager
    def _transaction(self, write=False):
        held = self._held()
        if write and not held:
            raise RuntimeError('lock_required')
        with nullcontext() if held else self.locked():
            with _storage(), self._db as db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db

    def trip(self, reason: str) -> None:
        with self._transaction(write=True) as db:
            _set_reason(db, reason or 'manual')

    def resume(self) -> None:
        with self._transaction(write=True) as db:
            _set_reason(db, None)

    def reserve(self, task_id: str, request_id: str, follow: bool, prompt: str) -> list[str]:
        _text(task_id, 'invalid_task_id')
        _text(request_id, 'invalid_request_id')
        if type(follow) is not bool:
            raise RuntimeError('invalid_follow')
        _text(prompt, 'invalid_prompt')
        normalized = unicodedata.normalize('NFC', ' '.join(prompt.split()))
        digest = hashlib.sha256(normalized.encode('utf-8')).digest()
        with self._transaction(write=True) as db:
            if _circuit(db)[0] is not None:
                raise RuntimeError('circuit_open')
            if db.execute('SELECT 1 FROM turns WHERE request_id = ?', (request_id,)).fetchone():
                raise RuntimeError('duplicate')
            rows = db.execute(
                'SELECT marker, state, digest FROM turns WHERE task_id = ? ORDER BY seq',
                (task_id,)
            ).fetchall()
            if follow:
                if not rows:
                    raise RuntimeError('not_found')
                if rows[-1][1] != 'complete':
                    raise RuntimeError('not_complete')
                if len(rows) >= 1 + _FOLLOWS:
                    raise RuntimeError('follow_limit')
                if any(row[2] == digest for row in rows):
                    raise RuntimeError('duplicate_prompt')
            elif rows:
                raise RuntimeError('duplicate_task')
            now = time.time_ns()
            budget = _usage(db, now)
            if not budget['hourly_remaining']:
                raise RuntimeError('hourly')
            if not budget['daily_remaining']:
                raise RuntimeError('daily')
            if budget['cooldown_seconds']:
                raise RuntimeError('cooldown')
            marker = 'GDM-' + uuid4().hex
            db.execute(
                'INSERT INTO turns(task_id, request_id, digest, marker, reserved_ns) VALUES(?,?,?,?,?)',
                (task_id, request_id, digest, marker, now)
            )
            return [row[0] for row in rows] + [marker]

    def finish(self, request_id: str, state: str, reason: Optional[str] = None) -> None:
        _text(request_id, 'invalid_request_id')
        if type(state) is not str or state not in _FINAL:
            raise RuntimeError('invalid_state')
        with self._transaction(write=True) as db:
            row = db.execute('SELECT state, reserved_ns FROM turns WHERE request_id = ?',
                             (request_id,)).fetchone()
            if not row:
                raise RuntimeError('not_found')
            if row[0] != 'reserved':
                raise RuntimeError('already_finished')
            db.execute('UPDATE turns SET state = ?, finished_ns = ? WHERE request_id = ?',
                       (state, max(time.time_ns(), row[1]), request_id))
            if state == 'unknown' or reason:
                _set_reason(db, reason or 'unknown')

    def recover(self, request_id: str) -> None:
        # Only after the exact last marker and completed answer have been verified in the UI.
        with self._transaction(write=True) as db:
            change = db.execute(
                "UPDATE turns SET state='complete', finished_ns=MAX(?,reserved_ns,COALESCE(finished_ns,0)) "
                "WHERE request_id=? AND state IN ('reserved','unknown')", (time.time_ns(),request_id))
            if change.rowcount != 1:
                raise RuntimeError('not_recoverable')

    def status(self, task_id: str) -> dict:
        _text(task_id, 'invalid_task_id')
        with self._transaction() as db:
            rows = db.execute(
                'SELECT request_id, state, marker FROM turns WHERE task_id = ? ORDER BY seq',
                (task_id,)
            ).fetchall()
            if not rows:
                raise RuntimeError('not_found')
            return {'task_id': task_id, 'request_id': rows[-1][0], 'state': rows[-1][1],
                    'turns': len(rows), 'markers': [row[2] for row in rows]}

    def budget(self) -> dict:
        with self._transaction() as db:
            reason, _ = _circuit(db)
            return dict(_usage(db, time.time_ns()), blocked=reason is not None, block_reason=reason)
