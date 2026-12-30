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

THE RECEIPT
-----------
Beside each dump: railway-<stamp>.receipt.json. It ties the archive's SHA-256 to
this run, to the login the DATABASE reported for the session that dumped it, to
the restore comparison and to the monitor's answer.
"""

from __future__ import annotations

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


def _prunable(directory: Path) -> tuple:
    """Split the dumps in a directory into (beyond retention, empty leftovers).

    Retention previously sorted every railway-*.dump by filename and kept the
    last KEEP names. A failed run leaves a dated zero-byte file behind, because
    pg_dump creates its output file before it knows whether it can proceed, so
    sixteen empty dumps sorted ahead of every real one. The first successful
    run would have deleted all fourteen surviving backups and retained the
    empty files.

    Retention now applies only to dumps that contain data, ordered by
    modification time, so an artifact that is not a backup can never displace
    one that is. Empty files are reported separately and always removed.
    """
    dumps = list(directory.glob("railway-*.dump"))
    empty = sorted(f for f in dumps if f.stat().st_size == 0)
    usable = sorted((f for f in dumps if f.stat().st_size > 0),
                    key=lambda f: f.stat().st_mtime)
    beyond = usable[:-KEEP] if KEEP else []
    return beyond, empty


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
    finally:
        _run("rm", "-f", cname)
    receipt.update(tables_restored=landed, tables_compared=len(want), rows_compared=sum(want.values()), mismatched=sorted(bad),
                   archive_unchanged=_sha256(dump) == receipt["archive_sha256"], dump_seconds=round(dump_s, 1),
                   restore_seconds=round(restore_s, 1))

    old, empty = _prunable(BACKUP_DIR)
    for f in old + empty:
        f.unlink()
        f.with_suffix(".receipt.json").unlink(missing_ok=True)
    if old:
        print(f"\npruned {len(old)} dump(s) beyond the {KEEP} most recent")
    if empty:
        print(f"  removed {len(empty)} zero-byte file(s) left by a failed run")

    if bad:
        print(f"\nRESTORE VERIFICATION FAILED on: {', '.join(bad)}")
        print("  The dump exists but does not reproduce production. Do not")
        print("  treat it as a backup until this is explained.")
        receipt["monitor"] = {"reported": "fail", "http": _ping(False, f"restore verification failed on: {', '.join(bad)}")}
        _save_receipt(dump, receipt)
        return 1
    print(f"\nverified: every checked table matches production")
    if EXCLUDE_TABLES:
        print(f"  NOT in this backup: {', '.join(sorted(EXCLUDE_TABLES))}"
              f" -- see docs/runbook_restore.md")
    print(f"  RPO = time since this ran.  RTO = {restore_s:.0f}s + provisioning.")

    _mirror(dump)
    if reopened:
        # The backup is good. The monitor is the only channel somebody reads, so
        # a security control that was undone is reported there as a failure.
        print(f"\nSECURITY: crm_readonly can read {', '.join(reopened)} again. An older "
              f"sql/readonly_role.sql or a restore undid F02-A; run its owner tool with -Mode verify.")
        receipt["monitor"] = {"reported": "fail", "http": _ping(False, "the backup is verified, but crm_readonly can read what "
                                                                       "was withheld from it again (F02-A was undone)")}
        _save_receipt(dump, receipt)
        return 2
    receipt["monitor"] = {"reported": "ok", "http": _ping(True, f"verified {len(want)} tables; restore {restore_s:.1f}s")}
    _save_receipt(dump, receipt)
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


def _ping(ok: bool, detail: str = ""):
    """Tell a dead-man's-switch service this run finished, and how.

    The backup verifies itself thoroughly and then tells nobody. Every failure
    mode that matters is SILENT from outside: the machine is off, Docker is not
    running, the script raised, the task was deleted. In each case the outcome
    is identical — no backup — and the only evidence is a log file on the
    machine that did not run it.

    A dead-man's switch inverts that. Success must be actively reported, so the
    absence of a report IS the alert. That is the property a status check cannot
    have: it can only tell you about runs that happened.

    Never raises. A monitoring call that can break a backup is a bad trade.
    Returns the monitor's HTTP status, or None when it was not reached."""
    base = os.getenv("BACKUP_PING_URL", "").strip()
    if not base:
        return None
    url = base.rstrip("/") + ("" if ok else "/fail")
    try:
        import urllib.request
        req = urllib.request.Request(
            url, data=detail.encode("utf-8")[:9000] if detail else None,
            headers={"User-Agent": "backup_railway"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"  pinged monitor ({'ok' if ok else 'FAIL'}): {resp.getcode()}")
            return resp.getcode()
    except Exception as exc:                                    # noqa: BLE001
        print(f"  monitor ping failed (backup itself is unaffected): "
              f"{type(exc).__name__}")
        return None


def _mirror(dump_path: Path) -> None:
    """Copy the verified dump to a second physical device.

    Only VERIFIED dumps are mirrored — copying one that failed verification
    would propagate a bad backup and, worse, make the off-site copy look
    healthier than the primary.

    A missing drive is reported but never fails the run. An external disk that
    happens to be unplugged is a normal Tuesday; turning that into a backup
    failure would train someone to ignore backup failures. The staleness is
    what matters, so the age of the newest mirrored copy is always printed —
    'the mirror is 9 days old' is the sentence that needs to reach a human.
    """
    target = os.getenv("BACKUP_MIRROR_DIR", "").strip()
    if not target:
        return
    dest = Path(target)
    try:
        if not dest.parent.exists():
            print(f"\nMIRROR SKIPPED — {dest.parent} not available "
                  f"(external drive not connected?). The off-site copy is NOT "
                  f"up to date.")
            return
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dump_path, dest / dump_path.name)
        # Mirror the retention policy too, or the second copy grows forever.
        # The same rule applies: an empty file must never displace a backup.
        old, empty = _prunable(dest)
        for f in old + empty:
            f.unlink()
        copies = sorted(dest.glob("railway-*.dump"))
        newest = max((f.stat().st_mtime for f in copies), default=0)
        age_h = (time.time() - newest) / 3600 if newest else -1
        print(f"\nmirrored to {dest}  ({len(copies)} dump(s) there, "
              f"newest {age_h:.1f}h old)")
        if old:
            print(f"  pruned {len(old)} old mirror copy/copies")
    except Exception as exc:                                    # noqa: BLE001
        print(f"\nMIRROR FAILED — the off-site copy is NOT up to date: "
              f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":                                   # pragma: no cover
    raise SystemExit(_guarded())
