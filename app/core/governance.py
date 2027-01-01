"""Phase 5 — Governance: confidence-gating + approval queue.

Makes the autonomy safe to turn on. Every WRITE/outbound A2A action is gated by
its confidence:

    confidence >= GOV_ACT_MIN      → ACT      (execute now)
    GOV_PROPOSE_MIN <= c < ACT_MIN → PROPOSE  (queue for human approval)
    c < GOV_PROPOSE_MIN            → SKIP     (don't act)

Proposed actions land in `action_approvals` (pending). A human approves/rejects
via the endpoints; approving re-dispatches the action through A2A (gate bypassed)
and records the result. Every proposal and decision is audited in the table.

Reads are never gated. Gating only engages when GOV_ENABLED=1 — otherwise writes
execute exactly as before (additive, opt-in).

CONFIG (env)
  GOV_ENABLED       0     master on/off (gating no-ops when 0)
  GOV_ACT_MIN       0.8   confidence at/above which a write auto-executes
  GOV_PROPOSE_MIN   0.5   confidence at/above which a write is queued (else skip)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import unicodedata
import time
import uuid as _uuid_mod
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from app.core.database import get_connection

from html import escape as _esc

logger = logging.getLogger("governance")


def _flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


ENABLED = _flag("GOV_ENABLED")
ACT_MIN = _float("GOV_ACT_MIN", 0.8)
PROPOSE_MIN = _float("GOV_PROPOSE_MIN", 0.5)


# ============================================================================
# POLICY-AS-DATA (audit #4) — guardrail numbers become editable rows
# ============================================================================
# A governance_policies row overrides the env/code default at runtime — no
# deploy, no restart, fully audited (updated_by/updated_at). No row (or no
# table, or any DB failure) = the default applies: the guardrails can be
# TUNED from data but never LOST to it. Only whitelisted keys are accepted.

_KNOWN_POLICIES: Dict[str, Dict[str, Any]] = {
    "gov.act_min": {
        "description": "confidence at/above which a governed write auto-executes",
        "min": 0.0, "max": 1.0, "default": lambda: ACT_MIN},
    "gov.propose_min": {
        "description": "confidence at/above which a governed write queues for "
                       "approval (below = skip)",
        "min": 0.0, "max": 1.0, "default": lambda: PROPOSE_MIN},
    "planner.max_steps": {
        "description": "hard cap on steps in a bounded plan",
        "min": 1, "max": 12, "int": True, "default": lambda: 6},
    "planner.max_writes": {
        "description": "hard cap on WRITE steps per plan",
        "min": 0, "max": 6, "int": True, "default": lambda: 2},
    "gov.hitl_amount": {
        "description": "human-in-the-loop floor: a governed write whose params "
                       "carry an amount at/above this ALWAYS queues for "
                       "approval, regardless of confidence (0 = off)",
        "min": 0, "max": 10_000_000,
        "default": lambda: _float("GOV_HITL_AMOUNT", 1000.0)},
    "brand.max_discount_pct": {
        "description": "deterministic brand boundary: the largest discount any "
                       "agent-built quote may carry — requests above it are "
                       "clamped, never sent",
        "min": 0, "max": 100,
        "default": lambda: _float("BRAND_MAX_DISCOUNT_PCT", 15.0)},
}

_POL_TTL = int(os.getenv("POLICY_TTL_SECS", "30"))
_pol_cache: Dict[str, Any] = {"at": 0.0, "vals": {}}


def _policy_rows() -> Dict[str, Any]:
    """Cached {policy_key: value} from governance_policies ({} on failure)."""
    if time.time() - _pol_cache["at"] < _POL_TTL:
        return _pol_cache["vals"]
    vals: Dict[str, Any] = {}
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT policy_key, value FROM governance_policies")
                for k, v in cur.fetchall():
                    vals[k] = v
        finally:
            conn.close()
    except Exception as exc:
        logger.debug(f"[governance] policy table skipped: {exc}")
    _pol_cache.update(at=time.time(), vals=vals)
    return vals


def invalidate_policy_cache() -> None:
    _pol_cache["at"] = 0.0


def policy_value(key: str, default: Optional[float] = None) -> float:
    """Effective numeric value for a policy key: DB row if present and valid,
    else the caller's default, else the registered default."""
    spec = _KNOWN_POLICIES.get(key) or {}
    fallback = default if default is not None else (
        spec["default"]() if spec.get("default") else 0.0)
    raw = _policy_rows().get(key)
    if raw is None:
        return fallback
    try:
        v = float(raw)
        if not (spec.get("min", v) <= v <= spec.get("max", v)):
            return fallback
        return int(v) if spec.get("int") else v
    except (TypeError, ValueError):
        return fallback


def act_min() -> float:
    return policy_value("gov.act_min")


def propose_min() -> float:
    return policy_value("gov.propose_min")


def hitl_amount() -> float:
    return policy_value("gov.hitl_amount")


# ============================================================================
# Policy
# ============================================================================

def decide(confidence: float) -> str:
    """'act' | 'propose' | 'skip' from a confidence score. Thresholds are the
    LIVE policy values (governance_policies row overrides the env default)."""
    c = float(confidence or 0)
    if c >= act_min():
        return "act"
    if c >= propose_min():
        return "propose"
    return "skip"


# ============================================================================
# Queue
# ============================================================================

class ProposalCapReached(RuntimeError):
    """This action class has used its daily share of an executive's attention.

    Raised by `propose()` when `governance_action_policies.daily_proposal_cap`
    is met. It is an exception rather than a silent return because the caller
    has produced a real candidate: something must decide whether to defer it,
    record it, or drop it, and that decision belongs to the producer, not to a
    `None` nobody checks."""

    def __init__(self, action_type: str, cap: int, approver: Optional[str] = None):
        self.action_type, self.cap, self.approver = action_type, cap, approver
        super().__init__(f"{action_type} has reached its daily cap of {cap} "
                         f"proposal(s) for the {approver or 'approver'}")


def _requesting_person() -> Optional[str]:
    """The signed-in person behind this request, or None for background work."""
    from app.core.a2a import current_principal
    p = current_principal()
    return (p.id or "").strip().lower() or None if p and p.kind == "user" else None


def _visible(text: str) -> str:
    """Characters that are invisible or change the reading direction, written out."""
    return "".join(c if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp")
                   else f"<U+{ord(c):04X}>" for c in text)


def _full_content(ap: Dict[str, Any]) -> str:
    """Everything fn_approval_content_digest covers, nothing shortened. The summary
    beside it is for reading; this is what the code approves."""
    about = " ".join(str(x) for x in (ap.get("entity_type"), ap.get("entity_id")) if x)
    out = [f"Action: {ap['action_type']}", f"Request: {ap['approval_uuid']}",
           f"About: {about or 'nothing named'}", f"Amount: {ap.get('amount_text') or 'none'}", "Details:",
           json.dumps(ap.get("params"), indent=2, ensure_ascii=False, sort_keys=True, default=str)]
    if ap.get("proposition") is not None or ap.get("proposition_hash"):
        out += ["Financial facts:", json.dumps(ap.get("proposition"), indent=2, ensure_ascii=False,
                                                sort_keys=True, default=str),
                f"Check value: {ap.get('proposition_hash')}"]
    return _visible("\n".join(out))


# Selected together with the row that is shown, in one statement, so the digest and
# what the approver reads belong to the same version of the request.
_SHOWN = (", fn_approval_content_digest(a) AS content_digest, requested_by, "
          "amount::text AS amount_text")


def propose(action_type: str, proposed_by: str, params: Dict[str, Any],
            entity_type: Optional[str] = None, entity_id: Optional[str] = None,
            confidence: float = 0.0, severity: Optional[str] = None,
            ttl_hours: Optional[int] = 72) -> str:
    """Enqueue a pending action for human approval. Returns approval_uuid.

    ACTIVATION (docs/governance/activation_plan.md §6–§8). A proposal is born
    with its governance facts, not annotated with them later:

        authority_role        which of the five authorities decides (policy)
        accountable_owner_id  the ELIGIBLE human who owns the outcome — the
                              authority's executive, or the CEO flagged as an
                              ownership exception. The trigger refuses a
                              pending row without one.
        due_at / sla_hours    the 48-hour decision clock (D3), durable
        decision_mode / policy_version   what policy put it here

    `expires_at` is written NULL. Expiry is no longer a state a proposal can
    reach on its own: at due_at it is BREACHED and escalated (D4), and it stays
    decidable. `ttl_hours` is kept in the signature so every caller still
    compiles; it is deliberately ignored.

    Raises `ProposalCapReached` when the class has used its `daily_proposal_cap`
    — a governance statement about how much of one executive's day this class
    may consume, versioned in the same row that names them. The refusal is
    counted and alerted, never silent.
    """
    from app.core import approver_phones, governance_policy as gp
    pol = gp.policy_for(action_type)
    owner = gp.resolve_accountable_owner(pol.get("approver_role"))   # raises when nobody eligible
    sla_hours = int(pol.get("sla_hours") or gp.DEFAULT_SLA_HOURS)
    cap = pol.get("daily_proposal_cap")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # THE CAP, CHECKED IN THE SAME STATEMENT THAT INSERTS. A separate
            # count-then-insert would let two producers each see room; this
            # cannot exceed the cap by more than the number of TRULY concurrent
            # inserts, which for the nightly miner on the leader is one. Stated
            # rather than claimed exact: READ COMMITTED does not serialise the
            # subselect, and pretending otherwise would be the kind of comment
            # this codebase keeps finding to be wrong.
            if cap:
                cur.execute(
                    """SELECT count(*) >= %(cap)s FROM action_approvals
                        WHERE action_type=%(at)s
                          AND created_at >= date_trunc('day', now())""",
                    {"cap": int(cap), "at": action_type})
                if cur.fetchone()[0]:
                    conn.rollback()
                    _record_cap_refusal(action_type, int(cap), pol, owner)
                    raise ProposalCapReached(action_type, int(cap),
                                             pol.get("approver_role"))
            # The person who asked may not approve (sql/approval_phone_code.sql).
            # Recorded here because every producer's proposed_by names an agent.
            person = (_requesting_person() if approver_phones.status(cur)["state"] in approver_phones.ASKS
                      else None)
            cur.execute(
                """INSERT INTO action_approvals
                     (action_type, proposed_by, entity_type, entity_id, params,
                      confidence, severity, expires_at,
                      authority_role, accountable_owner_id, accountable_owner,
                      ownership_exception, decision_mode, policy_version,
                      sla_hours, due_at""" + (", requested_by" if person else "") + """)
                   VALUES (%(at)s,%(by)s,%(et)s,%(eid)s,%(p)s::jsonb,%(cf)s,%(sev)s,
                           NULL,
                           %(role)s, %(oid)s::uuid, %(olabel)s, %(oexc)s,
                           %(mode)s, %(pver)s, %(sla)s,
                           now() + make_interval(hours => %(sla)s)"""
                + (", %(person)s" if person else "") + """)
                   RETURNING approval_uuid""",
                {"at": action_type, "by": proposed_by, "et": entity_type,
                 "person": person,
                 "eid": str(entity_id) if entity_id else None,
                 "p": json.dumps(params or {}), "cf": confidence, "sev": severity,
                 "role": owner["role"], "oid": owner["owner_id"],
                 "olabel": owner.get("label"), "oexc": bool(owner.get("exception")),
                 "mode": pol.get("decision_mode"), "pver": pol.get("policy_version"),
                 "sla": sla_hours})
            aid = str(cur.fetchone()[0])
        conn.commit()
        if owner.get("exception"):
            # Owned by the CEO because the responsible role has no eligible
            # executive. That is a governance gap, and it gets its own work item
            # so it is counted and closed rather than absorbed silently.
            try:
                from app.core import governance_alerts
                governance_alerts.open_alert(
                    "ownership_exception",
                    f"{action_type} routed to the CEO: no eligible "
                    f"{owner.get('requested_role')} executive",
                    rule="ownership_exception", severity="medium", source="governance",
                    affected_type="approval", affected_id=aid,
                    detail={"requested_role": owner.get("requested_role"),
                            "action_type": action_type},
                    dedupe_key=f"ownership_exception:{owner.get('requested_role')}")
            except Exception as exc:                          # noqa: BLE001
                logger.warning(f"[governance] ownership-exception alert skipped: {exc}")
        logger.info(f"[governance] proposed {action_type} by {proposed_by} "
                    f"(conf={confidence}) → {aid[:8]}")
        # Independent critique FIRST (best-effort) so the routed notification
        # and email carry the second opinion alongside the proposal.
        critique = None
        try:
            from app.core import critic
            critique = critic.review(aid, action_type, params or {},
                                     entity_type, entity_id)
        except Exception as exc:
            logger.warning(f"[governance] critique skipped for {aid[:8]}: {exc}")
        # Critic→revise loop: when the critic OBJECTS to a revisable draft,
        # the drafting side gets the findings back for ONE bounded revision,
        # then the critic re-reviews. The human always sees the final state.
        try:
            params, critique = _revise_cycle(aid, action_type, params or {},
                                             entity_type, entity_id, critique)
        except Exception as exc:
            logger.warning(f"[governance] revise cycle skipped for {aid[:8]}: {exc}")
        # ── the economic proposition (A3) ───────────────────────────────────
        #
        # HERE, and not at the INSERT above, because _revise_cycle may have
        # just rewritten `params`. A proposition built at the INSERT would hash
        # a draft that the intervening lines replaced, and the executive would
        # then authenticate a superseded economic statement.
        #
        # And BEFORE route_approval, because routing mints the decision link,
        # and the link signature binds the proposition hash. Minting first
        # would issue a link bound to a proposition that did not yet exist.
        if not _persist_financial_proposition(aid, action_type, params or {}):
            # The proposition could not be established from authoritative
            # state. The row keeps its blocking reasons and is NOT routed: an
            # executive must not be shown a financial decision the system
            # cannot state. It is also un-approvable -- the database refuses a
            # financial approval with no proposition -- so this fails closed
            # rather than queuing work nobody can action honestly.
            logger.warning(f"[governance] {aid[:8]} not routed: its financial "
                           f"proposition could not be established")
            return aid
        # Route to the right decision-maker (best-effort: tolerates the
        # governance_routing migration not being applied yet).
        try:
            route_approval(aid, action_type, params or {}, critique=critique)
        except Exception as exc:
            logger.warning(f"[governance] routing skipped for {aid[:8]}: {exc}")
        return aid
    finally:
        conn.close()


# ============================================================================
# Policy execution — the same durable contract approve() uses (G-2a)
# ============================================================================
#
# WHY THESE EXIST. The policy path used to write a TERMINAL row AFTER the side
# effect, best-effort. Measured 2026-09-24: 1,821 of 1,977 local approvals took that
# path, carrying zero execution tokens and zero verification records, against 156 on
# the approve() path. A refused record then left the external action DONE and the
# record ABSENT, so authority was never established before acting.
#
# That function (`record_preauthorized`) is gone, and the database refuses a row
# that is born 'executed'. Every policy execution, including a customer's own
# cancellation, claims here first.
#
# WHAT THESE DO NOT DO. They invent nothing. `approve()` already establishes
# durable authority before acting: an atomic claim into 'executing' carrying an
# execution_token, a fresh re-read, post-execution verification, a
# compare-and-set finish, and a lease whose sweep recovers anything stranded.
# These two functions give the policy path the same contract. The Path A
# functions are deliberately NOT generalised to accommodate this — the proven
# path is left alone and the unproven one is made to conform to it.
#
# THE ONE REAL DIFFERENCE is who authorises: an executive's session there, a
# standing policy here. That distinction already has a home in the schema and
# needs no new vocabulary — decided_by='policy:<owner>' with accountable_owner
# naming the executive who owns the policy (activation §10/§16).


