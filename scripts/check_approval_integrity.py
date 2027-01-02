"""Assert that the B3b approval and policy guards are in force and complete.

sql/b3b_approval_integrity_boundary.sql lets the application role tighten a
governance policy and never loosen one, runs approvals through a fixed state
machine, and requires an owner release for high-risk action types. Guards of
that kind are undone quietly: a trigger is disabled, sql/app_role.sql grants the
writes back, a re-run of an older file drops a function's fixed search_path, or
a new SECURITY DEFINER function writes the same tables. This reports each.
Read-only.

EXIT CODES
  0  every guard is in force
  1  at least one is not
  2  the facts could not be established. NEVER treated as a pass.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CONTAINED, OPEN, UNDETERMINED = 0, 1, 2
APP_ROLE = "crm_app"
GOVERNED = ["action_approvals", "governance_action_policies", "governance_action_policy_history",
            "governance_policies", "governance_policy_changes"]
OWNER_ONLY = ["governance_tunable_limits", "approval_execution_modes", "approval_releases"]
# trigger -> (table, required tgtype bits: 1 row, 2 before, 4 insert, 8 delete, 16 update, 32 truncate)
GUARDS = {
    "trg_zz_b3b_approval_lifecycle": ("action_approvals", 1 | 2 | 4 | 8 | 16),
    "trg_zz_b3b_policy_tighten_only": ("governance_action_policies", 1 | 2 | 4 | 8 | 16),
    "trg_zz_b3b_tunable_tighten_only": ("governance_policies", 1 | 2 | 4 | 8 | 16),
    "trg_financial_approval_needs_proposition": ("action_approvals", 1 | 2 | 4 | 16),
    "trg_financial_decision_names_an_executive": ("action_approvals", 1 | 2 | 4 | 16),
    "trg_approval_proposition_immutable": ("action_approvals", 1 | 2 | 16),
}
OWNER_FUNCTIONS = ["fn_release_approval", "fn_revoke_approval_release"]
_WRITES = re.compile(r"\b(?:insert\s+into|update(?:\s+only)?|delete\s+from(?:\s+only)?|truncate(?:\s+table)?|merge\s+into)\s+"
                     r"(?:public\.)?\"?(%s)\b" % "|".join(GOVERNED + OWNER_ONLY), re.I)


def failures(cur) -> list:
    """Problems with the guards; an empty list means all are in force."""
    out = []
    cur.execute("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (APP_ROLE,))
    if not cur.fetchone()[0]:
        return ["%s does not exist" % APP_ROLE]
    cur.execute("SELECT t FROM unnest(%s::text[]) t WHERE to_regclass('public.' || t) IS NULL", (GOVERNED + OWNER_ONLY,))
    absent = [r[0] for r in cur.fetchall()]
    if absent:
        return ["table absent: %s" % ", ".join(absent)]

    cur.execute("""SELECT t.tgrelid::regclass::text, t.tgname, t.tgenabled::text, t.tgtype::int
                     FROM pg_trigger t WHERE NOT t.tgisinternal
                      AND t.tgrelid = ANY (SELECT to_regclass('public.' || x) FROM unnest(%s::text[]) x)""", (GOVERNED + OWNER_ONLY,))
    have = {(tbl.replace("public.", ""), name): (en, typ) for tbl, name, en, typ in cur.fetchall()}
    wanted = [(t, n, bits) for n, (t, bits) in GUARDS.items()] + [(t, "trg_b3b_owner_only", 4 | 8 | 16 | 32) for t in OWNER_ONLY]
    for table, name, bits in wanted:
        en, typ = have.get((table, name), (None, 0))
        if en is None:
            out.append("%s has no trigger %s" % (table, name))
        elif en not in ("O", "A"):
            out.append("%s on %s is disabled" % (name, table))
        elif typ & bits != bits:
            out.append("%s on %s no longer covers every operation" % (name, table))

    cur.execute("""SELECT t, p FROM unnest(%(own)s::text[]) t, unnest(ARRAY['INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p
                    WHERE has_table_privilege(%(app)s, to_regclass('public.' || t), p)
                   UNION ALL
                   SELECT t, p FROM unnest(%(gov)s::text[]) t, unnest(ARRAY['TRUNCATE','TRIGGER']) p
                    WHERE has_table_privilege(%(app)s, to_regclass('public.' || t), p) ORDER BY 1, 2""",
                {"own": OWNER_ONLY, "gov": GOVERNED, "app": APP_ROLE})
    out += ["%s holds %s on %s" % (APP_ROLE, p, t) for t, p in cur.fetchall()]
    cur.execute("""SELECT relname FROM pg_class WHERE oid = ANY (SELECT to_regclass('public.' || x) FROM unnest(%s::text[]) x)
                      AND pg_has_role(%s, relowner, 'MEMBER') ORDER BY 1""", (GOVERNED + OWNER_ONLY, APP_ROLE))
    out += ["%s owns, or belongs to the owner of, %s" % (APP_ROLE, r[0]) for r in cur.fetchall()]
    cur.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (APP_ROLE,))
    if cur.fetchone()[0]:
        out.append("%s can create objects in schema public" % APP_ROLE)

    cur.execute("""SELECT f, (SELECT bool_or(has_function_privilege(%s, p.oid, 'EXECUTE')) FROM pg_proc p
                               WHERE p.proname = f AND p.pronamespace = 'public'::regnamespace) FROM unnest(%s::text[]) f""",
                (APP_ROLE, OWNER_FUNCTIONS))
    for f, can in cur.fetchall():
        if can is None:
            out.append("function %s is absent" % f)
        elif can:
            out.append("%s can execute %s" % (APP_ROLE, f))

    cur.execute("""SELECT DISTINCT p.proname FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
                    WHERE NOT t.tgisinternal AND t.tgrelid = ANY (SELECT to_regclass('public.' || x) FROM unnest(%s::text[]) x)
                      AND NOT EXISTS (SELECT 1 FROM unnest(p.proconfig) c WHERE c LIKE 'search_path=%%' AND c LIKE '%%pg_temp')
                    ORDER BY 1""", (GOVERNED + OWNER_ONLY,))
    out += ["trigger function %s has no fixed search_path" % r[0] for r in cur.fetchall()]

    # A definer function runs as its owner. The guards still judge session_user,
    # so this is a second line: such a function should not exist unreviewed.
    cur.execute("""SELECT p.oid::regprocedure::text, p.prosrc FROM pg_proc p
                    WHERE p.prosecdef AND has_function_privilege(%s, p.oid, 'EXECUTE') ORDER BY 1""", (APP_ROLE,))
    for sig, src in cur.fetchall():
        hit = _WRITES.search(re.sub(r"--[^\n]*", "", src))
        if hit:
            out.append("SECURITY DEFINER %s, which %s can execute, writes %s" % (sig, APP_ROLE, hit.group(1)))
    return out + phone_code_failures(cur) + administrator_failures(cur)


# sql/approval_phone_code.sql. Checked once any part of it is present, so a part
# that disappears later is reported. Written out here as well as in the database
# (fn_phone_code_problems), so that a change to that function is noticed.
PHONE_TABLES = ["approval_authenticators", "approval_proofs", "approver_phone_consents", "approver_phone_events",
                "approval_delegations", "approval_phone_acceptance"]
PHONE_GUARDS = ([("action_approvals", "trg_zzz_approval_needs_proof"), ("approval_releases", "trg_release_names_executive")]
                + [(t, "trg_written_as_table_owner") for t in PHONE_TABLES])
PHONE_PRIVATE = ["fn_totp", "fn_approver_code_check", "fn_phone_works", "fn_phone_owner", "fn_holds_authority", "fn_requested_by",
                 "fn_approval_obstacle", "fn_release_with_code", "fn_phone_admin", "fn_consent_to_phone", "fn_enrol_approver",
                 "fn_confirm_approver", "fn_authorise_pair", "fn_remove_approver", "fn_review_phone_event", "fn_phone_code_problems",
                 "fn_phone_code_fingerprint", "fn_phone_code_checks", "fn_phone_code_configuration", "fn_accept_phone_codes"]


def phone_code_failures(cur) -> list:
    cur.execute("SELECT EXISTS (SELECT 1 FROM unnest(%s::text[]) t WHERE to_regclass('public.' || t) IS NOT NULL) "
                "OR to_regprocedure('public.fn_prove_approval(uuid, text, text, text)') IS NOT NULL", (PHONE_TABLES,))
    if not cur.fetchone()[0]:
        return []
    out = []
    cur.execute("SELECT t FROM unnest(%s::text[]) t WHERE to_regclass('public.' || t) IS NULL", (PHONE_TABLES + ["auth_secrets"],))
    out += ["table absent: %s" % r[0] for r in cur.fetchall()]
    for table, name in PHONE_GUARDS:
        cur.execute("SELECT tgenabled::text FROM pg_trigger WHERE tgrelid = to_regclass('public.' || %s) AND tgname = %s", (table, name))
        r = cur.fetchone()
        if r is None or r[0] not in ("O", "A"):
            out.append("%s on %s is %s" % (name, table, "missing" if r is None else "disabled"))
    cur.execute("""SELECT r.rolname, p, c.relname FROM pg_roles r, pg_class c, unnest(ARRAY['INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','SELECT']) p
                    WHERE r.rolname IN ('crm_app', 'crm_readonly', 'crm_backup') AND c.oid = ANY (SELECT to_regclass('public.' || x) FROM unnest(%s::text[]) x)
                      AND has_table_privilege(r.oid, c.oid, p) AND NOT (p = 'SELECT' AND c.relname <> 'auth_secrets') ORDER BY 1, 3, 2""",
                (PHONE_TABLES + ["auth_secrets"],))
    out += ["%s holds %s on %s" % r for r in cur.fetchall()]
    cur.execute("""SELECT f, (SELECT bool_or(has_function_privilege(%s, p.oid, 'EXECUTE')) FROM pg_proc p
                               WHERE p.proname = f AND p.pronamespace = 'public'::regnamespace) FROM unnest(%s::text[]) f""", (APP_ROLE, PHONE_PRIVATE))
    out += ["function %s is absent" % f if can is None else "%s can execute %s" % (APP_ROLE, f) for f, can in cur.fetchall() if can is not False]
    if not out:
        cur.execute("SELECT public.fn_phone_code_status()")
        said = cur.fetchone()[0]
        if said["state"] == "suspended":
            out += ["approvals are suspended: %s" % p for p in said["problems"]]
    return out


# sql/administrator_accounts.sql. As above: once any part is there, all of it must be.
ADMIN_PARTS = ["administrator_accounts", "administrator_actions"]


def administrator_failures(cur) -> list:
    cur.execute("SELECT EXISTS (SELECT 1 FROM unnest(%s::text[]) t WHERE to_regclass('public.' || t) IS NOT NULL) OR EXISTS (SELECT 1 FROM pg_proc "
                "WHERE pronamespace = 'public'::regnamespace AND proname LIKE 'fn\\_admin\\_%%')", (ADMIN_PARTS,))
    if not cur.fetchone()[0]:
        return []
    cur.execute("SELECT t FROM unnest(%s::text[]) t WHERE to_regclass('public.' || t) IS NULL", (ADMIN_PARTS,))
    out = ["table absent: %s" % r[0] for r in cur.fetchall()]
    cur.execute("SELECT to_regprocedure('public.fn_administrator_problems()') IS NOT NULL")
    if not cur.fetchone()[0]:
        return out + ["function fn_administrator_problems is absent"]
    if not out:
        cur.execute("SELECT unnest(public.fn_administrator_problems())")
        out += ["administrator accounts: %s" % r[0] for r in cur.fetchall()]
    return out


def _dsn(explicit):
    if explicit:
        return explicit, "--dsn"
    for var in ("DATABASE_URL", "DB_DSN"):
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
        print("UNDETERMINED: cannot connect: %s" % type(exc).__name__, file=sys.stderr)
        return UNDETERMINED
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            db = cur.fetchone()[0]
            found = failures(cur)
    except Exception as exc:
        print("UNDETERMINED: catalogue unreadable: %s" % type(exc).__name__, file=sys.stderr)
        return UNDETERMINED
    finally:
        conn.close()
    verdict = OPEN if found else CONTAINED
    if args.json:
        print(json.dumps({"database": db, "dsn_source": source, "verdict": "OPEN" if found else "CONTAINED",
                          "exit": verdict, "failures": found}, indent=1))
        return verdict
    print("APPROVAL INTEGRITY check: %s (dsn from %s)" % (db, source))
    for f in found:
        print("  FAIL  %s" % f)
    print("  %s" % ("OPEN: %d problem(s)" % len(found) if found else "CONTAINED: every approval and policy guard is in force"))
    return verdict


if __name__ == "__main__":
    raise SystemExit(main())
