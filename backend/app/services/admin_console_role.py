"""Roles the OpenEyes admin console set for people in Fin AI.

The admin console (oe-app-switcher) lets an administrator pick a per-app role
for each person — e.g. Interviewer in Fin AI while the same person is HR Admin
in LeaveDesk. Every other app *asks* the console over loopback at sign-in;
Fin AI runs in Docker and cannot reach the host's loopback, so the console
*pushes* each change here instead (POST /api/v1/auth/admin-console-role, see
api/auth.py) with { email, role } — role null meaning "back to Fin AI's own
default".

Pushed roles are kept in a small JSON file on the persistent data volume
(they can arrive before the person has ever signed in, so there may be no
user row to write to yet), applied immediately to an existing user row, and
re-applied at every sign-in (apply()) so they win over the realm-role
first-login mapping and HR_ADMIN_EMAILS.
"""
import json
import logging
import os
import tempfile
import threading
from typing import Optional

from .. import models

logger = logging.getLogger(__name__)

ROLES = frozenset({models.HR_ADMIN, models.RECRUITER, models.HIRING_MANAGER, models.INTERVIEWER})

_lock = threading.Lock()


def _path() -> str:
    return os.environ.get("ADMIN_CONSOLE_ROLES_FILE", "/app/data/admin_console_roles.json")


def _read() -> dict:
    try:
        with open(_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("[AdminConsoleRole] unreadable %s: %s", _path(), exc)
        return {}


def _write(data: dict) -> None:
    directory = os.path.dirname(_path()) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".admin_console_roles.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, _path())


def pinned_role(email: str) -> Optional[str]:
    role = _read().get((email or "").strip().lower())
    return role if role in ROLES else None


def set_pinned_role(email: str, role: Optional[str]) -> None:
    key = (email or "").strip().lower()
    with _lock:
        data = _read()
        if role:
            data[key] = role
        else:
            data.pop(key, None)
        _write(data)


def apply(user) -> bool:
    """Puts the pinned role (if any) on `user`. Returns whether it changed."""
    role = pinned_role(user.email)
    if role and user.role != role:
        user.role = role
        return True
    return False
