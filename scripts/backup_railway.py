"""Dump production, restore it, and time the restore. Every run.

WHY THIS VERIFIES RATHER THAN JUST COPIES
-----------------------------------------
A backup nobody has restored is a hypothesis. This project has produced five
cases where a control's documented behaviour and its real behaviour differed, so
a dump file that has never been read back is not evidence of anything.

Each run therefore does the whole loop: dump from Railway, restore into a local
scratch database, compare row counts against the source, and report the elapsed
restore time. That number IS the RTO — measured, not estimated — and it is
re-measured every time rather than being a one-off drill someone remembers doing.

WHAT THIS IS AND IS NOT
-----------------------
It is a LOGICAL backup: RPO equals the interval between runs. Everything written
since the last dump is lost in a disaster.

It is NOT point-in-time recovery, so RPO is the interval between runs.

CORRECTION (2026-08-05): this docstring previously claimed Railway's managed
Postgres CANNOT do PITR, reasoning from archive_mode being context=postmaster
and WAL living on the same volume as the data. That reasoning was sound about
self-managed WAL archiving and wrong about the actual question. Railway sells
Backups and PITR on the Pro plan (Postgres service -> Backups tab). Closing the
RPO gap is a billing decision, not a re-platform.

Kept as a correction rather than deleted: the original claim was confident,
specific, technically literate, and would have sent someone to migrate a
database to solve a problem a plan upgrade solves. Checking what the vendor
sells is not the same as inferring it from pg_settings.

WHERE THE DUMPS GO
------------------
A local directory, which is off-platform and therefore survives a Railway
incident — but is one machine. It survives the provider, not the building. Copy
them somewhere else if the data justifies it.

    python -m scripts.backup_railway              # dump + verify + prune
    python -m scripts.backup_railway --dump-only  # skip the restore drill

THE LOGIN, AND WHERE IT MAY APPEAR
----------------------------------
    --login-file FILE     the login, encrypted by Windows for this user (F02-A)
    --settings-root DIR   the folder with .env and backups/ (this repository)
    --anchor FILE         the certificate authority the server must prove itself to
    --anchor-sha256 HEX   the approved digest of that file

Without --login-file the login is RAILWAY_DB_URL and the anchor is
BACKUP_SSLROOTCERT. A server on another machine is never contacted without an
anchor: every connection uses sslmode=verify-full, so neither the password nor
the data goes to a machine that merely answers at the address.

The password reaches pg_dump through standard input and a file in the
container's memory. It is not an argument, not an environment variable and not in
`docker inspect`; child processes get a short list of ordinary variables rather
than this process's environment; and messages are redacted before they are
printed. Of .env, only the BACKUP_* settings are read with --login-file.

THE PERMISSIONS
---------------
The dump holds no login, owner or permission. Beside it are
railway-<stamp>.permissions.json (what production had, names only, never a
password) and .permissions.sql (one transaction that rebuilds it on a restored
database; the restore check has run it and compared the result). A login it
creates has no password and stays closed (NOLOGIN) until somebody opens it.

THE RECEIPT
-----------
Beside each dump: railway-<stamp>.receipt.json. It ties the archive's SHA-256 to
this run, to the login the DATABASE reported for the session that dumped it, to
the restore comparison and to the monitor's answer.

THE SECOND COPY
---------------
BACKUP_MIRROR_DIR, if set, receives the dump, both permission files and the final
receipt: all four, read back and compared, or none. A set that is not complete goes
to a folder "incomplete" there. second_copy.json says how the last attempt went. A
newest complete copy older than BACKUP_MIRROR_MAX_AGE_HOURS (24) raises an alarm.
BACKUP_MIRROR_VOLUME is the identity of the one designated drive, as mountvol shows
it. Nothing is written to another drive, or to one that is not encrypted with
BitLocker and unlocked.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from urllib.parse import unquote, urlsplit


def _argument(name: str) -> str:
    """The value after --name, or ''. Read this early because the settings below
    depend on --settings-root."""
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv[:-1] else ""


ROOT = Path(_argument("--settings-root") or Path(__file__).resolve().parents[1])
LOGIN_FILE = _argument("--login-file")


def _load_settings() -> None:
    """Settings from .env; a variable that is already set wins.

    With a login file only BACKUP_* is taken, so the application's secrets never
    enter this process. RAILWAY_DB_URL is needed only without one."""
    from dotenv import dotenv_values
    for k, v in dotenv_values(ROOT / ".env").items():
        if v is not None and (k.startswith("BACKUP_") or (k == "RAILWAY_DB_URL" and not LOGIN_FILE)):
            os.environ.setdefault(k, v)


_load_settings()

BACKUP_DIR = Path(os.getenv("BACKUP_DIR", str(ROOT / "backups")))
KEEP = int(os.getenv("BACKUP_KEEP", "14"))
MIRROR_MAX_AGE_HOURS = float(os.getenv("BACKUP_MIRROR_MAX_AGE_HOURS", "24"))
SCRATCH_DB = os.getenv("BACKUP_SCRATCH_DB", "restore_drill")

# Schemas the dump deliberately skips, and the ceiling that keeps that decision
# honest.
#
# This database carries Supabase scaffolding, `auth` and `storage`, left over
# from an earlier platform. Both have row-level security enabled, and pg_dump
# refuses to copy a table whose rows a policy could filter, because the result
# would look like a backup while silently omitting rows. The alternative to
# skipping them is granting the dump role BYPASSRLS, which is a standing
# permission to see through every present and future policy.
#
# They are skipped instead, because on 2026-09-27 all 29 tables were empty:
# 26 occupied zero bytes, and the remaining two held Supabase's own migration
# bookkeeping. Nothing in `public` references either schema by foreign key,
# function or view. The application authenticates against
# `public.auth_credentials`.
#
# That measurement is the premise of the exclusion, so the backup re-checks it
# every run rather than trusting a comment. If these schemas ever hold real
# data, skipping them would be data loss, and the run stops instead.
#
# `n8n_legacy` and `realtime` joined them on 2026-10-08, for a different reason
# with the same conclusion. The 2026-10-05 revoke of pg_read_all_data left the
# dump role unable to read all 62 of their tables, because neither schema ever
# carried a direct grant -- the role reached them only through the membership.
#
# Restoring that reach would have meant granting the audit credential standing
# SELECT on two vendor schemas to preserve a copy of nothing. Measured from the
# last good dump (railway-20261005): n8n_legacy holds 751 rows across 59 tables,
# and every one of them is n8n's own installation bookkeeping -- 415 role_scope,
# 174 scope, 143 migrations, 13 role, 3 settings, and one row each in project,
# project_relation and "user". There are no workflows, no executions and no
# credentials; the backend moved off n8n and nothing in `public` references
# either schema. Together the two schemas occupy 131,072 bytes, which the
# ceiling below already covers, so the same re-measurement keeps this honest.
EXCLUDE_SCHEMAS = [x.strip() for x in
                   os.getenv("BACKUP_EXCLUDE_SCHEMAS",
                             "auth,storage,n8n_legacy,realtime").split(",")
                   if x.strip()]
MAX_EXCLUDED_BYTES = int(os.getenv("BACKUP_MAX_EXCLUDED_BYTES", str(1 << 20)))

# Individual tables the dump deliberately omits, because the dump role is not
# permitted to read them.
#
# On 2026-10-05 the OTP trust boundary revoked pg_read_all_data from
# crm_readonly so that the audit credential could not read the OTP pepper in
# public.auth_secrets. That is the intended posture. It also stopped this
# backup for three nights: the row census selects from every table in public,
# and pg_dump takes an ACCESS SHARE lock on every table it dumps, so both died
# on `permission denied for table auth_secrets`.
#
# --exclude-table-data is NOT a way out. Measured on PostgreSQL 18.6: pg_dump
# issues one LOCK TABLE covering the whole dump set before it reads anything,
# and that set still includes a table whose data was excluded, so the run fails
# identically. Only --exclude-table removes the table from the set, and it
# removes the table DEFINITION along with the rows.
#
# So a restore from these dumps has no auth_secrets table at all. That is a
# recovery obligation, not a silent gap: see docs/runbook_restore.md, which
# carries the statement that recreates it and re-provisions a fresh pepper. The
# pepper is a credential, and keeping a credential out of fourteen dump files
# on a laptop and an external drive is the better trade.
EXCLUDE_TABLES = [x.strip() for x in
                  os.getenv("BACKUP_EXCLUDE_TABLES", "public.auth_secrets").split(",")
                  if x.strip()]

# EVERY table is verified, not a sample.
#
# The first version checked ten representative tables and printed only those,
# which read as though ten tables were the entire backup. Sampling was also the
# weaker choice: a restore that drops one obscure table passes a ten-table spot
# check, and 223 exact counts cost one round trip per side when they are issued
# as a single UNION ALL rather than 223 separate queries.
#
# These few are printed individually because a human reading the output wants to
# see business data, audit trail and derived state named. The PASS/FAIL is
# decided across all of them.
HIGHLIGHT = ("accounts", "contacts", "opportunities", "orders", "activities",
             "cases", "audit_log", "content_embeddings",
             "record_field_history", "memory_erasure_log")


# THE RESTORE TARGET MUST CARRY PRODUCTION'S EXTENSIONS.
#
# With plain postgres:18 the restore silently lost the `items` table: it uses
# the `vector` type, CREATE EXTENSION vector failed in the container, and the
# dependent table never landed. 223 tables restored against 224 in production,
# and a ten-table spot check called it verified.
#
# pgvector/pgvector is the same postgres image with the extension present.
PG_IMAGE = os.getenv("BACKUP_PG_IMAGE", "pgvector/pgvector:pg18")


class Source:
    """The production database: where it is, who logs in, and how it proves itself."""

    def __init__(self):
        if LOGIN_FILE:
            try:
                rec = json.loads(_unprotect(Path(LOGIN_FILE).read_bytes()).decode("utf-8"))
                self.host, self.port, self.dbname, self.user, self.password = (
                    str(rec[k]) for k in ("host", "port", "dbname", "user", "password"))
            except Exception as exc:                            # noqa: BLE001
                raise SystemExit(f"the saved login could not be read ({type(exc).__name__})") from None
        else:
            u = urlsplit((os.environ.pop("RAILWAY_DB_URL", "") or "").strip())
            if not u.hostname:
                raise SystemExit("RAILWAY_DB_URL is not set")
            self.host, self.port = u.hostname, str(u.port or 5432)
            self.dbname, self.user = unquote(u.path.lstrip("/")), unquote(u.username or "")
            self.password = unquote(u.password or "")
        for v in (self.host, self.port, self.dbname, self.user):
            if not re.fullmatch(r"[A-Za-z0-9_.\-]+", v):
                raise SystemExit("the login has an unexpected character in its host, port, database or user")
        if not self.password or re.search(r"[\r\n\0]", self.password):
            raise SystemExit("the login has no usable password")
        _SECRETS.append(self.password)

        self.anchor = _argument("--anchor") or os.getenv("BACKUP_SSLROOTCERT", "").strip()
        if not self.anchor:
            raise SystemExit("no certificate authority given (--anchor or BACKUP_SSLROOTCERT); "
                             "production is not contacted without one")
        self.anchor = str(Path(self.anchor).resolve())
        try:
            pem = Path(self.anchor).read_bytes()
        except OSError as exc:
            raise SystemExit(f"the certificate authority file could not be read ({type(exc).__name__})") from None
        if pem.count(b"-----BEGIN CERTIFICATE-----") != 1:
            raise SystemExit("the certificate authority file must hold exactly one certificate")
        self.anchor_sha256 = hashlib.sha256(pem).hexdigest()
        want = _argument("--anchor-sha256").lower()
        if (LOGIN_FILE or want) and self.anchor_sha256 != want:
            raise SystemExit("the certificate authority file is not the approved one")

    def connect(self, name: str = "crm_backup_check"):
        import psycopg2
        return psycopg2.connect(host=self.host, port=self.port, dbname=self.dbname, user=self.user,
                                password=self.password, sslmode="verify-full", sslrootcert=self.anchor,
                                gssencmode="disable", connect_timeout=20, application_name=name)

    def conninfo(self, name: str) -> str:
        """For pg_dump, inside the container. Everything but the password."""
        return (f"host={self.host} port={self.port} dbname={self.dbname} user={self.user} "
                f"sslmode=verify-full sslrootcert=/anchor.crt gssencmode=disable connect_timeout=20 "
                f"passfile=/run/login/pgpass application_name={name}")

    def passfile(self) -> bytes:
        secret = self.password.replace("\\", "\\\\").replace(":", "\\:")
        return f"*:*:*:*:{secret}\n".encode("utf-8")


_SECRETS: list = []


def _redact(text: str) -> str:
    """Remove the password, and the user part of any database address."""
    for secret in _SECRETS:
        text = text.replace(secret, "[hidden]")
    return re.sub(r"(postgres(?:ql)?://)[^\s@/]*@", r"\1[hidden]@", text or "")


def _unprotect(data: bytes) -> bytes:
    """Decrypt with Windows for the current user (DPAPI)."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("n", wintypes.DWORD), ("p", ctypes.POINTER(ctypes.c_char))]
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    k32.LocalFree.argtypes, k32.LocalFree.restype = [ctypes.c_void_p], ctypes.c_void_p
    buf = ctypes.create_string_buffer(data, len(data))
    src, dst = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):      # 1: never show a window
        raise OSError(ctypes.get_last_error(), "Windows could not decrypt the login")
    try:
        return ctypes.string_at(dst.p, dst.n)
    finally:
        k32.LocalFree(ctypes.cast(dst.p, ctypes.c_void_p))


