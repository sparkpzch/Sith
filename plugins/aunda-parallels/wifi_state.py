"""Private, bounded JSON records. No state directories or subprocesses on import."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import tempfile

MAX_BYTES = 65536


def directory(name):
    root = Path.home() / '.aunda'
    path = root / name
    if root.is_symlink() or path.is_symlink():
        raise ValueError('Refusing symlink state directory')
    return path


def read(path):
    try:
        if path.is_symlink() or path.stat().st_size > MAX_BYTES:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as handle:
            value = json.loads(handle.read(MAX_BYTES + 1))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


@contextlib.contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd = os.open(path.parent / '.state.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write(path, value):
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if len(payload.encode()) > MAX_BYTES or path.is_symlink():
        raise ValueError('Invalid/oversized state record')
    fd, temporary = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
