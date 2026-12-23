"""Assert that the application role can write only the reviewed credential columns (B3a).

crm_app may UPDATE exactly access_role, is_active, account_id, contact_id and
lead_id on public.auth_credentials, may SELECT it, and may not INSERT, DELETE,
TRUNCATE or write any other column. Every other credential write is made by a
SECURITY DEFINER function owned by postgres. PUBLIC holds nothing on the table.

sql/app_role.sql grants SELECT, INSERT, UPDATE and DELETE on every table to
crm_app, so a re-provisioning silently restores the full write privileges. This
check is what reports it. Read-only.

B3a-F01: the unused roles auth_owner and auth_service, where they exist, must
not be able to log in, and neither may INSERT, UPDATE, DELETE or TRUNCATE
public.auth_credentials or public.password_reset_tokens.
sql/b3a_f01_auth_owner_retire.sql established that; sp/sp_auth.sql run again
would undo it, and this check reports that too. A role that does not exist
passes (a fresh environment has neither).

EXIT CODES
  0  the write scope is exactly the reviewed one
  1  it is not
  2  the facts could not be established. NEVER treated as a pass.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CONTAINED, OPEN, UNDETERMINED = 0, 1, 2
APP_ROLE = "crm_app"
TABLE = "public.auth_credentials"
APP_UPDATE_COLUMNS = ["access_role", "account_id", "contact_id", "is_active", "lead_id"]
RETIRED_ROLES = ["auth_owner", "auth_service"]
CREDENTIAL_TABLES = ["public.auth_credentials", "public.password_reset_tokens"]

_FACTS = """
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %(app)s),
           to_regclass(%(t)s) IS NOT NULL
"""
_SCOPE = """
    SELECT ARRAY(SELECT attname::text FROM pg_attribute
                  WHERE attrelid = %(t)s::regclass AND attnum > 0 AND NOT attisdropped
                    AND has_column_privilege(%(app)s, %(t)s::regclass, attnum, 'UPDATE') ORDER BY 1),
           has_any_column_privilege(%(app)s, %(t)s::regclass, 'INSERT'),
           ARRAY(SELECT p FROM unnest(ARRAY['DELETE','TRUNCATE','REFERENCES','TRIGGER']) p
                  WHERE has_table_privilege(%(app)s, %(t)s::regclass, p) ORDER BY 1),
           has_table_privilege(%(app)s, %(t)s::regclass, 'SELECT'),
           has_any_column_privilege('public', %(t)s::regclass, 'SELECT, INSERT, UPDATE, REFERENCES')
             OR has_table_privilege('public', %(t)s::regclass, 'DELETE, TRUNCATE, TRIGGER')
"""

_RETIRED = """
    SELECT r.rolname, r.rolcanlogin,
           ARRAY(SELECT t FROM unnest(%(ts)s::text[]) AS t
                  WHERE to_regclass(t) IS NOT NULL
                    AND (has_any_column_privilege(r.oid, to_regclass(t), 'INSERT, UPDATE')
                         OR has_table_privilege(r.oid, to_regclass(t), 'DELETE, TRUNCATE')) ORDER BY 1)
      FROM pg_roles r WHERE r.rolname = ANY(%(roles)s) ORDER BY 1
"""


def failures(cur) -> list:
    """Problems with the write scope; an empty list means it is exactly the reviewed one."""
    cur.execute(_FACTS, {"app": APP_ROLE, "t": TABLE})
    has_role, has_table = cur.fetchone()
    if not has_role or not has_table:
        return ["%s or %s is absent" % (APP_ROLE, TABLE)]
    cur.execute(_SCOPE, {"app": APP_ROLE, "t": TABLE})
    update_cols, insert, table_privs, select, public_any = cur.fetchone()
    out = []
    if list(update_cols) != APP_UPDATE_COLUMNS:
        out.append("%s can UPDATE %s on %s; the reviewed set is %s" % (APP_ROLE, list(update_cols), TABLE, APP_UPDATE_COLUMNS))
    if insert:
        out.append("%s can INSERT into %s" % (APP_ROLE, TABLE))
    if table_privs:
        out.append("%s holds %s on %s" % (APP_ROLE, ", ".join(table_privs), TABLE))
    if not select:
        out.append("%s cannot SELECT %s" % (APP_ROLE, TABLE))
    if public_any:
        out.append("PUBLIC holds a privilege on %s" % TABLE)
    cur.execute(_RETIRED, {"ts": CREDENTIAL_TABLES, "roles": RETIRED_ROLES})
    for name, login, writes in cur.fetchall():
        if login:
            out.append("%s can log in; B3a-F01 retired it" % name)
        if writes:
            out.append("%s can write %s; B3a-F01 revoked that" % (name, ", ".join(writes)))
    return out


def _dsn(explicit):
    if explicit:
        return explicit, "--dsn"
    for var in ("CREDENTIAL_CHECK_DSN", "DATABASE_URL", "DB_DSN"):
        if os.getenv(var):
            return os.environ[var], var
    try:
        from app.core.config import get_settings
        return get_settings().db_dsn, "app settings"
    except Exception:
        return None, "none"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dsn")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    dsn, source = _dsn(args.dsn)
    if not dsn:
        print("UNDETERMINED: no DSN available", file=sys.stderr)
        return UNDETERMINED
    try:
        import psycopg2
        conn = psycopg2.connect(dsn)
        conn.set_session(readonly=True, autocommit=True)
    except Exception as exc:
        print("UNDETERMINED: cannot connect: %s" % str(exc).strip().splitlines()[0], file=sys.stderr)
        return UNDETERMINED
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            db = cur.fetchone()[0]
            found = failures(cur)
    except Exception as exc:
        print("UNDETERMINED: catalogue unreadable: %s" % str(exc).strip().splitlines()[0], file=sys.stderr)
        return UNDETERMINED
    finally:
        conn.close()
    verdict = OPEN if found else CONTAINED
    if args.json:
        print(json.dumps({"database": db, "dsn_source": source, "verdict": "OPEN" if found else "CONTAINED",
                          "exit": verdict, "failures": found}, indent=1))
        return verdict
    print("CREDENTIAL WRITE-SCOPE check: %s (dsn from %s)" % (db, source))
    for f in found:
        print("  FAIL  %s" % f)
    print("  %s" % ("OPEN: %d problem(s)" % len(found) if found else "CONTAINED: crm_app writes only the reviewed columns; auth_owner and auth_service are retired"))
    return verdict


if __name__ == "__main__":
    raise SystemExit(main())
