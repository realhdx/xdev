"""SQLite policy verification shared by the receiver and the offline operator tool."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
from uuid import uuid4


MAIN = "adapter-recipes.sqlite3"
NAMES = tuple(MAIN + suffix for suffix in ("", "-journal", "-wal", "-shm"))
SCHEMA_114 = "b54b357056b8d650f118a1aa23deb1be0899a1cecfd4c8aa8c9c5e4563b8121a"
# Exact supported migrations: the pre-retention schema with/without the
# reactivation table and letter index, and the retained pre-reactivation layout.
SCHEMAS = {SCHEMA_114,
           "aba45cfe8298a958817d0240907683732633ea2e2f7af8960c4627699d74d15b",
           "c9c3dfec6d9a69977257f5ef070fed7c3e57c44e64c99f1bc840e9c4bfdd58ad",
           "e5893e21fc860516b5317186c67eb9347f364bbd91f5b0a1cbff22cf1d71cf33"}
ANALYZE_STAT1 = ("table", "sqlite_stat1", "sqlite_stat1", "CREATE TABLE sqlite_stat1(tbl,idx,stat)")
_PARAMETERS = ("CREATE TABLE recipe_parameters (domain INTEGER NOT NULL, label TEXT NOT NULL, "
               "payload TEXT NOT NULL, stamp REAL NOT NULL, PRIMARY KEY(domain, label))")
_IDENT = r"[a-z_][a-z0-9_]{0,63}"
_EXT_NAME = re.compile(r"recipe_ext_[a-z][a-z0-9_]{0,48}", re.ASCII)
_FLAGS = re.ASCII | re.IGNORECASE
_COLUMN = re.compile(rf"({_IDENT}) (INTEGER|REAL|TEXT|BLOB|NUMERIC)( NOT NULL| PRIMARY KEY)?", _FLAGS)
_INDEX_COLUMN = re.compile(rf"({_IDENT})(?: ASC| DESC)?", _FLAGS)
_SCHEMA_LIMIT = 64
JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")


class Hold(sqlite3.DatabaseError):
    """A classified precondition was not met."""


HINTS = {
    "hot_journal": "A receiver can verify and roll back the interrupted transaction before checking the original letter.",
    "busy": "Wait for the existing policy writer to finish, then check the original letter.",
    "empty_history_unverified": "Establish whether this was the first initialization; preserve the files for local recovery.",
    "unknown_schema": "Preserve the local policy files and compare them with a verified backup.",
    "integrity_check_failed": "Keep the affected routes paused and verify the local backup with a maintainer.",
    "unexpected_journal_set": "Preserve the database and its companion files together for local verification.",
    "storage_unverified": "Check local storage access and the recovery guide, then check this letter again.",
}


def diagnostic(error):
    if isinstance(error, Hold):
        status = str(error)
        return status if status in HINTS else "storage_unverified"
    code = getattr(error, "sqlite_errorcode", 0)
    if code in (sqlite3.SQLITE_READONLY_ROLLBACK,):
        return "hot_journal"
    if code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return "busy"
    if code & 255 in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return "integrity_check_failed"
    return "storage_unverified"


def plain(path, directory=False):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            or (not directory and info.st_nlink != 1)):
        raise Hold("unexpected_storage_shape")
    return info


def manifest(directory):
    files = {}
    for name in NAMES:
        path = directory / name
        try:
            info = plain(path)
        except FileNotFoundError:
            continue
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        files[name] = (info.st_size, digest)
    return files


def copy_set(source, destination, expected):
    for name in expected:
        shutil.copyfile(source / name, destination / name)
    if manifest(destination) != expected:
        raise Hold("snapshot_changed")


def _extension_columns(name, sql):
    """Only detached metadata tables may be ignored by an older policy reader."""
    if name == "recipe_parameters" and sql == _PARAMETERS:
        return {"domain", "label", "payload", "stamp"}
    if (not _EXT_NAME.fullmatch(name)
            or not isinstance(sql, str) or len(sql) > 4096 or not sql.isascii()):
        return None
    match = re.fullmatch(rf"CREATE TABLE {name}\s*\(([^()]+?)(?:,\s*PRIMARY KEY\s*\(([^()]+)\))?\)(?: STRICT)?",
                         " ".join(sql.split()), _FLAGS)
    if not match:
        return None
    columns = set()
    for clause in match[1].split(","):
        column = _COLUMN.fullmatch(clause.strip())
        if not column or column[1].lower() in {"rowid", "_rowid_", "oid"}:
            return None
        if column[3] and column[3].upper() == " PRIMARY KEY" and column[2].upper() != "INTEGER":
            return None
        columns.add(column[1].lower())
    if match[2] and not all(key.strip().lower() in columns for key in match[2].split(",")):
        return None
    return columns


def _extension_index(row, extensions):
    kind, name, owner, sql = row
    if kind != "index" or owner not in extensions:
        return False
    if sql is None:
        return name == f"sqlite_autoindex_{owner}_1"
    if owner == "recipe_parameters" and name == "recipe_parameters_age":
        return sql == "CREATE INDEX recipe_parameters_age ON recipe_parameters(domain, stamp DESC)"
    # SQLite shares object names across tables. An extension must not reserve a missing
    # legacy object's name before CREATE ... IF NOT EXISTS performs a core migration.
    if not _EXT_NAME.fullmatch(name) or not isinstance(sql, str) or len(sql) > 4096 or not sql.isascii():
        return False
    match = re.fullmatch(rf"CREATE (?:UNIQUE )?INDEX {name} ON {owner}\s*\(([^()]+)\)", " ".join(sql.split()), _FLAGS)
    if not match:
        return False
    for clause in match[1].split(","):
        column = _INDEX_COLUMN.fullmatch(clause.strip())
        if not column or column[1].lower() not in extensions[owner]:
            return False
    return True


def checked_schema(db):
    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name LIMIT ?",
                        (_SCHEMA_LIMIT + 1,)).fetchall()
    if not schema:
        raise Hold("empty_history_unverified")
    if len(schema) > _SCHEMA_LIMIT:
        raise Hold("unknown_schema")
    extensions = {name: cols for kind, name, owner, sql in schema if kind == "table" and owner == name
                  and (cols := _extension_columns(name, sql))}
    application_schema = [row for row in schema if row != ANALYZE_STAT1
                          and not (row[0] == "table" and row[1] in extensions)
                          and not _extension_index(row, extensions)]
    encoded = json.dumps(application_schema, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if hashlib.sha256(encoded).hexdigest() not in SCHEMAS:
        raise Hold("unknown_schema")
    return schema  # Include extension and statistics rows in the recovery comparison.


def read_policy(path, mode):
    # mode=rw allows SQLite to roll back a hot journal on first read, without
    # creating a missing database. No user data or schema write is requested.
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        schema = checked_schema(db)
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise Hold("integrity_check_failed")
        # Detached indexes may differ while the data rows remain identical.
        digest = hashlib.sha256(json.dumps(schema, separators=(",", ":")).encode("ascii"))
        for kind, name, _, _ in schema:
            if kind == "table":  # Resolved only against the exact known schema above.
                digest.update(name.encode("ascii") + b"\0")
                for row in db.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
                    data = repr(row).encode("utf-8")
                    digest.update(len(data).to_bytes(8, "big") + data)
        return digest.digest()


def empty_first_journal(path, size):
    # Narrowly recognize the header-only record left by the Windows build when
    # BEGIN IMMEDIATE on a new DB dies before its first commit. No page records.
    if size != 512:
        return False
    header = path.read_bytes()
    return (header[:12] == bytes(12) and header[16:20] == bytes(4)
            and int.from_bytes(header[20:24], "big") == size
            and int.from_bytes(header[24:28], "big") == 4096 and not any(header[28:]))


def validate_hot(directory, before):
    journal = directory / NAMES[1]
    if set(before) != {MAIN, journal.name}:
        raise Hold("unexpected_journal_set")
    with journal.open("rb") as stream:
        if before[journal.name][0] <= 512 or stream.read(8) != JOURNAL_MAGIC:
            raise Hold("unsupported_or_cold_journal")
        stream.seek(-8, os.SEEK_END)
        if stream.read(8) == JOURNAL_MAGIC:
            raise Hold("possible_super_journal")


def verified_policy(directory, source, before):
    """Rehearse and verify the snapshot before any read/write open of the original."""
    journal = NAMES[1] in before
    if journal:
        validate_hot(source, before)
    with tempfile.TemporaryDirectory(dir=source, prefix=".recipe-recovery-") as temp:
        rehearsal = Path(temp)
        copy_set(source, rehearsal, before)
        recovered = read_policy(rehearsal / MAIN, "rw")
    if manifest(directory) != before:
        raise Hold("snapshot_changed")
    path = directory / MAIN
    if journal and read_policy(path, "rw") != recovered:
        raise Hold("verification_mismatch")
    if read_policy(path, "ro") != recovered:
        raise Hold("verification_mismatch")


def read_connection(path, *, allow_recovery=False):
    """Open a real read transaction. Automatic recovery requires SQLite's precise hot-journal error."""
    def open_read():
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            checked_schema(db)
            return db
        except BaseException:
            db.close()
            raise

    try:
        return open_read()
    except sqlite3.Error as error:
        if not allow_recovery or diagnostic(error) != "hot_journal":
            raise
    # Other writers can win the race. Originals are never copied back, deleted
    # or replaced. SQLite obtains its own locks for rollback; if anything changed
    # meanwhile, defer to the next check of this letter.
    before = manifest(path.parent)
    validate_hot(path.parent, before)
    verified_policy(path.parent, path.parent, before)
    return open_read()