def claim_policy_execution(action_type: str, performed_by: str, policy: str,
                           params: Dict[str, Any],
                           entity_type: Optional[str] = None,
                           entity_id: Optional[str] = None
                           ) -> Optional[Dict[str, Any]]:
    """Claim the right to execute under a standing policy, BEFORE acting.

    Returns {'approval_uuid', 'token'} when the claim is durably committed, and
    **None when it is not — in which case the caller MUST NOT execute.**

    That return contract is the whole point. This function is called before the
    side effect, so returning None costs a refused action, where recording
    afterwards would cost a lost record for an action that already happened.

    The policy and the execution mode are judged here as well as by the database,
    so a caller that did not ask first is still refused.

    WHY status='executing' AND NOT A NEW STATE. `sla_sweep` recovers rows left
    in 'executing' past the lease, marking them failed and alerting that the
    side effect is unknown. Reusing the state inherits that recovery exactly;
    a parallel state would have needed its own sweep, its own alert and its own
    proof, to say the same thing.

    WHY IT MAY BE REFUSED, AND WHY THAT IS CORRECT. 'executing' is one of the
    three states the financial controls guard. A financial-class action with no
    canonical proposition is refused here — before the send — instead of
    afterwards. The action stops. That is the invariant doing its job, and for
    `email.send_payment_reminder` it is the point at which D.3 stops being
    deferrable: an action cannot be both auto-executing and unable to state
    what it is executing.

    The accountable owner and the assigned executive are resolved from the
    policy's declared owner. That is attribution, not fabrication: a human
    ratified the standing policy at design time, and §10/§16 says the policy is
    the technical decider while its owner is the accountable human. Nothing
    here asserts that a person decided this particular execution.
    """
    token = str(_uuid_mod.uuid4())
    try:
        owner_id = owner_label = exec_id = None
        mode = pver = None
        try:
            from app.core import governance_policy as gp
            pol = gp.policy_for(action_type)
            permitted, why = gp.may_auto_execute(action_type, pol)
            if not permitted:
                logger.error(f"[governance] REFUSED to claim {action_type} under "
                             f"policy:{policy} — not executing: {why}")
                return None
            mode, pver = pol.get("decision_mode"), pol.get("policy_version")
            role = (pol.get("policy_owner")
                    if (pol.get("policy_owner") or "").upper() in gp.AUTHORITY_ROLES
                    else pol.get("approver_role"))
            resolved = gp.resolve_accountable_owner(role)
            owner_id, owner_label = resolved["owner_id"], resolved.get("label")
            # authority_owner carries executive_id; resolve_accountable_owner
            # does not surface it. Read it directly rather than widening that
            # function's contract for one caller.
            a = gp.authority_owner(resolved.get("role") or "")
            exec_id = (a or {}).get("executive_id")
        except Exception as exc:                              # noqa: BLE001
            # Deliberately NOT swallowed into a successful claim: a financial
            # action whose owner cannot be resolved will be refused by the
            # trigger below, which is the right outcome. This only records why.
            logger.warning(f"[governance] policy owner unresolved for "
                           f"{action_type}: {exc}")
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO action_approvals
                         (action_type, proposed_by, entity_type, entity_id,
                          params, confidence, status, decided_by, decided_at,
                          executing_at, execution_token, decided_via,
                          accountable_owner_id, accountable_owner,
                          assigned_executive_id, decision_mode, policy_version)
                       VALUES (%(at)s,%(by)s,%(et)s,%(eid)s,%(p)s::jsonb,1.0,
                               'executing', %(db)s, now(), now(), %(tok)s,
                               'policy', %(oid)s, %(ol)s, %(ex)s, %(dm)s, %(pv)s)
                    RETURNING approval_uuid::text""",
                    {"at": action_type, "by": performed_by,
                     "et": entity_type, "eid": entity_id,
                     "p": json.dumps(params, default=str),
                     "db": f"policy:{policy}", "tok": token,
                     "oid": owner_id, "ol": owner_label, "ex": exec_id,
                     "dm": mode, "pv": pver})
                aid = cur.fetchone()[0]
            conn.commit()
        finally:
            conn.close()
        logger.info(f"[governance] claimed {action_type} under policy:{policy} "
                    f"→ {aid[:8]} (token {token[:8]})")
        return {"approval_uuid": aid, "token": token}
    except Exception as exc:                              # noqa: BLE001
        logger.error(f"[governance] REFUSED to claim {action_type} under "
                     f"policy:{policy} — not executing: {exc}")
        return None


def finish_policy_execution(claim: Dict[str, Any], action_type: str,
                            result: Any, ok: bool) -> bool:
    """Close a policy claim. Mirrors approve()'s finish, including verification.

    Best-effort by necessity — the side effect has already happened by the time
    this runs, so a failure here must not raise into the caller. Unlike the old
    path, a failure is NOT silent in its consequences: the row is already
    committed in 'executing', so the lease sweep will find it, mark it failed
    and alert that the outcome is unknown. Losing the finish degrades the
    record to 'we permitted this and cannot confirm it', which is true, rather
    than to nothing at all.

    THE CLAIM IS THE AUTHORITY, AND THIS FUNCTION READS IT. The first version
    built the verification argument from its own parameters:

        _verify_execution({"approval_uuid": ..., "action_type": action_type},
                          {"ok": True, **payload})

    Two defects followed from that one line, and they are the same defect.

    FIRST, the action type steering verification was the caller's, not the
    claim's. `_finish_execution` matches on approval_uuid, token and status and
    has no action_type predicate, so a finish issued while holding a different
    intent was accepted: measured at rowcount=1 with a claim of 'order.cancel'
    finished as 'kb.publish'. The stored action_type was NOT overwritten, so no
    record could be falsified -- but the verifier queried the dispatch audit for
    the wrong intent and selected the wrong entity branch. The record stayed
    true while the evidence attached to it described another action.

    SECOND, and more costly, that two-key dict carried no `params`. Every
    entity-specific check in `_verify_execution` reads `ap["params"]`, so all of
    them were unreachable from this path. Measured against a real cancelled
    order: the approve() argument shape produces two checks including
    `orders.status=cancelled`; this shape produced one. The policy path was
    running a strictly weaker verification than the path it is documented as
    mirroring, on the only capability that can reach it.

    Reading the row closes both. Nothing new is stored -- action_type and params
    were already committed by the claim. A supplied action_type that disagrees
    with the claim REFUSES the finish rather than being ignored: the parameter
    is kept for exactly that reason. Dropping it would silently tolerate the
    disagreement, and a caller holding one claim and another intent has lost
    track of which action it is closing.

    Refusing leaves the row in 'executing' for the lease sweep, which is the
    truthful outcome: an effect has happened, and the only account of it
    contradicts the claim it belongs to.

    WHY NOT A ROW LOCK. Eligibility to finish is still decided by the CAS in
    `_finish_execution` -- status='executing' AND the token -- exactly as
    before. This read is advisory, in the same way approve() re-reads the row
    before dispatching. Adding a second authority for "may I finish" would be
    two answers to one question, and the one that drifts is the one nobody
    watches.
    """
    payload = result if isinstance(result, dict) else {"result": result}
    aid = claim["approval_uuid"]

    ap = _row(aid)
    if ap is None:
        logger.error(f"[governance] claim {aid[:8]} could not be read back and "
                     f"will not be finished — the lease sweep will recover it")
        return False

    claimed = ap.get("action_type")
    if action_type != claimed:
        logger.error(f"[governance] REFUSED to finish claim {aid[:8]}: it was "
                     f"claimed as '{claimed}' and the finish was issued as "
                     f"'{action_type}'. Nothing was closed; the lease sweep "
                     f"will recover the row as stranded.")
        return False

    try:
        # `res` is shaped as `_execute` shapes it for approve(): the structured
        # payload under 'data', which is where `_verify_execution` reads the
        # identifiers the kb.publish and campaign.winback checks need. The
        # flattened `{"ok": ok, **payload}` below is the STORED result and is
        # deliberately left alone -- changing the persisted shape would change
        # what undo() and every existing row mean.
        verification = (_verify_execution(ap, {"ok": True, "data": payload})
                        if ok else
                        {"ok": False, "checks": [], "note": "not executed"})
    except Exception as exc:                                  # noqa: BLE001
        verification = {"ok": False, "checks": [],
                        "note": f"verification raised: {exc}"}
    try:
        finished = _finish_execution(aid, claim["token"],
                                     "executed" if ok else "failed",
                                     {"ok": ok, **payload}, verification)
    except Exception as exc:                                  # noqa: BLE001
        logger.error(f"[governance] could not finish claim {aid[:8]} — the "
                     f"lease sweep will recover it as stranded: {exc}")
        return False
    if finished and ok:
        _alert_unverified_policy_execution(aid, claimed, verification)
    return finished


def _alert_unverified_policy_execution(approval_uuid: str, action_type: str,
                                       verification: Dict[str, Any]) -> None:
    """Raise the governance obligation when a policy execution is not verified.

    approve() has done this since it was written: an action that dispatched but
    could not be confirmed opens a `verification_failed` alert owned by the
    escalation authority. The policy path did not, so a claim could close with
    `verification.ok = false` and nobody was told. An auto-executed action is
    the case where that silence costs most, because no human was in the loop at
    any earlier point either.

    THREE OUTCOMES ARE DISTINGUISHED, because collapsing them is how a control
    becomes noise:

        a known refusal          the caller passed ok=False. No alert: the SP
                                 said no, or the endpoint did not accept, and
                                 the row records which. Nothing to investigate.
        transport uncertainty    also reaches here as ok=False, carrying the
                                 UNKNOWN outcome in `result`. No alert for the
                                 same reason -- the row already says the call
                                 may or may not have arrived.
        a verified-false check   a check ran and returned false. The effect was
                                 reported and cannot be confirmed.
        nothing could be checked every check came back 'unverified'. Different
                                 from the line above and said differently: the
                                 action may well have worked and this system
                                 has no way to know.

    Never raises, and never changes the execution result. The row is already in
    its terminal state before this runs; an alert that could fail a finish would
    be a control able to rewrite the record it is reporting on.
    """
    if verification.get("ok"):
        return
    checks = verification.get("checks") or []
    failed = [c for c in checks if c.get("ok") is False]
    if failed:
        headline = (f"{action_type} executed under policy, and the effect could "
                    f"not be confirmed ({approval_uuid[:8]})")
    else:
        headline = (f"{action_type} executed under policy with nothing this "
                    f"system can verify ({approval_uuid[:8]})")
    try:
        from app.core import governance_alerts
        governance_alerts.open_alert(
            "verification_failed", headline,
            rule="verification_failed", severity="high", source="governance",
            affected_type="approval", affected_id=approval_uuid,
            detail={"action_type": action_type, "decided_via": "policy",
                    "verification": verification},
            dedupe_key=f"verification_failed:{approval_uuid}")
    except Exception as exc:                                  # noqa: BLE001
        logger.warning(f"[governance] verification alert skipped for "
                       f"{approval_uuid[:8]}: {exc}")


# ============================================================================
# Critic→revise loop — one bounded self-correction before the human sees it
# ============================================================================

def _revise_kb_publish(params: Dict[str, Any],
                       findings: List[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    from app.core import knowledge
    return knowledge.revise_article(params, findings)


def _revise_meeting_book(params: Dict[str, Any],
                         findings: List[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    """Deterministic revision: a conflicting/unparseable requested slot is
    dropped — the booking engine then auto-picks the first free slot."""
    slot_failed = any(f.get("check") == "slot_free" and f.get("verdict") == "fail"
                      for f in findings or [])
    if slot_failed and params.get("start"):
        revised = dict(params)
        revised.pop("start", None)
        return revised
    return None


# action_type → reviser(params, critic findings) -> revised params or None.
# Only DRAFT-shaped actions belong here — a revision must never change what
# the human thinks they are approving in kind, only fix the flagged defects.
_REVISERS = {
    "kb.publish": _revise_kb_publish,
    "meeting.book": _revise_meeting_book,
}


def _revise_cycle(aid: str, action_type: str, params: Dict[str, Any],
                  entity_type: Optional[str], entity_id: Optional[str],
                  critique: Optional[Dict[str, Any]]):
    """If the critic objected and a reviser exists: revise ONCE, persist the
    new params, re-critique, and annotate the outcome. Returns the final
    (params, critique) — unchanged when no revision applies."""
    if not critique or critique.get("stance") != "object":
        return params, critique
    reviser = _REVISERS.get(action_type)
    if not reviser or params.get("_revised"):        # one iteration, ever
        return params, critique
    revised = reviser(dict(params), critique.get("findings") or [])
    if not revised:
        return params, critique
    revised["_revised"] = True
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE action_approvals SET params=%s::jsonb "
                        "WHERE approval_uuid=%s::uuid",
                        (json.dumps(revised), aid))
        conn.commit()
    finally:
        conn.close()
    from app.core import critic
    new_critique = critic.review(aid, action_type, revised,
                                 entity_type, entity_id)
    new_critique["revision"] = {
        "attempted": True,
        "improved": new_critique.get("stance") != "object",
        "previous_stance": "object",
        "fixed": [f.get("check") for f in (critique.get("findings") or [])
                  if f.get("verdict") == "fail"],
    }
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute("UPDATE action_approvals SET critique=%s::jsonb "
                        "WHERE approval_uuid=%s::uuid",
                        (json.dumps(new_critique), aid))
        conn.commit()
        conn.close()
    except Exception as exc:
        logger.debug(f"[governance] revision annotation skipped: {exc}")
    logger.info(f"[governance] {action_type} {aid[:8]} revised after critic "
                f"objection → {new_critique.get('stance')}")
    return revised, new_critique


# ============================================================================
# Executive routing — who decides this approval?
# ============================================================================

GOV_ROUTE_EMAIL = _flag("GOV_ROUTE_EMAIL")   # 1 = email the assigned executive

_AMOUNT_KEYS = ("amount", "total_amount", "total", "value", "balance",
                "computed_balance_due", "ltv")

# action_type keyword → executive role that owns the call
_ROLE_AFFINITY = (
    (("invoice", "payment", "dunning", "refund", "credit", "write_off", "ar"), "CFO"),
    (("opportunity", "deal", "discount", "campaign", "winback", "lead", "email"), "CRO"),
    (("order", "inventory", "shipment", "stock", "activity"), "COO"),
)


def _amount_from(params: Dict[str, Any]) -> float:
    for k in _AMOUNT_KEYS:
        v = (params or {}).get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return 0.0


def _affinity_role(action_type: str) -> str:
    at = (action_type or "").lower()
    for keywords, role in _ROLE_AFFINITY:
        if any(k in at for k in keywords):
            return role
    return "CEO"


_STANCE_ICON = {"endorse": "✅", "caution": "⚠️", "object": "⛔"}


def _critic_line(critique: Optional[Dict[str, Any]]) -> str:
    """One human line summarizing the critic's verdict ('' when absent)."""
    if not critique:
        return ""
    icon = _STANCE_ICON.get(critique.get("stance", ""), "•")
    return (f"{icon} Critic ({critique.get('stance', '?').upper()}): "
            f"{critique.get('summary', '')}")


# BOOKKEEPING THE PLATFORM INJECTS — never any capability's own business.
#
# These are written INTO a proposal's params by the platform itself:
# `_correlation_id` by the a2a gate, `plan_goal`/`plan_correlation_id` by the
# planner, `_revised` by the critic's revise loop. They exist so the stored row
# can be found again — `trace.build` selects on params->>'_correlation_id' and
# `supervisor` selects on params->>'plan_goal', both against the TABLE.
#
# Nothing reads them from the params dict at execution time, which is what makes
# it safe to remove them before re-dispatching an approved action. That removal
# is not cosmetic: `a2a.validate_params` rejects any field a capability did not
# declare, so passing these through refuses the approved execution of every
# capability that has a schema. Measured: three `campaign.winback` approvals are
# currently un-executable for exactly this reason.
_INTERNAL_PARAMS = {"_revised", "_correlation_id", "plan_correlation_id",
                    "plan_goal", "govern_bypass", "confidence"}


def strip_internal(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A copy of `params` with the platform's own bookkeeping removed.

    Deliberately a WHITELIST OF NAMES rather than a `startswith('_')` rule. A
    prefix rule would silently swallow any future underscore-prefixed field a
    capability legitimately declares, and — more importantly — it would let a
    caller suppress the critic's revision by sending `_revised` itself. Those
    keys must still be REFUSED when they come from outside; they are only
    removed here, on the way out of a row this system wrote.
    """
    return {k: v for k, v in (params or {}).items()
            if k not in _INTERNAL_PARAMS}


# Internal/bookkeeping params not worth showing the approver. Same set: what
# the approver should not be bothered with is what the executor should not be
# handed. Kept as a separate name so the display rule can diverge later without
# quietly changing what gets executed.
_HIDE_PARAMS = set(_INTERNAL_PARAMS)

# Plain-language description of what each action DOES — shown when the params
# alone don't convey it (e.g. planner-proposed batch actions carry only a goal).
_ACTION_DESC = {
    "supervisor.emit_dunning": "Start the overdue-invoice dunning loop — drafts "
        "payment reminders for materially overdue invoices.",
    "supervisor.emit_hot_leads": "Start hot-lead outreach — auto-schedules calls "
        "for high-scoring leads.",
    "email.send_payment_reminder": "Send an overdue-invoice payment reminder email.",
    "data.normalize_phones": "Normalize contact/lead phone numbers to E.164 "
        "(capped batch, undoable).",
    "data.merge_contacts": "Merge exact-duplicate contacts into the oldest (undoable).",
    "data.erase_record": "Erase a record's personal data — deletes custom fields, AI "
        "memories, transcripts and identity links, de-links activity history and "
        "redacts the core record; financial, suppression and audit records are "
        "retained. CANNOT BE UNDONE.",
    "identity.materialize_link": "Physically merge a confirmed duplicate record into "
        "its primary — dependent records are re-pointed and the duplicate is "
        "soft-deleted (undoable).",
    "campaign.winback": "Draft a win-back marketing campaign (nothing is sent).",
    "kb.publish": "Publish a knowledge-base article.",
    "tuning.adjust": "Change a governed model tuning parameter.",
    "scoring.activate": "Activate a trained lead-scoring model version.",
    "meeting.book": "Book a meeting on the owner's calendar.",
    "quote.generate": "Build and send a priced quotation.",
    "contact.update_profile": "Update a contact's profile field.",
    "order.cancel": "Cancel an order at a verified customer's request.",
}




# ── A3: the economic proposition ────────────────────────────────────────────
#
# These three helpers are the whole integration surface between governance and
# app.core.financial_proposition. They exist because the library was written,
# tested and then connected to nothing -- which reproduced, one level up, the
# defect the A3 review opened on: a mechanism with no producer and no consumer.

def _is_financial(action_type: str) -> bool:
    """Whether a DEPLOYED POLICY classes this action financial.

    Read from governance_action_policies rather than a list repeated here, so a
    capability that becomes financial later is covered without editing this
    file -- and so the classification has one owner.
    """
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""SELECT action_class FROM governance_action_policies
                                WHERE action_type = %s""", (action_type,))
                r = cur.fetchone()
                return bool(r and r[0] == "financial")
        finally:
            conn.close()
    except Exception as exc:                                       # noqa: BLE001
        # Fail CLOSED on the classification question: if we cannot tell whether
        # this is financial, treating it as ordinary would skip the proposition
        # entirely, which is the permissive answer to an unknown.
        logger.warning(f"[governance] action_class unreadable for "
                       f"{action_type}: {exc}")
        return True


def _declared_from_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """The subset of `params` a proposer is allowed to declare.

    Everything else in `params` is either a derived financial fact -- which the
    proposition takes from authoritative state, never from the caller -- or
    platform bookkeeping. Filtering here rather than passing `params` through
    means a caller cannot smuggle a derived field in and have build() raise on
    an otherwise valid proposal.
    """
    from app.core import financial_proposition as fp
    alias = {"accountId": "account_id", "orderIds": "order_ids",
             "invoiceType": "invoice_type", "dueDate": "due_date",
             "contactId": "contact_id", "discountAmount": "discount_amount",
             "shippingAmount": "shipping_amount",
             "adjustmentAmount": "adjustment_amount"}
    out: Dict[str, Any] = {}
    for k, v in (params or {}).items():
        key = alias.get(k, k)
        if key in fp.DECLARED_FIELDS and v not in (None, "", []):
            out[key] = v
    return out


def _persist_financial_proposition(aid: str, action_type: str,
                                   params: Dict[str, Any]) -> bool:
    """Build and store the proposition. True when the row may be routed.

    Returns True unchanged for a non-financial action: kb.publish has no
    economic proposition, and requiring one would block every non-financial
    approval in the system.

    On PropositionBlocked the reasons are written to decision_reason and False
    is returned. The row stays pending and unrouted, and the database refuses
    to approve a financial action with no proposition -- so a proposal the
    system cannot state is never put in front of a human as though it could be.
    """
    from app.core import financial_proposition as fp
    if not _is_financial(action_type):
        return True
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            try:
                prop = fp.build(cur, aid, action_type,
                                _declared_from_params(params))
            except fp.PropositionBlocked as blocked:
                cur.execute(
                    """UPDATE action_approvals
                          SET decision_reason = %(r)s
                        WHERE approval_uuid = %(id)s::uuid AND status='pending'""",
                    {"r": "financial proposition not established: "
                          + "; ".join(blocked.reasons)[:900], "id": aid})
                conn.commit()
                logger.warning(f"[governance] {aid[:8]} financial proposition "
                               f"BLOCKED: {'; '.join(blocked.reasons)}")
                return False
            except ValueError as exc:
                # build() refuses a caller-authored derived field. That is a
                # programming error in the proposer, not a data condition, and
                # it must not be recorded as though the ORDER were at fault.
                conn.rollback()
                logger.error(f"[governance] {aid[:8]} proposition rejected: {exc}")
                return False
            phash = fp.proposition_hash(prop)
            cur.execute(
                """UPDATE action_approvals
                      SET proposition = %(p)s::jsonb,
                          proposition_hash = %(h)s,
                          proposition_order_id = %(oid)s::uuid,
                          proposition_currency = %(ccy)s,
                          proposition_total = %(tot)s,
                          amount = %(tot)s
                    WHERE approval_uuid = %(id)s::uuid AND status='pending'""",
                {"p": json.dumps(prop, default=str), "h": phash,
                 # The promoted scalars are INDEXES over the proposition, not a
                 # second authority: each is copied from it rather than
                 # recomputed, so they cannot disagree with what was hashed.
                 "oid": (prop.get("order_ids") or [None])[0],
                 "ccy": prop.get("currency"),
                 "tot": prop.get("total_amount"), "id": aid})
            if cur.rowcount != 1:
                conn.rollback()
                logger.error(f"[governance] {aid[:8]} proposition not stored: "
                             f"the row is no longer pending")
                return False
        conn.commit()
        return True
    finally:
        conn.close()