# What a child process may know. Everything else, above all anything secret, stays here.
_CHILD_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "HOME", "USERPROFILE", "HOMEDRIVE",
              "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMW6432", "USERNAME",
              "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"}


def _run(*args, stdin: bytes = None) -> subprocess.CompletedProcess:
    """Run docker with a minimal environment. Output comes back as redacted text."""
    env = {k: v for k, v in os.environ.items() if k.upper() in _CHILD_ENV}
    r = subprocess.run(["docker", *args], capture_output=True, env=env,
                       **({"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}))
    r.stdout, r.stderr = (_redact(x.decode("utf-8", "replace")) for x in (r.stdout, r.stderr))
    return r


def _pg_dump(src: Source, name: str, out: str, snapshot: str) -> subprocess.CompletedProcess:
    """pg_dump inside a container of the server's major version.

    pg_dump REFUSES to dump a server newer than itself, and pg_restore cannot read
    an archive from a newer major version. Railway runs 18; the local client here
    is 17. Rather than require a client upgrade on every machine that takes a
    backup, the tool is pinned to the server's major version.

    The shell writes standard input to a file in memory that only root in this
    container can read, and is then replaced by pg_dump, which reads it as a
    password file."""
    return _run("run", "--rm", "-i", "--log-driver", "none", "--name", name.replace("_", "-"),
                "--tmpfs", "/run/login:size=64k,mode=0700", "-v", f"{src.anchor}:/anchor.crt:ro",
                "-v", f"{BACKUP_DIR}:/backup", "--entrypoint", "sh", PG_IMAGE,
                "-c", 'umask 077; cat > /run/login/pgpass; exec pg_dump "$@"', "pg_dump",
                "-d", src.conninfo(name), f"--snapshot={snapshot}", "--no-password",
                "-Fc", "--no-owner", "--no-acl",
                *[f"--exclude-schema={x}" for x in EXCLUDE_SCHEMAS],
                *[f"--exclude-table={x}" for x in EXCLUDE_TABLES],
                "-f", f"/backup/{out}", stdin=src.passfile())


class Watch(threading.Thread):
    """Ask the database who is dumping it.

    The login pg_dump was given is this script's own claim. pg_stat_activity is
    the server's: the login, whether that session is encrypted, and when it
    started. A login may see its own sessions there."""

    def __init__(self, src: Source, name: str):
        super().__init__(daemon=True)
        self.src, self.name_, self.seen, self.done = src, name, None, threading.Event()

    def run(self):
        try:
            conn = self.src.connect("crm_backup_watch")
            conn.autocommit = True
            with conn.cursor() as cur:
                while not self.seen and not self.done.wait(0.2):
                    cur.execute("SELECT a.usename::text, s.ssl, s.version, a.backend_start::text FROM pg_catalog.pg_stat_activity a "
                                "JOIN pg_catalog.pg_stat_ssl s USING (pid) WHERE a.application_name = %s", (self.name_,))
                    r = cur.fetchone()
                    if r:
                        self.seen = dict(zip(("login", "tls", "tls_version", "started"), r))
            conn.close()
        except Exception as exc:                                # noqa: BLE001
            print(f"  the dump session could not be observed: {type(exc).__name__}")


def _stderr_excerpt(text: str, head: int = 1200, tail: int = 400) -> str:
    """Excerpt a tool's stderr, keeping the beginning.

    PostgreSQL reports the reason first and the offending statement second, and
    pg_dump's statement here is a LOCK TABLE naming every table in the
    database. Keeping only the trailing 800 characters therefore preserved the
    table list and discarded the reason on every failed run between 2026-09-12
    and 2026-09-26. The cause, "permission denied for schema auth", was never
    once recorded, and the outage ran for sixteen nights.
    """
    text = (text or "").strip()
    if len(text) <= head + tail:
        return text
    omitted = len(text) - head - tail
    return f"{text[:head]}\n  ... {omitted} characters omitted ...\n{text[-tail:]}"


KEEP_INCOMPLETE = 3


def _claims(r: dict, name: str) -> bool:
    """Does this receipt say that the data and the permissions were restored and matched?"""
    p = r["permissions"]
    return bool(r["dump"] == name and r["mismatched"] == [] and r["tables_compared"] > 0
                and r["archive_unchanged"] is True and p["rebuilt"] is True and p["problem"] is None)


def _complete(dump: Path) -> bool:
    """Is this a whole, proven backup: four files, a receipt that says everything was
    verified, and files whose contents are still those the receipt names?

    The contents are read every time. A damaged file can keep its size, and a backup
    that cannot be restored must never push out one that can."""
    receipt, as_json, as_sql = _companions(dump)
    try:
        r = json.loads(receipt.read_text(encoding="utf-8"))
        p = r["permissions"]
        return bool(_claims(r, dump.name) and dump.stat().st_size == r["archive_bytes"] > 0
                    and _sha256(as_json) == p["json_sha256"] and _sha256(as_sql) == p["sql_sha256"]
                    and _sha256(dump) == r["archive_sha256"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _damaged(dump: Path) -> bool:
    """For a set that is not complete: did its receipt say that it was?"""
    try:
        return _claims(json.loads(_companions(dump)[0].read_text(encoding="utf-8")), dump.name)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _prunable(directory: Path) -> tuple:
    """Split the dumps in a directory into (beyond retention, empty leftovers,
    complete sets that stay, sets that were complete and are damaged now).

    Only complete sets count toward KEEP, so nothing else can displace one: on
    2026-12-31 a review showed three-file sets pushing out the last complete one.

      complete      the newest KEEP stay
      incomplete    the newest KEEP_INCOMPLETE stay, for diagnosis or an emergency;
                    a damaged set is one of these
      older script  a dump with no receipt and no permission files. The script before
                    this one checked its data but wrote no proof. It stays until KEEP
                    complete sets newer than it exist

    Order is the time in the name, which a copy does not change. Empty files are
    never backups (sixteen of them once sorted ahead of every real dump); they are
    reported separately and always removed.
    """
    dumps = sorted(directory.glob("railway-*.dump"), key=lambda f: f.name)
    empty = [f for f in dumps if f.stat().st_size == 0]
    whole, older, partial = [], [], []
    for f in dumps:
        if f in empty:
            continue
        if _complete(f):
            whole.append(f)
        elif any(c.exists() for c in _companions(f)):
            partial.append(f)
        else:
            older.append(f)
    beyond = whole[:-KEEP] if KEEP else []
    beyond += partial[:-KEEP_INCOMPLETE]
    if KEEP and len(whole) >= KEEP:
        beyond += [f for f in older if f.name < whole[-KEEP].name]
    return beyond, empty, whole[-KEEP:] if KEEP else whole, [f for f in partial if _damaged(f)]


def _prune(directory: Path) -> list:
    """Apply retention, and return the complete sets that stay."""
    old, empty, whole, damaged = _prunable(directory)
    for f in old + empty:
        f.unlink()
        for c in _companions(f):
            c.unlink(missing_ok=True)
    if old:
        print(f"  pruned {len(old)} dump(s) in {directory.name}; the {KEEP} newest complete sets stay")
    if empty:
        print(f"  removed {len(empty)} zero-byte file(s) left by a failed run")
    if damaged:
        text = (f"DAMAGED: {', '.join(f.name for f in damaged)} in {directory} no longer matches the receipt "
                "and does not count as a backup")
        print(f"  {text}")
        _ping("log", text)
    return whole


def _assert_excluded_are_empty(conn) -> None:
    """Confirm the schemas the dump skips still hold nothing worth keeping.

    Size is read from the catalog rather than counted, because row-level
    security is what makes these schemas unreadable in the first place: a
    SELECT would return whatever the policies allow and report empty tables
    that are not. pg_relation_size is not subject to policy.
    """
    if not EXCLUDE_SCHEMAS:
        return
    with conn.cursor() as cur:
        cur.execute("""
            SELECT n.nspname, c.relname, pg_relation_size(c.oid) AS bytes
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind = 'r' AND n.nspname = ANY(%s)
             ORDER BY bytes DESC""", (EXCLUDE_SCHEMAS,))
        rows = cur.fetchall()
    total = sum(r[2] for r in rows)
    print(f"  skipping {', '.join(EXCLUDE_SCHEMAS)} "
          f"({len(rows)} tables, {total:,} bytes)")
    if total > MAX_EXCLUDED_BYTES:
        biggest = "; ".join(f"{n}.{t} {b:,} bytes" for n, t, b in rows[:5])
        raise SystemExit(
            f"the schemas this backup skips now hold {total:,} bytes, above "
            f"the {MAX_EXCLUDED_BYTES:,} allowed.\n"
            f"  largest: {biggest}\n"
            f"  These were empty when they were excluded. Continuing would "
            f"omit real data from every backup.\n"
            f"  Either include them again -- which needs "
            f"ALTER ROLE <dump role> BYPASSRLS, because they use row-level "
            f"security -- or raise BACKUP_MAX_EXCLUDED_BYTES once the content "
            f"is known to be disposable.")


def _excluded_tables_in(schema: str) -> list:
    """Bare names of the excluded tables that live in `schema`."""
    out = []
    for qualified in EXCLUDE_TABLES:
        s, _, t = qualified.rpartition(".")
        if (s or "public") == schema:
            out.append(t)
    return out


def _assert_unreadable_are_excluded(conn) -> None:
    """Confirm the dump role can read every table this backup claims to carry.

    A table the dump role cannot read cannot be backed up by this path. Each
    one must therefore be named in BACKUP_EXCLUDE_TABLES and accounted for in
    the restore runbook. An unreadable table that is NOT named is a privilege
    change nobody decided here, and the run stops rather than producing a
    backup whose coverage quietly shrank -- which is the same failure the
    schema exclusion above is written to prevent.

    has_table_privilege is used rather than a trial SELECT: it answers the
    question for every table in a single round trip, it reflects role
    membership as well as direct grants -- the distinction that hid this exact
    defect from four earlier gates -- and it costs nothing on a large table.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT n.nspname, c.relname,
                   has_table_privilege(current_user, c.oid, 'SELECT')
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind IN ('r', 'p')
               AND n.nspname NOT IN ('pg_catalog', 'information_schema')
               AND NOT (n.nspname = ANY(%s))
             ORDER BY 1, 2""", (EXCLUDE_SCHEMAS,))
        rows = cur.fetchall()

    declared = {q if "." in q else f"public.{q}" for q in EXCLUDE_TABLES}
    unreadable = {f"{n}.{t}" for n, t, ok in rows if not ok}

    if EXCLUDE_TABLES:
        present = {f"{n}.{t}" for n, t, _ in rows}
        gone = sorted(declared - present)
        print(f"  omitting {', '.join(sorted(declared))} from the dump -- "
              f"a restore will NOT contain {'it' if len(declared) == 1 else 'them'}")
        if gone:
            print(f"  NOTE: {', '.join(gone)} no longer exist(s); the "
                  f"exclusion is stale and can be dropped from "
                  f"BACKUP_EXCLUDE_TABLES")
        readable_but_excluded = sorted(declared & present - unreadable)
        if readable_but_excluded:
            print(f"  NOTE: {', '.join(readable_but_excluded)} "
                  f"{'is' if len(readable_but_excluded) == 1 else 'are'} "
                  f"readable again; still omitted by configuration")

    undeclared = sorted(unreadable - declared)
    if undeclared:
        raise SystemExit(
            f"the dump role cannot read {len(undeclared)} table(s) that this "
            f"backup is supposed to carry:\n"
            f"  {', '.join(undeclared)}\n"
            f"  pg_dump locks every table it dumps, so the run would fail; the "
            f"row census fails first. Privileges changed since the last "
            f"successful backup.\n"
            f"  Either restore the dump role's SELECT on these tables, or -- if "
            f"the revoke was deliberate -- add them to BACKUP_EXCLUDE_TABLES "
            f"and record in docs/runbook_restore.md how a restore recovers "
            f"what they held.")


def _assert_sequences_readable(conn) -> None:
    """Confirm the dump role can read the sequences, which cannot be excluded.

    pg_dump reads every sequence it dumps to capture `last_value`, and a
    sequence has no equivalent of --exclude-table that is safe to use: the
    sequence behind a serial column is created as part of that column, so
    dropping it from the dump would restore a table whose default refers to
    nothing. There is therefore no configuration answer here. Either the role
    can read them or no backup can be taken.

    Worth checking separately for that reason, and worth checking BEFORE the
    dump: pg_dump discovers this about sixty seconds in, after the archive is
    already being written, and reports it as one sequence name rather than as a
    privilege gap with a shape.

    This gap is how the 2026-10-05 revoke of pg_read_all_data stayed invisible.
    The blast radius was measured against tables and views, found 173 of 174
    tables still readable through their own grants, and recorded the sequences
    as "42 objects nothing in the repo reads" -- true of the repo's queries,
    and false of pg_dump, which is the one consumer that reads all of them.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT n.nspname, c.relname,
                   has_sequence_privilege(current_user, c.oid, 'SELECT')
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind = 'S'
               AND n.nspname NOT IN ('pg_catalog', 'information_schema')
               AND NOT (n.nspname = ANY(%s))
             ORDER BY 1, 2""", (EXCLUDE_SCHEMAS,))
        rows = cur.fetchall()
    blocked = [f"{n}.{s}" for n, s, ok in rows if not ok]
    if not blocked:
        print(f"  all {len(rows)} sequences readable")
        return
    shown = ", ".join(blocked[:6]) + (f", +{len(blocked) - 6} more"
                                      if len(blocked) > 6 else "")
    raise SystemExit(
        f"the dump role cannot read {len(blocked)} of {len(rows)} sequences:\n"
        f"  {shown}\n"
        f"  pg_dump reads last_value from every sequence it dumps, and a "
        f"sequence cannot be excluded without breaking the column that owns "
        f"it. No backup can be taken until this is granted:\n"
        f"    GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO <dump role>;\n"
        f"    ALTER DEFAULT PRIVILEGES IN SCHEMA public\n"
        f"        GRANT SELECT ON SEQUENCES TO <dump role>;\n"
        f"  The second statement is what stops the next migration from "
        f"reopening this. A sequence's current value is not a secret; this is "
        f"far narrower than pg_read_all_data and leaves auth_secrets unreadable.")


def _identity(conn) -> dict:
    """What the server says about this session and itself."""
    with conn.cursor() as cur:
        cur.execute("""SELECT session_user::text, current_user::text, current_database()::text, current_setting('server_version'),
                              (SELECT system_identifier::text FROM pg_catalog.pg_control_system()),
                              (SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid = pg_catalog.pg_backend_pid())""")
        return dict(zip(("session_user", "current_user", "database", "server_version", "system_identifier", "tls"), cur.fetchone()))


# F02-A step 2. An older sql/readonly_role.sql, or a restore, gives the audit
# login SELECT on whole tables again, and with it the password verifiers and the
# one-time-code secret. That secret is withheld whether or not step 2 has run.
_STEP2 = "f02a_readonly_without_verifiers.sql"
_VERIFIERS = (("auth_credentials", "password_hash"), ("auth_credentials", "salt"), ("password_reset_tokens", "token_hash"))


def _reopened_verifiers(conn) -> list:
    """What the audit login can read again although it was withheld."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL AND to_regrole('crm_readonly') IS NOT NULL")
        if not cur.fetchone()[0]:
            return []
        cur.execute("SELECT to_regclass('public.auth_secrets') IS NOT NULL AND "
                    "coalesce(has_any_column_privilege('crm_readonly', to_regclass('public.auth_secrets'), 'SELECT'), false)")
        out = ["auth_secrets"] if cur.fetchone()[0] else []
        cur.execute("SELECT 1 FROM public.schema_migrations WHERE filename = %s", (_STEP2,))
        if not cur.fetchone():
            return out
        for t, c in _VERIFIERS:
            cur.execute("SELECT has_column_privilege('crm_readonly', a.attrelid, a.attnum, 'SELECT') FROM pg_catalog.pg_attribute a "
                        "WHERE a.attrelid = to_regclass('public.' || %s) AND a.attname = %s", (t, c))
            r = cur.fetchone()
            if r and r[0]:
                out.append(f"{t}.{c}")
        return out


def _counts(query, tables=None) -> dict:
    """Exact row counts for every ordinary table in `public`, in one round trip.

    `query` takes SQL and returns rows of text or numbers: production through its
    connection, the restored copy through psql inside its container.

    reltuples would be cheaper and is an ESTIMATE — useless for deciding whether
    a restore reproduced the data. A generated UNION ALL gives exact counts for
    all 223 tables at the cost of a single query."""
    present = {r[0] for r in query("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                   "WHERE n.nspname = 'public' AND c.relkind = 'r'")}
    if tables is None:
        # The excluded tables are left out here as well as from the dump.
        # Counting a table the dump does not carry would compare production
        # against a restore that was never meant to hold it, and selecting from
        # one the role may not read raises before any of that matters.
        tables = sorted(present - set(_excluded_tables_in("public")))
    # A table present in production but ABSENT here is the failure this exists to
    # catch, so it must be reported rather than raised.
    out = {t: None for t in tables if t not in present}
    here = [t for t in tables if t in present]
    if here:
        out.update((r[0], int(r[1])) for r in query(" UNION ALL ".join(
            "SELECT '%s' AS t, count(*) AS n FROM public.\"%s\"" % (t.replace("'", "''"), t.replace('"', '""')) for t in here)))
    return out


# ── permissions ─────────────────────────────────────────────────────────────
# The dump is taken with --no-owner --no-acl, so it says nothing about who may do
# what. A blanket GRANT after a restore would undo every restriction production
# has: on 2026-12-31 a rehearsal showed the application could then change the audit
# log and stored passwords. Each backup therefore records logins, owners and
# permissions beside the dump, from the same snapshot, and the restore check
# proves that the record rebuilds them.
#
# Names only: no row of any table, no password and no function text. A setting
# outside _SAFE_SETTINGS is named without its value.
_SAFE_SETTINGS = ("search_path", "default_transaction_read_only", "statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")
_P_NS = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_(toast|temp)'"
_P_X = "CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(x.grantee)::text END AS grantee, x.privilege_type AS priv, x.is_grantable AS opt"
_P_REL = "pg_catalog.quote_ident(n.nspname) || '.' || pg_catalog.quote_ident(c.relname)"
_PERMISSION_SQL = {
 "roles": """SELECT r.rolname::text AS role, r.rolcanlogin AS login, r.rolsuper AS superuser, r.rolinherit AS inherit, r.rolcreaterole AS createrole,
        r.rolcreatedb AS createdb, r.rolreplication AS replication, r.rolbypassrls AS bypassrls, r.rolconnlimit AS connlimit
   FROM pg_catalog.pg_roles r WHERE r.rolname !~ '^pg_' ORDER BY 1""",
 "members": """SELECT g.rolname::text AS role, m.rolname::text AS member, a.admin_option AS admin, a.inherit_option AS inherit, a.set_option AS set
   FROM pg_catalog.pg_auth_members a JOIN pg_catalog.pg_roles g ON g.oid = a.roleid JOIN pg_catalog.pg_roles m ON m.oid = a.member
  WHERE m.rolname !~ '^pg_' ORDER BY 1, 2, 3, 4, 5""",
 "settings": """SELECT pg_catalog.pg_get_userbyid(s.setrole)::text AS role, s.setdatabase <> 0 AS this_db, pg_catalog.split_part(c.v, '=', 1) AS name,
        CASE WHEN pg_catalog.split_part(c.v, '=', 1) = ANY(ARRAY[@SAFE@]) THEN pg_catalog.substr(c.v, pg_catalog.strpos(c.v, '=') + 1) END AS value
   FROM pg_catalog.pg_db_role_setting s CROSS JOIN LATERAL pg_catalog.unnest(s.setconfig) AS c(v)
  WHERE s.setrole <> 0 AND s.setdatabase IN (0, (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())) ORDER BY 1, 2, 3""",
 "owners": """SELECT * FROM (
   SELECT CASE c.relkind WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END AS kind, %s AS obj, pg_catalog.pg_get_userbyid(c.relowner)::text AS owner
     FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'v', 'm', 'p', 'f', 'S') AND %s
   UNION ALL SELECT 'ROUTINE', p.oid::regprocedure::text, pg_catalog.pg_get_userbyid(p.proowner)::text
     FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace WHERE %s
   UNION ALL SELECT 'SCHEMA', pg_catalog.quote_ident(n.nspname), pg_catalog.pg_get_userbyid(n.nspowner)::text FROM pg_catalog.pg_namespace n WHERE %s) q
  ORDER BY 1, 2""" % (_P_REL, _P_NS, _P_NS, _P_NS),
 "grants": """SELECT * FROM (
   SELECT CASE c.relkind WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END AS kind, %s AS obj, NULL::text AS col, %s
     FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
     CROSS JOIN LATERAL pg_catalog.aclexplode(COALESCE(c.relacl, pg_catalog.acldefault(CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END::"char", c.relowner))) x
    WHERE c.relkind IN ('r', 'v', 'm', 'p', 'f', 'S') AND %s
   UNION ALL SELECT 'TABLE', %s, pg_catalog.quote_ident(a.attname), %s
     FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
     CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) x WHERE NOT a.attisdropped AND %s
   UNION ALL SELECT 'ROUTINE', p.oid::regprocedure::text, NULL, %s
     FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
     CROSS JOIN LATERAL pg_catalog.aclexplode(COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))) x WHERE %s
   UNION ALL SELECT 'SCHEMA', pg_catalog.quote_ident(n.nspname), NULL, %s
     FROM pg_catalog.pg_namespace n CROSS JOIN LATERAL pg_catalog.aclexplode(COALESCE(n.nspacl, pg_catalog.acldefault('n', n.nspowner))) x WHERE %s
   UNION ALL SELECT 'DATABASE', '', NULL, %s
     FROM pg_catalog.pg_database d CROSS JOIN LATERAL pg_catalog.aclexplode(COALESCE(d.datacl, pg_catalog.acldefault('d', d.datdba))) x
    WHERE d.datname = current_database()) q ORDER BY 1, 2, 3 NULLS FIRST, 4, 5, 6""" % (_P_REL, _P_X, _P_NS, _P_REL, _P_X, _P_NS, _P_X, _P_NS, _P_X, _P_NS, _P_X),
 "defaults": """SELECT pg_catalog.pg_get_userbyid(d.defaclrole)::text AS role, pg_catalog.quote_ident(n.nspname) AS schema, d.defaclobjtype::text AS type, %s
   FROM pg_catalog.pg_default_acl d LEFT JOIN pg_catalog.pg_namespace n ON n.oid = d.defaclnamespace
   LEFT JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) x ON true ORDER BY 1, 2 NULLS FIRST, 3, 4, 5, 6""" % _P_X,
}


def _permissions(query) -> dict:
    """The permissions as data. `query` takes SQL and returns rows, as in _counts."""
    safe = ", ".join("'%s'" % x for x in _SAFE_SETTINGS)
    return {k: [json.loads(r[0]) for r in query("SELECT pg_catalog.row_to_json(q)::text FROM (%s) q" % sql.replace("@SAFE@", safe))]
            for k, sql in _PERMISSION_SQL.items()}


def _ident(s):
    return '"' + s.replace('"', '""') + '"'


def _lit(s):
    if "\\" in s or "\0" in s:
        raise ValueError("unexpected character in a name")
    return "'" + s.replace("'", "''") + "'"


def _who(s):
    return "PUBLIC" if s == "PUBLIC" else _ident(s)


_TYPES = {"r": "TABLES", "S": "SEQUENCES", "f": "ROUTINES", "T": "TYPES", "n": "SCHEMAS"}
_PROBE = {"TABLE": "to_regclass", "SEQUENCE": "to_regclass", "ROUTINE": "to_regprocedure", "SCHEMA": "to_regnamespace"}


def _permissions_to_sql(f, source):
    """One transaction that gives a restored database exactly the recorded logins, owners and permissions. New logins get NO password,
    and no login but postgres may be used: which ones were open is in the record ("login"), and opening them is a decision after the security check.
    Recorded objects the restored database lacks are reported; objects it has that were not recorded are reported and closed to everybody."""
    o = ["-- Generated from %s. Run as postgres on a RESTORED database, never on production. Every login stays closed." % source, "\\set ON_ERROR_STOP on", "\\o /dev/null", "BEGIN;",
         "SET LOCAL search_path = pg_catalog, pg_temp;", "SET LOCAL client_min_messages = notice;", "CREATE TEMP TABLE p_known(kind text, obj text, PRIMARY KEY (kind, obj)) ON COMMIT DROP;",
         "CREATE FUNCTION pg_temp.p(k text, o text, present boolean, stmts text[]) RETURNS void LANGUAGE plpgsql AS $p$ DECLARE s text; BEGIN INSERT INTO pg_temp.p_known VALUES (k, o); "
         "IF NOT present THEN RAISE NOTICE 'not in this backup: % %', k, o; RETURN; END IF; FOREACH s IN ARRAY stmts LOOP EXECUTE s; END LOOP; END $p$;"]
    names = [r["role"] for r in f["roles"]]
    for r in f["roles"]:
        n = r["role"]
        flags = "NOLOGIN " + " ".join((a if r[k] else "NO" + a) for a, k in (("SUPERUSER", "superuser"), ("INHERIT", "inherit"), ("CREATEROLE", "createrole"), ("CREATEDB", "createdb"), ("REPLICATION", "replication"), ("BYPASSRLS", "bypassrls")))
        o.append("DO $r$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s) THEN CREATE ROLE %s; RAISE NOTICE 'login created without a password: %%', %s; END IF; END $r$;" % (_lit(n), _ident(n), _lit(n)))
        if n != "postgres":
            o.append("ALTER ROLE %s %s CONNECTION LIMIT %d;" % (_ident(n), flags, r["connlimit"]))
    o.append("DO $r$ DECLARE m record; BEGIN FOR m IN SELECT g.rolname g, u.rolname u FROM pg_auth_members a JOIN pg_roles g ON g.oid = a.roleid JOIN pg_roles u ON u.oid = a.member WHERE u.rolname !~ '^pg_' LOOP EXECUTE format('REVOKE %I FROM %I', m.g, m.u); END LOOP; END $r$;")
    for m in f["members"]:
        o.append("GRANT %s TO %s WITH ADMIN %s, INHERIT %s, SET %s;" % (_ident(m["role"]), _ident(m["member"]), *(str(bool(m[k])).upper() for k in ("admin", "inherit", "set"))))
    for s in f["settings"]:
        if s["value"] is None:
            o.append("DO $r$ BEGIN RAISE WARNING 'setting recorded without its value, set it by hand: %% %%', %s, %s; END $r$;" % (_lit(s["role"]), _lit(s["name"]))); continue
        val = s["value"] if s["name"] == "search_path" else _lit(s["value"])
        body = "ALTER ROLE %s %sSET %s TO %s" % (_ident(s["role"]), "IN DATABASE %I " if s["this_db"] else "", s["name"], val)
        o.append("DO $r$ BEGIN EXECUTE format(%s, current_database()); END $r$;" % _lit(body) if s["this_db"] else body + ";")
    everybody = ", ".join(["PUBLIC"] + [_ident(n) for n in names])
    by = {}
    for g in f["grants"]:
        by.setdefault((g["kind"], g["obj"]), {}).setdefault((g["col"], g["grantee"], g["opt"]), []).append(g["priv"])
    for w in f["owners"]:
        k, obj = w["kind"], w["obj"]
        own = "DO $o$ BEGIN IF (SELECT %s) <> %s THEN ALTER %s %s OWNER TO %s; END IF; END $o$" % (
            {"TABLE": "pg_get_userbyid(relowner) FROM pg_class WHERE oid = to_regclass(%s)", "SEQUENCE": "pg_get_userbyid(relowner) FROM pg_class WHERE oid = to_regclass(%s)",
             "ROUTINE": "pg_get_userbyid(proowner) FROM pg_proc WHERE oid = to_regprocedure(%s)", "SCHEMA": "pg_get_userbyid(nspowner) FROM pg_namespace WHERE oid = to_regnamespace(%s)"}[k] % _lit(obj), _lit(w["owner"]), k, obj, _ident(w["owner"]))
        st = [own, "REVOKE ALL ON %s %s FROM %s" % (k, obj, everybody)]
        for (col, grantee, opt), privs in sorted(by.get((k, obj), {}).items(), key=str):
            p = ", ".join(x + (" (%s)" % col if col else "") for x in sorted(privs))
            st.append("GRANT %s ON %s %s TO %s%s" % (p, k, obj, _who(grantee), " WITH GRANT OPTION" if opt else ""))
        o.append("SELECT pg_temp.p(%s, %s, %s(%s) IS NOT NULL, ARRAY[%s]);" % (_lit(k), _lit(obj), _PROBE[k], _lit(obj), ", ".join(map(_lit, st))))
    st = ["REVOKE ALL ON DATABASE %I FROM " + everybody] + ["GRANT %s ON DATABASE %%I TO %s%s" % (", ".join(sorted(p)), _who(g), " WITH GRANT OPTION" if opt else "") for (c, g, opt), p in sorted(by.get(("DATABASE", ""), {}).items(), key=str)]
    o.append("DO $r$ DECLARE s text; BEGIN FOREACH s IN ARRAY ARRAY[%s] LOOP EXECUTE format(s, current_database()); END LOOP; END $r$;" % ", ".join(map(_lit, st)))
    sch = lambda d: " IN SCHEMA " + d["schema"] if d["schema"] else ""
    for role, sc, t in sorted({(d["role"], d["schema"], d["type"]) for d in f["defaults"]}, key=str):
        head = "ALTER DEFAULT PRIVILEGES FOR ROLE %s%s " % (_ident(role), sch({"schema": sc}))
        rows = [d for d in f["defaults"] if (d["role"], d["schema"], d["type"]) == (role, sc, t)]
        st = [head + "REVOKE ALL ON %s FROM %s" % (_TYPES[t], everybody)]
        for d in rows:
            if d["priv"]:
                st.append(head + "GRANT %s ON %s TO %s%s" % (d["priv"], _TYPES[t], _who(d["grantee"]), " WITH GRANT OPTION" if d["opt"] else ""))
        o.append("DO $r$ BEGIN IF %s THEN %s; ELSE RAISE NOTICE 'default permissions skipped, no such schema'; END IF; END $r$;" % ("to_regnamespace(%s) IS NOT NULL" % _lit(sc) if sc else "true", "; ".join(st)))
    o.append("""DO $u$ DECLARE x record; BEGIN FOR x IN SELECT 'TABLE' k, format('%%I.%%I', n.nspname, c.relname) o FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','v','m','p','f') AND %s
 UNION ALL SELECT 'SEQUENCE', format('%%I.%%I', n.nspname, c.relname) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind = 'S' AND %s
 UNION ALL SELECT 'ROUTINE', p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE %s
 EXCEPT SELECT kind, obj FROM pg_temp.p_known LOOP EXECUTE format('REVOKE ALL ON %%s %%s FROM %s', x.k, x.o); RAISE WARNING 'not recorded, so closed to everybody except its owner: %% %%', x.k, x.o; END LOOP; END $u$;""" % (_P_NS, _P_NS, _P_NS, ", ".join(["PUBLIC"] + [_ident(n).replace("%", "%%") for n in names if n != "postgres"])))
    o += ["COMMIT;", "\\o"]
    return "\n".join(o) + "\n"


def _permissions_diff(want, got):
    """Differences between two captures as readable lines; an empty list means identical."""
    out = []
    for k in _PERMISSION_SQL:
        a, b = ({tuple(sorted((x, str(y)) for x, y in r.items())) for r in s[k]} for s in (want, got))
        for s, w in ((a - b, "missing"), (b - a, "extra")):
            out += ["%s %s: %s" % (w, k, " ".join("%s=%s" % t for t in r)) for r in sorted(s)]
    return out


def _carried(facts: dict) -> dict:
    """The part of a record that this dump can restore: without the excluded schemas and tables."""
    schemas = set(EXCLUDE_SCHEMAS)
    tables = {q if "." in q else f"public.{q}" for q in EXCLUDE_TABLES}

    def kept(r):
        return r.get("schema") not in schemas and r.get("obj", "").split(".")[0] not in schemas and r.get("obj") not in tables
    return {k: [r for r in rows if kept(r)] for k, rows in facts.items()}


def _closed(facts: dict) -> dict:
    """What the SQL must produce: the record with every login but postgres closed."""
    return dict(facts, roles=[r if r["role"] == "postgres" else dict(r, login=False) for r in facts["roles"]])


# Security settings that exist in PostgreSQL but not in the record. Each row found is
# named in the receipt, so that nobody takes "identical" to mean more than the
# categories in _PERMISSION_SQL. Rebuilding them is work for a person.
_NOT_RECORDED_SQL = """
 SELECT 'login expires: ' || rolname FROM pg_catalog.pg_roles WHERE rolvaliduntil IS NOT NULL AND rolname !~ '^pg_'
 UNION ALL SELECT 'setting for every login of a database: ' || pg_catalog.split_part(c, '=', 1) FROM pg_catalog.pg_db_role_setting s, pg_catalog.unnest(s.setconfig) c WHERE s.setrole = 0
 UNION ALL SELECT 'member of a built-in role: ' || m.rolname || ' in ' || g.rolname FROM pg_catalog.pg_auth_members a JOIN pg_catalog.pg_roles g ON g.oid = a.roleid JOIN pg_catalog.pg_roles m ON m.oid = a.member WHERE g.rolname ~ '^pg_' AND m.rolname !~ '^pg_'
 UNION ALL SELECT 'permissions on a type: ' || t.oid::regtype::text FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace WHERE t.typacl IS NOT NULL AND n.nspname NOT IN ('pg_catalog', 'information_schema')
 UNION ALL SELECT 'permissions on a language: ' || lanname FROM pg_catalog.pg_language WHERE lanacl IS NOT NULL AND lanname NOT IN ('internal', 'c', 'sql', 'plpgsql')
 UNION ALL SELECT 'foreign data wrapper: ' || fdwname FROM pg_catalog.pg_foreign_data_wrapper
 UNION ALL SELECT 'foreign server: ' || srvname FROM pg_catalog.pg_foreign_server
 UNION ALL SELECT 'large objects: ' || pg_catalog.count(*) FROM pg_catalog.pg_largeobject_metadata HAVING pg_catalog.count(*) > 0
 UNION ALL SELECT 'permissions on a server parameter: ' || parname FROM pg_catalog.pg_parameter_acl
 UNION ALL SELECT 'extra tablespace: ' || spcname FROM pg_catalog.pg_tablespace WHERE spcname NOT IN ('pg_default', 'pg_global')
 UNION ALL SELECT 'security label on: ' || objtype FROM pg_catalog.pg_seclabels
 UNION ALL SELECT 'changed permissions on a system object: ' || c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_init_privs i ON i.objoid = c.oid AND i.classoid = 'pg_catalog.pg_class'::regclass AND i.objsubid = 0
   WHERE c.relnamespace = 'pg_catalog'::regnamespace AND c.relacl IS DISTINCT FROM i.initprivs
 ORDER BY 1"""


def _record_permissions(production) -> tuple:
    """(facts, SQL that rebuilds them, None, settings outside the record) or (None, None, why not, None). It must not cost the
    night's data: a failure is undone to a savepoint, so the snapshot and the dump go on."""
    production("SAVEPOINT permissions; SELECT 1")
    try:
        # Function names are written with their schema only when it is not on the path.
        production("SET LOCAL search_path = pg_catalog, pg_temp; SELECT 1")
        facts = _permissions(production)
        empty = [k for k in ("roles", "owners", "grants") if not facts[k]]
        if empty:
            raise ValueError("nothing was recorded for: " + ", ".join(empty))
        result = facts, _permissions_to_sql(facts, "the production record in this backup"), None, [r[0] for r in production(_NOT_RECORDED_SQL)]
    except Exception as exc:                                    # noqa: BLE001
        result = None, None, f"not recorded: {type(exc).__name__}: {_redact(str(exc)).strip()[:300]}", None
    # Released as well: a snapshot cannot be exported while a savepoint is open.
    production("ROLLBACK TO SAVEPOINT permissions; RELEASE SAVEPOINT permissions; SELECT 1")
    return result


