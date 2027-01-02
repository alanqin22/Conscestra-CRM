"""Declared inventory of routes that are reachable without authentication.

Every route object this application serves must either carry an authentication
dependency or be declared here with the reason it does not. A route that is
neither gated nor declared is an error, not a default.

The population is every route the application serves (`served_routes`), not only
the `APIRoute` objects. The first version of this module filtered on `isinstance(route,
APIRoute)`, which silently excluded four Starlette `Route` objects and one
`APIWebSocketRoute` while reporting complete coverage. A type filter is not a
security-relevance judgement, and a WebSocket serving customer data is exactly
the case this module exists to catch.

There are two kinds of declaration, and they are held apart deliberately.

`UNGATED_ROUTES` lists routes that are reachable without authentication.

`HANDLER_AUTHORIZED_ROUTES` lists routes that ARE authorised, but not by a
dependency the gate detector can see, because the check runs inside the
handler. Recording those in `UNGATED_ROUTES` would be false in one direction:
it would describe an authorised route as ungated. Recording them as gated would
be false in the other, and worse, because it would credit the dependency
mechanism with a control it does not perform and hide the route from anyone
auditing that mechanism.

Rationale. Enforcement of D-01 currently rests on an enumerated list of
customer-subject routers: a test asserts that six named routers carry the data
gate. That list is a statement about the routers that existed when it was
written, so a newly added customer-subject router is not covered by it. This is
not hypothetical. The 2026-09-09 reassessment examined the contacts, accounts
and leads surfaces and did not examine /order-chat, which disclosed contact_id,
account_id, email, phone and account_name across 2,462 orders to anonymous
callers. Per-endpoint reasoning omitted an endpoint during an audit whose
purpose was to find them.

This manifest inverts the question. Instead of listing the routes that must be
gated, it lists the routes that are permitted not to be, and requires every
other route to carry a gate. A new route is therefore covered on the day it is
added, and the author must either gate it or state why it does not need one.

A derived classification was attempted first and rejected. Inferring "this route
serves customer subjects" from the endpoint module's source flagged 35 routes,
of which approximately twenty were static pages, health endpoints and inbound
webhooks. The application serves 43 static page or asset routes and 48 health or
status routes, and a module-level signal cannot distinguish them from data
routes because app.main references customer tables elsewhere in the same file. A
control that reports twenty false positives is disabled within a week, which is
a worse outcome than the enumerated list it was intended to replace. The
manifest below is exact rather than inferred for that reason.

Relationship to the SQL manifest. This follows the model established by
`deploy_state.OUT_OF_BAND_SQL`, in which a file that enters neither the governed
chain nor the declared exceptions is refused. The discipline is the same:
absence of a declaration must be an error rather than a silent default.

What a declaration is not. Presence in this manifest is a statement that the
route does not require authentication, together with the control that makes that
acceptable. It is not an assertion that the route is harmless, and it does not
exempt the route from any other control.
"""
from __future__ import annotations

from typing import Any, Dict, List

# ── The dependencies that constitute a gate ──────────────────────────────────
#
# A route is gated when one of these appears among its resolved dependencies,
# whether applied at `include_router(...)` or at the `APIRouter(...)`
# construction. Both locations must be considered: `admin_users_router` and
# `executives_router` declare `dependencies=[Depends(require_admin)]` on the
# router itself and appear ungated if only the registration line is inspected.
GATE_DEPENDENCIES = frozenset({
    "require_data_access",
    "require_admin",
    "require_governance_actor",
    "require_session",
})

# ── Reasons ──────────────────────────────────────────────────────────────────

_STATIC = ("Static page or asset. The application serves the frontend, and a "
           "login cannot be presented to a caller who has not yet loaded the "
           "page that offers it. No database call and no subject data.")

_HEALTH = ("Liveness or status endpoint, consumed by the platform and by "
           "uptime monitoring, neither of which authenticates. Reports process "
           "state only.")

_AUTH = ("Authentication endpoint. It cannot require a session, because "
         "obtaining one is its purpose. Protected instead by per-IP and "
         "per-account rate limiting (20/900s and 3 failures/900s), and by "
         "single-use tokens on the reset path.")

_FEATURE_FLAG = ("Reports one boolean: whether the guest demo is offered. The "
                 "sign-in page reads it before anyone has a session, to decide "
                 "whether to show the demo button. It reads configuration only, "
                 "touches no data, and discloses no identifier, limit or count.")