def _stored_proposition(ap: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The proposition on an approval row, or None. Tolerates jsonb arriving
    as text, which it does through some read paths."""
    p = ap.get("proposition")
    if isinstance(p, str):
        try:
            return json.loads(p)
        except Exception:                                          # noqa: BLE001
            return None
    return p if isinstance(p, dict) else None


def _proposition_rows(prop: Dict[str, Any]) -> List:
    """The 'what you are approving' rows for a financial action, read straight
    off the stored proposition.

    Every economically material field appears. A field omitted here would be
    one the executive authenticates without seeing, which is the same defect as
    showing a value that was never approved -- in the other direction.
    """
    ccy = prop.get("currency") or ""
    money = lambda v: (f"{v} {ccy}".strip() if v not in (None, "") else "not stated")
    rows = [("Account", str(prop.get("account_id") or "")),
            ("Orders", ", ".join(prop.get("order_ids") or []) or "none"),
            ("Currency", ccy or "not stated"),
            ("Subtotal", money(prop.get("subtotal")))]
    if prop.get("subtotal_is_override"):
        # Named, never implied: an override replaces the derived subtotal
        # outright, and an executive must not have to infer that from a number.
        rows.append(("Subtotal basis",
                     f"DECLARED OVERRIDE of {prop.get('adjustment_amount')} "
                     f"-- not derived from the order lines"))
    else:
        rows.append(("Subtotal basis", "derived from the order lines"))
    rows += [("Tax jurisdiction", str(prop.get("tax_jurisdiction") or "not stated")),
             ("Tax treatment", str(prop.get("tax_treatment_basis") or "not stated")),
             ("Tax rate", str(prop.get("tax_rate") or "not stated")),
             ("Tax", money(prop.get("tax_amount"))),
             ("Discount", money(prop.get("discount_amount"))),
             ("Shipping", money(prop.get("shipping_amount"))),
             ("Total", money(prop.get("total_amount"))),
             ("Invoiceability", str(prop.get("invoiceability_basis") or "not stated")),
             ("Effective date", str(prop.get("effective_financial_date") or ""))]
    return rows


def _summary_rows(action_type: str, params: Optional[Dict[str, Any]],
                  proposition: Optional[Dict[str, Any]] = None):
    """The '(label, value)' rows describing WHAT an action does — the single
    source of truth shared by the email, the in-app notification, AND the
    governance queue UI. Never empty: falls back to an action description, then
    the goal it serves, then the action name."""
    p = params or {}

    # A FINANCIAL ACTION IS DESCRIBED BY ITS PROPOSITION, NOT BY `params`.
    # `params` is what the proposer supplied and is mutable while the row is
    # pending; the proposition is what was constructed from authoritative state
    # and is what the decision link signature binds. Rendering `params` meant
    # the executive could be shown one set of economics while authenticating
    # another. Non-financial actions keep the `params` rendering: they have no
    # proposition, and requiring one would leave them with no summary at all.
    if isinstance(proposition, dict):
        return _proposition_rows(proposition)

    def g(*keys, default=""):
        for k in keys:
            v = p.get(k)
            if v not in (None, "", []):
                return v
        return default

    at = (action_type or "").lower()
    rows: List = []
    if at == "kb.publish":
        rows = [("Title", str(g("title"))),
                ("Question", str(g("problem"))[:400]),
                ("Answer", str(g("answer"))[:600])]
        if p.get("keywords"):
            rows.append(("Keywords", ", ".join(map(str, p["keywords"]))[:200]))
    elif at == "email.send_payment_reminder":
        rows = [("To", str(g("to"))),
                ("Invoice", str(g("invoice_number", "invoice_id"))),
                ("Amount", str(g("amount"))),
                ("Days overdue", str(g("days_overdue")))]
    elif at == "campaign.winback":
        rows = [("Goal", str(g("goal")))]
        seg = g("segment")
        if seg:
            rows.append(("Segment", seg if isinstance(seg, str)
                         else json.dumps(seg, default=str)[:200]))
    elif at == "tuning.adjust":
        rows = [("Parameter", str(g("param"))), ("New value", str(g("value"))),
                ("Why", str(g("why", "reason")))]
    elif at == "contact.update_profile":
        rows = [("Contact", str(g("contact_id"))), ("Field", str(g("field"))),
                ("New value", str(g("new_value")))]
    elif at == "meeting.book":
        rows = [("With", f"{g('entity_type', 'lead')} "
                         f"{g('entity_id', 'lead_id', 'contact_id')}".strip()),
                ("When", str(g("start", "when", default="first available slot")))]
    elif at == "quote.generate":
        rows = [("Account", str(g("account_id"))),
                ("Line items", str(len(p.get("items") or [])))]
    elif at == "scoring.activate":
        rows = [("Model version", str(g("version")))]

    rows = [(k, v) for k, v in rows if v not in ("", "None")]
    # No specific fields (e.g. a planner-proposed batch action) → describe WHAT
    # the action does, then list any other visible params.
    if not rows:
        desc = _ACTION_DESC.get(at)
        if desc:
            rows.append(("Action", desc))
        for k, v in p.items():
            if k in _HIDE_PARAMS or str(k).startswith("_"):
                continue
            sv = json.dumps(v, default=str) if isinstance(v, (dict, list)) else str(v)
            rows.append((str(k).replace("_", " ").capitalize(), sv[:200]))
    # Planner-proposed actions carry the goal they serve — real approver context.
    goal = p.get("plan_goal")
    if goal:
        rows.append(("Proposed to accomplish", str(goal)[:200]))
    rows = [(k, v) for k, v in rows if v not in ("", "None")]
    if not rows:                    # never empty — at least name the action
        rows = [("Action", _ACTION_DESC.get(at, action_type))]
    return rows


def _action_summary(action_type: str, params: Optional[Dict[str, Any]],
                    proposition: Optional[Dict[str, Any]] = None):
    """Render the summary rows as a 'what you are approving' block (html, text)
    for the email + in-app notification. Never empty (see _summary_rows)."""
    from html import escape as _esc
    rows = _summary_rows(action_type, params, proposition)
    html = ('<div style="background:#f6f8fb;border:1px solid #e1e6ef;border-radius:6px;'
            'padding:10px 14px;margin:12px 0;font-size:13px;">'
            '<div style="font-weight:700;color:#15233f;margin-bottom:6px;">'
            'What you are approving</div>'
            + "".join(f'<div style="margin:3px 0;"><b>{_esc(str(k))}:</b> '
                      f'{_esc(str(v))}</div>' for k, v in rows) + '</div>')
    text = "What you are approving:\n" + "".join(f"  - {k}: {v}\n" for k, v in rows)
    return html, text


def _build_approval_email(action_type: str, params: Optional[Dict[str, Any]],
                          amount: float, label: str, approval_uuid: str,
                          critique: Optional[Dict[str, Any]],
                          links: Optional[Dict[str, str]] = None,
                          proposition: Optional[Dict[str, Any]] = None):
    """Compose the routed-approval email (subject, html, text) — shared by the
    initial routing AND re-notification, so both carry the same rich 'what you
    are approving' context, critic opinion, and one-click decision links.

    `links` is now passed IN rather than minted here. Minting binds a token to
    a named executive and rotates the row's issuance, which is a decision about
    WHO is being written to — not something a function whose job is to format
    HTML should be making on the caller's behalf. A caller with no recipient
    gets an email with no links and a pointer to the console, which is the
    correct degradation: no link at all beats a link that decides as nobody."""
    links = links or {}
    summ_html, summ_text = _action_summary(action_type, params, proposition)
    findings = [f for f in (critique or {}).get("findings", [])
                if f.get("verdict") in ("fail", "warn")][:4]
    critic_html = critic_text = ""
    if critique:
        col = {"endorse": "#1e7c45", "caution": "#a8720a",
               "object": "#a33a3a"}.get(critique.get("stance"), "#26304a")
        items = "".join(f'<li style="margin:2px 0;">{f["note"]}</li>' for f in findings)
        critic_html = (
            f'<div style="border-left:4px solid {col};background:#f6f8fb;'
            f'padding:10px 14px;margin:14px 0;font-size:13px;">'
            f'<b style="color:{col};">{_critic_line(critique)}</b>'
            + (f'<ul style="margin:6px 0 0 18px;padding:0;">{items}</ul>' if items else "")
            + '</div>')
        critic_text = ("\n" + _critic_line(critique) + "\n"
                       + "".join(f"  - {f['note']}\n" for f in findings))
    amt = f" (${amount:,.0f})" if amount else ""
    subject = f"Approval needed: {action_type}{amt}"
    body_html = (f"<p>A proposed action requires your decision "
                 f"(within your authority as {label}).</p>"
                 f"<p><b>{action_type}</b>{amt}"
                 f"<br>Approval ID: {approval_uuid}</p>"
                 + summ_html + critic_html +
                 (f'<p style="margin:18px 0;">'
                 f'<a href="{links["approve"]}" style="background:#1e7c45;'
                 f'color:#fff;padding:10px 22px;border-radius:6px;'
                 f'text-decoration:none;font-weight:700;">✓ Approve</a>&nbsp;&nbsp;'
                 f'<a href="{links["reject"]}" style="background:#a33a3a;'
                 f'color:#fff;padding:10px 22px;border-radius:6px;'
                 f'text-decoration:none;font-weight:700;">✕ Reject</a></p>'
                 f'<p style="color:#7b8497;font-size:12px;">These links open a '
                 f'confirmation page and decide as <b>you</b> — they are issued '
                 f'to your name, they expire, and a reminder replaces them. Or '
                 f'review the full context in the governance queue.</p>'
                  if links else
                  '<p style="color:#7b8497;font-size:12px;">Decide in the '
                  'governance queue, signed in as yourself.</p>'))
    body_text = (f"Approval needed: {action_type}{amt}\n"
                 f"Approval ID: {approval_uuid}\nAssigned to: {label}\n"
                 + (f"\n{summ_text}" if summ_text else "") + critic_text
                 + (f"\nApprove: {links['approve']}\nReject:  {links['reject']}\n"
                    if links else "\nDecide in the governance queue.\n"))
    return subject, body_html, body_text


def _deliver_approval_chat(chosen: Dict[str, Any], channel: str, approval_uuid: str,
                           action_type: str, amount: float, summ_text: str,
                           label: str) -> Dict[str, Any]:
    """Deliver an approval to an executive over their preferred chat channel
    (Slack/Teams) via the Unified Comms transports — the Executive-Intelligence →
    comms bridge. Best-effort: falls back to the in-app notification (already
    created) when the executive has no linked handle or the channel isn't
    configured, so an approval is never lost."""
    from app.core import approver_phones
    emp = chosen.get("employee_uuid")
    handle = None
    if emp:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT handle FROM channel_identities "
                            "WHERE party_type='employee' AND party_id=%s::uuid "
                            "AND channel=%s LIMIT 1", (emp, channel))
                r = cur.fetchone()
                handle = r[0] if r else None
        except Exception:
            conn.rollback()
        finally:
            conn.close()
    if not handle:
        logger.info(f"[governance] {label} prefers {channel} but has no linked "
                    f"{channel} handle — delivered in-app instead")
        return {"delivered": False, "reason": f"no {channel} handle (in-app fallback)"}
    # The chat card decides through /slack/interactive, which establishes the
    # deciding identity from the SLACK USER ID and not from the token — so this
    # path never needed a bearer link and does not mint one. The link-bearing
    # fallback text is now a pointer to the console rather than a live URL: an
    # approve link pasted into a channel is readable by everyone in it, which
    # is the same exposure the BCC archive had.
    amt = f" (${amount:,.0f})" if amount else ""
    text = (f"🛡️ Approval needed: {action_type}{amt}\n"
            + (summ_text + "\n" if summ_text else "")
            + "Decide with the buttons above, or in the governance queue.")
    from app.core import transports
    if channel == "slack":
        # Native in-thread Approve/Reject buttons (#6). The button values carry the
        # SAME HMAC (approval, action) token as the one-click email links, so the
        # /slack/interactive endpoint verifies the decision is untampered. The
        # link-bearing `text` is the fallback where blocks can't render.
        _, blocks = transports.approval_blocks(
            approval_uuid, action_type, amount, summ_text,
            decision_token(approval_uuid, "approve"),
            decision_token(approval_uuid, "reject"),
            approve_on_page=approver_phones.current()["state"] != "absent")
        res = transports._slack_post_blocks(handle, text, blocks)
    else:                                    # teams — connector-gated (drafted)
        res = {"sent": False, "reason": "teams connector not configured (drafted)"}
    logger.info(f"[governance] approval → {label} via {channel}: {res}")
    return {"delivered": bool(res.get("sent")), "channel": channel, "result": res}


def _record_cap_refusal(action_type: str, cap: int, pol: Dict[str, Any],
                        owner: Dict[str, Any]) -> None:
    """Make a capped candidate VISIBLE. One work item per class per day, owned
    by the approver — so "the KB miner has stopped proposing" is never something
    a person has to infer from an absence."""
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).date().isoformat()
    logger.info(f"[governance] {action_type} refused: daily cap {cap} reached "
                f"for {pol.get('approver_role')} on {day}")
    try:
        from app.core import governance_alerts
        governance_alerts.open_alert(
            "sampled_review",       # a review obligation, not a failure
            f"{action_type} hit its daily cap of {cap} — further candidates are "
            f"deferred to tomorrow",
            rule=None, severity="low", source="governance",
            affected_type="policy", affected_id=action_type,
            detail={"action_type": action_type, "daily_cap": cap, "date": day,
                    "approver_role": pol.get("approver_role"),
                    "meaning": "the producer had more to propose than this class "
                               "is allowed to ask of one executive in a day; "
                               "nothing was lost, and nothing was published"},
            owner_role=pol.get("approver_role"),
            dedupe_key=f"proposal_cap:{action_type}:{day}")
    except Exception as exc:                                       # noqa: BLE001
        logger.warning(f"[governance] cap alert not opened for {action_type}: {exc}")


def route_approval(approval_uuid: str, action_type: str,
                   params: Dict[str, Any],
                   critique: Optional[Dict[str, Any]] = None
                   ) -> Optional[Dict[str, Any]]:
    """Assign the approval to an executive: prefer the role that owns this kind
    of action, then the SMALLEST sufficient approval_authority_limit (delegate
    down, escalate only when the amount demands it; NULL limit = unlimited).
    Records the assignment, emits an approval.routed audit event, notifies the
    executive (in_app when they map to an employee; email when GOV_ROUTE_EMAIL).
    When a critic critique is supplied, it rides along in the notification,
    the audit event, and the one-click decision email."""
    amount = _amount_from(params)
    # The approver is POLICY DATA (governance_action_policies.approver_role),
    # restricted to the five authorities. The keyword affinity table survives
    # only as the fallback for an action type nobody has declared yet — and
    # even then it is clamped to an admissible role.
    from app.core import governance_policy as gp
    _pol = gp.policy_for(action_type)
    role = (_pol.get("approver_role") if _pol.get("source") == "db"
            else _affinity_role(action_type))
    if role not in gp.AUTHORITY_ROLES:
        role = gp.ESCALATION_ROLE
    _, summ_text = _action_summary(action_type, params)

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT executive_id::text, role_code, full_name, email,
                          approval_authority_limit, auto_email_enabled,
                          employee_uuid::text, preferred_channel
                   FROM executives WHERE is_active""")
            execs = [dict(zip([d[0] for d in cur.description], r))
                     for r in cur.fetchall()]
            if not execs:
                return None

            def limit_of(e):
                lim = e["approval_authority_limit"]
                return float(lim) if lim is not None else float("inf")

            candidates = [e for e in execs if limit_of(e) >= amount] or \
                [max(execs, key=limit_of)]   # nobody sufficient → highest authority
            # role match first; then smallest sufficient limit; then stable order
            chosen = sorted(candidates,
                            key=lambda e: (e["role_code"] != role,
                                           limit_of(e), e["role_code"]))[0]
            label = f"{chosen['role_code']} {chosen['full_name']}"

            # Executive Intelligence → Unified Comms: deliver the way THIS
            # executive's profile prefers. 'all' (default) = email + in-app;
            # a single channel narrows it; slack/teams route over the comms
            # transports with in-app kept as a reliable safety net.
            pref = (chosen.get("preferred_channel") or "all").strip().lower()
            want_inapp = pref in ("all", "in_app", "both", "")
            want_email = pref in ("all", "email", "both", "")
            want_chat = pref in ("slack", "teams")
            if want_chat:
                want_inapp = True

            cur.execute(
                """UPDATE action_approvals
                   -- THE PROPOSITION WINS. `amount` here is _amount_from(params),
                   -- a caller-derived figure; proposition_total is copied from
                   -- the proposition that was built from authoritative state and
                   -- hashed. Overwriting it would leave the promoted index
                   -- disagreeing with the statement the executive authenticates,
                   -- which is a false index rather than a harmless duplicate.
                   SET amount = COALESCE(proposition_total, %s),
                       assigned_executive_id=%s::uuid, assigned_to=%s
                   WHERE approval_uuid=%s::uuid""",
                (amount, chosen["executive_id"], label, approval_uuid))

            cur.execute(
                "SELECT emit_event(%s,%s,%s,%s,%s,%s)",
                ("approval.routed", "approval", approval_uuid,
                 json.dumps({"context": {"action_type": action_type,
                                         "amount": amount, "assigned_to": label,
                                         "affinity_role": role,
                                         "critic_stance": (critique or {}).get("stance")}}),
                 None, "governance"))
            event_uuid = cur.fetchone()[0]

            # Prefer the executive's linked employee; else resolve an owner by
            # the executive's email so the in-app notification still reaches them
            # when they're a CRM user under a different id (self-healing).
            emp_uuid = chosen.get("employee_uuid")
            if not emp_uuid and chosen.get("email"):
                cur.execute("SELECT owner_id::text FROM owners "
                            "WHERE lower(email)=lower(%s) AND COALESCE(is_active,true) "
                            "LIMIT 1", (chosen["email"],))
                _o = cur.fetchone()
                emp_uuid = _o[0] if _o else None
            if want_inapp and emp_uuid:
                critic_note = _critic_line(critique)
                cur.execute(
                    """INSERT INTO notifications
                         (employee_uuid, event_uuid, channel, status, title, body, metadata)
                       VALUES (%s::uuid, %s, 'in_app', 'pending', %s, %s, %s)""",
                    (emp_uuid, event_uuid,
                     f"🛡️ Approval needed: {action_type}" +
                     (f" (${amount:,.0f})" if amount else ""),
                     f"Proposed action awaits your decision. Review in the "
                     f"governance queue (approval {approval_uuid[:8]})."
                     + (f"\n\n{summ_text}" if summ_text else "")
                     + (f"\n{critic_note}" if critic_note else ""),
                     json.dumps({"kind": "approval_routed",
                                 "approval_uuid": approval_uuid,
                                 "critic_stance": (critique or {}).get("stance")})))
        conn.commit()
    finally:
        conn.close()

    # ── Staff-email Stage 2: SHADOW OBSERVATION ─────────────────────────────
    # An assigned approval is the archetypal Tier 1 interrupt: a named person
    # must click Approve or Reject, and nothing else makes that happen. This
    # records what the new rules WOULD decide; the existing email below is
    # unchanged either way.
    #
    # ORDER MATTERS HERE, AND GETTING IT WRONG WAS SILENT. This block first sat
    # AFTER the email. By the time it ran, Stage 3 had already claimed the
    # ledger key, so decide() correctly answered "already in the ledger in a
    # terminal state" — and every approval observed as `already_handled`
    # instead of as the decision actually taken. The Stage 2 evidence for
    # approvals was quietly worthless, and no test failed; it was caught by
    # reading one live counter row.
    #
    # Passes executive_id rather than a name: this is the one path in the
    # codebase that already carries a properly typed identity, with no
    # free-text assignee to discard.
    try:
        from app.core import staff_email
        staff_email.observe(kind="approval", tier=staff_email.TIER_INTERRUPT,
                            ref=approval_uuid,
                            executive_id=chosen["executive_id"])
    except Exception as exc:                                   # noqa: BLE001
        logger.debug(f"[governance] staff-email observation skipped: {exc}")

    if want_email and GOV_ROUTE_EMAIL and chosen.get("auto_email_enabled") \
            and chosen.get("email"):
        try:
            from app.agents.email.smtp_imap import send_email, NO_BCC
            # Mint this issuance FOR THE EXECUTIVE BEING WRITTEN TO. Rotates
            # the row's nonce, so any earlier link — including the copy in the
            # BCC archive — is dead from this moment.
            _mint = mint_decision_links(approval_uuid, [chosen])
            subject, body_html, body_text = _build_approval_email(
                action_type, params, amount, label, approval_uuid, critique,
                links=_mint.get(str(chosen["executive_id"])),
                proposition=_stored_proposition(_row(approval_uuid) or {}))

            # ── Staff-email Stage 3 ────────────────────────────────────────
            # The recipient, the template and the send are unchanged. The
            # ledger row around them is what is new: this approval email now
            # carries an idempotency key and a recorded provider outcome
            # instead of a bare call whose result was discarded.
            #
            # FAIL-OPEN ON BOOKKEEPING. If the ledger table is absent — as it
            # is anywhere the migration has not been applied yet — the approval
            # still goes out. No executive may miss a decision because our
            # audit table was missing.
            #
            # renotify_pending() is DELIBERATELY not wired: that is a human
            # explicitly asking to re-send with a better template, the one case
            # where suppressing a duplicate would be the wrong answer.
            claim_info = {"proceed": True, "recorded": False, "email_id": None}
            try:
                from app.core import staff_email
                claim_info = staff_email.begin_send(
                    kind="approval", tier=staff_email.TIER_INTERRUPT,
                    ref=approval_uuid,
                    recipient_email=chosen["email"],
                    recipient_kind="executive",
                    recipient_owner_id=emp_uuid,
                    subject=subject,
                    subject_ref_type="approval",
                    subject_ref_id=approval_uuid,
                    decision_reason=f"routed to {label}")
            except Exception as exc:                          # noqa: BLE001
                logger.debug(f"[governance] staff-email claim skipped: {exc}")

            if not claim_info.get("proceed"):
                logger.info(f"[governance] approval {approval_uuid[:8]} email "
                            f"not sent: {claim_info.get('why')}")
            else:
                # NO_BCC: this message carries a live decision link, so it
                # goes to the executive and NOWHERE ELSE. The default archive
                # is a mailbox several people can read.
                res = send_email(to=chosen["email"], subject=subject,
                                 body_html=body_html, body_text=body_text,
                                 bcc=NO_BCC)
                # internal/administrative — transactional, not commercial
                try:
                    from app.core import staff_email
                    staff_email.finish_send(claim_info.get("email_id"), res)
                except Exception as exc:                      # noqa: BLE001
                    logger.debug(f"[governance] staff-email outcome "
                                 f"skipped: {exc}")
        except Exception as exc:
            logger.warning(f"[governance] route email failed: {exc}")

    if want_chat:
        try:
            _deliver_approval_chat(chosen, pref, approval_uuid, action_type,
                                   amount, summ_text, label)
        except Exception as exc:
            logger.warning(f"[governance] chat delivery failed: {exc}")

    logger.info(f"[governance] routed {approval_uuid[:8]} → {label} "
                f"(amount=${amount:,.0f}, affinity={role}, channel={pref})")
    return {"assigned_to": label, "amount": amount,
            "executive_id": chosen["executive_id"]}


