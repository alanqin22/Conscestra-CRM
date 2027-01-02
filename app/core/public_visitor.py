"""What a visitor who has not signed in may cost.

With public reading on (API_PUBLIC_READ=1) a visitor can ask the agents
questions. The operations are listed in route_exposure.PUBLIC_READ_OPERATIONS.
The limit on page requests (auth_dep._enforce_public_read_limit) is sized for
browsing and does not bound AI cost, so this module adds:

  per address   AI questions in an hour. In memory, per worker; the address is
                not stored anywhere.
  per day       AI questions of all visitors together, counted in the database
                (sql/visitor_ai_usage.sql), so a restart or a second worker does
                not start a new count.
  per request   model calls one question may make, which bounds the fan-out of
                the orchestrator.

A question is counted at its first model call, in llm_meter, and not by the form
of the request: a request that names a `mode` can still reach the model.

FAILS CLOSED. If the daily count cannot be taken, the model is not called. Lists
and searches use no model and keep working.

WHO IS A VISITOR. The data gate decides, once per request, in auth_dep. The
first decision holds for the whole request, because the orchestrator calls the
other agents inside the process without the caller's token and would otherwise
turn a signed-in user into a visitor. Work the application starts itself
(scheduler, event bus, chat transports) enters through internal_call().

CONFIG (env). A value that is not a number means the default, 0 means none.
  VISITOR_AI_PER_ADDRESS        20    AI questions per address per hour
  VISITOR_AI_PER_DAY            200   AI questions per UTC day, all visitors
  VISITOR_LLM_CALLS_PER_REQUEST 8     model calls one request may make
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Optional, Union

from fastapi import HTTPException, Request

from app.core.llm_meter import LLMBudgetExceeded
from app.core.rate_limit import SlidingWindowLimiter, client_ip

logger = logging.getLogger("public_visitor")


def _limit(name: str, default: int) -> int:
    try:
        return max(int(os.getenv(name, "").strip()), 0)
    except ValueError:
        return default


AI_PER_ADDRESS = _limit("VISITOR_AI_PER_ADDRESS", 20)
AI_PER_DAY = _limit("VISITOR_AI_PER_DAY", 200)
LLM_CALLS_PER_REQUEST = _limit("VISITOR_LLM_CALLS_PER_REQUEST", 8)
WARN_SHARE = 0.8

ai_per_address = SlidingWindowLimiter(AI_PER_ADDRESS, 3600)

ADDRESS_MESSAGE = ("You have reached the number of AI questions for visitors in one hour. "
                   "Lists and searches still work. Please sign in for full access.")
DAY_MESSAGE = ("The AI assistant has reached today's limit for visitors. Lists and searches "
               "still work. Please try again tomorrow, or sign in for full access.")
UNAVAILABLE_MESSAGE = ("The AI assistant is not available to visitors at the moment. Lists and "
                       "searches still work. Please sign in for full access.")
REQUEST_MESSAGE = "This question has reached its AI limit."


class VisitorAILimitReached(LLMBudgetExceeded):
    """A visitor was refused a model call, before any provider was contacted.
    Call sites already handle LLMBudgetExceeded."""


class _Ticket:
    """The AI account of one visitor request. Mutable and shared, so that worker
    threads and in-process agent calls count on the same one."""

    __slots__ = ("address", "charged", "calls", "lock")

    def __init__(self, address: str) -> None:
        self.address, self.charged, self.calls = address, False, 0
        self.lock = threading.Lock()


_NOT_A_VISITOR = "identified"
_caller: ContextVar[Union[None, str, _Ticket]] = ContextVar("public_caller", default=None)
_address_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Who is calling
# ---------------------------------------------------------------------------
def mark_identified() -> None:
    """The request comes from a signed-in user or a guest session."""
    if _caller.get() is None:
        _caller.set(_NOT_A_VISITOR)


@contextmanager
def internal_call():
    """Around an agent call the application makes inside its own process. Leaves
    the decision of an outer request unchanged."""
    token = _caller.set(_NOT_A_VISITOR) if _caller.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _caller.reset(token)


def is_visitor() -> bool:
    return isinstance(_caller.get(), _Ticket)


def admit(request: Request, mode: Optional[str]) -> None:
    """Called by the data gate for a request it admits without an identity.

    Refuses an evident AI question with a clear message when a limit is already
    spent. The binding check is charge()."""
    if _caller.get() is None:
        _caller.set(_Ticket(client_ip(request)))
    ticket = _caller.get()
    if not isinstance(ticket, _Ticket) or ticket.charged or mode:
        return
    # Only the operations that are open to visitors: any other has a gate after
    # this one, and its refusal is the answer the caller should get.
    from app.core.route_exposure import PUBLIC_READ_OPERATIONS
    path = request.url.path.rstrip("/")
    if not path.endswith("-chat") or f"{request.method.upper()} {path}" not in PUBLIC_READ_OPERATIONS:
        return
    if ai_per_address.is_limited(ticket.address):
        raise HTTPException(status_code=429, detail=ADDRESS_MESSAGE, headers={"Retry-After": "3600"})
    used = used_today()
    if used is None:
        raise HTTPException(status_code=503, detail=UNAVAILABLE_MESSAGE)
    if used >= AI_PER_DAY:
        _count_refusal()
        raise HTTPException(status_code=429, detail=DAY_MESSAGE)


# ---------------------------------------------------------------------------
# The daily count
# ---------------------------------------------------------------------------
_TODAY = "(now() AT TIME ZONE 'utc')::date"


def _run(sql: str, params: tuple = ()) -> Optional[tuple]:
    from app.core.database import get_connection
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _take_one_today() -> bool:
    """Count one question if the day has room. One statement, so two requests
    cannot both take the last place."""
    if AI_PER_DAY < 1:
        return False
    return _run(f"""INSERT INTO public.visitor_ai_usage AS u (day, used) VALUES ({_TODAY}, 1)
                    ON CONFLICT (day) DO UPDATE SET used = u.used + 1 WHERE u.used < %s
                    RETURNING u.used""", (AI_PER_DAY,)) is not None


def _count_refusal() -> None:
    """For the alert and the health page. A failure changes nothing for the caller."""
    try:
        _run(f"""INSERT INTO public.visitor_ai_usage AS u (day, refused) VALUES ({_TODAY}, 1)
                 ON CONFLICT (day) DO UPDATE SET refused = u.refused + 1 RETURNING u.refused""")
    except Exception as exc:                                       # noqa: BLE001
        logger.warning(f"[visitor] refusal not counted: {str(exc).splitlines()[0][:160]}")


def usage_today() -> Optional[Dict[str, int]]:
    """{'used', 'refused'} for the current UTC day, or None if it cannot be read."""
    try:
        row = _run(f"""SELECT coalesce(max(used), 0), coalesce(max(refused), 0)
                       FROM public.visitor_ai_usage WHERE day = {_TODAY}""")
        return {"used": int(row[0]), "refused": int(row[1])}
    except Exception as exc:                                       # noqa: BLE001
        logger.warning(f"[visitor] daily count not readable: {str(exc).splitlines()[0][:160]}")
        return None


def installed() -> bool:
    """The table is there and this login may count in it. Raises if the database
    cannot be asked."""
    return bool(_run("""SELECT coalesce(bool_and(has_table_privilege(c.oid, p)), false)
                        FROM pg_class c, unnest(ARRAY['SELECT','INSERT','UPDATE']) p
                        WHERE c.oid = to_regclass('public.visitor_ai_usage')""")[0])


def used_today() -> Optional[int]:
    usage = usage_today()
    return None if usage is None else usage["used"]


def charge(caller: str) -> None:
    """Gate one model call or paid lookup. Does nothing unless a visitor asks.

    The first call of a request takes one question from the address and from the
    day. Every call counts against the ceiling of the request."""
    ticket = _caller.get()
    if not isinstance(ticket, _Ticket):
        return
    with ticket.lock:
        if ticket.calls >= LLM_CALLS_PER_REQUEST:
            logger.warning(f"[visitor] model calls of one request used up: caller={caller}")
            raise VisitorAILimitReached(REQUEST_MESSAGE)
        if not ticket.charged:
            with _address_lock:
                if ai_per_address.is_limited(ticket.address):
                    logger.warning(f"[visitor] address limit reached: caller={caller}")
                    raise VisitorAILimitReached(ADDRESS_MESSAGE)
                ai_per_address.record(ticket.address)
            try:
                taken = _take_one_today()
            except Exception as exc:
                logger.error(f"[visitor] daily count unavailable, AI refused: caller={caller} "
                             f"{str(exc).splitlines()[0][:160]}")
                raise VisitorAILimitReached(UNAVAILABLE_MESSAGE) from exc
            if not taken:
                logger.warning(f"[visitor] daily limit reached: caller={caller}")
                _count_refusal()
                raise VisitorAILimitReached(DAY_MESSAGE)
            ticket.charged = True
        ticket.calls += 1


# ---------------------------------------------------------------------------
# Alert and health
# ---------------------------------------------------------------------------
def public_reading() -> bool:
    from app.core import auth_dep
    return bool(auth_dep.API_AUTH_ENABLED and auth_dep.API_PUBLIC_READ)


def state() -> Dict[str, Any]:
    """{'level': off | ok | near | full | unavailable, 'used', 'refused', 'quota'}."""
    out: Dict[str, Any] = {"level": "off", "used": None, "refused": None, "quota": AI_PER_DAY}
    if not public_reading():
        return out
    usage = usage_today()
    if usage is None:
        return {**out, "level": "unavailable"}
    used = usage["used"]
    level = ("full" if used >= AI_PER_DAY else
             "near" if used >= AI_PER_DAY * WARN_SHARE else "ok")
    return {**out, **usage, "level": level}
