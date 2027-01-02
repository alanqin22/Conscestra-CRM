"""Shared API authentication/authorization dependencies (security hardening #1).

Two FastAPI dependencies enforce identity at the edge of the API:

  require_admin    Protects the privileged COMMAND endpoints (agent-bus,
                   supervisor, notification-triage, governance, a2a, blackboard)
                   that can trigger mass mutations. Enforced whenever
                   ADMIN_API_TOKEN is configured — recommended in EVERY deployed
                   environment. Callers present the secret via the 'X-Admin-Token'
                   header (or 'Authorization: Bearer <token>'). The web frontend
                   never calls these endpoints, so enabling this NEVER breaks the
                   UI. Fails closed (403) once a token is set; constant-time compare.

  require_session  Protects the CRM DATA endpoints (the *-chat APIs). Validates a
                   user session issued by /auth/signin. GATED by API_AUTH_ENABLED
                   (default 0) so the current frontend keeps working until it sends
                   the session token — then flip the flag to enforce. Staged
                   rollout, mirroring the rest of this codebase.

CONFIG (env)
  ADMIN_API_TOKEN   ''   shared secret for admin/command endpoints (set a strong value)
  API_AUTH_ENABLED   0   1 = enforce user sessions on data endpoints (after the
                         frontend is updated to send 'Authorization: Bearer <token>')
"""
from __future__ import annotations

import logging
import os
import secrets
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request

logger = logging.getLogger("auth_dep")


def _flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


ADMIN_API_TOKEN = os.getenv("ADMIN_API_TOKEN", "").strip()
# Roles allowed to write. viewer + anonymous are read-only.
WRITE_ROLES = {"admin", "member"}

# THE REGISTRANT ROLE (AC-1 interim containment).
#
# Public signup creates a credential, and until this role existed every new
# credential took the column default, `viewer`. The data gate grants every read
# to any valid session, so registering was sufficient to read the whole CRM
# under the locked posture. Staff accounts are created by the same signup and
# then promoted by an administrator, so nothing in the credential distinguished
# a member of staff from a member of the public.
#
# `registrant` is what signup now assigns. It identifies a person and entitles
# them to nothing behind the data gate; an administrator promotes it through
# the existing user administration. It is also what an unrecognised stored role
# resolves to, so a value this code does not know can never become a role that
# reads or writes.
REGISTRANT_ROLE = "registrant"
KNOWN_ROLES = frozenset({"admin", "member", "viewer", REGISTRANT_ROLE})

# Two ways to choose the data-endpoint posture, in priority order:
#   1) API_SECURITY_MODE — a single switch (recommended; foolproof):
#        open        → no auth (anyone read + write)
#        public-read → anyone READS; create/update/delete need an Admin/writer login
#        locked      → every data call requires a login (full lockdown)
#   2) Otherwise fall back to the individual flags API_AUTH_ENABLED / API_PUBLIC_READ.
_MODE = os.getenv("API_SECURITY_MODE", "").strip().lower().replace("_", "-")

# Every value each posture answers to. Named rather than inlined because the
# release guard has to distinguish "not configured" from "configured wrong",
# and those are the same `else` branch below.
_MODE_OPEN = ("open", "off")
_MODE_PUBLIC = ("public-read", "publicread", "read")
_MODE_LOCKED = ("locked", "lockdown", "full", "strict")
_MODE_KNOWN = _MODE_OPEN + _MODE_PUBLIC + _MODE_LOCKED

# A MODE NOBODY RECOGNISES MEANS 'open', AND THAT IS THE TRAP.
#
# The fallback below is correct for an UNSET mode — it is the documented legacy
# path. It is catastrophic for a MISSPELLED one. `API_SECURITY_MODE=blocked`
# reads like lockdown, matches nothing, falls through to API_AUTH_ENABLED /
# API_PUBLIC_READ — neither of which is set in a deployment that chose the
# single-switch form — and both default to 0. Posture: `open`. No auth at all,
# writes included, silently, from a string an operator wrote to TIGHTEN
# security.
#
# The value cannot simply be rejected here: raising at import would take down a
# running deployment over a typo, and this module is imported by everything.
# So the mistake is RECORDED and release_guard refuses to start on it — the
# same division of labour the calendar-feed control already uses. Accepted
# spellings: open|off · public-read|publicread|read · locked|lockdown|full|strict
SECURITY_MODE_RAW = _MODE
SECURITY_MODE_UNRECOGNISED = _MODE if (_MODE and _MODE not in _MODE_KNOWN) else ""