def renotify_pending(to: Optional[str] = None, limit: int = 20,
                     action_type: Optional[str] = None) -> Dict[str, Any]:
    """Re-send the routed-approval email for PENDING approvals using the CURRENT
    (richer 'what you are approving') template — so items proposed before the
    template improved get an informative email. `to` overrides the recipient (for
    testing); otherwise each goes to its assigned executive. Read-only: re-sends
    email only, never touches the approval or executes anything."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT a.approval_uuid::text AS approval_uuid,
                          a.action_type AS action_type, a.params AS params,
                          COALESCE(a.amount, 0) AS amount,
                          a.assigned_to AS assigned_to, a.critique AS critique,
                          e.email AS exec_email
                   FROM action_approvals a
                   LEFT JOIN executives e ON e.executive_id = a.assigned_executive_id
                   WHERE a.status='pending'
                     AND (%(at)s IS NULL OR a.action_type = %(at)s)
                   ORDER BY a.created_at DESC LIMIT %(lim)s""",
                {"at": action_type, "lim": int(limit)})
            rows = [dict(zip([d[0] for d in cur.description], r))
                    for r in cur.fetchall()]
    finally:
        conn.close()

    from app.agents.email.smtp_imap import send_email, NO_BCC
    from app.core import governance_policy as gp
    sent, skipped = [], []
    for r in rows:
        dest = to or r.get("exec_email")
        if not dest:
            skipped.append({"approval_uuid": r["approval_uuid"], "reason": "no recipient"})
            continue
        try:
            # A re-notification is a NEW issuance, not a repeat of the old
            # one: minting here is what stops renotify() from re-posting a
            # token that has been sitting in a mailbox since the first send.
            # `to=` may override the destination for testing, and an override
            # deliberately gets NO link — a link minted for one executive and
            # mailed to another is exactly the confusion being removed.
            _ex = (gp.executive_for_identifier(r.get("exec_email"))
                   if r.get("exec_email") else None)
            _mint = (mint_decision_links(r["approval_uuid"], [_ex])
                     if _ex and not to else {})
            subject, body_html, body_text = _build_approval_email(
                r["action_type"], r["params"], float(r.get("amount") or 0),
                r.get("assigned_to") or "the approver", r["approval_uuid"],
                r.get("critique"),
                links=_mint.get(str(_ex["executive_id"])) if _ex and _mint else None,
                proposition=_stored_proposition(r))
            res = send_email(to=dest, subject=subject,
                             body_html=body_html, body_text=body_text,
                             bcc=NO_BCC)
            ok = bool((res or {}).get("success", True))
            (sent if ok else skipped).append(
                {"approval_uuid": r["approval_uuid"], "action_type": r["action_type"],
                 "to": dest, "ok": ok})
        except Exception as exc:
            skipped.append({"approval_uuid": r["approval_uuid"], "error": str(exc)[:150]})
    logger.info(f"[governance] renotify — sent {len(sent)}, skipped {len(skipped)}")
    return {"pending_matched": len(rows), "sent": sent, "skipped": skipped,
            "recipient_override": to}


def _row(approval_uuid: str, shown: bool = False) -> Optional[Dict[str, Any]]:
    """`shown` adds the content digest, read in the same statement."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT approval_uuid, action_type, proposed_by, entity_type,
                          entity_id, params, confidence, severity, status,
                          created_at, expires_at, result, executed_at,
                          decided_by, decided_at, decision_reason,
                          authority_role, accountable_owner_id::text AS accountable_owner_id,
                          accountable_owner, ownership_exception, decision_mode,
                          policy_version, sla_hours, due_at, breached_at,
                          escalated_at, escalation_status, executing_at,
                          execution_token, verification, decided_via, assigned_to,
                          amount, critique, decided_actor,
                          assigned_executive_id::text AS assigned_executive_id,
                          decision_link_nonce, decision_link_issued_at,
                          decision_link_recipients,
                          -- THE ECONOMIC PROPOSITION. Omitting these was a
                          -- silent, total failure rather than a partial one:
                          -- every consumer reads the row through this function,
                          -- so the execution gate saw no proposition and
                          -- refused EVERY financial approval, the decision link
                          -- signed the empty string instead of the stored hash,
                          -- and the approval summary fell back to caller params.
                          -- The unit tests could not see it because they build
                          -- row dicts directly and never come through here.
                          proposition, proposition_hash""" + (_SHOWN if shown else "") + """
                   FROM action_approvals a WHERE approval_uuid=%s::uuid""",
                (approval_uuid,))
            r = cur.fetchone()
            if not r:
                return None
            d = dict(zip([c[0] for c in cur.description], r))
            d["approval_uuid"] = str(d["approval_uuid"])
            d["entity_id"] = str(d["entity_id"]) if d["entity_id"] else None
            d["confidence"] = float(d["confidence"]) if d["confidence"] is not None else None
            d["amount"] = float(d["amount"]) if d.get("amount") is not None else None
            for k in ("created_at", "expires_at", "decided_at", "due_at", "breached_at",
                      "escalated_at", "executing_at", "executed_at"):
                d[k] = d[k].isoformat() if d.get(k) else None
            return d
    finally:
        conn.close()


def pending(authority: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every proposal still awaiting a decision, breached ones FIRST.

    No `expires_at` filter any more: a proposal past its deadline is breached
    and escalated, and it must be the most visible thing in the queue rather
    than the one thing hidden from it. `authority` narrows to one role's
    desk; the CEO additionally sees everything escalated to them."""
    from app.core import approver_phones
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            phones = approver_phones.status(cur)
            shown = phones["state"] in approver_phones.ASKS
            try:
                cur.execute(
                    """SELECT approval_uuid, action_type, proposed_by, entity_type,
                              entity_id, params, confidence, severity, created_at,
                              expires_at, amount, assigned_to, critique,
                              authority_role, accountable_owner, ownership_exception,
                              decision_mode, policy_version, sla_hours, due_at,
                              breached_at, escalated_at, escalation_status,
                              EXTRACT(EPOCH FROM (due_at - now()))/3600.0 AS hours_left"""
                    + (_SHOWN + ", proposition, proposition_hash" if shown else "") + """
                       FROM action_approvals a
                       WHERE status='pending'
                         AND (%(auth)s IS NULL OR authority_role=%(auth)s
                              OR (%(auth)s='CEO' AND escalation_status='escalated'))
                       ORDER BY (escalation_status <> 'none') DESC, due_at NULLS LAST, created_at""",
                    {"auth": (authority or "").upper() or None})
            except Exception:
                conn.rollback()   # activation migration not applied yet
                cur.execute(
                    """SELECT approval_uuid, action_type, proposed_by, entity_type,
                              entity_id, params, confidence, severity, created_at,
                              expires_at
                       FROM action_approvals
                       WHERE status='pending'
                       ORDER BY created_at""")
            cols = [c[0] for c in cur.description]
            out = []
            for r in cur.fetchall():
                d = dict(zip(cols, r))
                d["approval_uuid"] = str(d["approval_uuid"])
                d["entity_id"] = str(d["entity_id"]) if d["entity_id"] else None
                d["confidence"] = float(d["confidence"]) if d["confidence"] is not None else None
                if d.get("amount") is not None:
                    d["amount"] = float(d["amount"])
                if d.get("hours_left") is not None:
                    d["hours_left"] = round(float(d["hours_left"]), 1)
                for k in ("created_at", "expires_at", "due_at", "breached_at", "escalated_at"):
                    if k in d:
                        d[k] = d[k].isoformat() if d[k] else None
                # 'What you are approving' — same rows the email/notification use.
                d["summary"] = [{"label": k, "value": v} for k, v in
                                _summary_rows(d.get("action_type"), d.get("params"), d.get("proposition"))]
                if phones["state"] != "absent":
                    d["needs_code"] = True
                    d["suspended"] = phones["state"] == "suspended"
                if d.get("content_digest"):
                    d["content"] = _full_content(d)
                d["reversible"] = False          # see undo()
                out.append(d)
            return out
    finally:
        conn.close()


def history(limit: int = 30) -> List[Dict[str, Any]]:
    """Recent decided/expired proposals — the audit trail for the admin UI."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """SELECT approval_uuid, action_type, proposed_by, entity_type,
                              entity_id, confidence, severity, status, decided_by,
                              decided_at, decision_reason, result, created_at,
                              assigned_to, authority_role, accountable_owner,
                              decided_via, verification, breached_at, escalated_at
                       FROM action_approvals
                       WHERE status <> 'pending'
                       ORDER BY COALESCE(decided_at, created_at) DESC
                       LIMIT %s""", (int(limit),))
            except Exception:
                conn.rollback()   # activation migration not applied yet
                cur.execute(
                    """SELECT approval_uuid, action_type, proposed_by, entity_type,
                              entity_id, confidence, severity, status, decided_by,
                              decided_at, decision_reason, result, created_at
                       FROM action_approvals
                       WHERE status <> 'pending'
                       ORDER BY COALESCE(decided_at, created_at) DESC
                       LIMIT %s""", (int(limit),))
            cols = [c[0] for c in cur.description]
            out = []
            for r in cur.fetchall():
                d = dict(zip(cols, r))
                d["approval_uuid"] = str(d["approval_uuid"])
                d["entity_id"] = str(d["entity_id"]) if d["entity_id"] else None
                d["confidence"] = float(d["confidence"]) if d["confidence"] is not None else None
                for k in ("created_at", "decided_at", "breached_at", "escalated_at"):
                    if k in d:
                        d[k] = d[k].isoformat() if d[k] else None
                out.append(d)
            return out
    finally:
        conn.close()


def principal_for_decider(decided_by: Optional[str]) -> "Any":
    """The approving authority, WITH ITS CATEGORY TOLD TRUTHFULLY.

    THE DEFECT THIS REPLACES. The first version asserted
    `Principal(kind="user", id=decided_by)` on the reasoning that "the approver
    is the authority". The authority part is right; the `user` part is false
    most of the time. Measured across 118 approvals:

        policy:web_order_cancel     46   a POLICY decided it, not a person
        system                      36   the expiry sweep
        email-link                  13   a CHANNEL — one-click, HMAC-authorised
        admin@conscestra.local      12   an actual identity
        policy:voice_order_cancel    3
        ui-test@local                1

    Only 12 of 111 decided approvals name a human. Stamping `user:` on the other
    99 puts a false category into the one column that exists to answer "who
    initiated this" — and by this codebase's own doctrine a FALSE record is
    worse than an absent one, which is what the field was before.

    `decided_by` is caller-supplied (`_Decision.decided_by`, default "human")
    on an admin-gated endpoint, or the literal "email-link" on the HMAC path.
    So AUTHORIZATION is genuine either way — a gate always precedes execution —
    but the VALUE is not an authenticated identity, and the kind must not claim
    it is. Shape is the only honest signal available.
    """
    from app.core.a2a import Principal
    d = (decided_by or "").strip()
    if not d:
        return Principal.service("governance")
    if d.startswith("policy:"):
        # An auto-decision by a named policy. Not a person, and recording it as
        # one would hide that no human looked.
        # The kind already carries "policy"; keeping the prefix in the id too
        # renders as `policy:policy:web_order_cancel`.
        return Principal(kind="policy", id=d.split(":", 1)[1] or d,
                         display=d, role="auto-approver")
    if d == "system":
        return Principal.service("governance-expiry")
    if d == "email-link":
        # Authorised by possession of an HMAC token mailed to the assigned
        # executive. A real authorisation, an unknown person: the token proves
        # the mailbox was reached, not who clicked.
        return Principal(kind="token", id="email-link",
                         display="one-click approval link", role="approver")
    return Principal(kind="user", id=d, display=d, role="approver")


def _with_approval_ref(ap: Dict[str, Any],
                       params: Dict[str, Any]) -> Dict[str, Any]:
    """Tell a capability WHICH approval authorised it, when it declares that it
    wants to know.

    Most capabilities must not care: the approval is bookkeeping, and passing it
    to everything would put a governance concern into every handler. But a
    capability whose whole job is to change governance has to record the
    decision that permitted it -- governance_policy_changes has a CHECK that a
    widening record names its approval -- and it cannot invent that reference.

    Opt-in through params_schema, so the contract stays readable: a capability
    that declares `approval_uuid` as an optional parameter is asking for it, and
    validate_params will therefore accept it. Nothing else receives it."""
    try:
        from app.core.a2a import CAPABILITIES
        cap = CAPABILITIES.get(ap["action_type"])
        schema = getattr(cap, "params_schema", None) if cap else None
        if schema and "approval_uuid" in (schema[1] or ()):
            return {**params, "approval_uuid": str(ap["approval_uuid"])}
    except Exception as exc:                                    # noqa: BLE001
        logger.debug(f"[governance] approval-ref injection skipped: {exc}")
    return params


def _classification_verifier(cur, stored, stored_hash):
    """Imported lazily, as the economic verifier is, so importing governance
    never pulls a proposition module in before it is needed."""
    from app.core import classification_proposition as cp
    return cp.rebuild_and_compare(cur, stored, stored_hash)


# PROPOSITION KINDS THIS BUILD CAN VERIFY. A kind absent from this map is
# REFUSED, so adding one is an explicit act and a rollback to an earlier build
# cannot silently widen what passes -- it narrows it, which is the safe
# direction. A module-level literal with no environment or database input, so
# every worker builds an identical map.
_PROPOSITION_KINDS = {
    "classification.v1": _classification_verifier,
}


def _verify_proposition_unchanged(ap: Dict[str, Any]) -> Dict[str, Any]:
    """{ok, reason}. Is the approved proposition still true right now?

    Non-financial actions have no proposition and pass unchanged: kb.publish
    has no economic statement to diverge from.

    A financial action with no stored proposition is REFUSED rather than
    waved through. That combination should be impossible -- the database
    refuses such an approval -- so reaching it means a control failed, and the
    permissive reading of a failed control is how this class of defect survives.

    A financial action MAY carry a proposition of a declared non-economic KIND.
    The marker lives inside that kind's own closed field set, so a proposition
    cannot claim a kind without satisfying it, and cannot carry the marker
    without being hashed under it. A proposition declaring NO kind takes the
    economic path -- which is every proposition in existence today, because
    `financial_proposition.canonical()` refuses undeclared fields and therefore
    cannot carry the marker at all. An UNRECOGNISED kind is REFUSED rather than
    passed, for the reason stated above: an unverifiable authorisation is not a
    verified one.
    """
    from app.core import financial_proposition as fp
    action_type = ap.get("action_type") or ""
    if not _is_financial(action_type):
        return {"ok": True, "reason": "not a financial action"}
    stored = _stored_proposition(ap)
    stored_hash = ap.get("proposition_hash")
    if not stored or not stored_hash:
        return {"ok": False,
                "reason": "this financial approval carries no economic "
                          "proposition; there is nothing to verify the "
                          "execution against"}
    kind = stored.get("proposition_kind")
    if kind is not None:
        verifier = _PROPOSITION_KINDS.get(str(kind))
        if verifier is None:
            return {"ok": False,
                    "reason": f"this approval declares proposition kind "
                              f"{kind!r}, which this build cannot verify; an "
                              f"unverifiable authorisation is refused"}
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                res = verifier(cur, stored, stored_hash)
        finally:
            # Read-only by construction, exactly as below: the kind verifiers
            # only SELECT, and the rollback makes that structural.
            conn.rollback()
            conn.close()
        return {"ok": bool(res.get("ok")), "reason": res.get("reason") or ""}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            res = fp.rebuild_and_compare(cur, stored, stored_hash)
    finally:
        # Read-only by construction: rebuild_and_compare only SELECTs, and the
        # rollback makes that structural rather than a promise.
        conn.rollback()
        conn.close()
    return {"ok": bool(res.get("ok")), "reason": res.get("reason") or ""}


async def _execute(ap: Dict[str, Any]) -> Dict[str, Any]:
    """Run an approved action by re-dispatching it through A2A (gate bypassed)."""
    from app.core.a2a import A2ARequest, EntityRef, dispatch
    params = ap.get("params") or {}
    # THE APPROVER IS THE AUTHORITY, and its CATEGORY is told truthfully —
    # see principal_for_decider. Not "governance", which is the mechanism, and
    # not the agent that proposed it, which was refused permission to act alone.
    #
    # Found by the write gate refusing this path outright: the first version of
    # that gate would have broken every approved execution, because
    # `govern_bypass=True` skips the CONFIDENCE gate and was silently assumed to
    # skip identity too. Bypassing "is the agent sure enough" must not bypass
    # "on whose authority".
    # THE APPROVED ACTION IS DISPATCHED WITH THE CAPABILITY'S OWN PARAMETERS,
    # not with the row's bookkeeping. `params` is what was STORED — it carries
    # the platform's own tagging (see _INTERNAL_PARAMS) — and `validate_params`
    # refuses any field the capability did not declare. Passing the row through
    # verbatim therefore made a capability reject its own approved execution:
    # three `campaign.winback` approvals sit un-executable today because the
    # planner tagged them with plan_goal/plan_correlation_id.
    #
    # The correlation id is read out FIRST (below) so the lineage survives the
    # strip, and the stored row is untouched — trace and supervisor both select
    # against the table, not against this dict.
    req = A2ARequest(
        intent=ap["action_type"], from_agent="governance",
        params=_with_approval_ref(ap, strip_internal(params)),
        principal=principal_for_decider(ap.get("decided_by")),
        entity=EntityRef(ap["entity_type"], ap["entity_id"]) if ap.get("entity_type") else None,
        confidence=1.0, govern_bypass=True,
        # reuse the originating play's lineage so the approved execution lands
        # in the same GET /trace/{cid} as the proposal that spawned it
        correlation_id=(params.get("_correlation_id")
                        or params.get("plan_correlation_id")))
    res = await dispatch(req)
    out = {"ok": res.ok, "output": res.output, "error": res.error}
    # Persist the structured result when it serializes — undo() needs it to
    # know WHAT was created (e.g. the campaign_uuid to cancel).
    try:
        json.dumps(res.data)
        out["data"] = res.data
    except (TypeError, ValueError):
        pass
    return out


# ============================================================================
# Decisions — authority-checked, atomic, verified
# ============================================================================
#
# docs/governance/activation_plan.md §7, §15. The previous approve() read the
# row, checked status in Python, and issued an unconditional UPDATE — twice,
# across three transactions. Two concurrent approvals of one row both passed the
# check and both executed; a crash between the second and third transaction
# left the row 'approved' forever. Now:
#
#   1. AUTHORITY.  decided_by must resolve to one of the five authorities
#      (D2: CEO, CRO, CFO, CTO, COO), and must be the row's authority_role, or
#      the CEO, or — when the row has been escalated — the escalation
#      authority. "human", "admin" and a Slack user id that links to no
#      executive are REFUSED, not recorded. Over HTTP the identity is not even
#      taken from the request body: `_bound_authority` uses the executive the
#      SESSION is signed in as (§26.7), so an administrator cannot decide on an
#      executive's behalf. The one-click email link is the single non-session
#      path, authorised by possession of the HMAC token mailed to that
#      executive's own mailbox, and it records decided_actor='email-link' so it
#      can never be read as a person at a keyboard.
#   2. ATOMIC CLAIM.  UPDATE ... WHERE status='pending' RETURNING moves the
#      row to 'executing' with a fresh execution_token. A second approver
#      finds 0 rows and is told the truth.
#   3. VERIFY.  After dispatch, _verify_execution asks whether the effect is
#      observable (dispatch audit row; capability-specific state where known)
#      and stores the answer. A function returning is not the same as the
#      business effect existing.
#   4. FINISH.  UPDATE ... WHERE execution_token=<ours> AND status='executing'.
#      A row left in 'executing' past EXECUTION_LEASE_MINUTES is STRANDED and
#      recovered by sla_sweep(): marked failed, alerted, never silently kept.

EXECUTION_LEASE_MINUTES = int(os.getenv("GOV_EXECUTION_LEASE_MINUTES", "15"))
DUE_SOON_HOURS = float(os.getenv("GOV_DUE_SOON_HOURS", "12"))
# How often an escalated, still-undecided approval is re-announced. An
# escalation stated once is one a busy person can miss; the only thing that
# stops these is a DECISION (approve / reject / delegate). See §8 of the plan.
REESCALATE_HOURS = float(os.getenv("GOV_REESCALATE_HOURS", "24"))


def _authority_check(ap: Dict[str, Any], decided_by: Optional[str],
                     via: str) -> Dict[str, Any]:
    """{ok, role, reason}. Who may decide THIS row."""
    from app.core import governance_policy as gp
    row_role = (ap.get("authority_role") or "").upper() or None
    # THERE IS NO LONGER AN email-link BRANCH HERE, and its absence is the fix.
    # It used to return ok=True on sight, deciding as whatever authority the row
    # named, because possession of the token was treated as the authorisation.
    # The token now carries an executive id, verify_decision_token resolves it
    # to a real, eligible executive, and that executive is passed to this
    # function exactly like a signed-in one — so a link mailed to the CFO cannot
    # decide a row assigned to the CRO, and a revoked executive's outstanding
    # links decide nothing.
    role = gp.decider_role(decided_by)
    if role is None and via == "chat":
        # Slack / Teams: the user id must link to an executive through the
        # identity spine. An unlinked id is not an authority.
        try:
            from app.core import identity
            ident = identity.resolve("slack", decided_by or "")
            email = (getattr(ident, "email", None) or (ident.get("email") if isinstance(ident, dict) else None))
            role = gp.decider_role(email) if email else None
        except Exception:                                      # noqa: BLE001
            role = None
    if role is None:
        return {"ok": False, "role": None,
                "reason": (f"'{decided_by}' is not an approval authority. Decisions are "
                           f"made by {', '.join(gp.AUTHORITY_ROLES)} — decide as one of "
                           f"them (executive email or role code).")}
    if row_role is None or role == row_role or role == gp.ESCALATION_ROLE:
        return {"ok": True, "role": role, "reason": "authority matches"}
    if (ap.get("escalation_status") == "escalated"
            and role == (gp.policy_for(ap["action_type"]).get("escalation_role") or gp.ESCALATION_ROLE)):
        return {"ok": True, "role": role, "reason": "escalation authority"}
    return {"ok": False, "role": role,
            "reason": f"this proposal is assigned to the {row_role}; a {role} may not "
                      f"decide it (the CEO may, or the {row_role} may delegate)."}


def _claim_execution(approval_uuid: str, decided_by: str, reason: Optional[str],
                     token: str, via: str, role: Optional[str],
                     actor: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Atomically move pending → executing. None when the row was not pending.

    `decided_by` is the AUTHORITY the decision is recorded against; `actor` is
    the authenticated identity that performed it. They differ only on the
    delegated and token paths, and both are kept — the plan's §16 rule that
    technical attribution and business accountability are separate columns."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE action_approvals
                      SET status='executing', decided_by=%(by)s, decided_at=now(),
                          decision_reason=COALESCE(%(r)s, decision_reason),
                          executing_at=now(), execution_token=%(tok)s,
                          decided_via=%(via)s, decided_actor=%(actor)s
                    WHERE approval_uuid=%(id)s::uuid AND status='pending'
                RETURNING approval_uuid::text, action_type""",
                {"by": decided_by, "r": reason, "tok": token, "via": via,
                 "id": approval_uuid, "actor": actor or decided_by})
            r = cur.fetchone()
        conn.commit()
        if r:
            # The row has left 'pending', so its outstanding decision link is
            # spent. verify_decision_token would refuse it anyway on the status
            # check; retiring the nonce means a stale link in a mailbox fails on
            # the FIRST check rather than the last, and stops the row carrying a
            # live-looking credential it no longer honours.
            clear_decision_links(approval_uuid)
        return {"approval_uuid": r[0], "action_type": r[1]} if r else None
    finally:
        conn.close()