def _stamp_time(name):
    """The time in a backup's name, or None."""
    m = re.fullmatch(r"railway-(\d{8}-\d{6})\.dump", name or "")
    return datetime.strptime(m[1], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc).timestamp() if m else None


def _companions(dump: Path) -> list:
    return [dump.with_suffix(x) for x in (".receipt.json", ".permissions.json", ".permissions.sql")]


def _save_receipt(dump: Path, receipt: dict) -> None:
    path = dump.with_suffix(".receipt.json")
    path.write_text(json.dumps(receipt, indent=1), encoding="utf-8", newline="\n")
    print(f"  receipt: {path.name}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for part in iter(lambda: fh.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def main() -> int:
    # libpq reads PG* variables for anything a connection leaves out.
    for k in [k for k in os.environ if k.upper().startswith("PG")]:
        del os.environ[k]
    src = Source()
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dump = BACKUP_DIR / f"railway-{stamp}.dump"
    receipt = {"kind": "backup receipt", "stamp": stamp, "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "script_sha256": _sha256(Path(__file__)), "anchor_sha256": src.anchor_sha256, "sslmode": "verify-full"}

    # ── dump ────────────────────────────────────────────────────────────────
    # COUNT AND DUMP THE SAME SNAPSHOT.
    #
    # The dump runs for a minute or more while the application keeps writing.
    # Counting production before or after it therefore compares the restore with
    # a moving source: content_embeddings once read 3,570 restored against 3,698
    # live and the run failed, with nothing actually wrong. This transaction
    # holds one snapshot, the counts are read in it, and pg_dump is told to use
    # it, so the restore must match exactly at any hour. Any difference is a
    # defect.
    conn = src.connect()
    try:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)

        def production(sql):
            with conn.cursor() as cur:
                cur.execute(sql)
                return cur.fetchall()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
        receipt["database"] = who = _identity(conn)
        major = int(who["server_version"].split(".")[0])
        print(f"  production is PostgreSQL {major}; using {PG_IMAGE} client tools")
        print(f"  the database reports login {who['session_user']}, TLS {'on' if who['tls'] else 'OFF'}, certificate verified")
        _assert_excluded_are_empty(conn)
        _assert_unreadable_are_excluded(conn)
        _assert_sequences_readable(conn)
        receipt["verifiers_reopened"] = reopened = _reopened_verifiers(conn)
        want = _counts(production)
        print(f"  production before dump: {len(want)} tables, "
              f"{sum(v for v in want.values() if v):,} rows")
        facts, rebuild, problem, outside = _record_permissions(production)
        snapshot = production("SELECT pg_export_snapshot()")[0][0]
        # Write under a name the retention glob cannot match, and rename only
        # after pg_dump reports success.
        #
        # A failed dump is not always empty. On 2026-09-27 two runs stopped partway
        # through COPY and left 2.3 MB archives that pg_restore reads without
        # complaint, because the table of contents is written first. They were
        # counted as backups and displaced three real ones. Neither file size nor
        # archive readability separates a partial custom-format dump from a
        # complete one, so neither can be the test. The exit code is the only
        # signal that means anything, and a file that does not yet carry the final
        # name cannot be mistaken for a backup by anything -- including a run
        # killed partway, or a power loss.
        partial = dump.with_suffix(".dump.partial")
        for stale in BACKUP_DIR.glob("railway-*.dump.partial"):
            stale.unlink()
        name = f"crm_backup_{stamp}"
        watch = Watch(src, name)
        watch.start()
        t0 = time.perf_counter()
        r = _pg_dump(src, name, partial.name, snapshot)
        dump_s = time.perf_counter() - t0
        watch.done.set()
        watch.join(30)
        conn.rollback()
    finally:
        conn.close()
    if r.returncode != 0:
        if partial.exists():
            partial.unlink()
        raise SystemExit(f"pg_dump failed:\n{_stderr_excerpt(r.stderr)}")
    partial.rename(dump)
    size_mb = dump.stat().st_size / 1e6
    print(f"  dumped   {size_mb:7.1f} MB in {dump_s:6.1f}s -> {dump.name}")
    receipt.update(dump=dump.name, dump_session=watch.seen, archive_bytes=dump.stat().st_size, archive_sha256=_sha256(dump))
    print(f"  the database saw the dump session as {watch.seen['login'] if watch.seen else 'NOT OBSERVED'}")
    receipt["permissions"] = perms = {"rebuilt": None, "problem": problem, "not_recorded": outside}
    if facts:
        _, as_json, as_sql = _companions(dump)
        as_json.write_text(json.dumps(facts, indent=0, sort_keys=True), encoding="utf-8", newline="\n")
        as_sql.write_text(rebuild, encoding="utf-8", newline="\n")
        perms.update(json_sha256=_sha256(as_json), sql_sha256=_sha256(as_sql), **{k: len(v) for k, v in facts.items()})
        print(f"  permissions: {len(facts['roles'])} logins and roles, {len(facts['owners'])} owners, {len(facts['grants'])} permissions -> {as_json.name}")
        for x in outside:
            print(f"  not in the permission record: {x}")
    else:
        print(f"  PERMISSIONS {problem}")

    if "--dump-only" in sys.argv:
        print("  --dump-only: restore drill skipped (RTO NOT measured this run)")
        _save_receipt(dump, receipt)
        return 0

    # ── restore into a THROWAWAY container of the production major version ──
    # Restoring into a different major version proves nothing about whether
    # production could be rebuilt from this file.
    #
    # The container has no network, so it needs neither a port nor a password.
    # It holds a full copy of the customer data for a few seconds; it used to
    # listen on every interface of this machine with a fixed password.
    cname = f"restore-drill-{stamp}"
    up = _run("run", "-d", "--name", cname, "--network", "none", "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
              "-v", f"{BACKUP_DIR}:/backup:ro", PG_IMAGE)
    if up.returncode != 0:
        raise SystemExit(f"could not start the restore container:\n{up.stderr[-500:]}")

    def psql(sql, db=SCRATCH_DB):
        p = _run("exec", "-i", cname, "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", db, "-qAt", "-F", "\t",
                 "-v", "ON_ERROR_STOP=1", stdin=sql.encode("utf-8"))
        if p.returncode != 0:
            raise SystemExit(f"the restored copy could not be read:\n{_stderr_excerpt(p.stderr)}")
        return [line.split("\t") for line in p.stdout.splitlines()]

    bad, restore_s = [], 0.0
    try:
        # READINESS: pg_isready IS NOT ENOUGH.
        #
        # The postgres image starts a temporary server on a unix socket to run
        # initdb, then RESTARTS it. pg_isready succeeds against that temporary
        # server, so a check that trusts it proceeds against a server about to
        # bounce — createdb fails, pg_restore fails, and (before this was fixed)
        # the script printed "restored in 0.2s <-- THIS IS THE RTO" for a restore
        # that never happened.
        #
        # The temporary server does not listen on TCP, so a query over 127.0.0.1
        # that succeeds twice, a second apart, is the final server.
        ready = 0
        for _ in range(90):
            time.sleep(1)
            p = _run("exec", cname, "psql", "-h", "127.0.0.1", "-U", "postgres", "-qAtc", "SELECT 1")
            ready = ready + 1 if p.returncode == 0 else 0
            if ready >= 2:
                break
        else:
            raise SystemExit("restore container never accepted TCP connections")

        r = _run("exec", cname, "createdb", "-U", "postgres", SCRATCH_DB)
        if r.returncode != 0:
            raise SystemExit(f"createdb failed — the restore did NOT run:\n"
                             f"{r.stderr[-400:]}")

        t0 = time.perf_counter()
        r = _run("exec", cname, "pg_restore", "-U", "postgres", "-d", SCRATCH_DB,
                 "--no-owner", "--no-acl", "-j", "4", f"/backup/{dump.name}")
        restore_s = time.perf_counter() - t0

        # pg_restore exits non-zero for WARNINGS too (extensions and roles it
        # cannot recreate), so the exit code alone cannot decide. What settles it
        # is whether tables actually landed — checked before any timing is
        # reported as an RTO, because a number attached to a failed restore is
        # worse than no number.
        landed = int(psql("SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")[0][0])
        if landed == 0:
            raise SystemExit(f"pg_restore produced NO tables — the restore "
                             f"failed:\n{r.stderr[-600:]}")
        print(f"  restored {landed:4} tables in {restore_s:6.1f}s  <-- THIS IS THE RTO")

        got = _counts(psql, list(want))           # the same list, restored
        bad = [t for t in want if want[t] != got.get(t)]
        print(f"\ncomparing ALL {len(want)} tables; showing the main ones:")
        print(f"\n{'table':24} {'production':>11} {'restored':>10}")
        for t in sorted(HIGHLIGHT):
            if t in want:
                flag = "" if want[t] == got.get(t) else "   <-- MISMATCH"
                print(f"  {t:24} {want[t]:11} {got.get(t) or 0:10}{flag}")
        for t in sorted(bad):                     # never hide a mismatch
            if t not in HIGHLIGHT:
                g = got.get(t)
                shown = "ABSENT" if g is None else str(g)
                print(f"  {t:24} {want[t]:11} {shown:>10}   <-- MISMATCH")

        # The restored copy starts with no login and no permission of ours. Run the
        # recorded SQL there and read everything back.
        if facts:
            try:
                psql(rebuild)
                left = _permissions_diff(_closed(_carried(facts)), _carried(_permissions(
                    lambda sql: psql("SET search_path = pg_catalog, pg_temp;\n" + sql))))
                if left:
                    problem = f"the record does not rebuild them, {len(left)} difference(s), first: {left[0]}"
            except (SystemExit, Exception) as exc:              # noqa: BLE001
                problem = f"the record failed on the restored copy: {_redact(str(exc)).strip()[-300:]}"
            perms.update(rebuilt=problem is None, problem=problem)
            if problem:
                # SQL that failed its test must not look ready to use. The JSON stays: it is what was observed.
                as_sql.unlink()
            print("  permissions rebuilt on the restored copy and identical in every recorded category" if not problem else f"  PERMISSIONS: {problem}")
    finally:
        _run("rm", "-f", cname)
    receipt.update(tables_restored=landed, tables_compared=len(want), rows_compared=sum(want.values()), mismatched=sorted(bad),
                   archive_unchanged=_sha256(dump) == receipt["archive_sha256"], dump_seconds=round(dump_s, 1),
                   restore_seconds=round(restore_s, 1))

    if bad:
        print(f"\nRESTORE VERIFICATION FAILED on: {', '.join(bad)}")
        print("  The dump exists but does not reproduce production. Do not")
        print("  treat it as a backup until this is explained.")
        receipt["monitor"] = {"reported": "fail", "http": _ping(False, f"restore verification failed on: {', '.join(bad)}")}
        _save_receipt(dump, receipt)
        _prune(BACKUP_DIR)
        return 1
    print(f"\nverified: every checked table matches production")
    if EXCLUDE_TABLES:
        print(f"  NOT in this backup: {', '.join(sorted(EXCLUDE_TABLES))}"
              f" -- see docs/runbook_restore.md")
    print(f"  RPO = time since this ran.  RTO = {restore_s:.0f}s + provisioning.")

    # The data is good. The monitor is the only channel somebody reads, so a security
    # control that was undone, or permissions that could not be saved, are reported
    # there as a failure.
    wrong = []
    if reopened:
        print(f"\nSECURITY: crm_readonly can read {', '.join(reopened)} again. An older "
              f"sql/readonly_role.sql or a restore undid F02-A; run its owner tool with -Mode verify.")
        wrong.append("crm_readonly can read what was withheld from it again (F02-A was undone)")
    if problem:
        print(f"\nPERMISSIONS NOT SAVED: {problem}\n  The data in this backup is good. For permissions use the record of an earlier backup.")
        wrong.append("logins and permissions were not saved with it")
    if wrong:
        receipt["monitor"] = {"reported": "fail", "http": _ping(False, "the backup is verified, but " + "; ".join(wrong))}
        _save_receipt(dump, receipt)
        _prune(BACKUP_DIR)
        _mirror(dump)
        return 2
    receipt["monitor"] = {"reported": "ok", "http": _ping(True, f"verified {len(want)} tables; restore {restore_s:.1f}s")}
    _save_receipt(dump, receipt)
    _prune(BACKUP_DIR)                      # after the receipt: without it this backup is not complete yet
    _mirror(dump)
    return 0


def _guarded() -> int:
    """Run main() so that no failure can print a login. A traceback is replaced by
    the kind of error, where it happened, and its redacted text."""
    code = 1
    try:
        code = main()
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(_redact(exc.code))
        else:
            code = exc.code or 0
    except BaseException as exc:                                # noqa: BLE001
        tb = exc.__traceback__
        while tb.tb_next:
            tb = tb.tb_next
        print(f"backup failed: {type(exc).__name__} at line {tb.tb_lineno}: {_redact(str(exc))}")
    print(f"backup finished, exit {code}", flush=True)
    return code


def _ping(ok, detail: str = "", url: str = ""):
    """Tell a dead-man's-switch service this run finished, and how.

    The backup verifies itself thoroughly and then tells nobody. Every failure
    mode that matters is SILENT from outside: the machine is off, Docker is not
    running, the script raised, the task was deleted. In each case the outcome
    is identical — no backup — and the only evidence is a log file on the
    machine that did not run it.

    A dead-man's switch inverts that. Success must be actively reported, so the
    absence of a report IS the alert. That is the property a status check cannot
    have: it can only tell you about runs that happened.

    `ok` is True, False, or "log" for a note that neither satisfies nor raises an alarm.

    Never raises. A monitoring call that can break a backup is a bad trade.
    Returns the monitor's HTTP status, or None when it was not reached."""
    base = url or os.getenv("BACKUP_PING_URL", "").strip()
    if not base:
        return None
    url = base.rstrip("/") + {True: "", False: "/fail"}.get(ok, "/log")
    try:
        import urllib.request
        req = urllib.request.Request(
            url, data=detail.encode("utf-8")[:9000] if detail else None,
            headers={"User-Agent": "backup_railway"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"  pinged monitor ({ {True: 'ok', False: 'FAIL'}.get(ok, 'note') }): {resp.getcode()}")
            return resp.getcode()
    except Exception as exc:                                    # noqa: BLE001
        print(f"  monitor ping failed (backup itself is unaffected): "
              f"{type(exc).__name__}")
        return None


def _copy_checked(files: list, dest: Path) -> dict:
    """Copy one backup's files so that the folder holds the whole set or none of it.

    Each file is written under a temporary name, forced to the device and read back.
    Only when every digest matches do they get their names, the receipt last: a dump
    beside its receipt is a complete set."""
    for stale in dest.glob("railway-*.copying"):
        stale.unlink()
    made, placed = {}, []
    try:
        for f in files:
            want, tmp = _sha256(f), dest / (f.name + ".copying")
            shutil.copy2(f, tmp)
            with open(tmp, "rb+") as fh:
                os.fsync(fh.fileno())
            if _sha256(tmp) != want or _sha256(f) != want:
                raise OSError(f"the copy of {f.name} is not identical")
            made[f] = want
        for f in files:
            os.replace(dest / (f.name + ".copying"), dest / f.name)
            placed.append(dest / f.name)
    except BaseException:
        for f in [dest / (f.name + ".copying") for f in files] + placed:
            f.unlink(missing_ok=True)
        raise
    return {f.name: d for f, d in made.items()}


def _volume(path: Path) -> tuple:
    """(identity, BitLocker state) of the volume that holds a path, (None, None) when it
    is not connected. State 1 means encrypted and unlocked; anything else does not."""
    if os.name != "nt":
        return None, None
    k = ctypes.WinDLL("kernel32")
    root, name = ctypes.create_unicode_buffer(1024), ctypes.create_unicode_buffer(64)
    if (not k.GetVolumePathNameW(ctypes.c_wchar_p(os.path.realpath(path)), root, 1024)
            or not k.GetVolumeNameForVolumeMountPointW(root, name, 64)):
        return None, None
    # The Shell property needs no administrator, unlike Get-BitLockerVolume.
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    r = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command",
                        "(New-Object -ComObject Shell.Application).NameSpace($env:CRM_VOLUME_ROOT).Self."
                        "ExtendedProperty('System.Volume.BitLockerProtection')"],
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                       env={**{k: v for k, v in os.environ.items() if k.upper() in _CHILD_ENV}, "CRM_VOLUME_ROOT": root.value})
    state = r.stdout.strip()
    return name.value, int(state) if r.returncode == 0 and state.isdigit() else None


