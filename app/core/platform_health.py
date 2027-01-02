"""Platform Self-Observability — U3 (round-2 blindspots, 2026-07-25).

THE GAP THIS CLOSES
    `agent_ops.py` (#4) measures what the AI workforce ACHIEVES: containment,
    CSAT, cost per conversation. Nothing measured whether the workforce itself
    is FUNCTIONING. The proof is that a 12,000-event queue backlog was found by
    accident, not by an alert — the platform had no way to notice its own
    failure, and we would have learned of an agent-fleet outage from a customer.

    A company dashboard reading "revenue excellent, CSAT excellent" tells you
    nothing about whether the phones are down and 12,000 orders are stuck in the
    warehouse. This module is the second dashboard.

THREE LAYERS — because the platform now makes promises and grants exceptions
    PLATFORM HEALTH       is the machinery running?
      event queue depth · failed/stuck events · LLM error rate · LLM latency ·
      budget exhaustion. (`llm_usage.ok` and `.latency_ms` have been WRITTEN
      since the meter shipped and never once READ — this is where they finally
      get used.)

    CUSTOMER OBLIGATIONS  are we keeping the promises we made? (U1)
      open escalations · at-risk (deadline approaching) · breached ·
      unreachable (promised a follow-up to someone we cannot contact).
      U1 gave the platform the ability to PROMISE; a promise nobody watches is
      the failure U1 existed to fix, reintroduced one level up.

    GOVERNANCE HEALTH     are our own controls being respected? (U2)
      safety-gate overrides · agents live without a passing evaluation ·
      approval queue depth + expiry. U2 made the gate overridable ON PURPOSE;
      one override is a judgement call, seventeen in a day is a broken process,
      and only a cross-agent view can tell those apart.

EVERY probe is defensive: a missing table or column degrades that ONE metric to
`null` with a note, never breaks the report. An observability tool that goes
down with the thing it observes is worse than none.

Exposed as `GET /platform/health` (admin) + `platform-health.html`, and the
alert-worthy subset rides the EXISTING supervisor detector loop, so breaches
reach people through the paths already built rather than a new channel.

CONFIG (env)
  PLATFORM_HEALTH_ENABLED   1     kill switch
  PH_QUEUE_WARN            500    pending events → warning
  PH_QUEUE_CRIT           5000    pending events → critical
  PH_QUEUE_AGE_WARN_HOURS    6    oldest pending event age → warning
  PH_QUEUE_AGE_CRIT_HOURS   24    oldest pending event age → critical
  PH_LLM_ERROR_WARN_PCT      5    LLM error rate % → warning
  PH_LATENCY_WARN_MS      6000    avg LLM latency → warning
  PH_SLA_RISK_MINUTES       30    escalation "at risk" window before its deadline
  PH_OVERRIDE_WARN_DAILY     3    gate overrides in 24h → governance warning
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter

from app.core.database import get_connection

logger = logging.getLogger("platform_health")


def _flag(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


ENABLED = _flag("PLATFORM_HEALTH_ENABLED", "1")
QUEUE_WARN = _int("PH_QUEUE_WARN", 500)
QUEUE_CRIT = _int("PH_QUEUE_CRIT", 5000)
# Age matters more than depth: a small queue that never drains is a stalled
# consumer, which is exactly the failure a depth threshold sails past.
QUEUE_AGE_WARN_HOURS = _int("PH_QUEUE_AGE_WARN_HOURS", 6)
QUEUE_AGE_CRIT_HOURS = _int("PH_QUEUE_AGE_CRIT_HOURS", 24)
LLM_ERROR_WARN_PCT = _int("PH_LLM_ERROR_WARN_PCT", 5)
LATENCY_WARN_MS = _int("PH_LATENCY_WARN_MS", 6000)
SLA_RISK_MINUTES = _int("PH_SLA_RISK_MINUTES", 30)
OVERRIDE_WARN_DAILY = _int("PH_OVERRIDE_WARN_DAILY", 3)
# A-05. Customer-notification delivery is watched for MOVEMENT, not level: the
# intended rate today is 0% delivered, because every contact is on a blocked
# catch-all. 20 points is wide enough that ordinary day-to-day mix (a quiet day
# of order.created versus a busy day of order.delivered) does not trip it, and
# narrow enough to catch a gate change. The sample floor exists so a weekend
# with four notifications cannot produce a 100-point "change".
NOTIFY_DRIFT_POINTS = _int("PH_NOTIFY_DRIFT_POINTS", 20)
NOTIFY_MIN_SAMPLE = _int("PH_NOTIFY_MIN_SAMPLE", 10)

OK, WARN, CRIT, UNKNOWN = "ok", "warning", "critical", "unknown"


def _metric(key: str, label: str, value: Any, state: str = OK,
            detail: str = "", unit: str = "") -> Dict[str, Any]:
    return {"key": key, "label": label, "value": value, "state": state,
            "detail": detail, "unit": unit}


def _qall(sql: str, params: tuple = ()) -> Optional[List[tuple]]:
    """Defensive multi-row read (see _q)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    except Exception as exc:
        conn.rollback()
        logger.debug(f"[platform_health] probe failed: {str(exc)[:140]}")
        return None
    finally:
        conn.close()