# Refusals the database makes at the claim (sql/b3b_approval_integrity_boundary.sql).
# They are governance answers, not faults, so approve() reports them as such.
_CLAIM_REFUSALS = {
    "ck_b3b_owner_release_required": (
        "owner_release",
        "this action also needs a release by the database owner. It is still "
        "pending; approve it again once the owner has released it."),
    "ck_b3b_action_is_owner_run": (
        "owner_run",
        "this action is not executed from an approval: it is either switched off "
        "or made directly by the database owner. Nothing has changed; reject "
        "this request once the owner has dealt with it."),
    "ck_approval_proof_required": (
        "code_required",
        "approving needs the six-digit code from your authenticator app. Nothing "
        "has changed; enter the code in the governance queue or on the page your "
        "email link opens."),
}

# What fn_prove_approval answers when it does not accept a code.
_CODE_REFUSALS = {
    "wrong_code": "that code is not right. Enter the one your authenticator app shows now.",
    "used_code": "that code has already been used. Wait for your app to show the next one.",
    "locked": "five wrong codes in a row. Approving is locked for you for 15 minutes.",
    "disabled": "too many wrong codes in a row. The database owner must set up your "
                "authenticator app again.",
    "not_enrolled": "your authenticator app is not set up. Ask the database owner to set it "
                    "up with you.",
    "same_person": "you requested or released this action, so someone else must approve it.",
    "changed": "this request has changed since you opened it. Load it again and check it.",
    "not_pending": "this request is no longer waiting for a decision.",
    "needs_release": _CLAIM_REFUSALS["ck_b3b_owner_release_required"][1],
    "blocked": _CLAIM_REFUSALS["ck_b3b_action_is_owner_run"][1],
    "not_your_decision": "this request is not yours to decide, or may not be handed over.",
    "delegate_cannot_approve": "that executive cannot approve it: they have no working phone, or "
                               "they requested it.",
    "suspended": "approving is suspended, because the protection of approvals is incomplete. The "
                 "database owner has been told. Rejecting still works.",
}


def _prove(approval_uuid: str, email: str, digest: Optional[str], code: str) -> str:
    """Ask the database to check the code. It commits before the claim, so a wrong
    code is counted even though the approval does not happen."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT fn_prove_approval(%s::uuid, %s, %s, %s)",
                        (approval_uuid, email, digest, code))
            status = cur.fetchone()[0]
        conn.commit()
        return status
    finally:
        conn.close()


def _delegate_with_code(approval_uuid: str, email: str, to_role: str, digest: Optional[str],
                        reason: str, code: Optional[str]) -> str:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT fn_delegate_approval(%s::uuid, %s, %s, %s, %s, %s)",
                        (approval_uuid, email, to_role, digest, reason, code))
            said = cur.fetchone()[0]
        conn.commit()
        return said
    finally:
        conn.close()


def _claim_refusal(exc: Exception) -> Optional[Tuple[str, str]]:
    """(refusal code, message) when `exc` is one of those refusals, else None."""
    name = getattr(getattr(exc, "diag", None), "constraint_name", None)
    return _CLAIM_REFUSALS.get(name or "")


def _finish_execution(approval_uuid: str, token: str, status: str,
                      result: Dict[str, Any], verification: Dict[str, Any]) -> bool:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE action_approvals
                      SET status=%(s)s, result=%(res)s::jsonb, executed_at=now(),
                          verification=%(ver)s::jsonb
                    WHERE approval_uuid=%(id)s::uuid AND status='executing'
                      AND execution_token=%(tok)s""",
                {"s": status, "res": json.dumps(result, default=str),
                 "ver": json.dumps(verification, default=str),
                 "id": approval_uuid, "tok": token})
            n = cur.rowcount
        conn.commit()
        return n == 1
    finally:
        conn.close()


def _no_observable_effect(data: Any) -> bool:
    """True when a result reports counts and every one of them is zero.

    Deliberately conservative: it claims "nothing happened" only when the
    result is all zeros and carries nothing that looks like a created record.
    Anything ambiguous -- an identifier, a non-empty collection, a non-zero
    number, an empty payload -- returns False, because a verifier that guesses
    wrong in this direction raises a false alarm on legitimate work.
    """
    if not isinstance(data, dict) or not data:
        return False
    numbers: List[float] = []
    for v in data.values():
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            numbers.append(float(v))
        elif isinstance(v, str) and v.strip():
            return False          # an id, a message, anything substantive
        elif isinstance(v, (list, tuple, dict)) and len(v):
            return False          # records came back
    return bool(numbers) and all(n == 0 for n in numbers)


def _verify_execution(ap: Dict[str, Any], res: Dict[str, Any]) -> Dict[str, Any]:
    """Post-action verification: is the effect OBSERVABLE, not just returned?

    Generic check: the dispatch left an audit row with an accepted outcome.
    Specific checks: where the capability's effect is a row we can read, read
    it. Best-effort — a verifier that cannot run says so ('unverified'), which
    is distinct from 'verified false'."""
    checks: List[Dict[str, Any]] = []
    ok_all = True
    # A POLICY EXECUTION CANNOT SATISFY THE DISPATCH-AUDIT CHECK, AND SAYING SO
    # IS NOT THE SAME AS FAILING IT.
    #
    # The check below is calibrated to approve(): that path re-dispatches
    # through the public `dispatch()` entry with from_agent='governance', so the
    # trace row is written and carries that agent before verification runs.
    #
    # A policy execution satisfies neither half. The dispatch carries the real
    # caller -- measured: 1,620 order.cancel trace rows, every one from_agent
    # ='orders', none from 'governance' -- and the row is written by the public
    # entry AFTER dispatch() returns, which is after this function has run. The
    # check is therefore false for structural reasons on every policy execution,
    # for ever, whatever happened.
    #
    # Left as a false check it would fail every successful auto-execution, and
    # the alert on the other side of that verdict would fire on all of them. An
    # alert that fires on every success is the storm this function already warns
    # about further down, and the control gets switched off.
    #
    # 'unverified' is the state this function already has for a check that
    # cannot run, and it is the truthful one here. `decided_via` is read from
    # the claim rather than passed in, so no caller can select it.
    _is_policy = (ap.get("decided_via") == "policy")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if _is_policy:
                checks.append({
                    "check": "dispatch_audit_row", "ok": None,
                    "note": "unverified: a policy execution's trace row is "
                            "written by the calling agent after this "
                            "verification runs, and never names governance"})
            else:
                try:
                    cur.execute(
                        """SELECT outcome FROM a2a_dispatches
                            WHERE intent=%s AND from_agent='governance'
                              AND at > now() - interval '10 minutes'
                            ORDER BY at DESC LIMIT 1""", (ap["action_type"],))
                    r = cur.fetchone()
                    dispatched = bool(r and r[0] == "accepted")
                    checks.append({"check": "dispatch_audit_row", "ok": dispatched,
                                   "note": f"outcome={r[0] if r else 'none'}"})
                    ok_all &= dispatched
                except Exception as exc:                      # noqa: BLE001
                    conn.rollback()
                    checks.append({"check": "dispatch_audit_row", "ok": None,
                                   "note": f"unverified: {str(exc)[:80]}"})
            data = (res.get("data") or {}) if isinstance(res.get("data"), dict) else {}
            at = ap["action_type"]
            try:
                if at == "order.cancel" and (ap.get("params") or {}).get("order_id"):
                    cur.execute("SELECT status FROM orders WHERE order_id=%s::uuid",
                                (ap["params"]["order_id"],))
                    row = cur.fetchone()
                    good = bool(row and str(row[0]).lower() == "cancelled")
                    checks.append({"check": "orders.status=cancelled", "ok": good,
                                   "note": f"status={row[0] if row else 'missing'}"})
                    ok_all &= good
                elif at == "kb.publish" and data.get("article_uuid"):
                    cur.execute("SELECT status FROM knowledge_articles WHERE article_uuid=%s::uuid",
                                (data["article_uuid"],))
                    row = cur.fetchone()
                    good = bool(row and row[0] == "active")
                    checks.append({"check": "knowledge_articles.active", "ok": good,
                                   "note": f"status={row[0] if row else 'missing'}"})
                    ok_all &= good
                elif at == "campaign.winback" and data.get("campaign_uuid"):
                    cur.execute("SELECT 1 FROM marketing_campaigns WHERE campaign_uuid=%s::uuid",
                                (data["campaign_uuid"],))
                    good = cur.fetchone() is not None
                    checks.append({"check": "marketing_campaigns.exists", "ok": good})
                    ok_all &= good

                # A PLAN STEP THAT DID NOTHING DID NOT SERVE ITS GOAL.
                #
                # Every check above this point is either specific to three
                # action types or is `dispatch_audit_row`, which asks whether
                # the CALL WAS MADE. For any other capability that is the whole
                # of the verification, and "the call was made" was then read as
                # "the effect happened" -- a proxy standing in for the property.
                #
                # It cost five days. The supervisor composed the goal "Close
                # revenue leakage ... generate their invoices", the planner had
                # no invoice-creation capability in its manifest and, instead of
                # returning the error its prompt asks for, proposed
                # supervisor.emit_dunning. Three executives approved it on three
                # days. Each run returned {"ok": true, "emitted_invoice_overdue
                # _events": 0} -- a clean no-op -- and verified, because the
                # dispatch really had been accepted. The alert recurred each
                # time with an identical headline and nobody connected the two.
                #
                # NARROWED TO PLAN-DERIVED APPROVALS ON PURPOSE. A scheduled
                # action that finds nothing to do is doing its job, and alerting
                # on it would be the storm that gets a control switched off. An
                # action PROPOSED TO SERVE A STATED GOAL is different: zero
                # effect means the goal is not served, whatever the step
                # returned.
                plan_goal = (ap.get("params") or {}).get("plan_goal")
                if plan_goal and _no_observable_effect(data):
                    checks.append({
                        "check": "plan_effect",
                        "ok": False,
                        "note": (f"executed with no observable effect ({data}) "
                                 f"against the goal: {str(plan_goal)[:120]}")})
                    ok_all = False
            except Exception as exc:                          # noqa: BLE001
                conn.rollback()
                checks.append({"check": f"{at}.state", "ok": None,
                               "note": f"unverified: {str(exc)[:80]}"})
    finally:
        conn.close()
    # A VERIFICATION THAT CHECKED NOTHING DID NOT VERIFY ANYTHING.
    #
    # `ok_all` starts true and is only ever weakened, so a run in which every
    # check came back 'unverified' returned ok=true having established nothing.
    # That was already reachable before -- both the dispatch query and the
    # entity branch can throw -- and it becomes ordinary once the check above
    # reports 'unverified' for a whole class of executions. The weaker reading
    # is the dangerous one: "verified" is what an operator acts on.
    #
    # This does NOT collapse 'unverified' into 'verified false'. The distinction
    # the docstring draws survives where it is readable, in `checks` and in the
    # note below; what changes is that neither one may be summarised as ok.
    if not any(c.get("ok") is not None for c in checks):
        return {"ok": False, "checks": checks, "verified_at": _now_iso(),
                "note": "no check could be run; nothing about this execution "
                        "was verified either way"}
    return {"ok": bool(ok_all), "checks": checks, "verified_at": _now_iso()}


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _decision_event(approval_uuid: str, ap: Dict[str, Any], decision: str,
                    decided_by: str, role: Optional[str], via: str,
                    extra: Optional[Dict[str, Any]] = None) -> None:
    """Audit event for the decision itself (approval.decided). Best-effort."""
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT emit_event('approval.decided','approval',%s::uuid,%s::jsonb,NULL,'governance')",
                    (approval_uuid, json.dumps({"context": {
                        "decision": decision, "decided_by": decided_by, "authority": role,
                        "via": via, "action_type": ap.get("action_type"),
                        "accountable_owner": ap.get("accountable_owner"),
                        "escalation_status": ap.get("escalation_status"),
                        **(extra or {})}}, default=str)))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:                                       # noqa: BLE001
        logger.debug(f"[governance] decision event skipped: {exc}")


async def approve(approval_uuid: str, decided_by: str = "human",
                  reason: Optional[str] = None, via: str = "api",
                  actor: Optional[str] = None, code: Optional[str] = None,
                  digest: Optional[str] = None) -> Dict[str, Any]:
    """`code` is the approver's authenticator code and `digest` the content they were
    shown, as it came with the request. The database refuses the claim without a code it accepted."""
    ap = _row(approval_uuid)
    if not ap:
        return {"ok": False, "error": "not found"}
    if ap["status"] != "pending":
        return {"ok": False, "error": f"not pending (status={ap['status']})",
                "status": ap["status"]}
    auth = _authority_check(ap, decided_by, via)
    if not auth["ok"]:
        logger.warning(f"[governance] approve {approval_uuid[:8]} REFUSED for "
                       f"'{decided_by}' via {via}: {auth['reason']}")
        return {"ok": False, "refused": "authority", "error": auth["reason"],
                "status": ap["status"], "approval_uuid": approval_uuid}
    from app.core import governance_policy as gp
    mode, installed = gp.decision_mode(ap["action_type"], ap.get("params"))
    if mode != gp.EXECUTIVE and not installed:
        # No database guard yet, so no release can exist for this type.
        code, text = _CLAIM_REFUSALS["ck_b3b_action_is_owner_run" if mode == gp.BLOCKED
                                     else "ck_b3b_owner_release_required"]
        return {"ok": False, "refused": code, "error": text,
                "status": ap["status"], "approval_uuid": approval_uuid}
    from app.core import approver_phones, identity_exception
    phones = approver_phones.current()["state"]
    if phones == "suspended":
        return {"ok": False, "refused": "suspended", "error": _CODE_REFUSALS["suspended"],
                "status": ap["status"], "approval_uuid": approval_uuid}
    # Codes alone do not end the exception; the CEO's acceptance does.
    if mode == gp.EXECUTIVE and phones != "active" and identity_exception.lapsed():
        return {"ok": False, "refused": "identity_exception_ended",
                "error": f"the exception that allowed an executive to decide this ended on "
                         f"{identity_exception.ENDS}; it needs a new signed decision or an owner release",
                "status": ap["status"], "approval_uuid": approval_uuid}
    if phones in approver_phones.ASKS and (code or "").strip():
        proved = _prove(approval_uuid, decided_by, digest, code)
        if proved != "ok":
            logger.warning(f"[governance] approve {approval_uuid[:8]} "
                           f"({ap['action_type']}) code not accepted: {proved}")
            return {"ok": False, "refused": proved, "error": _CODE_REFUSALS[proved],
                    "status": ap["status"], "approval_uuid": approval_uuid}
    token = str(_uuid_mod.uuid4())
    try:
        claimed = _claim_execution(approval_uuid, decided_by, reason, token, via,
                                   auth["role"], actor)
    except Exception as exc:                                       # noqa: BLE001
        refusal = _claim_refusal(exc)
        if refusal is None:
            raise
        logger.warning(f"[governance] approve {approval_uuid[:8]} "
                       f"({ap['action_type']}) not executed: {refusal[0]}")
        return {"ok": False, "refused": refusal[0], "error": refusal[1],
                "status": ap["status"], "approval_uuid": approval_uuid}
    if not claimed:
        cur_status = (_row(approval_uuid) or {}).get("status")
        return {"ok": False, "error": f"not pending (status={cur_status}) — already "
                                      f"decided by someone else", "status": cur_status}
    # ── APPROVED MUST EQUAL EXECUTED (A3) ──────────────────────────────────
    #
    # The row is claimed; nothing else can decide it now. Before anything is
    # dispatched, the proposition is REBUILT from authoritative state as it
    # stands at this moment and compared to the hash the executive
    # authenticated.
    #
    # `ap` is deliberately NOT reused for this. It was read before the claim,
    # so verifying against it would check the same snapshot the caller already
    # held -- the stale value this control exists to catch. A fresh read is the
    # whole point.
    #
    # This catches the case with no attacker in it: an order line edited
    # between approval and execution changes the money, and the executive
    # authorised the earlier figure.
    fresh = _row(approval_uuid) or {}
    # EVERYTHING BELOW ACTS ON `fresh`, the row read after the claim. It used to
    # verify `fresh` and then execute `ap`, the row read BEFORE the claim. If a
    # proposal's parameters changed between the two reads, the proposition that
    # was checked and the parameters that were dispatched were different rows.
    # A row that has vanished cannot be executed at all.
    if not fresh:
        _finish_execution(approval_uuid, token, "failed",
                          {"ok": False, "error": "approval row not found after claim"},
                          {"ok": False, "checks": [],
                           "note": "row missing after claim; nothing dispatched"})
        return {"ok": False, "error": "approval row not found after claim",
                "approval_uuid": approval_uuid}
    ap = fresh
    verdict = _verify_proposition_unchanged(fresh)
    if not verdict["ok"]:
        _finish_execution(approval_uuid, token, "failed",
                          {"ok": False, "error": verdict["reason"]},
                          {"ok": False, "checks": [],
                           "note": "proposition diverged; nothing dispatched"})
        logger.warning(f"[governance] {approval_uuid[:8]} REFUSED at execution: "
                       f"{verdict['reason']}")
        return {"ok": False, "refused": "proposition", "error": verdict["reason"],
                "approval_uuid": approval_uuid}
    try:
        res = await _execute(ap)
    except Exception as exc:                                       # noqa: BLE001
        res = {"ok": False, "error": f"execution raised: {exc}"}
    verification = _verify_execution(ap, res) if res.get("ok") else \
        {"ok": False, "checks": [], "note": "not executed"}
    status = "executed" if res.get("ok") else "failed"
    finished = _finish_execution(approval_uuid, token, status, res, verification)
    if not finished:
        logger.error(f"[governance] {approval_uuid[:8]} finished but the claim was "
                     f"no longer ours — the lease sweep may have recovered it")
    if res.get("ok") and not verification.get("ok"):
        try:
            from app.core import governance_alerts
            governance_alerts.open_alert(
                "verification_failed",
                f"{ap['action_type']} approved and dispatched, but the effect could "
                f"not be verified", rule="verification_failed", severity="high",
                source="governance", affected_type="approval", affected_id=approval_uuid,
                detail={"verification": verification, "result": res})
        except Exception as exc:                                   # noqa: BLE001
            logger.warning(f"[governance] verification alert skipped: {exc}")
    _decision_event(approval_uuid, ap, "approve", decided_by, auth["role"], via,
                    {"status": status, "verified": verification.get("ok"),
                     "actor": actor or decided_by})
    return {"ok": bool(res.get("ok")), "status": status, "approval_uuid": approval_uuid,
            "result": res, "verification": verification, "authority": auth["role"]}