_GUEST_DEMO = ("Issues the shared guest demo session. It cannot require a "
               "session, because obtaining one is its purpose. Answers 404 "
               "unless GUEST_DEMO_ENABLED=1, and the release guard refuses a "
               "deployed start with the demo on unless the dataset is attested "
               "as demo data. Protected by a per-IP limit (30/hour), Turnstile "
               "when configured, and a cap on concurrent guest sessions. The "
               "session it issues is confined by the guest boundary to an "
               "allowlist of read routes, with AI caps.")

_WEBHOOK = ("Inbound provider webhook. The sender is Slack, Teams or a "
            "telephony carrier, none of which can present a CRM session. "
            "Authenticity is established by the provider's own signature or "
            "shared secret, not by this layer.")

_REFUSED_IN_CODE = ("Refused in code: returns HTTP 410 before reading the request, "
                    "reads no configuration and has no side effect (finding "
                    "NEW-01; owner decision 2026-11-15, WhatsApp disabled and "
                    "provider deferred). Re-enabling it requires new code that "
                    "verifies the provider's signature before any side effect, "
                    "an independent security review, and a separate owner "
                    "decision.")

_CUSTOMER_SCOPED = ("Customer self-service, scoped to the caller's own records "
                    "by `write_guard.set_customer_scope`. The caller is "
                    "identified by the portal token, and `execute_sp` refuses "
                    "general CRM queries outright while a customer scope is "
                    "set, so the scope cannot be widened from inside.")

_LINK_TOKEN = ("Customer self-service reached from a link in an email the "
               "customer already received. Authorisation is the signed token in "
               "the link, verified per request; an unsigned or expired request "
               "returns `invalid_link`.")

_PUBLIC_PRODUCT = ("Public product surface, deliberately anonymous. Serves "
                   "no customer subject: verified by probe on 2026-09-11, when "
                   "/sdr/chat declined a request to list contacts and returned "
                   "no subject identifier.")

_AGGREGATE = ("Aggregate figures only, and no customer subject. Bounded by "
              "`response_model=HomeIndexResponse`, so the payload cannot carry "
              "a record even if the stored procedure returned one. Business "
              "scale is withheld separately: `total_amount` and "
              "`weighted_amount` are null unless the caller is authenticated. "
              "See docs/decision_d01_retire_public_read.md.")

_DECISION_LINK = ("Governance decision link. Authorisation is an HMAC bound to "
                  "the approval, the action, the executive and a per-issuance "
                  "nonce, valid for 72 hours. The GET renders a confirmation "
                  "and decides nothing; only the POST decides.")

_EMBED_KEY = ("Embedded widget surface, authorised by the embed key in the "
              "path. A CRM session is not available in a third-party page, "
              "which is the reason the key exists.")

_CONSENT = ("CASL consent surface. An unsubscribe link must work for a "
            "recipient who has no account, which is the point of it. Verified "
            "on 2026-09-11 not to be an existence oracle: a known address and "
            "an unknown address return identical responses.")

_DSAR = ("Data-subject request intake. A subject exercising Article 15 or 17 "
         "rights is by definition not a CRM user, so a session cannot be "
         "required. Intake only; fulfilment is governed separately.")

_CONTACT_FORM = ("Public contact form. Accepts a message and creates no "
                 "customer subject on the read side.")

_FRAMEWORK_DOCS = (
    "Framework documentation route, served by FastAPI's defaults. The "
    "application does not set `docs_url`, `openapi_url` or `redoc_url`, so "
    "anonymous access here is the framework default rather than a decision "
    "this repository has recorded. These routes are outside customer-subject "
    "authorisation: they publish the API description, which is route names, "
    "methods and schemas, and no customer record. They are not thereby "
    "approved for public exposure. The 2026-09-07 architecture reassessment "
    "recorded the exposure as N-03, graded it a reconnaissance aid rather than "
    "a direct breach, and marked it DECISION REQUIRED; that decision is still "
    "open and is not this module's to make. Declared here so the route is "
    "visible to the audit, and so that N-03 is reachable from the code.")

_CALENDAR_TOKEN = (
    "Calendar subscription feed, consumed by a calendar client that cannot "
    "present a CRM session. Authorisation is the shared secret in "
    "CALENDAR_FEED_TOKEN, verified per request; production returned 403 to an "
    "unauthenticated probe on 2026-09-11. The route does disclose customer "
    "subjects, specifically account names, activity subjects and activity "
    "descriptions, so the token is load-bearing rather than incidental. The "
    "check is `if required and token != required`, which means an unset "
    "CALENDAR_FEED_TOKEN serves the feed to everyone. That configuration "
    "dependency is covered by the blocking `calendar_feed` control in "
    "release_guard, which refuses release unless the token is set or "
    "CALENDAR_FEED_PUBLIC=1 records the exposure as a deliberate choice.")

