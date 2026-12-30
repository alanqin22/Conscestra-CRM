"""F02-A: the backup login reads everything the dump carries, and the audit login reads no password verifier.

    python -m scripts.check_backup_scope --target local|railway

Read-only and catalogue-only: it never selects a verifier. sql/f02a_backup_principal.sql and
sql/f02a_readonly_without_verifiers.sql make these statements true. A copy of readonly_role.sql from before 2026-12-30 undoes the second
one, and gives back the one-time-code secret, because it grants SELECT on every table; this is what notices. The nightly backup looks too.
"""
import argparse
import os
import sys

VERIFIERS = {"auth_credentials": ("password_hash", "salt"), "password_reset_tokens": ("token_hash",)}
NOT_IN_DUMP = "auth_secrets"


def failures(cur):
    cur.execute("SELECT rolname, rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles"
                " WHERE rolname IN ('crm_backup', 'crm_readonly')")
    roles = dict(cur.fetchall())
    out = ["role %s does not exist" % r for r in ("crm_backup", "crm_readonly") if r not in roles]
    if out:
        return out
    out = ["%s holds an elevated attribute" % r for r, elevated in sorted(roles.items()) if elevated]
    cur.execute("""SELECT c.relname, c.relkind::text,
                          CASE WHEN c.relkind = 'S' THEN has_sequence_privilege('crm_backup', c.oid, 'SELECT')
                               ELSE has_table_privilege('crm_backup', c.oid, 'SELECT') END,
                          CASE WHEN c.relkind = 'S' THEN has_sequence_privilege('crm_backup', c.oid, 'UPDATE, USAGE')
                               ELSE has_table_privilege('crm_backup', c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE') END
                     FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'S') ORDER BY 1""")
    for name, _kind, reads, writes in cur.fetchall():
        if reads == (name == NOT_IN_DUMP):
            out.append("crm_backup %s %s" % ("can read" if reads else "cannot read", name))
        if writes:
            out.append("crm_backup can change %s" % name)
    cur.execute("SELECT to_regclass('public.' || %s) IS NOT NULL", (NOT_IN_DUMP,))
    readable = [(NOT_IN_DUMP, None)] if cur.fetchone()[0] else []
    for table, column in readable + [(t, c) for t, cs in sorted(VERIFIERS.items()) for c in cs]:
        if column:
            cur.execute("SELECT has_column_privilege('crm_readonly', 'public.' || %s, %s, 'SELECT')", (table, column))
        else:
            cur.execute("SELECT has_any_column_privilege('crm_readonly', 'public.' || %s, 'SELECT')", (table,))
        if cur.fetchone()[0]:
            out.append("crm_readonly can read %s" % (table + ("." + column if column else "")))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--target", choices=("local", "railway"), required=True)
    a = ap.parse_args()
    import psycopg2
    from app.core import config as _config  # noqa: F401  (loads .env)
    dsn = (os.getenv("RAILWAY_DB_URL") if a.target == "railway" else os.getenv("DATABASE_URL") or os.getenv("DB_DSN") or "").strip()
    if not dsn:
        raise SystemExit("no database address is set for --target %s" % a.target)
    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            found = failures(cur)
    finally:
        conn.close()
    for f in found:
        print("FAIL ", f)
    print("NOT HELD" if found else "HELD: the backup login covers the dump, and the audit login reads no verifier")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
