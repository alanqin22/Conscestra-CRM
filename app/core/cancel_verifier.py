"""The customer's proof for a cancellation, issued and checked by the database.

Uses the login crm_cancel_verifier, which can run three functions and read no table. The application's own login, crm_app, can run none of them:
it could otherwise supply its own proof (governance/sql/cancellation_independent_proof.sql, S1-R18). Without CANCEL_VERIFIER_PASSWORD nothing is
issued and the customer is passed to a person.
"""
import logging
import os
from typing import Any, Dict, Optional

import psycopg2
from psycopg2.extras import RealDictCursor

logger = logging.getLogger("cancel_verifier")
LOGIN = "crm_cancel_verifier"


class Unavailable(Exception):
    """No proof can be issued or checked now. Never means that a code was wrong."""


def configured() -> bool:
    return bool(os.getenv("CANCEL_VERIFIER_PASSWORD", "").strip())


def _call(sql: str, params: Dict[str, Any]) -> Dict[str, Any]:
    from app.core import tenancy
    if not configured():
        raise Unavailable("CANCEL_VERIFIER_PASSWORD is not set")
    conn = None
    try:
        # The application's own address, with this login in place of its own.
        conn = psycopg2.connect(tenancy.resolve()[0], user=LOGIN, password=os.environ["CANCEL_VERIFIER_PASSWORD"].strip(),
                                connect_timeout=5, application_name="conscestra-cancel-verifier")
        # Autocommit: a wrong answer is counted before the caller can fail.
        conn.autocommit = True
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET statement_timeout = '10s'")
            cur.execute(sql, params)
            return dict(cur.fetchone() or {})
    except psycopg2.errors.UndefinedFunction:
        raise Unavailable("governance/sql/cancellation_independent_proof.sql is not applied to this database") from None
    except psycopg2.OperationalError as exc:
        # The class only: a connection message can hold the address and the login.
        raise Unavailable(f"the verifier login could not connect or did not answer ({type(exc).__name__})") from None
    except psycopg2.Error as exc:
        raise Unavailable(f"the database refused the request ({exc.pgcode})") from None
    finally:
        if conn is not None:
            conn.close()


def issue(order_id: Any, channel: str, reason: Optional[str] = None, reason_detail: Optional[str] = None) -> Dict[str, Any]:
    """status, verification_id, code, destination, expires_in. The database chooses the destination from the order's contact."""
    return _call("SELECT status, verification_id::text, code, destination, expires_in FROM public.fn_cancel_issue(%(o)s::uuid, %(c)s, %(r)s, %(d)s)",
                 {"o": str(order_id), "c": channel, "r": reason, "d": reason_detail})


def confirm(order_id: Any, channel: str, code: str) -> Dict[str, Any]:
    """status, verification_id, attempts_left, reason, reason_detail."""
    return _call("SELECT status, verification_id::text, attempts_left, reason, reason_detail FROM public.fn_cancel_confirm(%(o)s::uuid, %(c)s, %(k)s)",
                 {"o": str(order_id), "c": channel, "k": code or ""})


def abandon(verification_id: str) -> None:
    """End a code whose message could not be sent."""
    try:
        _call("SELECT public.fn_cancel_abandon(%(v)s::uuid)", {"v": str(verification_id)})
    except Unavailable as exc:
        logger.warning("[cancel_verifier] could not end an unsent code: %s", exc)


def ready() -> bool:
    """Can this service issue a code now? For the status page: signs in, issues nothing."""
    try:
        return bool(_call("SELECT has_function_privilege('public.fn_cancel_issue(uuid, text, text, text)', 'EXECUTE') AS ok", {}).get("ok"))
    except Unavailable:
        return False