if _MODE in _MODE_OPEN:
    API_AUTH_ENABLED, API_PUBLIC_READ = False, False
elif _MODE in _MODE_PUBLIC:
    API_AUTH_ENABLED, API_PUBLIC_READ = True, True
elif _MODE in _MODE_LOCKED:
    API_AUTH_ENABLED, API_PUBLIC_READ = True, False
else:
    API_AUTH_ENABLED = _flag("API_AUTH_ENABLED")
    API_PUBLIC_READ = _flag("API_PUBLIC_READ")

if SECURITY_MODE_UNRECOGNISED:
    logger.error(
        f"[security] API_SECURITY_MODE={SECURITY_MODE_UNRECOGNISED!r} is NOT a "
        f"recognised value and was IGNORED. The posture fell back to "
        f"API_AUTH_ENABLED/API_PUBLIC_READ. Accepted: "
        f"{', '.join(_MODE_KNOWN)}.")

_POSTURE = ("open" if not API_AUTH_ENABLED else
            "public-read" if API_PUBLIC_READ else "locked")
# Public name — surfaced via /auth-health so the frontend shim can adapt its
# sign-in notice (locked → "Back to Home"; public-read → "Continue browsing").
SECURITY_POSTURE = _POSTURE
logger.info(f"[security] data-endpoint posture: {_POSTURE} "
            f"(API_AUTH_ENABLED={int(API_AUTH_ENABLED)}, API_PUBLIC_READ={int(API_PUBLIC_READ)})")

# Two ways to express one posture, and the mode wins SILENTLY. An operator who
# sets API_AUTH_ENABLED=1 on the platform while a stale API_SECURITY_MODE sits
# beside it gets the mode's answer with no indication — so say which won.
_LEGACY_SET = [n for n in ("API_AUTH_ENABLED", "API_PUBLIC_READ")
               if os.getenv(n) is not None]
# Public name so the release guard can report the conflict without re-reading
# the environment — re-deriving the posture from os.environ is exactly the bug
# that made the guard misreport it.
POSTURE_CONFLICT = ", ".join(_LEGACY_SET) if (_MODE and _LEGACY_SET) else ""
if POSTURE_CONFLICT:
    logger.warning(
        f"[security] API_SECURITY_MODE={_MODE!r} is in force; "
        f"{POSTURE_CONFLICT} {'is' if len(_LEGACY_SET) == 1 else 'are'} "
        f"being IGNORED. Remove the legacy flag(s), or clear "
        f"API_SECURITY_MODE to use them.")

# Surface the posture once at import (startup) rather than per request.
if not ADMIN_API_TOKEN:
    logger.warning(
        "[security] ADMIN_API_TOKEN is unset — admin/command endpoints "
        "(/agent-bus, /supervisor, /notif-triage, /governance, /a2a, /blackboard) "
        "are NOT protected. Set ADMIN_API_TOKEN to lock them down."
    )
if not API_AUTH_ENABLED:
    logger.info(
        "[security] API_AUTH_ENABLED=0 — data (*-chat) endpoints accept "
        "unauthenticated calls (staged rollout; enable once the frontend sends "
        "the session token)."
    )


def _bearer(request: Request) -> Optional[str]:
    """Extract a token from 'Authorization: Bearer <t>' or 'X-Session-Token'."""
    h = request.headers.get("authorization") or ""
    if h[:7].lower() == "bearer ":
        return h[7:].strip()
    return request.headers.get("x-session-token")