def reject(approval_uuid: str, decided_by: str = "human",
           reason: Optional[str] = None, via: str = "api",
           actor: Optional[str] = None) -> Dict[str, Any]:
    ap = _row(approval_uuid)
    if not ap:
        return {"ok": False, "error": "not found"}
    if ap["status"] != "pending":
        return {"ok": False, "error": f"not pending (status={ap['status']})",
                "status": ap["status"]}
    auth = _authority_check(ap, decided_by, via)
    if not auth["ok"]:
        logger.warning(f"[governance] reject {approval_uuid[:8]} REFUSED for "
                       f"'{decided_by}' via {via}: {auth['reason']}")
        return {"ok": False, "refused": "authority", "error": auth["reason"],
                "status": ap["status"], "approval_uuid": approval_uuid}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE action_approvals
                      SET status='rejected', decided_by=%(by)s, decided_at=now(),
                          decision_reason=COALESCE(%(r)s, decision_reason),
                          decided_via=%(via)s, decided_actor=%(actor)s
                    WHERE approval_uuid=%(id)s::uuid AND status='pending'""",
                {"by": decided_by, "r": reason, "via": via, "id": approval_uuid,
                 "actor": actor or decided_by})
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    if n != 1:
        cur_status = (_row(approval_uuid) or {}).get("status")
        return {"ok": False, "error": f"not pending (status={cur_status})", "status": cur_status}
    clear_decision_links(approval_uuid)
    _decision_event(approval_uuid, ap, "reject", decided_by, auth["role"], via,
                    {"actor": actor or decided_by})
    return {"ok": True, "status": "rejected", "approval_uuid": approval_uuid,
            "authority": auth["role"]}


def delegate(approval_uuid: str, to_role: str, decided_by: str,
             reason: str, code: Optional[str] = None,
             digest: Optional[str] = None) -> Dict[str, Any]:
    """Move a pending proposal to another authority's desk. Only when the
    action's policy allows delegation, and only by the current authority or
    the CEO. The SLA clock does NOT restart — delegation is not a decision.

    With phone codes the database records the delegation first: with the
    delegator's own code, for this content only, for 24 hours."""
    from app.core import approver_phones, governance_policy as gp
    ap = _row(approval_uuid)
    if not ap:
        return {"ok": False, "error": "not found"}
    if ap["status"] != "pending":
        return {"ok": False, "error": f"not pending (status={ap['status']})"}
    if not (reason or "").strip():
        return {"ok": False, "error": "a reason is required to delegate"}
    to_role = (to_role or "").upper()
    if to_role not in gp.AUTHORITY_ROLES:
        return {"ok": False, "error": f"to_role must be one of {gp.AUTHORITY_ROLES}"}
    pol = gp.policy_for(ap["action_type"])
    if not pol.get("delegation_allowed"):
        return {"ok": False, "refused": "policy",
                "error": f"policy for {ap['action_type']} does not allow delegation"}
    auth = _authority_check(ap, decided_by, "api")
    if not auth["ok"]:
        return {"ok": False, "refused": "authority", "error": auth["reason"]}
    try:
        owner = gp.resolve_accountable_owner(to_role)
    except gp.GovernanceConfigError as exc:
        return {"ok": False, "error": str(exc)}
    phones = approver_phones.current()["state"]
    if phones != "absent":
        said = ("suspended" if phones == "suspended" else
                _delegate_with_code(approval_uuid, decided_by, to_role, digest, reason.strip(), code))
        if said != "ok":
            return {"ok": False, "refused": said, "error": _CODE_REFUSALS[said]}
        if owner["role"] != to_role:
            return {"ok": False, "error": f"no eligible executive holds the role {to_role}"}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE action_approvals
                      SET authority_role=%(role)s, accountable_owner_id=%(oid)s::uuid,
                          accountable_owner=%(olabel)s, ownership_exception=%(oexc)s,
                          assigned_to=%(olabel)s,
                          decision_reason=COALESCE(decision_reason,'') || %(note)s
                    WHERE approval_uuid=%(id)s::uuid AND status='pending'""",
                {"role": owner["role"], "oid": owner["owner_id"], "olabel": owner.get("label"),
                 "oexc": bool(owner.get("exception")), "id": approval_uuid,
                 "note": f"\n[delegated {ap.get('authority_role')}→{to_role} by {decided_by}: {reason.strip()}]"})
            n = cur.rowcount
            try:
                cur.execute(
                    "SELECT emit_event('approval.delegated','approval',%s::uuid,%s::jsonb,NULL,'governance')",
                    (approval_uuid, json.dumps({"context": {"from": ap.get("authority_role"),
                                                           "to": to_role, "by": decided_by,
                                                           "reason": reason.strip()}})))
            except Exception:                                      # noqa: BLE001
                pass
        conn.commit()
    finally:
        conn.close()
    return {"ok": n == 1, "approval_uuid": approval_uuid, "authority_role": owner["role"],
            "accountable_owner": owner.get("label")}


# ============================================================================
# The 48-hour clock — breach, escalate, recover. Never expire.
# ============================================================================

def _notify_owner_breach(cur, owner_id: Optional[str], approval_uuid: str,
                         ap: Dict[str, Any], event_type: str, title: str, body: str,
                         kind: str) -> None:
    if not owner_id:
        return
    try:
        cur.execute(
            "SELECT emit_event(%s,'approval',%s::uuid,%s::jsonb,NULL,'governance')",
            (event_type, approval_uuid,
             json.dumps({"context": {"action_type": ap.get("action_type"),
                                     "authority": ap.get("authority_role"),
                                     "due_at": ap.get("due_at"),
                                     "accountable_owner": ap.get("accountable_owner")}},
                        default=str)))
        ev = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO notifications
                 (employee_uuid, event_uuid, channel, status, title, body, metadata)
               VALUES (%s::uuid, %s, 'in_app', 'pending', %s, %s, %s::jsonb)""",
            (owner_id, ev, title[:200], body[:2000],
             json.dumps({"kind": kind, "approval_uuid": approval_uuid,
                         "action_type": ap.get("action_type")})))
    except Exception as exc:                                       # noqa: BLE001
        logger.debug(f"[governance] breach notice skipped: {exc}")


def sla_sweep() -> Dict[str, Any]:
    """Run every 15 minutes. Three passes, each idempotent:

        BREACH    pending & due_at < now & breached_at IS NULL
                  → breached_at, escalation_status='breached', notify authority
        ESCALATE  breached & not yet escalated
                  → escalated_at, escalation_status='escalated', CEO alert +
                    notice (D4). Same pass as breach: a breach IS the escalation
                    trigger; splitting them only adds a window in which nobody
                    has been told.
        RECOVER   executing/approved rows older than the lease
                  → status='failed' with a stranded-execution alert. The side
                    effect may or may not have happened; a human must look.
        REMIND    escalated & still pending & last notice older than
                  GOV_REESCALATE_HOURS → say it again, numbered, to the
                  escalation authority. Acknowledgement IS the decision: there
                  is no "seen" button, because a governance system whose
                  reminders can be dismissed without deciding has re-created
                  the silence it was built to remove.

    Nothing here approves, rejects or expires. Expiry is not a decision."""
    from app.core import governance_policy as gp
    out = {"breached": [], "escalated": [], "stranded": []}
    try:
        ceo = gp.resolve_accountable_owner(gp.ESCALATION_ROLE)
    except gp.GovernanceConfigError as exc:
        logger.error(f"[governance] sla_sweep cannot escalate: {exc}")
        ceo = None

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT approval_uuid::text FROM action_approvals
                    WHERE status='pending' AND due_at IS NOT NULL AND due_at < now()
                      AND escalation_status <> 'escalated'
                    ORDER BY due_at LIMIT 200""")
            ids = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()

    for aid in ids:
        ap = _row(aid) or {}
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE action_approvals
                          SET breached_at=COALESCE(breached_at, now()),
                              escalated_at=now(), escalation_status='escalated'
                        WHERE approval_uuid=%s::uuid AND status='pending'
                    RETURNING breached_at""", (aid,))
                if cur.rowcount != 1:
                    conn.rollback(); continue
                out["breached"].append(aid)
                # Tell the authority that owned it that the clock ran out.
                _notify_owner_breach(
                    cur, ap.get("accountable_owner_id"), aid, ap, "approval.breached",
                    f"⏰ Decision SLA breached: {ap.get('action_type')}",
                    f"This proposal passed its {ap.get('sla_hours') or 48}h decision "
                    f"deadline without a decision. It has been escalated to the "
                    f"{gp.ESCALATION_ROLE}. It is still yours to decide.",
                    "approval_breached")
                if ceo:
                    _notify_owner_breach(
                        cur, ceo["owner_id"], aid, ap, "approval.escalated",
                        f"🚨 Escalated to you: {ap.get('action_type')} "
                        f"(assigned {ap.get('authority_role')})",
                        f"The {ap.get('authority_role')} did not decide this within "
                        f"{ap.get('sla_hours') or 48}h. Per policy it is now yours. "
                        f"Nothing was executed or rejected automatically.",
                        "approval_escalated")
                    out["escalated"].append(aid)
            conn.commit()
        except Exception as exc:                                   # noqa: BLE001
            conn.rollback()
            logger.warning(f"[governance] breach pass failed for {aid[:8]}: {exc}")
            continue
        finally:
            conn.close()
        # EMAIL IMMEDIATELY (§26.6, owner decision 2026-09-05). An in-app
        # notice is only seen by someone already looking at the CRM, and the
        # failure this whole activation exists to fix is precisely that nobody
        # was looking. Both the authority whose clock ran out and the CEO it
        # escalated to are mailed, with the one-click decision links, and the
        # send is ledgered idempotently per (approval, role).
        try:
            # BOTH recipients are minted in ONE issuance. Minting per recipient
            # would rotate the nonce twice and leave the first executive holding
            # a dead link — which is why the row stores a recipient SET rather
            # than a single executive id.
            _roles = [r for r in {ap.get("authority_role"), gp.ESCALATION_ROLE} if r]
            _execs = [x for x in (gp.authority_owner(r) for r in _roles) if x]
            _mint = mint_decision_links(aid, _execs)
            _head = (
                f"Approval SLA breached: {ap.get('action_type')} "
                f"(approval {aid[:8]})\n"
                f"Assigned authority: {ap.get('authority_role')}\n"
                f"Accountable owner:  {ap.get('accountable_owner')}\n"
                f"Due:                {ap.get('due_at')}\n\n"
                f"Per policy this is now escalated to the {gp.ESCALATION_ROLE}. It has "
                f"NOT been executed, rejected or expired — the decision is still "
                f"yours to make.\n\n")
            for _ex in _execs:
                _l = _mint.get(str(_ex["executive_id"]))
                _tail = (
                    f"Decide in the governance console signed in as yourself, or "
                    f"with these links, which are issued to you by name and ask "
                    f"you to confirm before anything happens:\n"
                    f"  approve: {_l['approve']}\n"
                    f"  reject:  {_l['reject']}\n"
                    if _l else
                    "Decide in the governance console, signed in as yourself.\n")
                gp.email_authority(
                    _ex,
                    f"[Action needed] Approval SLA breached: {ap.get('action_type')}",
                    _head + _tail, kind="approval_breach",
                    ref=f"{aid}:{_ex.get('role_code')}")
        except Exception as exc:                                   # noqa: BLE001
            # N-05: was logger.debug. An escalation that fails to send is the
            # failure this whole path exists to prevent, and DEBUG is where a
            # control goes to degrade unobserved.
            logger.warning(f"[governance] breach email FAILED for {aid[:8]}: {exc}")

        # The breach is itself a governed work item owned by the CEO.
        try:
            from app.core import governance_alerts
            al = governance_alerts.open_alert(
                "approval_breach",
                f"Approval SLA breached: {ap.get('action_type')} assigned to "
                f"{ap.get('authority_role')} ({aid[:8]})",
                rule="approval_breach", severity="high", source="governance",
                affected_type="approval", affected_id=aid,
                detail={"action_type": ap.get("action_type"),
                        "authority_role": ap.get("authority_role"),
                        "due_at": ap.get("due_at"), "proposed_by": ap.get("proposed_by")},
                owner_role=gp.ESCALATION_ROLE, dedupe_key=f"approval_breach:{aid}")
            if al.get("alert_id"):
                conn = get_connection()
                try:
                    with conn.cursor() as cur:
                        cur.execute("UPDATE action_approvals SET alert_id=%s::uuid "
                                    "WHERE approval_uuid=%s::uuid", (al["alert_id"], aid))
                    conn.commit()
                finally:
                    conn.close()
        except Exception as exc:                                   # noqa: BLE001
            logger.warning(f"[governance] breach alert skipped for {aid[:8]}: {exc}")

    # RECOVER stranded executions.
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE action_approvals
                      SET status='failed', executed_at=now(),
                          result=COALESCE(result,'{}'::jsonb) || %(res)s::jsonb,
                          verification=%(ver)s::jsonb
                    WHERE status IN ('executing','approved')
                      AND COALESCE(executing_at, decided_at, created_at)
                          < now() - make_interval(mins => %(lease)s)
                RETURNING approval_uuid::text, action_type, decided_by""",
                {"res": json.dumps({"ok": False,
                                    "error": "stranded: execution never reported back "
                                             "within the lease; side effects unknown"}),
                 "ver": json.dumps({"ok": False, "checks": [],
                                    "note": "stranded execution recovered by sla_sweep"}),
                 "lease": EXECUTION_LEASE_MINUTES})
            stranded = cur.fetchall()
        conn.commit()
    finally:
        conn.close()
    for aid, at, by in stranded:
        out["stranded"].append(aid)
        try:
            from app.core import governance_alerts
            governance_alerts.open_alert(
                "stranded_execution",
                f"{at} was approved by {by} but its execution never completed ({aid[:8]})",
                rule="stranded_execution", severity="high", source="governance",
                affected_type="approval", affected_id=aid,
                detail={"action_type": at, "decided_by": by},
                dedupe_key=f"stranded:{aid}")
        except Exception as exc:                                   # noqa: BLE001
            logger.warning(f"[governance] stranded alert skipped for {aid[:8]}: {exc}")

    # REMIND — the escalation is a standing obligation, not an announcement.
    out["reminded"] = []
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT approval_uuid::text, action_type, authority_role,
                          accountable_owner, due_at, escalation_notices
                     FROM action_approvals
                    WHERE status='pending' AND escalation_status='escalated'
                      AND COALESCE(last_escalation_notice_at, escalated_at)
                          < now() - make_interval(hours => %(h)s)
                    ORDER BY escalated_at LIMIT 50""",
                {"h": int(REESCALATE_HOURS)})
            due = cur.fetchall()
    except Exception as exc:
        conn.rollback()
        due = []
        logger.debug(f"[governance] reminder pass unavailable: {str(exc)[:120]}")
    finally:
        conn.close()

    for aid, at, auth_role, owner_label, due_at, sent in due:
        n = int(sent or 0) + 1
        # Stamp FIRST. If the mail fails, the cadence still advances — a
        # reminder loop that retries every 15 minutes because a send failed
        # would turn an escalation into a flood, which is the fastest way to
        # get the channel filtered into a folder nobody reads.
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE action_approvals
                          SET escalation_notices=%(n)s, last_escalation_notice_at=now()
                        WHERE approval_uuid=%(id)s::uuid AND status='pending'""",
                    {"n": n, "id": aid})
                if cur.rowcount != 1:
                    conn.rollback(); continue
                ap = _row(aid) or {}
                _notify_owner_breach(
                    cur, (gp.authority_owner(gp.ESCALATION_ROLE) or {}).get("owner_id"),
                    aid, ap, "approval.escalated",
                    f"🔁 Reminder {n}: still undecided — {at}",
                    f"This proposal was escalated to you and is still pending. "
                    f"Reminder {n}; it will repeat every "
                    f"{int(REESCALATE_HOURS)}h until it is approved, rejected or "
                    f"delegated. Nothing else stops it, and nothing will decide "
                    f"it on your behalf.",
                    "approval_escalation_reminder")
            conn.commit()
        except Exception as exc:                                   # noqa: BLE001
            conn.rollback()
            logger.warning(f"[governance] reminder failed for {aid[:8]}: {exc}")
            continue
        finally:
            conn.close()
        out["reminded"].append(aid)
        try:
            # THE UNBOUNDED-TOKEN DEFECT WAS HERE. This loop re-sent THE SAME
            # link every REESCALATE_HOURS for as long as the row stayed pending,
            # so one undecided proposal emitted an endless stream of identical
            # live bearer tokens into a mailbox that is archived. Re-minting is
            # the fix and it is cheap: reminder n+1 invalidates reminder n.
            _ceo = gp.authority_owner(gp.ESCALATION_ROLE)
            _l = (mint_decision_links(aid, [_ceo]) or {}).get(
                str(_ceo["executive_id"])) if _ceo else None
            gp.email_authority(
                _ceo,
                f"[Reminder {n}] Still undecided after escalation: {at}",
                f"{at} (approval {aid[:8]}) was escalated to you and has still "
                f"not been decided.\n"
                f"Originally assigned to: {auth_role} · owner {owner_label}\n"
                f"Deadline passed: {due_at}\n"
                f"Reminder number: {n}\n\n"
                f"This repeats every {int(REESCALATE_HOURS)}h until a decision "
                f"exists. There is no way to acknowledge it without deciding.\n\n"
                + (f"  approve: {_l['approve']}\n  reject:  {_l['reject']}\n"
                   f"(These replace the links in reminder {n - 1}, which no "
                   f"longer work.)\n"
                   if _l else "Decide in the governance console.\n"),
                # `_remind` is the vocabulary's repeat suffix (staff_email.
                # EMAIL_KINDS); `reescalation` was this caller's own spelling
                # and was never a declared kind.
                kind="approval_remind", ref=f"{aid}:reminder:{n}")
        except Exception as exc:                                   # noqa: BLE001
            # N-05: was logger.debug. A reminder that silently fails to send is
            # the escalation not happening.
            logger.warning(f"[governance] reminder email FAILED for "
                           f"{aid[:8]}: {exc}")

    if any(out.values()):
        logger.warning(f"[governance] SLA sweep — breached {len(out['breached'])}, "
                       f"escalated {len(out['escalated'])}, stranded "
                       f"{len(out['stranded'])}, reminded {len(out['reminded'])}")
    return {"ok": True, **{k: len(v) for k, v in out.items()}, "ids": out}


def expire_stale() -> Dict[str, Any]:
    """RETIRED. Expiry was a system decision recorded as `decided_by='system'`;
    59 of 66 Railway proposals ended that way. Kept as a name so old callers
    still run — it now runs the SLA sweep, which breaches and escalates instead.
    No row is ever set to 'expired' again."""
    res = sla_sweep()
    return {"expired": 0, "deprecated": True,
            "note": "expiry is a governance breach, not a decision — see sla_sweep()",
            "sweep": res}


def my_approvals(authority: str) -> Dict[str, Any]:
    """One authority's desk: pending / due soon / breached / escalated / recent."""
    from app.core import governance_policy as gp
    role = (authority or "").upper()
    if role not in gp.AUTHORITY_ROLES:
        return {"error": f"authority must be one of {gp.AUTHORITY_ROLES}"}
    rows = pending(role)
    due_soon = [r for r in rows if r.get("hours_left") is not None
                and 0 <= r["hours_left"] <= DUE_SOON_HOURS]
    breached = [r for r in rows if r.get("escalation_status") in ("breached", "escalated")]
    escalated_to_me = [r for r in rows if role == gp.ESCALATION_ROLE
                       and r.get("escalation_status") == "escalated"
                       and r.get("authority_role") != role]
    recent = [h for h in history(40) if str(h.get("decided_by") or "").lower()
              in {a.get("email") for a in gp.authorities() if a["role_code"] == role}
              or (h.get("assigned_to") or "").startswith(role)][:15]
    return {"authority": role, "pending": rows, "due_soon": due_soon,
            "breached": breached, "escalated_to_me": escalated_to_me,
            "recent": recent, "due_soon_hours": DUE_SOON_HOURS}


