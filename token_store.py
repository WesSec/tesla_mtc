"""Remembers the newest Tesla refresh token between runs.

Tesla can answer a refresh with a new refresh token, after which the old one may stop working.
The newest token is kept in TESLA_TOKEN_FILE, together with a fingerprint of the
TESLA_REFRESH_TOKEN it came from: entering another token in .env always wins over the file.
"""
import hashlib
import json
import logging
import os
import tempfile
import time

DEFAULT_TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "tesla_token.json")


def _token_file():
    return os.getenv("TESLA_TOKEN_FILE") or DEFAULT_TOKEN_FILE


def _fingerprint(token):
    return hashlib.sha256((token or "").encode()).hexdigest()


def _read(env_token):
    """(refresh token, time of the last refresh) saved for env_token, or (None, 0)."""
    try:
        with open(_token_file(), encoding="utf-8") as f:
            stored = json.load(f)
        if stored["source"] == _fingerprint(env_token) and stored["refresh_token"]:
            return stored["refresh_token"], float(stored["refreshed"])
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as e:
        logging.warning(f"Could not read the saved Tesla token, using TESLA_REFRESH_TOKEN: {type(e).__name__}")
    return None, 0


def load(env_token):
    """The newest refresh token that descends from env_token, or env_token itself."""
    return _read(env_token)[0] or env_token


def last_refresh(env_token):
    """When env_token, or a token that descends from it, was last refreshed (0: never)."""
    return _read(env_token)[1]


def can_save():
    try:
        folder = os.path.dirname(os.path.abspath(_token_file()))
        os.makedirs(folder, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


def save(env_token, refresh_token):
    """Save refresh_token, readable by this user only. Failing to save never stops the run."""
    path = _token_file()
    tmp = None
    try:
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        # Write next to the target and swap, so an interrupted run never leaves half a token.
        # mkstemp creates the file with mode 0600.
        fd, tmp = tempfile.mkstemp(dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"source": _fingerprint(env_token), "refresh_token": refresh_token,
                       "refreshed": time.time()}, f)
            # On disk before the swap: the old token may already be useless after a power cut
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as e:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
        logging.warning(f"Could not save the Tesla refresh token; a next run may fail: {e}")
