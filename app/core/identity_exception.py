"""The end date of the Stage 1 identity exception, its reminders, and what happens without a new decision.

Until Stage 2 the application cannot prove that an approval came from the executive it names (G2/G3). The owner accepted that for the action
types in mode 'executive' until ENDS. The CEO and the CFO are reminded before that date. From the day after it, an executive's decision on those
types is refused, so the exception cannot continue unnoticed.

The exception ends early only when the CEO has accepted the phone codes in the database (sql/approval_phone_code.sql, state 'active'): that proof
then replaces it. Installing them is not enough, and if the protection is incomplete later, the end date and the reminders apply again.

Continuing needs a new signed decision: a release that changes ENDS, or the database owner moving the types to owner release. A customer's own
cancellation does not depend on this exception, because the customer's verified code proves it, and it keeps working.

The reminders have their own schedule. GOV_REESCALATE_HOURS and GOV_OWNER_REMIND_FRACTION, which quiet repeated approval mail, do not apply.
"""
import json
import logging
import uuid
from datetime import date, datetime
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("identity_exception")

ENDS = date(2027, 3, 31)                    # the last day it applies, Toronto time
DECISION = "Stage 1 decision record, section 3"
REMIND_DAYS = (60, 30, 14, 7, 3, 1, 0)      # days left; afterwards once a week until it is decided
ROLES = ("CEO", "CFO")


def today() -> date:
    return datetime.now(ZoneInfo("America/Toronto")).date()


def lapsed(on: Optional[date] = None) -> bool:
    return (on or today()) > ENDS


def milestone(on: Optional[date] = None) -> Optional[int]:
    """The reminder that is due: the smallest listed number of days not below the days left, or minus the weeks since the end."""
    left = (ENDS - (on or today())).days
    if left < 0:
        return -1 - (-left - 1) // 7
    due = [d for d in REMIND_DAYS if d >= left]
    return min(due) if due else None


def _text(on: date) -> tuple:
    left = (ENDS - on).days
    if left < 0:
        return ("Action needed: the approval exception has ended",
                f"The Stage 1 identity exception ended on {ENDS:%d %B %Y}. Executive decisions on the affected action types are now refused. "
                f"Customers can still cancel their own orders. Decide: renew it by a signed decision, or move the types to owner release ({DECISION}).")
    when = "today" if left == 0 else f"in {left} day{'s' if left != 1 else ''}"
    return (f"Decision needed: the approval exception ends {when}",
            f"The Stage 1 identity exception ends on {ENDS:%d %B %Y}. Without a signed decision before then, executive decisions on the affected "
            f"action types will be refused from the next day. Choose: finish the Stage 2 identity controls, renew the exception, or move the types "
            f"to owner release ({DECISION}).")


def remind(on: Optional[date] = None) -> Dict[str, Any]:
    """Send the due reminder once to each accountable executive. Called by the 15-minute governance sweep."""
    from app.core import governance_policy as gp
    on = on or today()
    step = milestone(on)
    from app.core import approver_phones
    if step is None or approver_phones.current()["state"] == "active":
        return {"due": None, "sent": []}
    title, body = _text(on)
    sent = []
    for role in ROLES:
        who = gp.authority_owner(role)
        if not who:
            logger.error("[identity_exception] no eligible %s to remind that the exception ends on %s", role, ENDS)
            continue
        ref = str(uuid.uuid5(uuid.NAMESPACE_URL, f"identity-exception/{ENDS}/{step}/{role}"))
        about = {"kind": "identity_exception", "ref": ref, "ends": str(ENDS), "step": step, "role": role}
        if notify_once(who["owner_id"], title, body, about):
            mail = gp.email_authority(who, title, body, kind="escalation", ref=ref)
            sent.append({"role": role, "email": mail})
            logger.warning("[identity_exception] %s reminded: %s", role, title)
    return {"due": step, "sent": sent}


def notify_once(owner_id: str, title: str, body: str, about: Dict[str, Any]) -> bool:
    """One in-app notice per (kind, ref). True when it was written now. The notification row decides whether the notice was given, so the mail
    cannot repeat when the mail ledger is unavailable."""
    from app.core.database import get_connection
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('identity_exception'))")
            cur.execute("SELECT 1 FROM notifications WHERE metadata->>'kind' = %s AND metadata->>'ref' = %s LIMIT 1", (about["kind"], about["ref"]))
            new = cur.fetchone() is None
            if new:
                cur.execute("SELECT emit_event('governance.alert_escalated', 'alert', %s::uuid, %s::jsonb, NULL, 'governance')", (about["ref"], json.dumps(about)))
                cur.execute("""INSERT INTO notifications (employee_uuid, event_uuid, channel, status, title, body, metadata)
                               VALUES (%s::uuid, %s, 'in_app', 'pending', %s, %s, %s::jsonb)""", (owner_id, cur.fetchone()[0], title, body, json.dumps(about)))
        conn.commit()
        return new
    finally:
        conn.close()