def metrics() -> Dict[str, Any]:
    """The governance numbers the briefing and the health page both read."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT
                     count(*) FILTER (WHERE status='pending')                                    AS pending,
                     count(*) FILTER (WHERE status='pending' AND due_at IS NOT NULL
                                        AND due_at BETWEEN now() AND now() + make_interval(hours => %(soon)s)) AS due_soon,
                     count(*) FILTER (WHERE status='pending' AND escalation_status='breached')  AS breached_open,
                     count(*) FILTER (WHERE status='pending' AND escalation_status='escalated') AS escalated_open,
                     count(*) FILTER (WHERE status='pending' AND ownership_exception)           AS pending_ownership_exceptions,
                     count(*) FILTER (WHERE status IN ('executing','approved'))                 AS in_flight,
                     count(*) FILTER (WHERE status IN ('executing','approved')
                                        AND COALESCE(executing_at, decided_at) < now() - make_interval(mins => %(lease)s)) AS stranded,
                     count(*) FILTER (WHERE created_at > now() - interval '24 hours')           AS created_24h,
                     count(*) FILTER (WHERE status='executed' AND decided_at > now() - interval '24 hours'
                                        AND decided_by NOT LIKE 'policy:%%')                    AS approved_24h,
                     count(*) FILTER (WHERE status='executed' AND decided_at > now() - interval '24 hours'
                                        AND decided_by LIKE 'policy:%%')                        AS auto_executed_24h,
                     count(*) FILTER (WHERE status='rejected' AND decided_at > now() - interval '24 hours') AS rejected_24h,
                     count(*) FILTER (WHERE status='failed' AND executed_at > now() - interval '24 hours')  AS failed_24h,
                     count(*) FILTER (WHERE breached_at > now() - interval '7 days')            AS breached_7d,
                     count(*) FILTER (WHERE status='expired' AND decided_at > now() - interval '7 days') AS expired_7d,
                     count(*) FILTER (WHERE created_at > now() - interval '7 days')             AS created_7d,
                     count(*) FILTER (WHERE status='executed' AND verification IS NOT NULL
                                        AND (verification->>'ok')='false'
                                        AND executed_at > now() - interval '7 days')            AS verification_failed_7d,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (decided_at - created_at))/3600.0)
                        FILTER (WHERE decided_at > now() - interval '30 days' AND decided_by NOT LIKE 'policy:%%'
                                  AND decided_by <> 'system' AND status IN ('executed','failed','rejected')) AS median_decision_hours,
                     percentile_cont(0.95) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (decided_at - created_at))/3600.0)
                        FILTER (WHERE decided_at > now() - interval '30 days' AND decided_by NOT LIKE 'policy:%%'
                                  AND decided_by <> 'system' AND status IN ('executed','failed','rejected')) AS p95_decision_hours
                   FROM action_approvals""",
                {"soon": int(DUE_SOON_HOURS), "lease": int(EXECUTION_LEASE_MINUTES)})
            r = cur.fetchone()
            cols = [c[0] for c in cur.description]
            m: Dict[str, Any] = {}
            for k, v in zip(cols, r):
                m[k] = (round(float(v), 1) if k.endswith("_hours") and v is not None
                        else (int(v) if v is not None and not k.endswith("_hours") else v))
            cur.execute(
                """SELECT COALESCE(authority_role,'unassigned'), count(*)
                     FROM action_approvals WHERE status='pending' GROUP BY 1 ORDER BY 1""")
            m["pending_by_authority"] = {k: int(v) for k, v in cur.fetchall()}
            cur.execute(
                """SELECT COALESCE(split_part(decided_by,' ',1),'?') , count(*)
                     FROM action_approvals
                    WHERE decided_at > now() - interval '30 days'
                      AND decided_by NOT LIKE 'policy:%%' AND decided_by <> 'system'
                    GROUP BY 1 ORDER BY 2 DESC LIMIT 8""")
            m["decisions_30d_by_decider"] = {k: int(v) for k, v in cur.fetchall()}
            created7 = m.get("created_7d") or 0
            m["breach_rate_7d_pct"] = (round(100.0 * (m.get("breached_7d") or 0) / created7, 1)
                                       if created7 else 0.0)
            m["available"] = True
            return m
    except Exception as exc:
        conn.rollback()
        return {"available": False, "error": str(exc).splitlines()[0][:160]}
    finally:
        conn.close()


# ============================================================================
# Reversibility — undo an EXECUTED action (per-action-type handlers)
# ============================================================================

UNDO_WINDOW_HOURS = int(os.getenv("GOV_UNDO_WINDOW_HOURS", "72"))


