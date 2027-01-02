"""The gate. One command that runs the whole verification path, fail-closed.

    python -m scripts.verify_gate            # provision, verify, tear down
    python -m scripts.verify_gate --keep     # leave the scratch database behind

WHY THIS EXISTS. Every control this codebase has is enforced by somebody
remembering to type `pytest`. CI runs 222 imports and a frozen benchmark; its
integration job is written but skipped, because `if: … has_base_schema ==
'true'` is false and A SKIPPED JOB DOES NOT FAIL A WORKFLOW. So the strongest
claims in the system are guarded by tests that a green tick says nothing about.

This is the sequence that has to run for that tick to mean something:

    provision   a fresh, empty database
    baseline    schema/00_base_schema.sql applied to it
    migrations  the declared chain, verified complete
    seed        the knowledge base, which the controls read
    controls    the security + detector suite, against THAT database

`evals` was a stage here and is not one now: eval_suite measures retrieval
quality, which is a property of an EMBEDDED corpus rather than of the schema,
so on a fresh build it fails for a reason unrelated to the code under test.
It is declared in NOT_GATED_HERE and printed on every run instead.

THE ONE RULE THAT MAKES IT A GATE: a stage that cannot run is a FAILURE, never
a skip. That is the entire defect being corrected — an absent verification
reported as success. Every early return below is non-zero.

WHAT IT DELIBERATELY DOES NOT VERIFY. The baseline is dumped with
--no-privileges, because CI has no `auth_owner` or `crm_app` roles to grant to
and including them would make the apply fail. Grant-based controls and
privilege separation are therefore NOT covered here and remain post-deployment
checks (scripts/postdeploy_verify.py). Saying so is the point: a gate that
implies coverage it does not have is the failure mode this replaces.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.artifact_paths import (                    # noqa: E402
    BASELINE, SQL_DIR, control_test_paths)

# The tests that run WITHOUT seed data. Measured, not guessed: each of these
# passes against a database built from the baseline alone (92 passed, 1 skipped
# on 2026-08-27). The wider suite reads ambient rows and would fail on an empty
# database for reasons that have nothing to do with the controls — so a gate
# built on it would be red for the wrong cause and get switched off.
CONTROL_TESTS: List[str] = control_test_paths([
    "test_readonly_role_enforcement.py",   # anonymous cannot write
    "test_capability_integrity.py",        # the 5 class detectors
    "test_approved_execution_params.py",   # R-11
    "test_irreversible_write_contracts.py",  # R-09 + R-12
    "test_write_call_sites.py",            # R-03 direct-write surface
    "test_case_write_authorization.py",    # case writes need a writer role
    "test_public_chat_limiter_address.py",  # limiters key on the visitor
    "test_session_credential_revalidation.py",  # revocation is immediate
    "test_demo_order_jobs_gate.py",        # demo order jobs are opt-in
    "test_demo_pipeline_jobs_gate.py",     # demo pipeline jobs are opt-in
    "test_scheduler_banner.py",            # the banner claims no time that does not fire
    "test_schema_drift_rules.py",          # R-17/R-18 drift checker
    "test_profile_change_audit.py",        # R-13
    "test_u4_action_execution.py",         # R-14
    "test_sql_disposition_governance.py",  # SQL corpus classification
    "test_baseline_provenance.py",         # the baseline is truthful
    "test_workflow_cannot_skip_verification.py",  # the job cannot be skipped
    "test_artifact_sync_verifier.py",      # the sync check cannot cry wolf

    # ── N-09 ATTEMPTED AND REVERTED, 2026-09-07. Reason recorded rather than
    #    the attempt deleted, because the next person will have the same idea.
    #
    # The governance plane is the newest and most consequential subsystem here
    # and none of its tests is gated, which is a real gap. So these four were
    # added:
    #
    #     test_governance_activation.py · test_policy_governance.py
    #     test_escalation_email_routing.py · test_executive_identity_mismatch.py
    #
    # CI went red: 61 failed, 31 UNDECLARED SKIPS, every one reporting
    # "no eligible CEO executive on this database (D4 precondition)" or
    # "no authorities configured on this database".
    #
    # THE REASON IS STRUCTURAL, not a fixable flake. These suites need an
    # OPERATED governance database -- five attested executives with owners,
    # credentials and assignable_identity memberships. Nothing creates those
    # rows in a build: no SQL file inserts into `executives`, deliberately,
    # because provisioning an executive is an operational act carrying real
    # credentials (scripts/provision_executive.py) and credentials do not
    # belong in a migration. A gate database built from base schema + the
    # declared chain therefore CANNOT satisfy their precondition.
    #
    # This is the hazard the header of .github/workflows/ci.yml already warns
    # about -- "red for the wrong cause, and it gets switched off, which is
    # worse than not running it". That warning was read and applied to
    # test_order_lifecycle_notifications.py, and then not applied to these.
    #
    # DO NOT close this by declaring the skips. verify_gate converts undeclared
    # skips to failures precisely because GitHub scores a skipped required
    # check as passing; declaring them would make the gate green while
    # verifying nothing, which is the defect the conversion exists to stop.
    #
    # Closing it properly needs a GOVERNANCE IDENTITY SEED stage: fixture
    # executives with throwaway credentials provisioned into the scratch
    # database before the control tests run. That is a design change with its
    # own decisions (what a fixture executive attests to, whether a seeded
    # identity may ever be eligible) and belongs in its own change.
    "test_approval_executes_verified_row.py",  # an approval executes the row it verified
    "test_release_guard_transport_flags.py",  # dev transport flags block a deployed start
    "test_unmetered_model_is_refused.py",  # an unmeterable model is refused
    "test_new01_whatsapp_refused.py",  # WhatsApp inbound refused in code (NEW-01)
    "test_new02_no_staff_by_number.py",  # no staff access by telephone number (NEW-02)
    "test_release_guard_containment.py",  # containment is a startup invariant; webhooks name verifiers
    "test_zi_f1_signin_fail_closed.py",  # sign-in refuses a NULL hash (ZI-F1)
    "test_zi_f1_no_vulnerable_signin_artifact.py",  # no active SQL restores the pre-ZI-F1 sign-in (ZIF1-O01)
    "test_zi_f3_convert_signup_lead_owner_only.py",  # only the owner may run the signup conversion (ZI-F3)
    "test_b3a_auth_credentials_app_write_scope.py",  # crm_app writes only five credential columns (B3a)
    "test_b3a_f01_auth_owner_retire.py",  # unused auth roles cannot log in or write credentials (B3a-F01)
    "test_b3b_approval_integrity.py",  # crm_app may tighten governance, never loosen it or manufacture an approval (B3b)
    "test_route_authorization_sweep.py",   # every gated route refuses before it runs (B3b-R13)
    "test_cancellation_definer_boundary.py",  # the cancellation functions are not open to everyone
    "test_f02a_backup_principal.py",       # the audit login reads no password verifier (F02-A)
    "test_cancellation_independent_proof.py",  # crm_app cannot supply the proof behind a cancellation (S1-R18)
    "test_sealed_invoice_amounts.py",      # an issued invoice keeps every amount it stated
    "test_approval_phone_code.py",         # a person's approval needs a code from their phone, and two people
    "test_administrator_accounts.py",      # an administrator's own login can do only the reviewed operations
    "test_public_visitor_limits.py",       # what a visitor without a login may cost
    "test_protected_order_lines.py",       # a billed order keeps its lines, and removed lines leave a record
    "test_dsar_export_completeness.py",    # a certified export is complete and about one person
    "test_identity_exception.py",          # the Stage 1 identity exception ends by itself, with reminders
    "test_escalation_notice.py",           # an urgent escalation reaches the executives
    "test_ungated_routes_are_declared.py",  # a route is gated or declared, nested routers included
    "test_ac1b_admin_containment.py",      # routing and anomaly writes need an administrator
    "test_ac1_registrant_containment.py",  # signing up does not grant CRM access
    "test_sf1_memory_containment.py",      # a guest neither reads nor writes staff memory
    "test_principal_kinds_and_routes.py",  # no static route is hidden by a parameterised one
    "test_session_routes_are_gated.py",    # stored sessions cannot be listed or deleted anonymously
    "test_openai_model_parameters.py",     # the request is one the model accepts
    "test_kb_rewrite_language.py",         # a missed question is searched again in English
])


# CHECKS THIS GATE DELIBERATELY DOES NOT MAKE, each with its reason and where
# it IS made instead. DECLARED rather than omitted: a gate that quietly covers
# less than a reader assumes is the same defect as a skipped job reported as
# success -- it just fails later, and with more confidence behind it.
NOT_GATED_HERE = [
    ("grants / privilege separation",
     "the baseline is dumped --no-privileges because CI has no auth_owner or "
     "crm_app role to grant to; including them would fail the apply. "
     "Verified post-deploy by scripts/postdeploy_verify.py."),
    ("eval_suite retrieval battery",
     "it measures RETRIEVAL QUALITY, a property of an EMBEDDED corpus rather "
     "than of the schema. Seeding gives article text but no vectors, so "
     "hybrid retrieval degrades to keyword-only and scores below threshold -- "
     "which would measure nothing about the code under test. Embedding in CI "
     "needs an API key, network and spend, and is not deterministic. Run it "
     "where the corpus is embedded: `python -m app.core.eval_suite` "
     "(measured local: 1,260 cases, accuracy 0.9897, GATE PASSED)."),
]


class Stage:
    def __init__(self, name: str, detail: str = ""):
        self.name, self.detail, self.ok, self.ran = name, detail, False, False
        self.secs = 0.0
        self.skips: List[Tuple[str, str]] = []
        self.undeclared: List[Tuple[str, str]] = []


# SKIPS THIS GATE TOLERATES, each with the reason it is acceptable. Any skip
# whose reason is not listed here FAILS the controls stage.
#
# WHY THIS EXISTS. The stage used to report "208 passed, 6 skipped" and pass.
# Six is not zero: those controls did not run. CI skipped five that pass
# locally because the posture defaulted to `open` there, and among them was
# the regression test for the anonymous-write defect this project was started
# to fix. Nothing failed. Nothing looked wrong.
#
# A skip is only acceptable when someone has written down why, in the same
# spirit as NOT_GATED_HERE below: an absence that is declared is a decision,
# and an absence that is not is an accident wearing a green tick.
# DELIBERATELY NOT DECLARED: "00_base_schema.sql is not present in this
# checkout". That skip guards the baseline controls, and its cause would be a
# `governance` checkout that failed to fetch -- exactly the condition this
# whole gate exists to catch. Declaring it would let a missing baseline turn
# the strongest controls into quiet skips and still report PASS. Leaving it
# undeclared means that day is a FAILURE, which is the point.
DECLARED_SKIPS: List[Tuple[str, str]] = [
    ("no contacts in this database",
     "the gate builds its database from the baseline and seeds only the "
     "knowledge base, so it holds no business rows. This control needs one "
     "contact. It runs locally and against production; it does not run here."),
    ("RAILWAY_DB_URL not configured",
     "this control reads PRODUCTION read-only, to confirm a historical ledger "
     "row was not tidied away. CI deliberately holds no production "
     "credentials: handing a public repository's runner a production DSN to "
     "raise a control count would be a bad trade. Runs from an operator "
     "machine that has the DSN."),
    ("filesystem rejected every name containing a space",
     "the adversarial-filename fixture cannot be built where the filesystem "
     "refuses spaces. Not expected on Linux or Windows; declared so a genuinely "
     "hostile filesystem degrades visibly rather than silently."),
]


def _psql() -> Optional[str]:
    exe = shutil.which("psql")
    if exe:
        return exe
    for v in ("18", "17", "16", "15"):
        p = Path(rf"C:\Program Files\PostgreSQL\{v}\bin\psql.exe")
        if p.exists():
            return str(p)
    return None


def _admin_dsn(dsn: str) -> str:
    """Same server, `postgres` database — where CREATE DATABASE is issued."""
    return dsn.rsplit("/", 1)[0] + "/postgres"


def _run(cmd: List[str], env: Optional[dict] = None,
         cwd: Optional[str] = None) -> Tuple[int, str]:
    p = subprocess.run(cmd, capture_output=True, text=True,
                       env=env or os.environ.copy(), cwd=cwd or str(ROOT))
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _ci_count(by) -> str:
    """The controls count, reported with its scope attached.

    "184 controls verified" is true and misleading: grants and the retrieval
    evals are outside this gate, so an unqualified number invites a reader to
    believe production privileges were checked too. The count is printed as
    CI-ENFORCED, immediately above the list of what is not.
    """
    d = by["controls"].detail
    for tok in d.replace(",", " ").split():
        if tok.isdigit():
            return tok
    return "?"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true",
                    help="do not drop the scratch database")
    ap.add_argument("--dsn", default=os.getenv("GATE_DSN") or
                    os.getenv("DATABASE_URL") or os.getenv("DB_DSN"),
                    help="a server to provision the scratch database on")
    args = ap.parse_args()

    print("=" * 66)
    print("  CONSCESTRA VERIFICATION GATE")
    print("=" * 66)

    stages = [Stage("provision"), Stage("baseline"), Stage("migrations"),
              Stage("seed"), Stage("controls")]
    by = {s.name: s for s in stages}
    scratch = f"gate_{uuid.uuid4().hex[:10]}"
    scratch_dsn = ""

    def report(code: int) -> int:
        print("\n" + "-" * 66)
        for s in stages:
            mark = "PASS" if s.ok else ("FAIL" if s.ran else "DID NOT RUN")
            print(f"  {s.name:11s} {mark:12s} {s.secs:6.1f}s  {s.detail}")
        print("-" * 66)
        # A stage that never ran is a failure. That sentence is the gate.
        unrun = [s.name for s in stages if not s.ran]
        if unrun:
            print(f"  VERDICT: FAIL — these never executed: {', '.join(unrun)}")
            print("           An absent verification is not a passing one.")
            return code or 1
        if any(not s.ok for s in stages):
            print("  VERDICT: FAIL")
            return code or 1
        print("  VERDICT: PASS -- every stage ran and held")
        print()
        print(f"  {_ci_count(by)} CI-ENFORCED CONTROLS (this gate alone). "
              f"NOT a total-coverage figure --")
        print("  the following are governed elsewhere, not here:")
        print()
        for name, why in NOT_GATED_HERE:
            print(f"  NOT GATED HERE: {name}")
            for i in range(0, len(why), 64):
                print(f"      {why[i:i+64]}")
        return 0

    # ---- provision ---------------------------------------------------------
    t = time.time()
    psql = _psql()
    if not psql:
        by["provision"].ran = True
        by["provision"].detail = "psql not found on PATH"
        return report(1)
    if not args.dsn:
        by["provision"].ran = True
        by["provision"].detail = "no DSN (set GATE_DSN or DATABASE_URL)"
        return report(1)
    if not BASELINE.is_file():
        by["provision"].ran = True
        by["provision"].detail = f"baseline missing: {BASELINE}"
        return report(1)

    by["provision"].ran = True
    admin = _admin_dsn(args.dsn)
    rc, out = _run([psql, admin, "-q", "-c", f'CREATE DATABASE "{scratch}";'])
    by["provision"].secs = time.time() - t
    if rc != 0:
        by["provision"].detail = f"CREATE DATABASE failed: {out.strip()[:120]}"
        return report(1)
    scratch_dsn = args.dsn.rsplit("/", 1)[0] + "/" + scratch
    by["provision"].ok = True
    by["provision"].detail = f"scratch db {scratch}"
    print(f"  provisioned {scratch}")

    try:
        # ---- baseline ------------------------------------------------------
        t = time.time()
        by["baseline"].ran = True
        rc, out = _run([psql, scratch_dsn, "--file", str(BASELINE),
                        "--single-transaction", "--set", "ON_ERROR_STOP=1"])
        by["baseline"].secs = time.time() - t
        if rc != 0:
            err = next((l for l in out.splitlines() if "ERROR" in l), out[:120])
            by["baseline"].detail = err.strip()[:120]
            return report(1)
        by["baseline"].ok = True
        by["baseline"].detail = f"{BASELINE.name} applied"
        print(f"  baseline applied")

        env = os.environ.copy()
        env["DATABASE_URL"] = scratch_dsn
        env["CRM_REQUIRE_DB"] = "1"          # env-shaped skips become failures

        # ---- migrations ----------------------------------------------------
        t = time.time()
        by["migrations"].ran = True
        rc, out = _run([sys.executable, "-m", "scripts.migrate", "--check"], env)
        by["migrations"].secs = time.time() - t
        by["migrations"].ok = rc == 0
        by["migrations"].detail = ("declared chain complete" if rc == 0
                                   else out.strip().splitlines()[-1][:120]
                                   if out.strip() else "migrate --check failed")
        print(f"  migrations: {'ok' if rc == 0 else 'FAILED'}")

        # ---- seed ----------------------------------------------------------
        # Content, not schema — and required, because the eval stage measures
        # RETRIEVAL. An empty knowledge base yields zero cases, and a suite
        # that evaluates nothing exits 0 while proving nothing. Seeding it is
        # what makes that stage capable of failing, which is the only reason
        # to run it.
        t = time.time()
        by["seed"].ran = True
        seed = SQL_DIR / "seed_kb_articles.sql"
        if not seed.is_file():
            by["seed"].detail = f"missing: {seed.name}"
            return report(1)
        rc, out = _run([psql, scratch_dsn, "--file", str(seed),
                        "--single-transaction", "--set", "ON_ERROR_STOP=1"])
        by["seed"].secs = time.time() - t
        by["seed"].ok = rc == 0
        by["seed"].detail = ("knowledge base seeded" if rc == 0
                             else next((l for l in out.splitlines()
                                        if "ERROR" in l), out[:110]).strip()[:110])
        print(f"  seed: {'ok' if rc == 0 else 'FAILED'}")

        # ---- controls ------------------------------------------------------
        t = time.time()
        by["controls"].ran = True
        # -rs: report skip REASONS. Without it the stage prints "208 passed,
        # 6 skipped" and passes -- and a skipped control is a control that did
        # not run. CI skipped five that pass locally, including
        # test_anonymous_cannot_execute_a_write_the_blocklist_misses, the
        # regression test for the anonymous-write defect. The gate was green.
        #
        # -rsfE, not -rs. `-r` REPLACES pytest's default of `fE` rather than
        # adding to it, so asking for skip reasons alone SUPPRESSED the
        # `FAILED <nodeid>` summary lines -- and those lines are the only thing
        # the `startswith("FAILED")` loop below can print. Measured on CI run
        # 37831174224: the stage reported "3 failed, 220 passed" and named none
        # of the three, so the log said a verification had failed without
        # saying which, and the failing tests had to be re-derived by rebuilding
        # the gate database by hand. A gate that cannot say what broke still
        # fails closed, which is why this survived; it just costs an
        # investigation every time it fires.
        rc, out = _run([sys.executable, "-m", "pytest", "-q", "-rsfE",
                        "-p", "no:cacheprovider", *CONTROL_TESTS], env)
        by["controls"].secs = time.time() - t
        tail = [l for l in out.splitlines() if "passed" in l or "failed" in l]

        skips = re.findall(r"^SKIPPED \[\d+\] (.+?): (.+)$", out, re.M)
        undeclared = [(loc, why) for loc, why in skips
                      if not any(d in why for d, _ in DECLARED_SKIPS)]
        by["controls"].skips = skips
        by["controls"].undeclared = undeclared
        by["controls"].ok = (rc == 0) and not undeclared
        detail = tail[-1][:90] if tail else "no result line"
        if undeclared:
            detail += f"  | {len(undeclared)} UNDECLARED SKIP(S)"
        by["controls"].detail = detail
        if undeclared:
            print(f"  controls: {len(undeclared)} control(s) did not run, and "
                  f"the reason is not declared:")
            for loc, why in undeclared:
                print(f"    {loc}")
                print(f"      {why[:120]}")
        if rc != 0:
            print("  controls: FAILED")
            for l in out.splitlines():
                # ERROR lines as well as FAILED lines. pytest reports a test whose
                # fixture or setup raised as ERROR, not FAILED, and the `-rsfE`
                # summary already emits both; printing only FAILED left a run
                # reporting "11 errors" without naming any of them (CI run
                # 50828248905). This changes what is printed, never the verdict.
                if l.startswith(("FAILED", "ERROR")):
                    # 110 characters cut these lines mid-NODE-ID -- the test
                    # names here reach 145 with their class path, so the width
                    # truncated the only part that says what failed. The reason
                    # text after the node id is still bounded, because an
                    # assertion message can run to several hundred characters
                    # and the full one belongs in a local run, not in a summary.
                    nodeid, _, why = l.partition(" - ")
                    print(f"    {nodeid}" + (f" - {why[:80]}" if why else ""))
        else:
            print(f"  controls: {by['controls'].detail}")

        return report(0)
    finally:
        if args.keep:
            print(f"\n  scratch database kept: {scratch}")
        else:
            _run([psql, admin, "-q", "-c",
                  f'DROP DATABASE IF EXISTS "{scratch}" WITH (FORCE);'])


if __name__ == "__main__":
    sys.exit(main())