def _same_volume(found, want: str) -> bool:
    return bool(found and want) and found.strip("\\?").casefold() == want.strip("\\?").casefold()


def _mirror(dump_path: Path) -> None:
    """Copy the verified backup to a second physical device: dump, permissions and
    the final receipt, so that the copy can prove itself when this computer is gone.

    It goes to the designated volume only, whatever letter that has, and only while
    the volume is encrypted and unlocked.

    The result is reported on its own, never as a failure of the local backup: an
    external disk that happens to be unplugged is a normal Tuesday, and turning that
    into a backup failure would train someone to ignore backup failures. It goes to
    the log, to second_copy.json beside the backups, and to the monitor as a note.

    Four things are an alarm, with the action to take: no designated volume, a
    designated volume that is not encrypted, one that is connected and holds no complete
    set, and a newest complete copy older than BACKUP_MIRROR_MAX_AGE_HOURS. What the
    drive held is remembered only while it is away; when it is here, what it holds
    now counts. BACKUP_MIRROR_PING_URL, if set, is a monitor for the second copy alone."""
    target, want = os.getenv("BACKUP_MIRROR_DIR", "").strip(), os.getenv("BACKUP_MIRROR_VOLUME", "").strip()
    if not target:
        return
    dest, now = Path(target), datetime.now(timezone.utc).isoformat(timespec="seconds")
    status = {"dump": dump_path.name, "at": now, "volume": want, "files": {}}
    try:            # what this same drive held when it was last connected
        before = json.loads((BACKUP_DIR / "second_copy.json").read_text(encoding="utf-8"))
        seen = {k: before[k] for k in ("newest", "count") if before.get(k)} if _same_volume(before.get("volume"), want) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        seen = {}
    receipt, as_json, as_sql = _companions(dump_path)
    files = [f for f in (dump_path, as_json, as_sql, receipt) if f.exists()]
    missing = [f.name for f in (dump_path, as_json, as_sql, receipt) if not f.exists()]
    here, whole, act = False, None, ""
    try:
        if not want:
            act = "Name the designated drive in BACKUP_MIRROR_VOLUME. Nothing was copied. "
            raise OSError("BACKUP_MIRROR_VOLUME is not set")
        found, lock = _volume(dest)
        if not _same_volume(found, want):
            status["state"] = "OTHER_DRIVE" if found else "SKIPPED"
            print(f"\nMIRROR SKIPPED — the designated drive is not connected at {dest.anchor or dest}"
                  + (", another drive is" if found else "") + ". The off-site copy is NOT up to date.")
        elif lock != 1:
            act = "The designated drive is not encrypted with BitLocker, or is locked. Nothing was copied. "
            raise OSError(f"the designated drive is not encrypted and unlocked (state {lock})")
        else:
            here = True
            # A set that cannot recover the system by itself goes to a folder of its own.
            # It may still save the data in an emergency, and it can displace nothing.
            whole_set = not missing and _complete(dump_path)
            folder = dest if whole_set else dest / "incomplete"
            folder.mkdir(parents=True, exist_ok=True)
            status["files"] = _copy_checked(files, folder)
            if whole_set and not _complete(dest / dump_path.name):
                raise OSError("the copy is not a complete set")
            status["state"] = "COMPLETE" if whole_set else "INCOMPLETE"
            # Mirror the retention policy too, or the second copy grows forever.
            whole = _prune(dest)
            _prune(dest / "incomplete")
            print(f"\nmirrored to {folder}: {len(files)} files, every copy read back and identical"
                  + (f"\nMIRROR INCOMPLETE — this set cannot recover the system by itself{'; not there: ' + ', '.join(missing) if missing else ''}" if not whole_set else ""))
    except Exception as exc:                                    # noqa: BLE001
        status["state"] = "FAILED"
        status["reason"] = f"{type(exc).__name__}: {exc}"[:300]
        print(f"\nMIRROR FAILED — the off-site copy is NOT up to date: "
              f"{type(exc).__name__}: {exc}")
    age = None
    try:
        if here:
            if whole is None:
                whole = [d for d in sorted(dest.glob("railway-*.dump"), key=lambda f: f.name) if _complete(d)]
            # A drive that was pulled out during the copy looks empty. Believe the list only
            # if the drive is still here.
            here = _same_volume(_volume(dest)[0], want)
        if here:
            seen = {"newest": whole[-1].name, "count": len(whole)} if whole else {}
            if not whole:
                act = "The designated drive is connected but holds no complete backup. Check it, then run a backup. "
        newest = _stamp_time(seen.get("newest"))
        age = (time.time() - newest) / 3600 if newest else None
        status.update(connected=here, newest=seen.get("newest"), count=seen.get("count", 0),
                      newest_complete_copy_hours=None if age is None else round(age, 2), missing=missing)
    except Exception as exc:                                    # noqa: BLE001
        act = act or "The second copy could not be examined. "
        status["inventory"] = f"{type(exc).__name__}: {exc}"[:300]
        print(f"  the second copy could not be examined: {type(exc).__name__}")
    # A copy that is too old is an alarm somebody must act on; one missed night is not.
    status["alarm"] = alarm = bool(act) or age is None or age > MIRROR_MAX_AGE_HOURS
    hours = "none" if age is None else f"{age:.2f} hours old"
    print(f"  complete copies: {status.get('count', 0)}{'' if here else ' when last seen'}, newest: {hours}")
    try:
        tmp = BACKUP_DIR / "second_copy.json.tmp"
        tmp.write_text(json.dumps(status, indent=1), encoding="utf-8", newline="\n")
        os.replace(tmp, BACKUP_DIR / "second_copy.json")
    except OSError as exc:
        print(f"  the state of the second copy could not be recorded: {type(exc).__name__}")
    own = os.getenv("BACKUP_MIRROR_PING_URL", "").strip()
    text = f"second copy of {dump_path.name}: {status['state']}. Newest complete copy: {hours} (limit {MIRROR_MAX_AGE_HOURS:g})."
    if alarm:
        text = ("The backup on this computer is good, but the second copy needs attention. "
                + (act or "Connect the external drive before the next backup. ") + text)
        print(f"\nALARM: {text}")
    # With a monitor of its own the alarm also comes when this computer is off.
    _ping(False if alarm else True if own and status["state"] == "COMPLETE" else "log", text, own)


if __name__ == "__main__":                                   # pragma: no cover
    raise SystemExit(_guarded())