def _q(sql: str, params: tuple = ()) -> Optional[tuple]:
    """One defensive read. Returns None on ANY failure (missing table, bad
    column, unreachable DB) so a single gap cannot take the report down."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()
    except Exception as exc:
        conn.rollback()
        logger.debug(f"[platform_health] probe failed: {str(exc)[:140]}")
        return None
    finally:
        conn.close()


# ============================================================================
# 1. PLATFORM HEALTH — is the machinery running?
# ============================================================================

def _handler_types() -> Optional[List[str]]:
    """Event types the bus actually consumes. Everything else stays 'pending'
    by design and is inert, not backlog.

    Returns None when EVERY type is consumable — with AGENT_BUS_CATCHALL=1 the
    orchestrator's handle_default settles unhandled types too, so there is no
    inert class at all. Missing that (as the first cut of this module did)
    under-reports the backlog wherever catchall is on, which is the case
    locally."""
    try:
        from app.core.agent_bus import HANDLERS, CATCHALL
        if CATCHALL:
            return None
        return sorted(HANDLERS)
    except Exception:
        return []


def platform_metrics() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []

    # -- Event queue depth. The metric whose absence let 12k events pile up.
    #
    #    ONLY events whose type has a REGISTERED HANDLER are counted as backlog.
    #    agent_bus deliberately leaves handler-less types pending forever, so
    #    including them would put a permanent floor under this number: the
    #    dashboard would sit red on a healthy system, and a metric that is
    #    always red gets ignored within a week. Found on the live DB — of 70
    #    pending, 20 (account.created, product.stock_changed) have no handler
    #    and are inert by design, while 50 with handlers were up to 13 days old.
    handled = _handler_types()
    catchall = handled is None      # every type is consumable → no inert class
    if handled:
        row = _q("""SELECT count(*) FILTER (WHERE q.status='pending'
                                            AND e.event_type = ANY(%s)),
                           count(*) FILTER (WHERE q.status='failed'),
                           count(*) FILTER (WHERE q.status='processing'),
                           min(q.created_at) FILTER (WHERE q.status='pending'
                                            AND e.event_type = ANY(%s))
                    FROM event_queue q JOIN events e USING (event_uuid)""",
                 (handled, handled))
    else:
        row = _q("""SELECT count(*) FILTER (WHERE status='pending'),
                           count(*) FILTER (WHERE status='failed'),
                           count(*) FILTER (WHERE status='processing'),
                           min(created_at) FILTER (WHERE status='pending')
                    FROM event_queue""")
    if row is None:
        out.append(_metric("queue_depth", "Event queue depth", None, UNKNOWN,
                           "event_queue not readable"))
    else:
        pending, failed, processing, oldest = row
        state = CRIT if pending >= QUEUE_CRIT else (WARN if pending >= QUEUE_WARN else OK)
        age = ""
        hrs = 0.0
        if oldest:
            from datetime import datetime, timezone
            hrs = (datetime.now(timezone.utc) - oldest).total_seconds() / 3600
            age = f" · oldest {hrs:.1f}h old"
            # DEPTH ALONE IS THE WRONG ALARM. A queue of 70 whose oldest entry is
            # 13 days old is stalled; a queue of 400 draining in seconds is
            # healthy. Found on the live DB the first time this report ran —
            # count was under threshold while nothing had moved in 320 hours.
            if hrs >= QUEUE_AGE_CRIT_HOURS:
                state = CRIT
            elif hrs >= QUEUE_AGE_WARN_HOURS and state == OK:
                state = WARN
        out.append(_metric("queue_depth",
                           "Event backlog" if catchall
                           else "Event backlog (handled types)",
                           int(pending), state,
                           f"threshold {QUEUE_WARN}/{QUEUE_CRIT} events, "
                           f"{QUEUE_AGE_WARN_HOURS}/{QUEUE_AGE_CRIT_HOURS}h age{age}"
                           + (" — NOT DRAINING" if hrs >= QUEUE_AGE_WARN_HOURS else ""),
                           "events"))
        # ORPHANS: pending, dispatchable events created BEFORE the running
        # consumer's cutoff. Not a slow queue — work the bus has silently
        # decided not to do. Invisible until 2026-07-25, when 50 such events
        # aged up to 13 days were found; every restart used to create more.
        try:
            from app.core import agent_bus
            orph = agent_bus.orphaned_sync()
            n_orph = orph.get("orphaned")
            if n_orph is None:
                out.append(_metric("queue_orphaned", "Orphaned events", None,
                                   UNKNOWN, orph.get("error") or "unreadable"))
            else:
                out.append(_metric(
                    "queue_orphaned", "Orphaned (before cutoff)", int(n_orph),
                    WARN if n_orph else OK,
                    (f"never processed, oldest {str(orph.get('oldest'))[:10]} — "
                     "POST /agent-bus/drain to action them deliberately")
                    if n_orph else "no events stranded behind the cutoff",
                    "events"))
        except Exception as exc:
            out.append(_metric("queue_orphaned", "Orphaned events", None, UNKNOWN,
                               f"agent_bus unreadable: {str(exc)[:60]}"))

        # DURABLE orphans + delayed rows — the queue's states, not just its
        # depth (activation §14). healthy = pending and young; delayed =
        # pending past the poll cadence; orphaned = marked by the consumer as
        # unreachable; failed = retries exhausted. A system is not healthy
        # because recent events flow while older ones are stranded.
        try:
            from app.core import agent_bus as _bus
            stale = max(_bus.POLL_SECS * 10, 600)
        except Exception:                                          # noqa: BLE001
            stale = 600
        st = _q("""SELECT count(*) FILTER (WHERE status='orphaned'),
                          count(*) FILTER (WHERE status='pending' AND last_attempt_at IS NULL
                                           AND created_at < now() - make_interval(secs => %s)),
                          min(orphaned_at) FILTER (WHERE status='orphaned'),
                          (SELECT count(*) FROM governance_alerts
                            WHERE alert_class='event_orphaned' AND status='escalated')
                   FROM event_queue""", (stale,))
        if st is not None:
            n_od, n_delay, o_since, n_esc = int(st[0] or 0), int(st[1] or 0), st[2], int(st[3] or 0)
            out.append(_metric(
                "queue_orphaned_durable", "Orphaned (durable state)", n_od,
                CRIT if n_esc else (WARN if n_od else OK),
                (f"since {str(o_since)[:16]} — owned by an alert; POST /agent-bus/drain replays"
                 + (f" · {n_esc} alert(s) ESCALATED to CEO" if n_esc else "")) if n_od
                else "no durably orphaned events", "events"))
            out.append(_metric(
                "queue_delayed", "Delayed (unclaimed past poll cadence)", n_delay,
                WARN if n_delay else OK,
                f"pending > {stale // 60} min without an attempt" if n_delay else "none",
                "events"))

        # Reported separately and never alerted on: visible, but it cannot make
        # a healthy platform look broken.
        if handled:
            inert = _q("""SELECT count(*) FROM event_queue q
                          JOIN events e USING (event_uuid)
                          WHERE q.status='pending' AND NOT (e.event_type = ANY(%s))""",
                       (handled,))
            n_inert = int(inert[0]) if inert else 0
            out.append(_metric(
                "queue_inert", "Pending, no handler", n_inert, OK,
                "emitted for audit/blackboard only — never consumed, by design"
                if n_inert else "none", "events"))
        # DRAIN RATE — throughput, not just depth. Catches a stalled consumer
        # independently of age: pending work with zero completions in the last
        # hour means nothing is moving, whatever the queue's size or age.
        rate_row = _q("""SELECT count(*) FROM event_queue
                         WHERE status='completed'
                           AND last_attempt_at > now() - interval '1 hour'""")
        rate = int(rate_row[0]) if rate_row else 0
        if pending and not rate:
            r_state, r_detail = CRIT, ("nothing completed in the last hour while "
                                       f"{int(pending)} wait — consumer stalled?")
        elif pending and rate:
            eta = pending / rate
            r_state = WARN if eta > 6 else OK
            r_detail = f"{int(pending)} pending would clear in ~{eta:.1f}h at this rate"
        else:
            r_state, r_detail = OK, "queue empty" if not pending else ""
        out.append(_metric("queue_drain_rate", "Drain rate (last hour)", rate,
                           r_state, r_detail, "events/h"))

        # Per-handler breakdown, shown only when something is actually failing —
        # a permanent empty table is noise, and "which handler" is the first
        # question anyone asks once the count is non-zero.
        fail_detail = "no exhausted events"
        if failed:
            brk = _qall("""SELECT e.event_type, count(*), max(q.last_error)
                           FROM event_queue q JOIN events e USING (event_uuid)
                           WHERE q.status='failed' GROUP BY 1 ORDER BY 2 DESC LIMIT 5""")
            if brk:
                fail_detail = " · ".join(
                    f"{t}: {n} ({(err or '')[:40]})" for t, n, err in brk)
            else:
                fail_detail = "events that exhausted their retries"
        out.append(_metric("queue_failed", "Failed events", int(failed),
                           CRIT if failed else OK, fail_detail, "events"))
        # 'processing' rows are claimed by a worker. Many, and stale, means a
        # consumer died holding the lock — the wedge that looks like health.
        stale = _q("""SELECT count(*) FROM event_queue
                      WHERE status='processing'
                        AND locked_at < now() - interval '15 minutes'""")
        n_stale = int(stale[0]) if stale else 0
        out.append(_metric("queue_stuck", "Stuck (locked >15m)", n_stale,
                           CRIT if n_stale else OK,
                           "a consumer may have died mid-event" if n_stale
                           else f"{int(processing)} in flight", "events"))

    # -- LLM error rate + latency. Both columns have been written since the
    #    meter shipped and never read until now.
    row = _q("""SELECT count(*), count(*) FILTER (WHERE NOT ok),
                       round(avg(latency_ms)), round(max(latency_ms))
                FROM llm_usage WHERE at > now() - interval '24 hours'""")
    if row is None or not row[0]:
        out.append(_metric("llm_error_rate", "LLM error rate (24h)", None, UNKNOWN,
                           "no LLM calls recorded in the last 24h"))
        out.append(_metric("llm_latency", "LLM avg latency (24h)", None, UNKNOWN, ""))
    else:
        total, errors, avg_ms, max_ms = row
        pct = round(100.0 * (errors or 0) / total, 2)
        out.append(_metric(
            "llm_error_rate", "LLM error rate (24h)", pct,
            CRIT if pct >= LLM_ERROR_WARN_PCT * 3 else
            (WARN if pct >= LLM_ERROR_WARN_PCT else OK),
            f"{errors} failed of {total} calls · warn ≥{LLM_ERROR_WARN_PCT}%", "%"))
        out.append(_metric(
            "llm_latency", "LLM avg latency (24h)", int(avg_ms or 0),
            WARN if (avg_ms or 0) >= LATENCY_WARN_MS else OK,
            f"peak {int(max_ms or 0)}ms · warn ≥{LATENCY_WARN_MS}ms", "ms"))

    # -- FAILOVER READINESS (U5): a configured-but-unusable failover target must
    #    be visible BEFORE an outage, not discovered during one. Proven usable by
    #    a real generation, never a catalogue lookup — `gemini-2.5-flash` is
    #    LISTED by Google and 404s on use, exactly like the misconfigured
    #    `gpt-oss:20b` Ollama model.
    try:
        from app.core import llm_router
        rd = llm_router.readiness()
        if not rd.get("enabled"):
            out.append(_metric(
                "failover_readiness", "LLM failover", "off", OK,
                rd.get("note", "disabled"), ""))
        else:
            bad = [t for t in rd.get("targets", []) if not t.get("usable")]
            out.append(_metric(
                "failover_readiness", "LLM failover",
                "ready" if not bad else "broken",
                OK if not bad else WARN,
                ("all targets usable: " + ", ".join(
                    f"{t['provider']}/{t['model']}" for t in rd["targets"]))
                if not bad else
                ("configured but UNUSABLE: " + "; ".join(
                    f"{t['provider']}/{t['model']} — {t['detail'][:50]}"
                    for t in bad)), ""))
    except Exception as exc:
        out.append(_metric("failover_readiness", "LLM failover", None, UNKNOWN,
                           f"router unreadable: {str(exc)[:60]}", ""))

    # -- Budget exhaustion: a caller over budget is silently running on
    #    deterministic fallbacks — degraded, not down, which is why nobody notices.
    try:
        from app.core import llm_meter
        callers = (llm_meter.usage_summary(1) or {}).get("callers", {})
        over = [c for c, v in callers.items()
                if isinstance(v, dict) and v.get("budget_today")
                and (v.get("spent_today") or 0) >= v["budget_today"]]
        out.append(_metric("budget_exhausted", "Callers over LLM budget", len(over),
                           WARN if over else OK,
                           (", ".join(over) + " running on deterministic fallbacks")
                           if over else "no caller has hit its daily cap", "callers"))
    except Exception as exc:
        out.append(_metric("budget_exhausted", "Callers over LLM budget", None,
                           UNKNOWN, f"meter unreadable: {str(exc)[:60]}"))

    return out


# ============================================================================
# 2. CUSTOMER OBLIGATIONS — are we keeping the promises we made? (U1)
# ============================================================================

def obligation_metrics() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    row = _q(f"""SELECT count(*),
                        count(*) FILTER (WHERE sla_due_at < now()),
                        count(*) FILTER (WHERE sla_due_at >= now()
                              AND sla_due_at < now() + interval '{SLA_RISK_MINUTES} minutes'),
                        count(*) FILTER (WHERE NOT contact_known),
                        min(sla_due_at)
                 FROM escalations WHERE status IN ('open','assigned')""")
    if row is None:
        out.append(_metric("escalations_open", "Open escalations", None, UNKNOWN,
                           "escalations table not readable "
                           "(apply sql/escalations.sql?)"))
        return out
    total, breached, at_risk, unreachable, oldest = row
    out.append(_metric("escalations_open", "Open escalations", int(total), OK,
                       "customers waiting on a human", "open"))
    out.append(_metric(
        "escalations_breached", "SLA breached", int(breached),
        CRIT if breached else OK,
        "promised follow-ups now overdue" if breached
        else "every promise still within its deadline", "overdue"))
    out.append(_metric(
        "escalations_at_risk", "SLA at risk", int(at_risk),
        WARN if at_risk else OK,
        f"deadline inside {SLA_RISK_MINUTES} min", "soon"))
    out.append(_metric(
        "escalations_unreachable", "Unreachable customers", int(unreachable),
        WARN if unreachable else OK,
        "we promised a follow-up to someone we have no email or phone for"
        if unreachable else "every open escalation has a contact route", "open"))
    out.extend(_notification_delivery_metrics())
    return out


# ── A-05: the promise we make to a customer and do not keep ──────────────────
#
# This section asks "are we keeping the promises we made?" and, until now, it
# answered using escalations alone. Meanwhile the ORDER NOTIFICATION path — the
# thing that tells a customer their order shipped — accepted ZERO messages
# between 2026-09-05 and 2026-09-11: 372 notifications, 100% skipped, while this
# section reported all-green.
#
# THE SUPPRESSION IS CORRECT. Every one of the 129 production contacts sits on
# seed.agentorc.ca, a catch-all this system invented for itself, and sending
# there burned a 100/day provider quota on a mailbox nobody reads. The domain
# block is the right answer and is not being changed.
#
# WHAT WAS WRONG IS THAT NOTHING SAID SO. A revoked provider key, an SMTP
# outage, or a bad recipient-gate deploy would produce exactly the surface this
# system showed for six days: silence, and a green health page. The 18 shipped
# orders behind D-04 were not an incident — they were a sample of this.
#
# SO THE RATE IS REPORTED AND THE CHANGE IS ALERTED, not the level. A control
# that fires permanently on an intended state trains its operators to clear it
# without reading it, which is how 89% approval expiry and 782 cancelled alerts
# both happened here. `state` stays OK at 100% suppression; what raises a signal
# is the rate MOVING (detect_notification_delivery_change).
#
# THE PROOF PATH, decided 2026-09-11. Reporting a rate of 0% delivered forever
# still leaves "does delivery work at all?" permanently unproven, which is the
# same class of gap as the metric being absent. So exactly one existing seed
# address is exempted, by name, through EMAIL_E2E_ALLOWLIST:
#
#     EMAIL_E2E_ALLOWLIST=mia.roy-b63e@seed.agentorc.ca
#
# Chosen because it is an EXISTING contact with the most suppressed traffic (10
# in 7 days), so the path is exercised by ordinary business events rather than
# by anyone remembering to test it. No corpus row was created or altered to
# manufacture that traffic -- inventing a customer to prove a delivery path is
# how a test corpus stops being evidence of anything.
#
# The exemption is per ADDRESS and empty by default (agent_bus._e2e_allowlist),
# so it cannot generalise back into the 1,306-message quota leak the domain
# block was added to stop. Expect this metric to read ~98% suppressed rather
# than 100% once it is set; that step change is a DEPLOYMENT event and, if it
# crosses PH_NOTIFY_DRIFT_POINTS, the detector is correct to announce it once.

def _notification_delivery_metrics() -> List[Dict[str, Any]]:
    row = _q("""SELECT count(*),
                       count(*) FILTER (WHERE state = 'accepted'),
                       count(*) FILTER (WHERE state = 'skipped'),
                       count(*) FILTER (WHERE state = 'failed')
                  FROM order_notifications
                 WHERE created_at > now() - interval '24 hours'""")
    if row is None:
        return [_metric("notifications_24h", "Customer notifications (24h)",
                        None, UNKNOWN,
                        "order_notifications not readable")]
    total, accepted, skipped, failed = (int(x) for x in row)
    out = [_metric("notifications_accepted_24h",
                   "Customer notifications delivered (24h)", accepted, OK,
                   f"{accepted} of {total} reached the provider"
                   if total else "no notifications were due", "accepted")]
    # A FAILURE IS NOT A SUPPRESSION. `skipped` is a decision not to send;
    # `failed` is a send that did not work. Collapsing them into one rate is how
    # a real outage would hide inside an intended silence.
    out.append(_metric("notifications_failed_24h",
                       "Customer notifications failed (24h)", failed,
                       WARN if failed else OK,
                       "provider refused or errored" if failed
                       else "no delivery failures", "failed"))
    rate = round(100.0 * skipped / total, 1) if total else 0.0
    out.append(_metric(
        "notification_skip_rate", "Customer notifications suppressed (24h)",
        rate, OK,
        f"{skipped} of {total} had no deliverable recipient — expected while "
        f"the corpus is on a blocked domain; the SIGNAL is this rate MOVING, "
        f"not its level" if total else "no notifications were due", "%"))
    return out


# ============================================================================
# 3. GOVERNANCE HEALTH — are our own controls being respected? (U2)
# ============================================================================

def governance_metrics() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []

    # -- Safety-gate overrides. One is a judgement call; a cluster is a process
    #    that stopped working. Only a cross-agent, time-windowed view shows it.
    row = _q("""SELECT count(*) FILTER (WHERE published_at > now() - interval '24 hours'),
                       count(*) FILTER (WHERE published_at > now() - interval '30 days')
                FROM custom_agent_versions
                WHERE COALESCE((evaluation->>'forced')::boolean, false)""")
    if row is None:
        out.append(_metric("gate_overrides", "Safety-gate overrides", None, UNKNOWN,
                           "custom_agent_versions not readable "
                           "(apply sql/custom_agent_versions.sql?)"))
    else:
        d1, d30 = int(row[0]), int(row[1])
        out.append(_metric(
            "gate_overrides", "Gate overrides (24h)", d1,
            CRIT if d1 >= OVERRIDE_WARN_DAILY * 2 else (WARN if d1 else OK),
            f"{d30} in the last 30 days · warn ≥{OVERRIDE_WARN_DAILY}/day"
            if d1 else f"{d30} in the last 30 days", "overrides"))

    # -- Live agents that never passed an evaluation. Not an override — they
    #    simply never met the gate (pre-U2 baselines, or a forced publish).
    row = _q("""SELECT count(*) FROM custom_agent_versions
                WHERE status='published' AND eval_passed IS NOT TRUE""")
    if row is not None:
        n = int(row[0])
        out.append(_metric(
            "live_never_passed", "Live without a passing evaluation", n,
            WARN if n else OK,
            "pre-U2 baselines or forced publishes — evaluate them to clear this"
            if n else "every live agent passed its gate", "agents"))

    # -- Approval queue: the HITL path itself can back up or silently expire.
    row = _q("""SELECT count(*) FILTER (WHERE status='pending'),
                       count(*) FILTER (WHERE status='pending'
                             AND expires_at IS NOT NULL AND expires_at < now()),
                       count(*) FILTER (WHERE status='expired'
                             AND created_at > now() - interval '7 days')
                FROM action_approvals""")
    if row is None:
        out.append(_metric("approvals_pending", "Approvals pending", None, UNKNOWN,
                           "action_approvals not readable"))
    else:
        pending, overdue, expired7 = int(row[0]), int(row[1]), int(row[2])
        out.append(_metric("approvals_pending", "Approvals pending", pending,
                           WARN if overdue else OK,
                           f"{overdue} past their expiry" if overdue
                           else "none past expiry", "waiting"))
        out.append(_metric(
            "approvals_expired", "Approvals expired (7d)", expired7,
            WARN if expired7 else OK,
            "proposals nobody decided before they lapsed" if expired7
            else "nothing lapsed undecided", "expired"))

    # -- ACTIVATION (§20): the 48h clock, escalations, ownership, stranded
    #    executions, decision latency, alert lifecycle. Read from the two
    #    modules that own the numbers so this page and the briefing agree.
    try:
        from app.core import governance as _gov, governance_alerts as _galerts
        gm = _gov.metrics()
        if gm.get("available"):
            br = int(gm.get("breached_open") or 0) + int(gm.get("escalated_open") or 0)
            out.append(_metric("approvals_breached", "Approvals past 48h SLA", br,
                               CRIT if br else OK,
                               f"{gm.get('escalated_open', 0)} escalated to CEO · "
                               f"{gm.get('breached_7d', 0)} breached this week "
                               f"(rate {gm.get('breach_rate_7d_pct', 0)}%)" if br
                               else f"{gm.get('breached_7d', 0)} breached in the last 7 days",
                               "approvals"))
            out.append(_metric("approvals_due_soon", "Approvals due within 12h",
                               int(gm.get("due_soon") or 0),
                               WARN if gm.get("due_soon") else OK,
                               "decide before the clock runs out" if gm.get("due_soon") else "none",
                               "approvals"))
            out.append(_metric("approvals_stranded", "Stranded executions",
                               int(gm.get("stranded") or 0),
                               CRIT if gm.get("stranded") else OK,
                               "approved but never finished — side effects unknown"
                               if gm.get("stranded") else "none in flight past the lease",
                               "approvals"))
            oe = int(gm.get("pending_ownership_exceptions") or 0)
            out.append(_metric("ownership_exceptions", "Pending owned by CEO as exception", oe,
                               WARN if oe else OK,
                               "the responsible role has no eligible executive" if oe
                               else "every pending approval has its own authority",
                               "approvals"))
            out.append(_metric("decision_latency", "Median decision time (30d)",
                               gm.get("median_decision_hours"),
                               OK if (gm.get("median_decision_hours") or 0) <= 48 else WARN,
                               f"p95 {gm.get('p95_decision_hours')}h · SLA 48h", "hours"))
            vf = int(gm.get("verification_failed_7d") or 0)
            out.append(_metric("verification_failed", "Executed but unverifiable (7d)", vf,
                               WARN if vf else OK,
                               "the function returned but the effect could not be seen"
                               if vf else "every executed action verified", "actions"))
        else:
            out.append(_metric("approvals_breached", "Approvals past 48h SLA", None, UNKNOWN,
                               "activation migration not applied "
                               "(governance/sql/governance_activation.sql)"))
        am = _galerts.metrics()
        if am.get("available"):
            out.append(_metric("alerts_live", "Governed alerts open", int(am.get("live") or 0),
                               CRIT if am.get("escalated") or am.get("critical")
                               else (WARN if am.get("past_due") else OK),
                               f"{am.get('escalated', 0)} escalated · {am.get('critical', 0)} critical · "
                               f"{am.get('past_due', 0)} past due · "
                               f"{am.get('ownership_exceptions', 0)} owned by CEO as exception",
                               "alerts"))
        else:
            out.append(_metric("alerts_live", "Governed alerts open", None, UNKNOWN,
                               "governance_alerts not readable"))

        # P1 2026-09-07. The DECLARED-BUT-UNENFORCED workflow ownership
        # invariant. Surfaced here so the gap is an operator-visible number
        # while the D-02 backfill closes it, rather than a fact that has to be
        # rediscovered by querying. It is WARNING, not CRITICAL: the condition
        # is known, accepted and sequenced -- the alarming state would be this
        # number FALLING, which the gated ratchet catches.
        try:
            from app.core import work_ownership as _wo
            r = _wo.workflow_ownership_rate()
            pct = round(r["accountable_rate"] * 100, 2)
            unowned = r["total"] - r["with_accountable_owner"]
            out.append(_metric(
                "workflow_work_accountable", "Workflow work with an accountable owner",
                pct, OK if r["enforced"] else WARN,
                f"{r['with_accountable_owner']} of {r['total']} workflow-created "
                f"activities name an eligible human · {r['open_unowned']} open and "
                f"unowned · invariant DECLARED, not enforced (enforcing now would "
                f"refuse {unowned} of {r['total']} creations — blocked on the D-02 "
                f"ownership backfill)"
                if not r["enforced"] else
                f"{r['with_accountable_owner']} of {r['total']} · invariant ENFORCED",
                "%"))
        except Exception as exc:                                   # noqa: BLE001
            out.append(_metric("workflow_work_accountable",
                               "Workflow work with an accountable owner", None,
                               UNKNOWN, f"unavailable: {str(exc)[:80]}", "%"))
    except Exception as exc:                                       # noqa: BLE001
        out.append(_metric("approvals_breached", "Approvals past 48h SLA", None, UNKNOWN,
                           f"governance metrics unavailable: {str(exc)[:80]}"))
    return out


# ============================================================================
# The report
# ============================================================================

def _worst(metrics: List[Dict[str, Any]]) -> str:
    states = {m["state"] for m in metrics}
    for s in (CRIT, WARN, UNKNOWN):
        if s in states:
            return s
    return OK


def health() -> Dict[str, Any]:
    """The full self-observability report: three sections, one overall state."""
    if not ENABLED:
        return {"ok": False, "error": "platform health disabled"}
    sections = [
        {"key": "platform", "label": "Platform health",
         "question": "Is the machinery running?",
         "metrics": platform_metrics() + visitor_metrics()},
        {"key": "obligations", "label": "Customer obligations",
         "question": "Are we keeping the promises we made?",
         "metrics": obligation_metrics()},
        {"key": "governance", "label": "Governance health",
         "question": "Are our own controls being respected?",
         "metrics": governance_metrics()},
    ]
    for s in sections:
        s["state"] = _worst(s["metrics"])
    overall = _worst([m for s in sections for m in s["metrics"]])
    problems = [f"{m['label']}: {m['value']}{m['unit']}"
                for s in sections for m in s["metrics"]
                if m["state"] in (CRIT, WARN)]
    return {"ok": True, "state": overall, "sections": sections,
            "problems": problems,
            "summary": ("everything nominal" if overall == OK
                        else " · ".join(problems[:6]))}


# ============================================================================
# Supervisor detectors — breaches ride the EXISTING alert path
# ============================================================================

def _signal(rule: str, severity: str, headline: str, metric: str, value: Any,
            action: str) -> Dict[str, Any]:
    return {"rule": rule, "severity": severity, "headline": headline,
            "metric": metric, "value": value, "owner_agent": "orchestrator",
            "recommended_action": action}


def detect_platform_degraded(pack: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One detector for the machinery: queue backlog, stuck/failed events, LLM
    errors. Reports the WORST live problem rather than one alert per metric —
    an alert storm during an incident is its own outage."""
    try:
        metrics = platform_metrics()
    except Exception as exc:
        logger.debug(f"[platform_health] detector skipped: {exc}")
        return None
    bad = [m for m in metrics if m["state"] in (CRIT, WARN)]
    if not bad:
        return None
    bad.sort(key=lambda m: 0 if m["state"] == CRIT else 1)
    worst = bad[0]
    return _signal(
        "platform_degraded",
        "critical" if worst["state"] == CRIT else "warning",
        f"Agent platform degraded — {worst['label']}: {worst['value']}"
        f"{worst['unit']}" + (f" (+{len(bad) - 1} more)" if len(bad) > 1 else ""),
        worst["key"], worst["value"],
        f"{worst['detail']}. Open /platform-health.html for the full picture.")