# Write operations a read-only ('viewer') role may NOT perform. Keyed off the
# explicit 'mode'/'action' in the request body (the structured create/update/
# delete forms). Default-deny by listing writes; unknown/absent modes (NL reads,
# list/get/report/forecast) are allowed.
# ⚠ When adding a NEW write mode to any agent, add it here too — otherwise both
# the HTTP gate and the deep write guard treat it as a read, and an ANONYMOUS
# caller can run it from the NL bar. Two traps this list has fallen into before:
#   • WRAPPER MODES — sp_activities rewrites log_call/add_note/create_task/
#     schedule_meeting/log_email → create and reopen → update INSIDE the
#     function. The guard only ever sees the pre-rewrite name, so the wrapper
#     must be listed BY NAME; matching 'create' is not enough.
#   • p_action VERBS — sp_orders branches on p_action (add_item, soft_delete,
#     update_header, …), which the guard reads alongside p_mode.
# Coverage test: `python scratch/test_write_modes.py` re-derives the write modes
# from sp/*.sql and fails on anything missing here. Run it after touching an SP.
WRITE_MODES = {
    "create", "update", "delete", "edit", "save", "remove", "add",
    "change_stage", "close_won", "close_lost", "convert", "qualify", "disqualify",
    "merge", "archive", "restore", "assign", "reassign", "snooze", "complete",
    "cancel", "approve", "reject", "send",
    "add_product", "update_product", "remove_product", "update_stock", "adjust",
    "show_lead_form", "show_lead_update_form",  # forms that lead to writes
    # Forms for the other entities — same reason as the lead forms above: the
    # form is the entry to a write, so a read-only caller is sent to sign in
    # rather than shown a form whose save would fail. (show_low_stock_form and
    # show_price_history_form are NOT here — those open read-only reports.)
    "show_account_form", "show_account_update_form",
    "show_contact_form", "show_contact_update_form",
    "show_opportunity_form", "show_opportunity_update_form",
    "show_opportunity_add_product_form", "show_opportunity_update_product_form",
    "show_order_form", "show_product_form", "show_bulk_stock_form",
    # WRAPPER MODES — sp_activities rewrites each of these into create/update
    # INSIDE the function ("WRAPPER MODES → CREATE / UPDATE"). The guard only
    # sees the pre-rewrite name in the SQL text, so they must be listed by name
    # or they read as harmless. 'complete' was already here; these were missed.
    "log_call", "log_email", "schedule_meeting", "create_task", "add_note",
    "reopen",
    # p_action verbs on sp_orders (the guard reads p_action as well as p_mode);
    # each writes orders / order_items / audit_log. 'restore' was already here.
    "add_item", "batch_update", "change_status", "hard_delete", "remove_item",
    "soft_delete", "update_header",
    # Direct writes: sp_store INSERTs order_items; sp_products UPDATEs products.
    "checkout_add_items", "bulk_adjust_stock",
    # Module-specific write modes (same names in the request body and in the
    # SQL's p_mode, so both the HTTP gate and the deep write guard catch them):
    "generate_invoice", "record_payment", "void_invoice",      # accounting
    "score",                                                   # leads
    "send_email", "send_template",                             # email
    "mark_read", "mark_unread", "mark_all_read",               # notifications
    "mark_all_unread", "click",
    "advance_statuses",                                        # orders
    "send_verification", "verify_email",                       # contacts
}


async def require_admin(request: Request) -> bool:
    """Gate privileged command endpoints.

    Accepts EITHER a machine/ops token (ADMIN_API_TOKEN via 'X-Admin-Token' or
    bearer) OR a logged-in session whose role is 'admin'. Fails closed (403) once
    any protection is configured; bypasses (with a startup warning) only when both
    ADMIN_API_TOKEN is unset AND API_AUTH_ENABLED=0 (local dev)."""
    # 1. machine/ops shared secret
    if ADMIN_API_TOKEN:
        provided = request.headers.get("x-admin-token") or _bearer(request) or ""
        if secrets.compare_digest(provided, ADMIN_API_TOKEN):
            return True
    # 2. human admin via session — accepted regardless of the data-endpoint
    #    posture (admin-only modules like Email must work in every mode).
    token = _bearer(request)
    sess = None
    if token:
        from app.agents.auth.router import get_session
        sess = get_session(token)
        if sess and sess.get("role") == "admin":
            request.state.session = sess
            return True
    # 3. dev bypass only when nothing is configured
    if not ADMIN_API_TOKEN and not API_AUTH_ENABLED:
        return True

    # A CREDENTIAL WAS PRESENTED AND IT IS NOT VALID -> 401, not 403.
    #
    # These are different failures and they need different fixes: 403 means
    # "you are who you say, but you may not do this" (sign in as someone else);
    # 401 means "re-authenticate" (sign in again). Returning 403 for an expired
    # session told an admin their ROLE was insufficient when the role was
    # correct and the token had simply lapsed — sending them to hunt for a
    # permission problem that did not exist.
    if token and not sess:
        raise HTTPException(
            status_code=401,
            detail="Session expired or invalid — please sign in again.")

    # No credential, or a valid session whose role is not admin: fails closed
    # as documented.
    raise HTTPException(status_code=403, detail="Admin authorization required")