_IDENTIFIER_ONLY = (
    "Storefront checkout address lookup. It cannot require a session, because "
    "the guest checkout flow in store-home.html calls it before any account "
    "exists. Authorisation is knowledge of the record identifier alone. See "
    "UNRESOLVED_EXPOSURES below: this declaration records the current state "
    "and does not assert that the state is correct.")

# ── The manifest ─────────────────────────────────────────────────────────────
#
# Keyed "METHOD /path" so that adding a method to an existing path is also
# caught. Paths use the FastAPI template form, e.g. "{session_id}".

UNGATED_ROUTES: Dict[str, str] = {
    # Static pages and assets
    "GET /": _STATIC,
    "GET /favicon.ico": _STATIC,
    "GET /index.html": _STATIC,
    "GET /setup.html": _STATIC,
    "GET /trust.html": _STATIC,
    "GET /widget.js": _STATIC,
    "GET /widget-demo.html": _STATIC,
    "GET /store-home.html": _STATIC,
    "GET /order-status.html": _STATIC,
    "GET /return-policy.html": _STATIC,
    "GET /platform-health.html": _STATIC,
    "GET /governance-mgmt.html": _STATIC,
    "GET /executives-mgmt.html": _STATIC,
    "GET /knowledge-mgmt.html": _STATIC,
    "GET /lead-chat.html": _STATIC,
    "GET /lead-mgmt.html": _STATIC,
    "GET /notifications-chat.html": _STATIC,
    "GET /notifications-mgmt.html": _STATIC,
    "GET /opportunity-chat.html": _STATIC,
    "GET /opportunity-mgmt.html": _STATIC,
    "GET /orchestrator-chat.html": _STATIC,
    "GET /orchestrator-mgmt.html": _STATIC,
    "GET /order-chat.html": _STATIC,
    "GET /order-mgmt.html": _STATIC,
    "GET /product-chat.html": _STATIC,
    "GET /product-mgmt.html": _STATIC,
    "GET /account-chat.html": _STATIC,
    "GET /account-mgmt.html": _STATIC,
    "GET /accounting-chat.html": _STATIC,
    "GET /accounting-mgmt.html": _STATIC,
    "GET /activity-chat.html": _STATIC,
    "GET /activity-mgmt.html": _STATIC,
    "GET /admin-users.html": _STATIC,
    "GET /agent-console.html": _STATIC,
    "GET /agent-ops.html": _STATIC,
    "GET /agent-studio.html": _STATIC,
    "GET /analytics-chat.html": _STATIC,
    "GET /analytics-mgmt.html": _STATIC,
    "GET /auth.html": _STATIC,
    "GET /case-mgmt.html": _STATIC,
    "GET /contact-chat.html": _STATIC,
    "GET /contact-mgmt.html": _STATIC,
    "GET /customer-portal.html": _STATIC,
    "GET /email-chat.html": _STATIC,
    "GET /email-mgmt.html": _STATIC,

    # Health and status
    "GET /health": _HEALTH,
    "GET /store-health": _HEALTH,
    "GET /portal/health": _HEALTH,
    "GET /order-status/health": _HEALTH,
    "GET /transports/status": _HEALTH,
    "GET /auth-health": _HEALTH,

    # Authentication
    "POST /auth/signup": _AUTH,
    "POST /auth/signin": _AUTH,
    "POST /auth/signout": _AUTH,
    "POST /auth/change-password": _AUTH,
    "POST /auth/password-reset/request": _AUTH,
    "POST /auth/password-reset/confirm": _AUTH,
    "POST /auth/verify-code": _AUTH,
    "POST /auth/verify-email": _AUTH,
    "POST /auth/resend-verification": _AUTH,
    "POST /auth/guest": _GUEST_DEMO,
    "GET /auth/guest/status": _FEATURE_FLAG,

    # Inbound provider webhooks
    "GET /whatsapp/inbound": _REFUSED_IN_CODE,
    "POST /whatsapp/inbound": _REFUSED_IN_CODE,
    "POST /slack/events": _WEBHOOK,
    "POST /slack/interactive": _WEBHOOK,
    "POST /teams/messages": _WEBHOOK,
    "POST /telephony/sms/inbound": _WEBHOOK,
    "GET /telephony/texml/say": _WEBHOOK,
    "POST /telephony/texml/say": _WEBHOOK,
    "POST /voice/support/inbound": _WEBHOOK,
    "POST /voice/support/turn": _WEBHOOK,
    "POST /voice/support/verify": _WEBHOOK,
    "POST /voice/support/transfer-result": _WEBHOOK,
    "POST /sdr/voice/inbound": _WEBHOOK,
    "POST /sdr/voice/turn": _WEBHOOK,
    "POST /sdr/voice/whisper": _WEBHOOK,
    "POST /sdr/voice/transfer-result": _WEBHOOK,

    # Customer self-service, scoped to the caller's own records
    "GET /portal/me": _CUSTOMER_SCOPED,
    "GET /portal/ask": _CUSTOMER_SCOPED,
    "GET /portal/cases": _CUSTOMER_SCOPED,
    "GET /portal/cases/{case_id}": _CUSTOMER_SCOPED,
    "GET /portal/orders": _CUSTOMER_SCOPED,
    "GET /portal/orders/{order_id}": _CUSTOMER_SCOPED,
    "GET /portal/invoices": _CUSTOMER_SCOPED,
    "GET /portal/quotes": _CUSTOMER_SCOPED,

    # Customer self-service reached from a signed link
    "GET /order-status": _LINK_TOKEN,
    "GET /order-status/summary": _LINK_TOKEN,
    "GET /order-status/cancel/reasons": _LINK_TOKEN,
    "POST /order-status/ask": _LINK_TOKEN,
    "POST /order-status/cancel/request": _LINK_TOKEN,
    "POST /order-status/cancel/confirm": _LINK_TOKEN,
    "GET /booking/invite": _LINK_TOKEN,
    "GET /return-policy": _LINK_TOKEN,
    "GET /return-policy/content": _LINK_TOKEN,

    # Public product surfaces
    "POST /store-chat": _PUBLIC_PRODUCT,
    "POST /sdr/chat": _PUBLIC_PRODUCT,
    "POST /agents/custom/{slug}/chat": _PUBLIC_PRODUCT,
    "GET /home-index": _AGGREGATE,
    "POST /contact": _CONTACT_FORM,
    "GET /consent/status": _CONSENT,
    "GET /email/unsubscribe": _CONSENT,
    "POST /dsar/request": _DSAR,
    "GET /calendar/activities.ics": _CALENDAR_TOKEN,
    "GET /auth/address": _IDENTIFIER_ONLY,
    "GET /compliance/posture": _PUBLIC_PRODUCT,
    "GET /compliance/summary": _PUBLIC_PRODUCT,

    # Framework documentation. See N-03; the decision is open.
    "GET /openapi.json": _FRAMEWORK_DOCS,
    "GET /docs": _FRAMEWORK_DOCS,
    "GET /docs/oauth2-redirect": _FRAMEWORK_DOCS,
    "GET /redoc": _FRAMEWORK_DOCS,

    # Governance decision link
    "GET /governance/decide": _DECISION_LINK,
    "POST /governance/decide": _DECISION_LINK,

    # Embedded widget
    "GET /embed/v1/{embed_key}/config": _EMBED_KEY,
    "POST /embed/v1/{embed_key}/chat": _EMBED_KEY,
    "OPTIONS /embed/v1/{embed_key}/{rest:path}": _EMBED_KEY,
}


