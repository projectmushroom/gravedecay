"""Owner-only rotation of an opted-in, local Linux T3 activity session."""
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

WINDOW = 3 * 86400
LIMIT = 8192
LOCAL_URL = "http://127.0.0.1:4711"


def _read(source):
    info = os.fstat(source.fileno())
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError("unsafe activity secret")
    text = source.read(LIMIT + 1)
    if len(text) > LIMIT:
        raise ValueError("oversized activity secret")
    return text.decode("utf-8")


def _expiry(value):
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def renew(root, t3, current, verify):
    """Return a live bearer. Only the dashboard's single background worker calls this."""
    directory = Path(root) / "config/secrets"
    info = directory.lstat()
    if (os.geteuid() == 0 or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or directory.resolve() != directory):
        raise ValueError("unsafe activity directory")
    path = directory / "t3-activity.env"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        text = _read(source)
        fields = {}
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith(("#", ";")):
                continue
            key, sep, value = line.partition("=")
            if not sep or key in fields or not re.fullmatch(r"T3_ACTIVITY_[A-Z_]+", key) or line.endswith("\\"):
                raise ValueError("ambiguous activity file")
            fields[key] = value
        if (fields.get("T3_ACTIVITY_AUTO_RENEW") != "1" or fields.get("T3_ACTIVITY_URL") != LOCAL_URL
                or fields.get("T3_ACTIVITY_TOKEN") != current or not current):
            raise ValueError("activity configuration changed")
        expires = fields.get("T3_ACTIVITY_EXPIRES_AT")
        if expires and _expiry(expires) > time.time() + WINDOW:
            return current

        # Do not mint on an outage, explicit revocation, or arbitrary auth error.
        verify(current, allow_expired=True)
        result = subprocess.run(
            [t3, "auth", "session", "issue", "--base-dir", str(Path(root) / "agents/t3code"),
             "--scope", "orchestration:read", "--ttl", "30d", "--label", "Gravedecay activity", "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=True, env={k: v for k, v in os.environ.items() if not k.startswith("T3_ACTIVITY_")})
        issued = json.loads(result.stdout)
        token, expiry = issued["token"], issued["expiresAt"]
        if (issued["scopes"] != ["orchestration:read"] or not re.fullmatch(r"[a-zA-Z0-9._~-]+", token)
                or not re.fullmatch(r"[0-9T:.+Z-]+", expiry)
                or not time.time() + WINDOW < _expiry(expiry) <= time.time() + 31 * 86400):
            raise ValueError("unexpected T3 session")
        verify(token, allow_expired=False)

        updated = re.sub(r"(?m)^T3_ACTIVITY_TOKEN=.*$", "T3_ACTIVITY_TOKEN=" + token, text)
        if expires is not None:
            updated = re.sub(r"(?m)^T3_ACTIVITY_EXPIRES_AT=.*$", "T3_ACTIVITY_EXPIRES_AT=" + expiry, updated)
        else:
            updated = updated.rstrip("\n") + "\nT3_ACTIVITY_EXPIRES_AT=" + expiry + "\n"
        if len(updated.encode()) > LIMIT:
            raise ValueError("oversized activity file")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stage:
            try:
                stage.write(updated.encode())
                stage.flush()
                os.fsync(stage.fileno())
                source.seek(0)
                if _read(source) != text or not os.path.samestat(path.lstat(), os.fstat(fd)):
                    raise ValueError("activity file changed during renewal")
                os.replace(stage.name, path)
            finally:
                Path(stage.name).unlink(missing_ok=True)
        return token