async def require_governance_actor(request: Request) -> bool:
    """Gate for the GOVERNANCE surface — the smallest thing wider than admin.

    THE PROBLEM THIS SOLVES (activation plan §26.3). Governance decisions are
    bound to the signed-in executive, but the governance routers were gated by
    `require_admin`. An executive could therefore only reach their own approval
    queue by being a platform administrator, which grants them every admin
    endpoint in the product: data import, retention purges, the erasure paths,
    the capability registry, the agent studio. "You may approve a discount"
    should not imply "you may erase a customer".

    So this dependency admits exactly three callers, and nothing else:

        1. the ops/machine token  — unchanged; it may READ the governance
           surface. It still cannot DECIDE: `_bound_authority` refuses a
           request with no session, which is the invariant this whole stage
           exists to protect.
        2. an admin session       — unchanged, for operators.
        3. an ACTIVE EXECUTIVE's session, whatever its application role. This
           is the new part, and it is deliberately narrow: it opens the
           governance routers to the five authorities and nothing else in the
           platform. An executive credential can now carry a read-only
           application role and still decide governance, which is the
           separation the previous stage documented as unresolved.

    WHY NOT A NEW ROLE IN `auth_credentials`. A role would be a second place to
    say who is an executive, and the copy that drifts is the one nobody
    watches. `executives` already answers it, `session_authority` already reads
    it, and revoking an executive row revokes governance access in the same
    act — no orphaned grant left behind.
    """
    # 1 + 2: everything require_admin already accepts, with its own errors.
    try:
        return await require_admin(request)
    except HTTPException as admin_refusal:
        # 3: an active executive, identified by the session's own identifier.
        token = _bearer(request)
        if not token:
            raise
        from app.agents.auth.router import get_session
        sess = get_session(token)
        if not sess:
            raise
        from app.core import governance_policy as gp
        ex = gp.executive_for_identifier(sess.get("identifier"))
        if not ex:
            # Not an administrator and not an executive: the admin gate's own
            # message is the truthful one.
            raise admin_refusal
        request.state.session = sess
        logger.info(f"[security] governance access for {ex['role_code']} "
                    f"{sess.get('identifier')} (application role "
                    f"{sess.get('role')!r}, not admin)")
        return True


async def require_session(request: Request) -> Optional[Dict[str, Any]]:
    """Validate a CRM user session on data endpoints.

    No-op unless API_AUTH_ENABLED=1 (staged rollout). When enabled, requires a
    valid, non-expired session token from /auth/signin or returns 401. Stashes the
    session on request.state for downstream role checks (e.g. require_write)."""
    if not API_AUTH_ENABLED:
        return None
    # Lazy import avoids any import-order coupling with the auth router.
    from app.agents.auth.router import get_session
    token = _bearer(request)
    sess = get_session(token) if token else None
    if not sess:
        raise HTTPException(status_code=401, detail="Authentication required")
    request.state.session = sess
    return sess


async def session_if_present(request: Request) -> Optional[Dict[str, Any]]:
    """The caller's session if they have one, else None. NEVER raises.

    For a route that is PUBLIC but must render differently for a signed-in
    caller — today only /home-index, which shows opportunity counts to everyone
    and pipeline VALUE only to a session.

    Deliberately not `require_session` with the exception swallowed: that
    function's job is to refuse, and a caller that silently discards its refusal
    is how a gate stops being one. This has the opposite contract, and says so
    in its name.

    It reuses `_bearer` rather than re-reading the header, because a second
    place that decides what counts as a token is a second place to forget that
    'X-Session-Token' is also one."""
    from app.agents.auth.router import get_session
    token = _bearer(request)
    return get_session(token) if token else None