# ── Authorised, but not by a dependency ──────────────────────────────────────
#
# Routes that perform their own authorisation inside the handler. They are not
# ungated, and they are not gated in the sense this module can verify. The
# distinction is kept in the type of the declaration rather than only in its
# prose, because a reader scanning for the word "ungated" would otherwise
# either miss the route or misread it.
#
# Two things follow from an entry here, and both are the point of it.
#
# The gate detector cannot verify the control. `gates_on` reads dependencies,
# and there is no dependency to read, so nothing in this module confirms the
# handler still performs the check it is credited with.
#
# The route therefore needs governance and tests of its own. An entry here
# records that requirement; it does not satisfy it.

HANDLER_AUTHORIZED_ROUTES: Dict[str, str] = {
    "WS /voice/stream/{line}": (
        "WebSocket carrying one carrier media stream per call. It is NOT "
        "dependency-gated: `include_router(voice_stream_ws_router)` passes no "
        "dependencies, and the route is registered unconditionally, "
        "irrespective of VOICE_STREAM_ENABLED. Authorisation is performed in "
        "the handler, which closes the connection with code 4403 unless the "
        "line is known and the HMAC token verifies, before `ws.accept()` and "
        "before any application work. The token is minted inside the "
        "signature-verified inbound webhook, which is why the carrier can "
        "present it and an arbitrary caller cannot: a WebSocket connect cannot "
        "itself be signed by the carrier. "
        "Two limits are recorded rather than implied. The control sits outside "
        "the dependency-gate mechanism, so nothing in this module verifies it "
        "and a regression in the handler would not fail this audit. No test in "
        "the governance suite exercises the WebSocket's authorisation at all, "
        "verified by search on 2026-09-12. Separate governance and test "
        "coverage are therefore outstanding for this route, and this entry is "
        "a record of that, not a substitute for it."),
}