def recover(root, *, quiesced, confirmed_first_use=False):
    if not quiesced:
        return {"ok": False, "status": "stop_writers_first"}
    if not root.is_absolute() or ".." in root.parts or root.anchor.startswith("\\\\"):
        return {"ok": False, "status": "use_absolute_local_root"}
    directory = root / "state"
    path = directory / MAIN
    backup = None
    try:
        for parent in reversed((directory, *directory.parents)):
            plain(parent, directory=True)
        before = manifest(directory)
        if not before:
            return {"ok": confirmed_first_use, "status": "no_database_or_journal"}
        backup = directory / ("recipe-recovery-" + uuid4().hex)
        backup.mkdir(mode=0o700)
        copy_set(directory, backup, before)
        if manifest(directory) != before:
            raise Hold("snapshot_changed")
        if MAIN not in before or any(name in before for name in NAMES[2:]):
            raise Hold("unexpected_journal_set")
        journal = directory / NAMES[1]
        if before[MAIN][0] == 0:
            if (not confirmed_first_use or (journal.name in before and
                    not empty_first_journal(journal, before[journal.name][0]))):
                raise Hold("empty_history_unverified")
            # Operator independently established the database never existed before
            # this failed first launch. Restore precisely that absence. Keep both copies.
            if journal.name in before:
                journal.rename(backup / "verified-first-use-original.journal")
            path.rename(backup / "verified-first-use-original.zero")
            return {"ok": True, "status": "first_use_absence_restored", "backup": backup.name}
        verified_policy(directory, backup, before)
        return {"ok": True, "status": "journal_recovered" if journal.name in before else "healthy", "backup": backup.name}
    except (Hold, OSError, sqlite3.Error, UnicodeError) as error:
        reason = str(error) if isinstance(error, Hold) else "storage_or_integrity_unverified"
        result = {"ok": False, "status": reason}
        if backup is not None:
            result["snapshot_directory"] = backup.name
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--quiesced", action="store_true", help="All writers for this local root have stopped.")
    parser.add_argument("--confirmed-first-use", action="store_true",
                        help="Independent deployment records prove the database was absent before this first initialization.")
    args = parser.parse_args()
    outcome = recover(args.root, quiesced=args.quiesced, confirmed_first_use=args.confirmed_first_use)
    print(json.dumps(outcome))
    raise SystemExit(0 if outcome["ok"] else 2)