async def _request_mode(request: Request) -> Optional[str]:
    """Best-effort extract of the operation 'mode'/'action' from a JSON body.
    Returns None for non-JSON / bodyless requests (treated as a read)."""
    try:
        body = await request.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    ci = body.get("chatInput") if isinstance(body.get("chatInput"), dict) else {}
    mode = body.get("mode") or body.get("action") or ci.get("mode") or ci.get("action")
    return str(mode).strip().lower() if mode else None


async def require_write(request: Request) -> None:
    """Block 'viewer' (read-only) sessions from write operations. No-op unless
    API_AUTH_ENABLED=1. admin/member pass through; viewer is rejected only when the
    request carries an explicit write mode (the structured create/update/delete
    forms)."""
    if not API_AUTH_ENABLED:
        return
    sess = getattr(request.state, "session", None)
    role = (sess or {}).get("role", "member")
    if role != "viewer":
        return
    mode = await _request_mode(request)
    if mode and mode in WRITE_MODES:
        raise HTTPException(
            status_code=403,
            detail="Read-only (viewer) role: write operations are not permitted.",
        )


async def caller_can_write(request: Request) -> bool:
    """True when the caller may perform WRITE-like actions under the current
    posture. For NL-driven write paths that carry NO structured `mode` — e.g. the
    planner's 'plan: … confirm', which queues governance proposals — and which
    require_data_access therefore reads as a harmless read. Open posture → always
    True; otherwise a valid admin token OR a write-capable (admin/member) session."""
    if not API_AUTH_ENABLED:
        return True
    if ADMIN_API_TOKEN:
        provided = request.headers.get("x-admin-token") or _bearer(request) or ""
        if secrets.compare_digest(provided, ADMIN_API_TOKEN):
            return True
    from app.agents.auth.router import get_session
    sess = get_session(_bearer(request) or "")
    return (sess or {}).get("role", "anonymous") in WRITE_ROLES


def _enforce_public_read_limit(request: Request) -> None:
    """Throttle anonymous CRM reads; raise 429 past the ceiling.

    Best-effort by construction: a failure inside the limiter must never take
    down the read surface it is protecting, because the surface working is the
    product decision and the limit is a guard on it. A limiter that cannot
    count degrades to the previous behaviour — unlimited — and says so, rather
    than refusing traffic it failed to measure.
    """
    try:
        from app.core import rate_limit
        if not rate_limit.PUBLIC_READ_LIMIT_ENABLED:
            return
        ip = rate_limit.client_ip(request)
        count = rate_limit.public_read_ip.record(ip)
        if count <= rate_limit.PUBLIC_READ_MAX_PER_IP:
            return
    except HTTPException:
        raise
    except Exception as exc:                                # pragma: no cover
        logger.warning(f"[security] public-read limiter unavailable: {exc}")
        return

    # Logged at WARNING with the address: the first evidence that somebody is
    # walking the corpus rather than reading it is this line.
    logger.warning(
        f"[security] public-read limit hit: ip={ip} "
        f"{count}/{rate_limit.PUBLIC_READ_MAX_PER_IP} in "
        f"{rate_limit.PUBLIC_READ_WINDOW_SECONDS}s")
    raise HTTPException(
        status_code=429,
        detail="Too many requests. This demonstration environment limits "
               "anonymous browsing — please sign in for full access.",
        headers={"Retry-After": str(rate_limit.PUBLIC_READ_WINDOW_SECONDS)},
    )