# ── Declared, but not thereby accepted ───────────────────────────────────────
#
# A declaration above records that a route is reachable without authentication
# and states the control that makes that so. It is not a finding that the
# arrangement is correct. Where the two differ, the difference is recorded here
# rather than resolved by the wording of the reason, because a reason written
# to sound acceptable is how an exposure becomes permanent.
#
# Entries here are open questions carried forward for decision. They must also
# appear in UNGATED_ROUTES, so that the manifest stays complete and the route
# does not fail the undeclared check while the question is open.

UNRESOLVED_EXPOSURES: Dict[str, str] = {
    "GET /auth/address": (
        "Returns the postal address held for a lead, contact or account to an "
        "unauthenticated caller who supplies the identifier. Three properties "
        "are worth separating. First, the identifier is a UUID and is "
        "therefore not enumerable, so this is not a bulk disclosure. Second, "
        "the identifier is nonetheless not a credential: it is not secret, not "
        "rotatable and not revocable, and it appears in ordinary application "
        "traffic. Third, and independently of whether the caller is "
        "authenticated, the handler does not verify that the identifier "
        "belongs to the caller. In the signed-in storefront path the "
        "identifiers are read from localStorage and sent by the browser, so a "
        "signed-in customer who substitutes another identifier receives that "
        "other party's address. Adding a session requirement would therefore "
        "not close the second half of this, and removing the route would break "
        "guest checkout, which has no session by design. The remedy is scope "
        "verification rather than a gate, and it is a change to the checkout "
        "flow rather than to the route alone. Raised 2026-09-11 by the "
        "construction of this manifest; not remediated in that change, and "
        "carried here so that it is not lost."),
}


def route_key(method: str, path: str) -> str:
    return f"{method.upper()} {path}"


def served_routes(app: Any) -> List[Any]:
    """Every route the application serves, in matching order, including those
    added through a router and routers nested inside routers.

    From FastAPI 0.14x `app.routes` holds one opaque object per included router,
    so reading it directly finds almost nothing. The framework's own walker gives
    each route with the prefix and the dependencies it is really served under. On
    an older framework `app.routes` is already flat. If neither holds, the opaque
    objects reach `classify`, which reports them and fails the audit."""
    try:
        from fastapi.routing import iter_route_contexts
    except ImportError:
        return list(app.routes)
    return list(iter_route_contexts(app.routes))


def is_a(route: Any, *kinds: type) -> bool:
    """isinstance for a served route, which may be the framework's wrapper."""
    return isinstance(getattr(route, "original_route", route), kinds)


def find_route(app: Any, method: str, path: str) -> Any:
    """The first served HTTP route for this method and path template."""
    from starlette.routing import Route
    for r in served_routes(app):
        if is_a(r, Route) and r.path == path and method in (r.methods or ()):
            return r
    raise AssertionError(f"{method} {path} is not registered")


def gates_on(route: Any) -> set:
    """The gate dependencies in force for one route.

    Reads both the route's own `dependencies` and its resolved `dependant`,
    because a gate applied at `APIRouter(...)` construction appears only in the
    latter.
    """
    found = set()
    for dep in getattr(route, "dependencies", []) or []:
        call = getattr(dep, "dependency", None)
        if call is not None:
            found.add(getattr(call, "__name__", str(call)))
    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        for sub in getattr(dependant, "dependencies", []) or []:
            call = getattr(sub, "call", None)
            if call is not None:
                found.add(getattr(call, "__name__", str(call)))
    return found & GATE_DEPENDENCIES


