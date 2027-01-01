"""The state of the phone codes (sql/approval_phone_code.sql), and the notices they need.

The database judges whether the protection is whole (fn_phone_code_status). The application asks it each time, and never concludes from the
existence of a function that approvals are protected.

  absent     not installed
  enforcing  codes are asked for; the Stage 1 identity exception and its end date still apply, because the CEO has not accepted the result
  active     accepted and whole
  suspended  a part is missing, changed or unreadable, or fewer than two phones work after acceptance: no approval by a person goes through
"""
import logging
import uuid
from typing import Any, Dict

from app.core.database import get_connection

logger = logging.getLogger("approver_phones")

ASKS = ("enforcing", "active")
TOLD = ("CEO", "CFO")
EVENTS = {"set_up": "An authenticator app was set up for your approvals", "replaced": "The phone for your approvals was replaced",
          "replaced_without_old_phone": "The phone for your approvals was replaced without a code from the old one",
          "stopped": "The phone for your approvals was stopped", "locked": "Approving is locked for you for 15 minutes",
          "stopped_after_wrong_codes": "The phone for your approvals stopped after 20 wrong codes"}


def status(cur) -> Dict[str, Any]:
    """{state, problems}. Any trace of the installation without an answer from it is 'suspended'."""
    cur.execute("""SELECT to_regprocedure('public.fn_phone_code_status()') IS NOT NULL,
                          to_regclass('public.approval_authenticators') IS NOT NULL OR to_regclass('public.approval_proofs') IS NOT NULL
                          OR to_regclass('public.approval_phone_acceptance') IS NOT NULL
                          OR to_regprocedure('public.fn_prove_approval(uuid, text, text, text)') IS NOT NULL,
                          coalesce(has_table_privilege(to_regclass('public.schema_migrations'), 'SELECT'), false)""")
    answers, traces, ledger = cur.fetchone()
    if not answers:
        if not traces and ledger:
            cur.execute("SELECT EXISTS (SELECT 1 FROM public.schema_migrations WHERE filename = 'approval_phone_code.sql')")
            traces = cur.fetchone()[0]
        return {"state": "suspended", "problems": ["the check itself is missing"]} if traces else {"state": "absent", "problems": []}
    cur.execute("SAVEPOINT phone_status")
    try:
        cur.execute("SELECT public.fn_phone_code_status()")
        said = cur.fetchone()[0]
        cur.execute("RELEASE SAVEPOINT phone_status")
        return said
    except Exception as exc:                                       # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT phone_status")
        logger.error("[approver_phones] the state cannot be read: %s", type(exc).__name__)
        return {"state": "suspended", "problems": ["the check cannot be run"]}


def current() -> Dict[str, Any]:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            return status(cur)
    finally:
        conn.close()


def sweep() -> Dict[str, Any]:
    """Every 15 minutes: tell an executive about each change to their phone, and the CEO and CFO once a day while approvals are suspended."""
    now = current()
    if now["state"] == "absent":
        return {"state": "absent", "notices": 0, "alerts": 0}
    alerts = _alert(now["problems"]) if now["state"] == "suspended" else 0
    try:
        notices = _notices()
    except Exception as exc:                                       # noqa: BLE001
        logger.error("[approver_phones] notices failed: %s", type(exc).__name__)
        notices = 0
    return {"state": now["state"], "notices": notices, "alerts": alerts}


def _alert(problems) -> int:
    from app.core import governance_policy as gp, identity_exception as ie
    title = "Approvals are suspended: their protection is incomplete"
    body = ("No approval by a person goes through until this is repaired. Rejecting works, and customers can still cancel their own orders. "
            "Found: " + "; ".join(problems) + ".")
    logger.error("[approver_phones] approvals suspended: %s", "; ".join(problems))
    n = 0
    for role in TOLD:
        who = gp.authority_owner(role)
        ref = str(uuid.uuid5(uuid.NAMESPACE_URL, f"approvals-suspended/{ie.today()}/{role}"))
        if who and ie.notify_once(who["owner_id"], title, body, {"kind": "approvals_suspended", "ref": ref, "role": role}):
            gp.email_authority(who, title, body, kind="escalation", ref=ref)
            n += 1
    return n


def _notices() -> int:
    """To the address the phone was set up for, and also to a new one. An unsent mail is tried again at the next sweep."""
    from app.core import governance_policy as gp, identity_exception as ie
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT v.event_id::text, v.event, v.happened_at, v.initiated_by, v.reason, v.notice_to, e.role_code, e.email_owner,
                                  (SELECT full_name FROM executives s WHERE s.executive_id = v.authorised_by),
                                  1 + floor(extract(epoch FROM now() - v.happened_at) / 3600)
                             FROM approver_phone_events v
                             JOIN (SELECT executive_id, role_code, COALESCE(owner_id, employee_uuid)::text AS email_owner FROM executives) e USING (executive_id)
                            WHERE v.outcome = 'in_force' AND v.notice_sent_at IS NULL ORDER BY v.happened_at LIMIT 50""")
            waiting = cur.fetchall()
    finally:
        conn.close()
    n = 0
    for event, what, at, by, reason, to, role, owner, second, hours in waiting:
        title = EVENTS[what]
        body = (f"{title}, on {at:%d %B %Y at %H:%M} UTC. Started by: {by}. Authorised by: {second or 'nobody'}. Reason given: {reason}. "
                f"If you did not expect this, tell the CEO and the CFO at once, by telephone or in person.")
        ie.notify_once(owner, title, body, {"kind": "approver_phone", "ref": event, "role": role})
        sent = []
        for address in to:
            ref = str(uuid.uuid5(uuid.NAMESPACE_URL, f"approver-phone/{event}/{address}"))
            # A failed send ends its ledger row, so a new try each hour needs a new number.
            r = gp.email_authority({"email": address, "auto_email_enabled": True, "role_code": role, "owner_id": owner}, title, body, kind="escalation",
                                   ref=ref, ordinal=int(hours))
            sent.append(bool(r.get("sent")) or r.get("why") == "already accepted")
        if all(sent):
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT fn_phone_notice_sent(%s::uuid)", (event,))
                conn.commit()
            finally:
                conn.close()
            n += 1
    return n