async def require_data_access(request: Request) -> Optional[Dict[str, Any]]:
    """Unified data-endpoint gate (the demo-friendly model).

      • API_AUTH_ENABLED=0  → no enforcement (open).
      • API_PUBLIC_READ=1   → anyone may READ; a WRITE (structured mode in
        WRITE_MODES) requires a logged-in session whose role is in WRITE_ROLES
        (admin/member). Anonymous writes → 401 (login); viewer writes → 403.
      • API_PUBLIC_READ=0   → every data call requires a valid session (full
        lockdown), and writes still require a write-capable role.

    Replaces the require_session + require_write pair on the data routers."""
    if not API_AUTH_ENABLED:
        return None

    # Resolve the caller's role up front and stamp it on the request context, so
    # the in-agent write guard (write_guard.guard_query, called from execute_sp)
    # can block NL-driven writes even on requests the HTTP layer reads as a read.
    from app.agents.auth.router import get_session
    from app.core.write_guard import set_request_role
    sess = get_session(_bearer(request) or "")
    role = (sess or {}).get("role", "anonymous")
    set_request_role(role)
    # Tenancy (P4 Phase 0): stamp the caller's tenant into the request context so
    # get_connection routes to the right schema. No-op today (MULTI_TENANT_ENABLED=0
    # → resolve() ignores context and returns the default DSN + public schema).
    from app.core import tenancy
    tenancy.set_tenant((sess or {}).get("tenant_id") or tenancy.DEFAULT_TENANT_ID)
    if sess:
        request.state.session = sess

    # Principal (architecture review P1-2). The session was already resolved
    # here and then discarded below the HTTP edge: `write_guard` kept only the
    # ROLE, so two staff users with the same role were indistinguishable to
    # every layer underneath, and `a2a_dispatches` could not answer "who
    # initiated this".
    #
    # Stamped on a request-scoped ContextVar for the same reason the role is —
    # the orchestrator hands work to agents over an in-process ASGI transport,
    # and anything not carried in context is lost at that hop. `a2a.dispatch`
    # reads it when the caller supplied none.
    #
    # An anonymous read leaves it None, deliberately: reads may proceed without
    # a named initiator, WRITES MAY NOT, and that refusal belongs at the write
    # gate rather than here where it would break public browsing.
    from app.core.a2a import Principal, set_principal
    set_principal(Principal.from_session(sess))

    mode = await _request_mode(request)
    is_write = bool(mode and mode in WRITE_MODES)

    # Guest demo boundary. A guest session is signed in, so it would otherwise
    # skip the anonymous read limit below; it is a public entry point, so the
    # limit applies to it as well, together with the route allowlist and the
    # AI caps. The marker is inherited by in-process agent calls, which carry
    # no bearer token of their own.
    from app.core import guest_demo, public_visitor
    # Somebody known, unless this is a registrant, who counts as a visitor below.
    if sess and role != REGISTRANT_ROLE:
        public_visitor.mark_identified()
    if guest_demo.is_guest_session(sess):
        guest_demo.mark_guest()
    if guest_demo.is_guest_request():
        guest_demo.enforce(request, mode, _bearer(request) or "")
        if sess:
            _enforce_public_read_limit(request)

    # Registrant boundary. A registrant holds a valid session and no
    # entitlement, so it is treated exactly as an anonymous caller: under
    # public-read it may read within the anonymous limit, and wherever a
    # session is required it is refused. Without the limit, registering would
    # be a way to obtain the exemption that signed-in callers receive below.
    if role == REGISTRANT_ROLE:
        if API_PUBLIC_READ and not is_write:
            _enforce_public_read_limit(request)
            public_visitor.admit(request, mode)
            return None
        raise HTTPException(
            status_code=403,
            detail="Your account has no access to CRM data yet. An "
                   "administrator must activate it.")

    # Public reads: allow anonymous when nothing needs a session (role already
    # stamped above for the deep write guard).
    if API_PUBLIC_READ and not is_write:
        # …but not without limit. The only control standing between the demo
        # posture and a full enumeration of the CRM is this ceiling, so it is
        # enforced HERE — the single gate every data endpoint already passes
        # through — rather than per router, where a new endpoint would be
        # unprotected by default. Signed-in callers are exempt: `sess` means
        # the caller is identified, which is what the limit is a substitute for.
        if not sess:
            _enforce_public_read_limit(request)
            public_visitor.admit(request, mode)
        return None

    # From here a session is required (a structured write, or full-lockdown read).
    if not sess:
        raise HTTPException(status_code=401, detail="Authentication required")
    if is_write and role not in WRITE_ROLES:
        raise HTTPException(
            status_code=403,
            detail="Your role is read-only — only Admin/authorized users may "
                   "create, update, or delete records.",
        )
    return sess