def route_keys(route: Any) -> List[str]:
    """The manifest keys for one route object, or [] if it serves no request.

    Three representations, one per route class the application registers:

        APIRoute, Route      "GET /contacts"      one key per method
        APIWebSocketRoute    "WS /voice/stream/{line}"

    A WebSocket has no HTTP method, so it is keyed on the `WS` prefix rather
    than being forced into a method slot. An unrecognised class returns [] and
    is reported by `classify` as unclassified, which fails the audit. That is
    deliberate: a route class nobody has considered must stop the build rather
    than be dropped the way `APIWebSocketRoute` was dropped by the type filter
    this function replaces.
    """
    from fastapi.routing import APIWebSocketRoute
    from starlette.routing import Route as StarletteRoute

    if is_a(route, APIWebSocketRoute):
        return [f"WS {route.path}"]
    if is_a(route, StarletteRoute):
        return [route_key(m, route.path)
                for m in sorted(route.methods or []) if m != "HEAD"]
    return []


def classify(app: Any) -> Dict[str, List[str]]:
    """Compare the application's live routes against this manifest.

    Returns `gated`, `declared`, `handler_authorized`, `undeclared`, `stale`
    and `unclassified`.

    `undeclared` is the failure this module exists to produce: a route that is
    reachable without authentication and that nobody has stated a reason for.

    `unclassified` is the failure that keeps the population honest. A route
    object whose class this function does not recognise is reported rather than
    skipped, so the audit cannot quietly shrink when a new route class appears.
    The first version of this module skipped everything that was not an
    `APIRoute` and reported full coverage while omitting five routes.

    `handler_authorized` is separated from `declared` because the two make
    different statements. A declared route is reachable without authentication.
    A handler-authorized route is authorised by a check this module cannot see,
    and collapsing them would describe one as the other.

    `stale` matters for its own reason. A declaration that no longer matches a
    live route is a permission granted to nothing, and it will be read by the
    next person as evidence that an exposure was considered and accepted when
    in fact the route has been renamed or removed.
    """
    from starlette.routing import Mount

    gated: List[str] = []
    declared: List[str] = []
    handler_authorized: List[str] = []
    undeclared: List[str] = []
    unclassified: List[str] = []
    seen: set = set()

    for route in served_routes(app):
        keys = route_keys(route)
        if not keys:
            # A Mount serves a whole sub-application and cannot be gated per
            # route; it is named so a reviewer sees it, rather than skipped.
            label = ("MOUNT " if is_a(route, Mount) else
                     type(getattr(route, "original_route", route)).__name__ + " ")
            unclassified.append(label + str(getattr(route, "path", "?")))
            continue
        for key in keys:
            seen.add(key)
            if gates_on(route):
                gated.append(key)
            elif key in HANDLER_AUTHORIZED_ROUTES:
                handler_authorized.append(key)
            elif key in UNGATED_ROUTES:
                declared.append(key)
            else:
                undeclared.append(key)

    stale = [k for k in list(UNGATED_ROUTES) + list(HANDLER_AUTHORIZED_ROUTES)
             if k not in seen]
    return {"gated": sorted(gated), "declared": sorted(declared),
            "handler_authorized": sorted(handler_authorized),
            "undeclared": sorted(undeclared), "stale": sorted(stale),
            "unclassified": sorted(unclassified)}


# ── Data-gated operations that public read opens to everyone ─────────────────
#
# The data gate reads a write from the request's `mode` or `action`. Under
# API_PUBLIC_READ=1 any other request is a read, whatever its HTTP method. These
# are the non-GET operations that posture therefore admits without a session.
# test_route_authorization_sweep.py measures the set and requires it to be this one.
_CHAT = ("Agent question endpoint; a POST because the question is in the body. "
         "The caller's role is stamped as anonymous, and the write guard "
         "refuses every stored procedure mode that writes for that role. "
         "Limited per address with every other anonymous read, and its model "
         "calls per address, per day and per request (app/core/public_visitor).")

PUBLIC_READ_OPERATIONS: Dict[str, str] = {
    **{f"POST /{name}": _CHAT for name in (
        "account-chat", "accounting-chat", "activity-chat", "case-chat",
        "contact-chat", "lead-chat", "leads-chat", "notification-chat",
        "notifications-chat", "opportunity-chat", "orchestrator-chat",
        "order-chat", "orders-chat", "prod-chat")},
    "POST /voice/azure-token": (
        "Admitted by the gate and refused by the handler: a visitor gets no "
        "speech token, because one token allows unlimited speech usage on the "
        "Azure account while it is valid. The pages fall back to the browser's "
        "own recognition. It reads and writes no CRM data."),
}
