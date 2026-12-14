"""PLAT-8195 §5.2 request-layer bindings — pure classification + accessors.

Slice 2, landed SHADOWED per the card's §11 partition: this module and the
``AdmissionBudgetMiddleware`` that consumes it MINT and OBSERVE only. There is
no enforcement surface here: no response is ever constructed, no response
status is ever set, and the request path can never be bypassed or altered
by this layer.
What binds (the 11:57 disposition's item 2):
- ``classify_budget_class`` — the §5.1 budget-class table applied to
  (method, path, membership-provider flag) at the gateway-equivalent layer.
- ``bind_request_deadline`` / ``request_deadline`` — the request attribute
  contract for the minted ``Deadline`` (from the landed §5.2 module).
- ``shadow_observation`` — the fixed observation schema handed to the
  injected sink (pinned by tests; carries no response-affecting field).

The ``NoEnforcement`` module invariant is structural: this file contains no
HTTP response construction, no response-status surface, and no exception that escapes to
the middleware chain (the middleware wraps every observation in try/except).
"""

from __future__ import annotations

from typing import Callable, Optional

from .admission_constants import (
    ASYNC_REJECT_THRESHOLD_S,
    LOCAL_MUTATION_WIRE_CUTOFF_S,
    MEMBERSHIP_PROVIDER_WIRE_CUTOFF_S,
    ORDINARY_READ_WIRE_CUTOFF_S,
)
from .admission_deadline import (
    BUDGET_LOCAL_MUTATION,
    BUDGET_MEMBERSHIP_PROVIDER,
    BUDGET_ORDINARY_READ,
    Deadline,
)

REQUEST_ATTR = "_admission_deadline"

MUTATION_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

WIRE_CUTOFFS = {
    BUDGET_MEMBERSHIP_PROVIDER: MEMBERSHIP_PROVIDER_WIRE_CUTOFF_S,
    BUDGET_ORDINARY_READ: ORDINARY_READ_WIRE_CUTOFF_S,
    BUDGET_LOCAL_MUTATION: LOCAL_MUTATION_WIRE_CUTOFF_S,
}

# --- fixed shadow-observation schema (pinned by tests) ----------------------
SHADOW_FIELDS = (
    "method",
    "path",
    "budget_class",
    "wire_cutoff_s",
    "request_id",
)

# The structural invariant, stated as data: this module enforces NOTHING.
ENFORCED_RESPONSES: tuple = ()

ShadowSink = Callable[[dict], None]


def classify_budget_class(
    method: str, path: str, is_membership_provider: bool
) -> str:
    """§5.1 budget-class table at the request layer (shadow classification).

    Membership-provider boundary wins (its 350/500 ms class is a lane
    property, not a method property); then method shape decides between the
    read and mutation classes. Unknown methods classify to the mutation
    class — the STRICTER of the two ordinary classes — so an unclassified
    verb can never mint a longer budget than it deserves. Work that cannot
    finish inside the local-mutation wire cutoff is a §5.1 async-reject
    surface (threshold = the mutation cutoff); the async-reject DECISION
    itself is enforcement and stays behind the registry gate — this module
    only carries the threshold constant through.
    """
    if is_membership_provider:
        return BUDGET_MEMBERSHIP_PROVIDER
    if method in READ_METHODS:
        return BUDGET_ORDINARY_READ
    return BUDGET_LOCAL_MUTATION


def async_reject_threshold_s() -> float:
    """The §5.1 threshold carried through for slice-3 consumers (constant
    only — the decision is enforcement and lives behind the registry gate)."""
    return ASYNC_REJECT_THRESHOLD_S


def wire_cutoff_for(budget_class: str) -> float:
    """Wire cutoff for a classified budget class (never widened here — the
    values come from the §10-gated constants module via the Deadline module)."""
    return WIRE_CUTOFFS[budget_class]


def bind_request_deadline(request, deadline: Deadline) -> None:
    """Attach the minted Deadline to the request (the request-attribute
    contract downstream views consume once the registry gate opens)."""
    setattr(request, REQUEST_ATTR, deadline)


def request_deadline(request) -> Optional[Deadline]:
    """Read the bound Deadline (None when unbound — never raises)."""
    return getattr(request, REQUEST_ATTR, None)


def shadow_observation(
    method: str, path: str, budget_class: str, deadline: Deadline
) -> dict:
    """The fixed observation dict handed to the sink. Pinned schema; carries
    no response-affecting field."""
    return {
        "method": method,
        "path": path,
        "budget_class": budget_class,
        "wire_cutoff_s": WIRE_CUTOFFS[budget_class],
        "request_id": deadline.request_id,
    }
