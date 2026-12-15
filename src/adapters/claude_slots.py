"""C (slot-root fix): the Claude config homes of this Windows account's account slots, one shared bounded helper.

A slot is %USERPROFILE%\\.rec\\claude\\accounts\\<slot>\\config. Slot directory names are numeric (10001) or named
(org-demo); both are accepted. Only plain directories count (no links, no junctions). At most MAX_SLOTS slot
directories are looked at; when there are more, or the accounts directory cannot be listed, the result says the
discovery is incomplete instead of silently returning part of it. Only directory entries are listed: no file in a
slot is opened here (sessions/*.key in particular is never opened).

Users: claude._candidate_homes / _select_home (legacy route), claude_pipe_route.homes (native pipe route),
claude_reception.discover (reception setup).
"""
import os
import re
import stat
from pathlib import Path

MAX_SLOTS = 64
SLOT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _plain_dir(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & 0x400)


def accounts_dir(base=None):
    return Path(base if base is not None else Path.home()) / ".rec" / "claude" / "accounts"


def slot_homes(base=None):
    """(homes, incomplete): <accounts>/<slot>/config for numeric and named slots, sorted by slot name, bounded."""
    accounts = accounts_dir(base)
    if not _plain_dir(accounts):
        return [], False
    names = []
    try:
        with os.scandir(accounts) as entries:
            for count, entry in enumerate(entries):
                if count >= MAX_SLOTS:
                    return _homes(accounts, names), True
                if SLOT_NAME.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                    names.append(entry.name)
    except OSError:
        return _homes(accounts, names), True
    return _homes(accounts, names), False


def _homes(accounts, names):
    return [accounts / name / "config" for name in sorted(names) if _plain_dir(accounts / name / "config")]