def _undo_campaign_winback(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import marketing
    cid = (((ap.get("result") or {}).get("data") or {}) or {}).get("campaign_uuid")
    if not cid:
        return {"ok": False, "error": "no campaign_uuid recorded on the approval"}
    return marketing.cancel_campaign(
        cid, f"undone via governance approval {ap['approval_uuid'][:8]}")


def _undo_tuning_adjust(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import tuning
    param = (ap.get("params") or {}).get("param")
    if not param:
        return {"ok": False, "error": "no param recorded on the approval"}
    return tuning.revert(param)


def _undo_kb_publish(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import knowledge
    aid = (((ap.get("result") or {}).get("data") or {}) or {}).get("article_uuid")
    if not aid:
        return {"ok": False, "error": "no article_uuid recorded on the approval"}
    return knowledge.retire(aid, f"undone via governance approval "
                                 f"{ap['approval_uuid'][:8]}")


# action_type → handler(approval_row) -> {'ok': bool, ...}. An action is
# reversible only if a handler exists AND the handler can still unwind it —
# handlers must report what could NOT be reversed (e.g. real emails sent).
def _undo_meeting_book(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import booking
    aid = (((ap.get("result") or {}).get("data") or {}) or {}).get("activity_id")
    if not aid:
        return {"ok": False, "error": "no activity_id recorded on the approval"}
    return booking.cancel(aid, f"undone via governance approval "
                               f"{ap['approval_uuid'][:8]}")


def _undo_scoring_activate(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import scoring
    prev = (((ap.get("result") or {}).get("data") or {}) or {}).get("previous_version")
    return scoring.deactivate_to(prev)


def _undo_dq_normalize(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import data_quality
    return data_quality.undo_normalize_phones(
        ((ap.get("result") or {}).get("data")) or {})


def _undo_dq_merge(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import data_quality
    return data_quality.undo_merge_contacts(
        ((ap.get("result") or {}).get("data")) or {})


def _undo_identity_materialize(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import identity_links
    return identity_links.undo_materialize(
        ((ap.get("result") or {}).get("data")) or {})


def _undo_contact_update_profile(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import voice_support
    return voice_support.undo_profile_update(ap)


def _undo_order_cancel(ap: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import voice_support
    return voice_support.undo_order_cancel(ap)


_UNDO = {
    "campaign.winback": _undo_campaign_winback,
    "tuning.adjust": _undo_tuning_adjust,
    "kb.publish": _undo_kb_publish,
    "meeting.book": _undo_meeting_book,
    "scoring.activate": _undo_scoring_activate,
    "data.normalize_phones": _undo_dq_normalize,
    "data.merge_contacts": _undo_dq_merge,
    "identity.materialize_link": _undo_identity_materialize,
    "contact.update_profile": _undo_contact_update_profile,
    "order.cancel": _undo_order_cancel,
}


async def undo(approval_uuid: str, decided_by: str = "human",
               reason: Optional[str] = None) -> Dict[str, Any]:
    """Undo is not available in this release. Nothing is reversed or written.

    It never completed: a type fault stopped it before any handler ran, and the
    status it would have written is not one the table accepts. The handlers in
    _UNDO are kept for the release that qualifies them. Until then the refusal is
    stated here, and the approval record keeps what was executed."""
    ap = _row(approval_uuid)
    if not ap:
        return {"ok": False, "error": "not found"}
    logger.info(f"[governance] undo {approval_uuid[:8]} ({ap['action_type']}) asked "
                f"for by {decided_by}: not available")
    return {"ok": False, "refused": "undo_unavailable", "status": ap["status"],
            "approval_uuid": approval_uuid,
            "error": "Undo is not available in this release. Nothing was reversed and the "
                     "record of the original action is unchanged. If the action has to be "
                     "corrected, make the correction as a new change."}


# ============================================================================
# One-click decisions — identity-bound, expiring, rotated decision links
# ============================================================================
# THE DEFECT THIS REPLACES (reassessment 2026-09-07, N-01, P0).
#
# The first version signed `HMAC(secret, "uuid:action")`. That token proved one
# thing: POSSESSION OF A URL. It carried no executive, no expiry and no
# issuance, and the endpoint that consumed it was an unauthenticated GET that
# executed the action on sight. Four things followed, and all four were
# measured on production rather than imagined:
#
#   * Of every decision in production history, NOT ONE was made through the
#     session path that `_bound_authority` so carefully protects. All were
#     `email-link` or the expiry sweep. The bound-identity architecture was
#     guarding a door nobody used.
#   * Three proposals assigned to TWO DIFFERENT executives were decided inside
#     69 seconds, each recording `decided_actor = NULL`. The system could not
#     say who, because the token never knew.
#   * Every governance mail is BCC'd to a shared archive mailbox, so each of
#     those links was copied to an inbox that is not the executive's.
#   * The escalation reminder re-sent THE SAME ETERNAL TOKEN every 24 hours,
#     without bound, for as long as the row stayed pending.
#
# WHAT THE TOKEN BINDS NOW. `HMAC(secret, "uuid:action:executive_id:nonce")`,
# with the executive id travelling in the URL so tampering with it breaks the
# signature rather than selecting a different authority:
#
#   uuid + action  — as before: this decision, this direction
#   executive_id   — WHO. The decision is recorded as this person.
#   nonce          — WHICH ISSUANCE. Rotated on every mint, so the previous
#                    link — including every copy of it sitting in the archive —
#                    stops working the moment a reminder goes out.
#   issued_at      — WHEN, on the row. Expiry is measured from the mint, not
#                    from the proposal, so a reminder grants a fresh window
#                    instead of extending an unbounded one.
#
# WHAT IT STILL DOES NOT PROVE, stated plainly because the previous version's
# comment overclaimed and that is how this survived: possession of a mailbox.
# A token in the right mailbox still decides. What has changed is that it
# decides AS A NAMED PERSON, within a window, for one issuance, and only if
# that person is still an eligible authority for this row — so the audit
# answers "who", the exposure is bounded in time, and revocation works. The
# GET/POST split below is what stops a machine that merely READS the mailbox
# from deciding at all.

GOV_LINK_TTL_HOURS = float(os.getenv("GOV_LINK_TTL_HOURS", "72"))


def _link_secret() -> bytes:
    s = (os.getenv("GOV_LINK_SECRET") or os.getenv("UNSUBSCRIBE_SECRET")
         or os.getenv("ADMIN_API_TOKEN") or "")
    return s.encode("utf-8")


def decision_token(approval_uuid: str, action: str,
                   executive_id: str = "", nonce: str = "",
                   proposition_hash: str = "") -> str:
    """The signed value in a decision link.

    `executive_id` and `nonce` are keyword-optional ONLY so that the Slack
    interactive path (transports.approval_blocks) can keep calling this with the
    identity it already establishes from the Slack user id. An email link with
    an empty executive is refused by verify_decision_token, so the default is
    not a way back to the bearer token.

    `proposition_hash` binds WHAT was approved to WHO approved it. The previous
    payload bound this decision, this direction and this person, and nothing
    about the economic content -- so the page could display one proposition,
    the content could change, and the same token would still decide. Both mint
    and verify read the hash from the row, so a proposition that moves between
    issuance and decision invalidates the signature rather than being approved
    unnoticed.

    An empty hash is the honest encoding for an approval that has no economic
    proposition -- kb.publish and the rest -- and reproduces the previous
    payload exactly. It is not a way to opt a FINANCIAL action out: that is
    refused where the proposition is required, at proposal time, because a
    token cannot tell whether a missing hash means "not applicable" or
    "removed"."""
    import hashlib
    import hmac as _hmac
    payload = f"{approval_uuid}:{action}:{executive_id}:{nonce}:{proposition_hash}"
    return _hmac.new(_link_secret(), payload.encode("utf-8"),
                     hashlib.sha256).hexdigest()[:32]


def _verify_token(approval_uuid: str, action: str, token: str) -> bool:
    """Legacy shape, kept for the Slack interactive endpoint, which establishes
    identity from the Slack user id rather than from the token."""
    import hmac as _hmac
    if not _link_secret() or not token:
        return False
    return _hmac.compare_digest(decision_token(approval_uuid, action), token)


def mint_decision_links(approval_uuid: str,
                        recipients: List[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """Rotate this row's issuance and return per-executive approve/reject links.

    {executive_id: {"approve": url, "reject": url}}, empty when the row is not
    pending — a decided row must never be handed a live link.

    ROTATION IS THE POINT. Every send calls this, so the escalation reminder
    that used to re-post an eternal token now issues a new one and kills the
    old. `recipients` is the whole set for this issuance because a breached
    approval is mailed to two people at once (the desk whose clock ran out and
    the CEO); minting them separately would have the second send silently
    invalidate the first."""
    ids = [str(r["executive_id"]) for r in recipients if r and r.get("executive_id")]
    if not ids:
        return {}
    nonce = secrets.token_hex(16)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE action_approvals
                      SET decision_link_nonce=%(n)s,
                          decision_link_recipients=%(r)s::uuid[],
                          decision_link_issued_at=now()
                    WHERE approval_uuid=%(id)s::uuid AND status='pending'
                RETURNING approval_uuid, coalesce(proposition_hash, ''), action_type""",
                {"n": nonce, "r": ids, "id": approval_uuid})
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                return {}
            if _is_financial(row[2]) and not row[1]:
                # A financial link with an empty proposition hash would bind
                # the empty string -- an authenticated decision about nothing.
                conn.rollback()
                logger.error(f"[governance] refusing to mint a financial "
                             f"decision link for {approval_uuid[:8]}: it "
                             f"carries no proposition hash")
                return {}
            # Read inside the same statement that rotates the nonce, so the
            # issuance and the proposition it was issued for cannot be taken
            # from two different moments.
            phash = row[1]
        conn.commit()
    finally:
        conn.close()
    base = (os.getenv("APP_URL", "") or "http://localhost:8000").rstrip("/")
    return {
        eid: {a: (f"{base}/governance/decide?g={approval_uuid}&a={a}"
                  f"&e={eid}&t={decision_token(approval_uuid, a, eid, nonce, phash)}")
              for a in ("approve", "reject")}
        for eid in ids}


def verify_decision_token(approval_uuid: str, action: str, executive_id: str,
                          token: str) -> Dict[str, Any]:
    """{ok, executive, role, reason}. Everything a decision link must satisfy.

    Ordered cheapest-first, and every failure is a refusal rather than a
    fallback. There is deliberately no branch here that ends in "decide anyway":
    the previous implementation's single branch — verify the HMAC, then decide
    as whichever authority the row named — is the whole defect."""
    from app.core import governance_policy as gp
    if action not in ("approve", "reject"):
        return {"ok": False, "reason": "unknown action"}
    if not _link_secret():
        return {"ok": False, "reason": "decision links are not configured"}
    if not token or not executive_id:
        # An old-format link: no executive travelled with it. Refused rather
        # than honoured, which is what makes rotating GOV_LINK_SECRET optional
        # rather than urgent — every pre-rotation link is already invalid here.
        return {"ok": False, "reason": "this decision link predates identity "
                                       "binding and is no longer valid"}
    ap = _row(approval_uuid)
    if not ap:
        return {"ok": False, "reason": "not found"}
    nonce = ap.get("decision_link_nonce")
    recipients = [str(x) for x in (ap.get("decision_link_recipients") or [])]
    if not nonce:
        return {"ok": False, "reason": "no decision link is outstanding for "
                                       "this approval"}
    import hmac as _hmac
    # The proposition hash is read from the row NOW, not from the URL. A
    # proposition that changed since the link was minted therefore produces a
    # different expected signature, and the decision is refused rather than
    # applied to content the executive was never shown.
    phash = ap.get("proposition_hash") or ""
    if not _hmac.compare_digest(
            decision_token(approval_uuid, action, str(executive_id), nonce,
                           phash), token):
        # Covers a forged token, a superseded issuance -- a link from before the
        # last reminder carries the old nonce -- and a proposition that moved
        # after the link went out.
        return {"ok": False, "reason": "this link is invalid, has been "
                                       "superseded by a newer notification, or "
                                       "the economic proposition it was issued "
                                       "for has changed"}
    if str(executive_id) not in recipients:
        return {"ok": False, "reason": "this link was not issued to that "
                                       "executive"}
    issued = ap.get("decision_link_issued_at")
    if issued is not None:
        age_h = (datetime.now(timezone.utc) - issued).total_seconds() / 3600.0
        if age_h > GOV_LINK_TTL_HOURS:
            return {"ok": False, "reason": f"this link expired "
                    f"({int(age_h)}h old; links are valid for "
                    f"{int(GOV_LINK_TTL_HOURS)}h). Decide in the governance "
                    f"console, or wait for the next reminder."}
    ex = gp.executive_by_id(str(executive_id))
    if not ex:
        return {"ok": False, "reason": "that executive no longer exists"}
    if not ex.get("eligible"):
        # The session path already refuses an ineligible executive. The email
        # path used to skip this check entirely, so a revoked executive's
        # outstanding links kept deciding.
        return {"ok": False, "reason": f"{ex.get('role_code')} is no longer an "
                                       f"eligible work owner and cannot decide"}
    chk = _authority_check(ap, ex.get("email"), via="session")
    if not chk.get("ok"):
        return {"ok": False, "reason": chk.get("reason")}
    return {"ok": True, "executive": ex, "role": chk.get("role")}


def clear_decision_links(approval_uuid: str) -> None:
    """Retire the outstanding issuance. Called when a row leaves 'pending', so
    a link cannot be replayed against a decided row even if the status check
    were ever loosened. Best-effort by design: failing to tidy a nonce must not
    fail a decision that already executed."""
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE action_approvals
                          SET decision_link_nonce=NULL,
                              decision_link_recipients=NULL,
                              decision_link_issued_at=NULL
                        WHERE approval_uuid=%(id)s::uuid
                          AND decision_link_nonce IS NOT NULL""",
                    {"id": approval_uuid})
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:                                    # noqa: BLE001
        logger.warning(f"[governance] could not retire decision link for "
                       f"{approval_uuid[:8]}: {exc}")


# ============================================================================
# Endpoints
# ============================================================================

router = APIRouter(tags=["governance"])


@router.get("/governance/status")
def governance_status():
    from app.core import approver_phones, governance_policy as gp
    pol = gp.list_policies()
    return {"enabled": ENABLED, "act_min": act_min(), "propose_min": propose_min(),
            "defaults": {"act_min": ACT_MIN, "propose_min": PROPOSE_MIN},
            "pending": len(pending()),
            # ACTIVATION: confidence no longer grants authority. These two
            # numbers are shown for what they still do — propose_min refuses
            # low-confidence writes; act_min is informational.
            "confidence_grants_authority": False,
            "policy_table": pol.get("available"),
            "decision_required": pol.get("decision_required"),
            "undeclared_write_capabilities": pol.get("undeclared_write_capabilities"),
            "sla_hours": gp.DEFAULT_SLA_HOURS, "escalation_role": gp.ESCALATION_ROLE,
            "authorities": gp.AUTHORITY_ROLES,
            "phone_codes": approver_phones.current(),
            "metrics": metrics()}


@router.get("/governance/my-approvals")
def governance_my_approvals(authority: str):
    """One authority's desk: pending, due soon, breached, escalated, recent."""
    return my_approvals(authority)


@router.get("/governance/work")
def governance_work():
    """Every open governance work item: pending approvals + live alerts."""
    from app.core import governance_alerts
    return {"approvals": pending(), "alerts": governance_alerts.list_alerts(),
            "metrics": metrics(), "alert_metrics": governance_alerts.metrics()}


@router.get("/governance/metrics")
def governance_metrics_api():
    from app.core import governance_alerts
    return {"approvals": metrics(), "alerts": governance_alerts.metrics()}


@router.post("/governance/sla-sweep")
def governance_sla_sweep():
    """Breach + escalate overdue approvals, recover stranded executions,
    escalate overdue alerts. Also runs every 15 minutes on the scheduler."""
    from app.core import governance_alerts
    return {"approvals": sla_sweep(), "alerts": governance_alerts.sweep_sla()}


class _Delegate(BaseModel):
    to_role: str
    decided_by: Optional[str] = None     # ignored — the signed-in executive delegates
    reason: str
    code: Optional[str] = None
    content_digest: Optional[str] = None


@router.post("/governance/delegate/{approval_uuid}")
def governance_delegate(request: Request, approval_uuid: str, body: _Delegate):
    ex = _bound_authority(request)
    return delegate(approval_uuid, body.to_role, ex["email"], body.reason,
                    code=body.code, digest=body.content_digest)


# ── Policy-as-data endpoints (audit #4) ──────────────────────────────────────

class _PolicyBody(BaseModel):
    value: float
    # Accepted and IGNORED, like _PolicyChange.updated_by. The actor is the
    # signed-in executive; a body-supplied name was how an ops token signed its
    # own change as somebody else.
    updated_by: Optional[str] = None
    reason: Optional[str] = None


@router.get("/governance/policies")
def governance_policies():
    """Every known policy: its effective value and where it comes from."""
    rows = _policy_rows()
    out = []
    for key, spec in _KNOWN_POLICIES.items():
        out.append({"key": key, "description": spec["description"],
                    "effective": policy_value(key),
                    "default": spec["default"](),
                    "source": "db" if key in rows else "default",
                    "bounds": [spec.get("min"), spec.get("max")]})
    unknown = [k for k in rows if k not in _KNOWN_POLICIES]
    return {"policies": out, **({"unknown_rows": unknown} if unknown else {})}


@router.put("/governance/policies/{key}")
def governance_policy_put(request: Request, key: str, body: _PolicyBody):
    from app.core import governance_policy as gp
    ex = gp.bound_authority(request)
    spec = _KNOWN_POLICIES.get(key)
    if not spec:
        return {"ok": False, "error": f"unknown policy '{key}' — known: "
                                      f"{sorted(_KNOWN_POLICIES)}"}
    v = float(body.value)
    if not (spec.get("min", v) <= v <= spec.get("max", v)):
        return {"ok": False, "error": f"value {v} outside bounds "
                                      f"[{spec.get('min')}, {spec.get('max')}]"}
    if spec.get("int"):
        v = int(v)
    # the act/propose band must stay a band
    if key == "gov.act_min" and v < propose_min():
        return {"ok": False, "error": f"act_min {v} would fall below "
                                      f"propose_min {propose_min()}"}
    if key == "gov.propose_min" and v > act_min():
        return {"ok": False, "error": f"propose_min {v} would exceed "
                                      f"act_min {act_min()}"}
    # WIDENING IS A DECISION, NOT AN UPDATE. Raising gov.hitl_amount sends
    # fewer things to a human; raising brand.max_discount_pct permits deeper
    # discounts; lowering gov.act_min auto-executes more. Each of those is a
    # bigger act than approving one proposal, and each was reachable with an
    # ops token. Tightening any of them still applies directly.
    before = policy_value(key)
    widening = gp.classify_tunable_change(key, before, v)
    reason = (body.reason or "").strip()
    if widening:
        if not reason:
            return {"ok": False, "error": "a reason is required to weaken a "
                                          "governance control"}
        aid = propose("policy.widen", "governance_policies",
                      {"scope": "tunable", "policy_key": key,
                       "changes": {"value": v}, "reason": reason,
                       "requested_by": ex["email"], "widening": widening},
                      confidence=1.0, severity="high")
        return JSONResponse(status_code=202, content={
            "ok": False, "requires_approval": True, "approval_uuid": aid,
            "widening": widening,
            "approver_role": gp.policy_for("policy.widen").get("approver_role"),
            "detail": "This weakens a governance control, so it is itself a "
                      "governed decision. Nothing has changed yet."})
    write_policy_value(key, v, ex["email"], spec["description"])
    gp.record_policy_change(
        scope="tunable", policy_key=key, field="value", old_value=before,
        new_value=v, widening=False, widening_reason=None,
        actor_email=ex["email"], actor_role=ex.get("role_code"),
        reason=reason or "tightened a governance control")
    logger.info(f"[governance] policy {key} → {v} (by {ex['email']})")
    return {"ok": True, "key": key, "effective": policy_value(key),
            "source": "db", "changed_by": ex["email"]}


def write_policy_value(key: str, v: Any, actor: str,
                       description: Optional[str] = None) -> None:
    """The ONLY writer of governance_policies. Separated from the endpoint so
    the approved policy.widen execution and the direct tightening path share one
    implementation -- two writers would be two places for the widening gate to
    be missing from one of them."""
    spec = _KNOWN_POLICIES.get(key) or {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO governance_policies
                     (policy_key, value, description, updated_by)
                   VALUES (%s, %s::jsonb, %s, %s)
                   ON CONFLICT (policy_key) DO UPDATE SET
                     value=EXCLUDED.value, updated_by=EXCLUDED.updated_by,
                     updated_at=now()""",
                (key, json.dumps(v), description or spec.get("description", ""),
                 actor))
        conn.commit()
    finally:
        conn.close()
    invalidate_policy_cache()


@router.delete("/governance/policies/{key}")
def governance_policy_delete(request: Request, key: str):
    """Remove the override — the env/code default applies again.

    Bound to an executive because removing an override CHANGES the effective
    value, and the direction it changes in is not knowable from the verb."""
    from app.core import governance_policy as gp
    ex = gp.bound_authority(request)
    before = policy_value(key)
    spec = _KNOWN_POLICIES.get(key)
    if not spec:
        return {"ok": False, "error": f"unknown policy '{key}' — known: "
                                      f"{sorted(_KNOWN_POLICIES)}"}
    after = spec["default"]()        # the default's VALUE; it is stored as a callable
    widening = gp.classify_tunable_change(key, before, after)
    if widening:
        aid = propose("policy.widen", "governance_policies",
                      {"scope": "tunable", "policy_key": key,
                       "changes": {"value": after},
                       "reason": "remove the override, reverting to the default",
                       "requested_by": ex["email"], "widening": widening},
                      confidence=1.0, severity="high")
        return JSONResponse(status_code=202, content={
            "ok": False, "requires_approval": True, "approval_uuid": aid,
            "widening": widening,
            "detail": "Removing this override would weaken the control, so it "
                      "is itself a governed decision."})
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM governance_policies WHERE policy_key=%s",
                        (key,))
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    invalidate_policy_cache()
    gp.record_policy_change(
        scope="tunable", policy_key=key, field="value", old_value=before,
        new_value=policy_value(key), widening=False, widening_reason=None,
        actor_email=ex["email"], actor_role=ex.get("role_code"),
        reason="override removed; the default applies again")
    return {"ok": True, "removed": n, "key": key,
            "effective": policy_value(key), "source": "default",
            "changed_by": ex["email"]}


@router.get("/governance/queue")
def governance_queue():
    return {"pending": pending()}


@router.get("/governance/history")
def governance_history(limit: int = 30):
    return {"history": history(limit)}


class _DeleteBody(BaseModel):
    ids: List[str]
    reason: Optional[str] = None
    deleted_by: Optional[str] = None


@router.post("/governance/history/delete")
def governance_history_delete(request: Request, body: _DeleteBody):
    """Clear decided rows (executed/failed/rejected/expired) out of the queue.

    NOT destructive any more. trg_action_approvals_deletion_log archives the
    whole row into governed_deletions first, so this removes a decision from
    the working list without destroying the record that it happened — and
    restore_governed_deletion() can put one back. See
    sql/governance_history_audit.sql for why that record matters: these rows
    are the ONLY trace of a governed decision anywhere in the database.

    Pending actions can never be deleted — they must be approved or rejected
    first.

    BOUND (N-02). The archive means nothing is lost, so this is not tampering —
    but "who cleared the record of that approval" is a question the archive can
    only answer if a real identity reached it, and `deleted_by` came from the
    request body on a route a machine token could call.
    """
    ex = _bound_authority(request)
    ids = [i for i in (body.ids or []) if i]
    if not ids:
        return {"deleted": 0}

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # An EXECUTED row records a human authorising a real change. It may
            # still be cleared — the archive makes that safe — but not silently:
            # the reason is captured in the archive alongside the row, so the
            # question "who cleared the record of that approval, and why" has an
            # answer that does not depend on someone remembering.
            cur.execute(
                "SELECT count(*) FROM action_approvals "
                "WHERE approval_uuid = ANY(%s::uuid[]) AND status = 'executed'",
                (ids,))
            executed = cur.fetchone()[0]
            if executed and not (body.reason or "").strip():
                raise HTTPException(
                    status_code=422,
                    detail=f"{executed} of these rows are 'executed' — they "
                           f"record an authorised action. Give a reason to "
                           f"clear them (the row is archived either way).")

            # The SESSION, not the body. body.deleted_by is inert.
            actor = ex["email"]
            # Read by log_governed_deletion(). The repair_key must NOT be
            # 'undeclared': that tier is purged after 30 days, which would
            # quietly undo the archive. A declared key is kept for a year.
            cur.execute("SET LOCAL app.repair_key = 'governance:history-delete'")
            cur.execute("SET LOCAL app.actor = %s", (actor[:120],))

            cur.execute(
                "DELETE FROM action_approvals "
                "WHERE approval_uuid = ANY(%s::uuid[]) AND status <> 'pending' "
                "RETURNING approval_uuid, status", (ids,))
            rows = cur.fetchall()
            n = len(rows)

            # Prove the archive actually happened in this same transaction
            # rather than trusting that the trigger is attached. If the
            # migration has not been applied, the delete is still destructive
            # and the caller must find out now, not at the next audit.
            cur.execute(
                "SELECT count(*) FROM governed_deletions "
                "WHERE table_name = 'action_approvals' "
                "  AND txid = txid_current()")
            archived = cur.fetchone()[0]
            if n and archived < n:
                conn.rollback()
                raise HTTPException(
                    status_code=500,
                    detail="refused: deleting these rows would not have been "
                           "archived (apply sql/governance_history_audit.sql). "
                           "Nothing was deleted.")
        conn.commit()
        logger.info(f"[governance] cleared {n} decided history row(s) by "
                    f"{actor} ({executed} executed); archived to "
                    f"governed_deletions")
        return {"deleted": n, "requested": len(ids), "archived": archived,
                "executed_cleared": executed, "recoverable": True}
    finally:
        conn.close()


class _Decision(BaseModel):
    # `decided_by` is KEPT FOR WIRE COMPATIBILITY AND IGNORED. The authority a
    # decision is recorded against is the executive the request is SIGNED IN
    # as (plan §6, §26.7) — a request body cannot choose whose decision this is,
    # which is the whole point of binding identity.
    decided_by: Optional[str] = None
    reason: Optional[str] = None
    # Approving only: the authenticator code, and the content_digest that came with
    # the queue entry the approver was looking at.
    code: Optional[str] = None
    content_digest: Optional[str] = None


def _bound_authority(request: Request) -> Dict[str, Any]:
    """The executive this request is authenticated as, or a 403 that says how to
    become one.

    An admin TOKEN carries no session, and an admin session that is not an
    executive is not an authority. Both may read every desk; neither may decide.
    Refusing here rather than recording the decision is the difference between
    "an executive approved this" being a fact and being a UI selection."""
    from app.core import governance_policy as gp
    ex = gp.session_authority(request)
    if not ex:
        sess = getattr(getattr(request, "state", None), "session", None) or {}
        who = sess.get("identifier") or "an admin token"
        raise HTTPException(
            status_code=403,
            detail=(f"Decisions are bound to the signed-in executive. This request is "
                    f"authenticated as {who}, which is not one of the approval "
                    f"authorities ({', '.join(gp.AUTHORITY_ROLES)}). Sign in with the "
                    f"executive's own credential — an administrator cannot decide on "
                    f"an executive's behalf."))
    if not ex.get("eligible"):
        raise HTTPException(
            status_code=403,
            detail=(f"{ex['role_code']} {ex['full_name']} is signed in but is not an "
                    f"eligible work owner yet (no active membership). Grant it before "
                    f"deciding, so the decision has an accountable owner."))
    return ex


@router.post("/governance/approve/{approval_uuid}")
async def governance_approve(request: Request, approval_uuid: str,
                             body: _Decision = _Decision()):
    ex = _bound_authority(request)
    res = await approve(approval_uuid, ex["email"], body.reason,
                        via="session", actor=ex["email"],
                        code=body.code, digest=body.content_digest)
    if res.get("refused") == "authority":
        raise HTTPException(status_code=403, detail=res.get("error"))
    return res


@router.post("/governance/reject/{approval_uuid}")
def governance_reject(request: Request, approval_uuid: str,
                      body: _Decision = _Decision()):
    ex = _bound_authority(request)
    res = reject(approval_uuid, ex["email"], body.reason, via="session",
                 actor=ex["email"])
    if res.get("refused") == "authority":
        raise HTTPException(status_code=403, detail=res.get("error"))
    return res


@router.post("/governance/undo/{approval_uuid}")
async def governance_undo(request: Request, approval_uuid: str,
                          body: _Decision = _Decision()):
    """Reports that Undo is not available in this release; see undo().

    BOUND (N-02). Reversing a decision an executive made is at least as
    consequential as making one, and this took `decided_by` from the request
    body on a route an ops token could reach -- so a machine could undo a CEO
    decision and record someone else as having done it."""
    ex = _bound_authority(request)
    return await undo(approval_uuid, ex["email"], body.reason)


@router.post("/governance/expire")
def governance_expire():
    """RETIRED name, kept for callers: runs the SLA sweep. Nothing expires.

    Deliberately NOT bound to an executive: it decides nothing. It is the same
    sweep the scheduler runs every 15 minutes, and requiring a human session
    would mean the scheduler could not call it. Left machine-callable because
    the audit answer -- "what did this change" -- is "a breach was declared",
    which is an observation, not an authorisation."""
    return expire_stale()


@router.post("/governance/renotify")
def governance_renotify(request: Request, to: Optional[str] = None,
                        limit: int = 20, action_type: Optional[str] = None):
    """Re-send informative approval emails for pending items (current template).
    ?to= overrides the recipient (testing); ?action_type= filters; ?limit= caps.
    Never executes or changes a decision.

    BOUND since N-01 changed what this does. It used to only re-send mail; it
    now RE-MINTS decision links, which invalidates the ones the executives are
    holding. An unbound caller could therefore repeatedly kill every outstanding
    link -- a denial of service against the decision path, delivered as a helpful
    reminder. Binding it also puts a name on a bulk send."""
    _ = _bound_authority(request)
    return renotify_pending(to=to, limit=limit, action_type=action_type)


@router.post("/governance/critique/{approval_uuid}")
async def governance_critique_one(approval_uuid: str):
    """(Re)run the independent critic on one approval — e.g. after resolving a
    complaint, to refresh the verdict before deciding."""
    import asyncio as _aio
    from app.core import critic
    return await _aio.to_thread(critic.review, approval_uuid)


@router.post("/governance/critique")
async def governance_critique_backfill():
    """Critique every live pending approval that has none yet."""
    import asyncio as _aio
    from app.core import critic
    return await _aio.to_thread(critic.review_pending)


# ── Public one-click decision endpoint (token IS the auth) ──────────────────

public_router = APIRouter(tags=["governance-public"])

_DECIDE_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title></head>
<body style="font-family:Arial,Helvetica,sans-serif;background:#eef1f6;margin:0;padding:40px 16px;">
<div style="max-width:460px;margin:0 auto;background:#fff;border:1px solid #e1e6ef;border-radius:8px;padding:28px;">
<div style="font-family:Georgia,serif;font-size:11px;letter-spacing:.22em;color:#b08a46;font-weight:700;text-transform:uppercase;">Conscestra CRM</div>
<h2 style="color:#15233f;margin:10px 0 6px;">{title}</h2>
<p style="color:#26304a;font-size:14px;line-height:1.55;">{body}</p>
</div></body></html>"""


@public_router.get("/governance/decide", response_class=HTMLResponse)
async def governance_decide_confirm(g: str = "", a: str = "", e: str = "",
                                    t: str = ""):
    """RENDER A CONFIRMATION. This endpoint does not decide anything.

    THE DEFECT THIS REPLACES (N-01). This was a GET that executed the governed
    action on sight. A GET is fetched by things that are not people: enterprise
    mail security scanners, URL-rewriting gateways, chat unfurlers, browser
    prefetchers, archiving crawlers. Any one of them, merely by SCANNING the
    message, approved the action — and the audit recorded a decision the
    executive never made. The mail is also BCC'd to a shared archive, so the
    set of machines that could reach the link was larger than the set of people
    entitled to.

    The split is the whole mitigation, and it needs no allow-list of user
    agents to maintain: a scanner follows links, it does not submit forms. The
    executive sees what they are deciding before they decide it, which is worth
    having on its own."""
    v = verify_decision_token(g, a, e, t)
    if not v.get("ok"):
        return HTMLResponse(_DECIDE_PAGE.format(
            title="Link not valid",
            body=f"{_esc(str(v.get('reason') or 'This decision link is invalid.'))}"
                 f"<br><br>Open the governance queue in the CRM and decide "
                 f"there, signed in as yourself."), status_code=403)
    from app.core import approver_phones
    phones = approver_phones.current()["state"]
    ap = _row(g, shown=phones in approver_phones.ASKS)
    if ap["status"] != "pending":
        return HTMLResponse(_DECIDE_PAGE.format(
            title="Already decided",
            body=f"This approval was already <b>{_esc(ap['status'])}</b>. "
                 f"Nothing further happened."))
    if phones == "suspended" and a == "approve":
        return HTMLResponse(_DECIDE_PAGE.format(
            title="Approving is suspended", body=_esc(_CODE_REFUSALS["suspended"])), status_code=409)
    ex = v["executive"]
    summ_html, _ = _action_summary(ap["action_type"], ap.get("params"), ap.get("proposition"))
    verb = "Approve" if a == "approve" else "Reject"
    colour = "#1e7c45" if a == "approve" else "#a33a3a"
    amount = float(ap.get("amount") or 0)
    amt = f" &middot; ${amount:,.0f}" if amount else ""
    digest = ap.get("content_digest") if a == "approve" else None
    if digest:
        summ_html += (f'<b>Everything this code approves</b><pre style="white-space:pre-wrap;'
                      f'overflow-wrap:anywhere;background:#f6f8fb;border:1px solid #e1e6ef;'
                      f'padding:10px;font-size:12px;">{_esc(_full_content(ap))}</pre>')
    code_field = (
        f'<input type="hidden" name="d" value="{_esc(digest)}">'
        f'<label style="display:block;margin-bottom:12px;">Code from your '
        f'authenticator app<br><input name="code" required inputmode="numeric" '
        f'autocomplete="one-time-code" pattern="[0-9 ]{{6,7}}" maxlength="7" '
        f'style="font-size:20px;letter-spacing:3px;width:130px;margin-top:5px;">'
        f'</label>') if digest else ""
    body = (
        f'<b>{_esc(ap["action_type"])}</b>{amt}<br>'
        f'<span style="color:#5b6478;font-size:13px;">Deciding as '
        f'{_esc(ex["role_code"])} {_esc(ex["full_name"])} '
        f'({_esc(ex["email"])})</span>'
        f'{summ_html}'
        f'<form method="post" action="/governance/decide" style="margin-top:18px;">'
        f'<input type="hidden" name="g" value="{_esc(g)}">'
        f'<input type="hidden" name="a" value="{_esc(a)}">'
        f'<input type="hidden" name="e" value="{_esc(e)}">'
        f'<input type="hidden" name="t" value="{_esc(t)}">'
        f'{code_field}'
        f'<button type="submit" style="background:{colour};color:#fff;border:0;'
        f'border-radius:5px;padding:11px 22px;font-size:15px;cursor:pointer;">'
        f'{verb} this action</button></form>'
        f'<p style="color:#8a93a6;font-size:12px;margin-top:14px;">'
        f'Nothing has happened yet. This link is valid for '
        f'{int(GOV_LINK_TTL_HOURS)}h from the notification that carried it, '
        f'decides only as the executive named above, and stops working once a '
        f'newer reminder is sent.</p>')
    return HTMLResponse(_DECIDE_PAGE.format(
        title=f"{verb}: {_esc(ap['action_type'])}", body=body))


@public_router.post("/governance/decide", response_class=HTMLResponse)
async def governance_decide_submit(request: Request):
    """DECIDE. Reached only by submitting the confirmation form above.

    The token is re-verified here rather than trusted from the GET: the two
    requests are independent, and a form that carried an already-checked flag
    would just move the bearer problem into a hidden input."""
    form = await request.form()
    g = str(form.get("g") or "")
    a = str(form.get("a") or "").strip().lower()
    e = str(form.get("e") or "")
    t = str(form.get("t") or "")
    v = verify_decision_token(g, a, e, t)
    if not v.get("ok"):
        return HTMLResponse(_DECIDE_PAGE.format(
            title="Link not valid",
            body=_esc(str(v.get("reason") or "This decision link is invalid."))),
            status_code=403)
    ap = _row(g)
    if ap["status"] != "pending":
        return HTMLResponse(_DECIDE_PAGE.format(
            title="Already decided",
            body=f"This approval was already <b>{_esc(ap['status'])}</b>. "
                 f"Nothing further happened."))
    ex = v["executive"]
    # decided_by is the AUTHORITY and decided_actor the AUTHENTICATED IDENTITY.
    # On this path they are the same named executive, which is the point: the
    # column that used to read 'email-link' with a NULL actor now reads a
    # person, and principal_for_decider therefore returns kind='user' honestly.
    if a == "approve":
        res = await approve(g, decided_by=ex["email"], via="email-link",
                            actor=ex["email"], code=str(form.get("code") or ""),
                            digest=str(form.get("d") or ""))
        ok = res.get("ok")
        if res.get("refused"):
            # Nothing was approved, so the page must not say that it was.
            return HTMLResponse(_DECIDE_PAGE.format(
                title="Not approved",
                body=f"<b>{_esc(ap['action_type'])}</b> was not approved: "
                     f"{_esc(str(res.get('error') or res['refused']))}"))
        return HTMLResponse(_DECIDE_PAGE.format(
            title="Approved &#10003;" if ok else "Approved — execution failed",
            body=(f"<b>{_esc(ap['action_type'])}</b> was approved by "
                  f"{_esc(ex['role_code'])} {_esc(ex['full_name'])} and "
                  f"{'executed' if ok else 'queued but FAILED to execute'}."
                  + (f"<br><br>{_esc(str((res.get('result') or {}).get('error') or ''))}"
                     if not ok else ""))))
    reject(g, decided_by=ex["email"], via="email-link", actor=ex["email"])
    return HTMLResponse(_DECIDE_PAGE.format(
        title="Rejected &#10003;",
        body=f"<b>{_esc(ap['action_type'])}</b> was rejected by "
             f"{_esc(ex['role_code'])} {_esc(ex['full_name'])}. "
             f"No action was taken."))