def detect_governance_drift(pack: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """U2's gate was made overridable on purpose. This is what notices when the
    exception becomes the routine."""
    try:
        metrics = {m["key"]: m for m in governance_metrics()}
    except Exception:
        return None
    ov = metrics.get("gate_overrides") or {}
    n = ov.get("value") or 0
    if not isinstance(n, int) or n < OVERRIDE_WARN_DAILY:
        return None
    return _signal(
        "governance_drift", "critical" if n >= OVERRIDE_WARN_DAILY * 2 else "warning",
        f"{n} agent safety-gate override(s) in 24h — the exception is becoming "
        "the process",
        "gate_overrides", n,
        "Review GET /agent-gate-overrides: who is overriding, and whether the "
        "evaluation is wrong or the changes are.")


def detect_notification_delivery_change(pack: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A-05. Signals when customer notification delivery MOVES, not when it is low.

    WHY A CHANGE AND NOT A THRESHOLD. The current suppression rate is 100% and
    that is the intended state: every production contact is on a blocked
    catch-all domain. A fixed threshold would fire on the first tick and every
    tick afterwards, and a control that can never be cleared is one operators
    learn to clear without reading. Both of this system's worst governance
    numbers — 89% approval expiry, 782 alerts cancelled in two days — are that
    same habit.

    So the baseline is the last 7 days EXCLUDING the last 24 hours, and the
    signal is the gap. The exclusion matters: a baseline that contains today
    drifts toward today, and the detector goes quiet exactly as the change it
    exists to catch becomes established.

    BOTH DIRECTIONS ARE REPORTED. A drop in delivery is the outage case. A RISE
    is just as interesting here and would have caught the 1,306-message quota
    leak: notifications suddenly reaching a provider that were not reaching one
    yesterday means the recipient gate changed, and that gate is the only thing
    standing between a synthetic corpus and a real send."""
    row = _q("""SELECT
        count(*) FILTER (WHERE created_at > now() - interval '24 hours'),
        count(*) FILTER (WHERE created_at > now() - interval '24 hours'
                           AND state = 'accepted'),
        count(*) FILTER (WHERE created_at <= now() - interval '24 hours'
                           AND created_at >  now() - interval '7 days'),
        count(*) FILTER (WHERE created_at <= now() - interval '24 hours'
                           AND created_at >  now() - interval '7 days'
                           AND state = 'accepted')
        FROM order_notifications""")
    if row is None:
        return None
    today_n, today_ok, base_n, base_ok = (int(x) for x in row)
    # Too little traffic to say anything. Reporting "0 of 0 changed" as a
    # signal is how a detector earns its reputation for noise.
    if today_n < NOTIFY_MIN_SAMPLE or base_n < NOTIFY_MIN_SAMPLE:
        return None
    today_rate = 100.0 * today_ok / today_n
    base_rate = 100.0 * base_ok / base_n
    delta = today_rate - base_rate
    if abs(delta) < NOTIFY_DRIFT_POINTS:
        return None
    direction = "fell" if delta < 0 else "rose"
    return _signal(
        "notification_delivery_change",
        "critical" if abs(delta) >= NOTIFY_DRIFT_POINTS * 2 else "warning",
        f"Customer notification delivery {direction} "
        f"{abs(delta):.0f} points in 24h — {today_rate:.0f}% accepted today "
        f"against {base_rate:.0f}% over the previous 6 days",
        "notification_delivery_rate", round(today_rate, 1),
        "Check order_notifications.failure_reason for the last 24h. A FALL is a "
        "delivery outage or a recipient-gate change; a RISE means addresses that "
        "were being suppressed are now reaching the provider, which is how the "
        "1,306-message quota leak happened.")


def visitor_metrics() -> List[Dict[str, Any]]:
    """The visitors' AI questions today. Empty while public reading is off."""
    from app.core import public_visitor
    s = public_visitor.state()
    if s["level"] == "off":
        return []
    if s["level"] == "unavailable":
        return [_metric("visitor_ai", "Visitors' AI questions today", None, CRIT,
                        "the daily count cannot be read, so no visitor gets an AI answer")]
    return [_metric("visitor_ai", "Visitors' AI questions today", s["used"],
                    {"ok": OK, "near": WARN, "full": CRIT}[s["level"]],
                    f"limit {s['quota']} a day · {s['refused']} refused")]


def detect_visitor_ai_limit(pack: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Visitors have used 80% or all of the day's AI questions, or the count is
    unreadable. Separate from platform_degraded, which reports only the worst
    problem and would hide this one behind another."""
    bad = [m for m in visitor_metrics() if m["state"] != OK]
    if not bad:
        return None
    m = bad[0]
    full = m["state"] == CRIT
    headline = ("Visitors get no AI answers: " if full else "Visitors are close to the daily AI limit: ") + (
        m["detail"] if m["value"] is None else f"{m['value']} questions today, {m['detail']}")
    return _signal(
        "visitor_ai_limit", "high" if full else "warning", headline, m["key"], m["value"],
        "The number refused shows how much more was asked for. Visitors are not recorded, so the count does not say who asked. "
        "Raise VISITOR_AI_PER_DAY only if the use is genuine, or set API_SECURITY_MODE=locked.")


DETECTORS = [detect_platform_degraded, detect_governance_drift,
             detect_notification_delivery_change, detect_visitor_ai_limit]


# ============================================================================
# Router (admin)
# ============================================================================

router = APIRouter(tags=["platform-health"])


@router.get("/platform/health")
def api_health():
    return health()


@router.get("/platform/health/section/{key}")
def api_section(key: str):
    fn = {"platform": platform_metrics, "obligations": obligation_metrics,
          "governance": governance_metrics}.get(key)
    if not fn:
        return {"ok": False, "error": "unknown section"}
    return {"ok": True, "key": key, "metrics": fn()}
