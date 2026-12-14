"""PLAT-8195 §10 reference-constants lint — value pins for the ship-gate.

The card's ship gate: "the reference-constants lint (any widening of the
10 s / 15 s / 20 s / 30 s / 150 s constants requires Architecture
re-review)". ``validate_reference_constants`` (nagi, test_plat8195_
admission_modules.py:78) enforces STRUCTURE (ladder monotonic, coop < wire)
but no test pinned the VALUES — a structure-preserving widening (10 → 12,
relist 150 → 200) would pass CI and reach review unflagged. These pins make
any widening fail CI; they also bind the constants to HLD v12 §8 semantics
and catch the 2026-09-09 seed's relist/pod-grace conflation.
"""

import tasks.services.admission_constants as ac


def test_structural_validator_passes_on_hld_constants():
    ac.validate_reference_constants()


def test_budget_classes_match_hld_s51():
    assert ac.MEMBERSHIP_PROVIDER_COOPERATIVE_S == 0.350
    assert ac.MEMBERSHIP_PROVIDER_WIRE_CUTOFF_S == 0.500
    assert ac.ORDINARY_READ_COOPERATIVE_S == 4.5
    assert ac.ORDINARY_READ_WIRE_CUTOFF_S == 5.0
    assert ac.LOCAL_MUTATION_COOPERATIVE_S == 8.0
    assert ac.LOCAL_MUTATION_WIRE_CUTOFF_S == 10.0
    assert ac.ASYNC_REJECT_THRESHOLD_S == 10.0


def test_phase_ladder_matches_hld_s54():
    assert ac.PHASE_COOPERATIVE_CANCEL_S == 8.0
    assert ac.PHASE_TERM_FENCE_S == 8.25
    assert ac.PHASE_KILL_AND_DB_FENCE_S == 8.75
    assert ac.PHASE_PROOF_WINDOW_S == 9.75
    assert ac.PHASE_WIRE_CUTOFF_S == 10.0


def test_reference_constants_match_hld_s8():
    assert ac.REFERENCE_DRAIN_ACK_BUDGET_S == 15.0
    assert ac.REFERENCE_QUIESCE_BUDGET_S == 20.0
    assert ac.REFERENCE_TERMINATE_BUDGET_S == 30.0
    assert ac.REFERENCE_POD_GRACE_S == 150.0
    assert ac.REFERENCE_OBSERVER_RELIST_INTERVAL_S == 60.0
    assert ac.REFERENCE_FINALIZER_STUCK_ALERT_S == 180.0


def test_hld_s9_monotonic_chain():
    """HLD §9 must-always: coop < TERM < KILL < proof < wire < drain target
    < graceful timeout < supervisor stopwait < pod grace."""
    assert ac.LOCAL_MUTATION_COOPERATIVE_S < ac.PHASE_TERM_FENCE_S
    assert ac.PHASE_TERM_FENCE_S < ac.PHASE_KILL_AND_DB_FENCE_S
    assert ac.PHASE_KILL_AND_DB_FENCE_S < ac.PHASE_PROOF_WINDOW_S
    assert ac.PHASE_KILL_AND_DB_FENCE_S < ac.LOCAL_MUTATION_WIRE_CUTOFF_S
    assert ac.LOCAL_MUTATION_WIRE_CUTOFF_S < ac.REFERENCE_DRAIN_ACK_BUDGET_S
    assert ac.REFERENCE_DRAIN_ACK_BUDGET_S < ac.REFERENCE_QUIESCE_BUDGET_S
    assert ac.REFERENCE_QUIESCE_BUDGET_S < ac.REFERENCE_TERMINATE_BUDGET_S
    assert ac.REFERENCE_TERMINATE_BUDGET_S < ac.REFERENCE_POD_GRACE_S


def test_observer_relist_bound_is_60s_not_150s():
    """HLD §8/M3: relist at most 60 s stale; 150 s is the POD GRACE. The
    2026-09-09 seed pinned 150.0 under the relist name — this pin keeps the
    two bounds distinct so a relist widening cannot hide as pod-grace."""
    assert ac.REFERENCE_OBSERVER_RELIST_INTERVAL_S == 60.0
    assert ac.REFERENCE_OBSERVER_RELIST_INTERVAL_S < ac.REFERENCE_POD_GRACE_S
