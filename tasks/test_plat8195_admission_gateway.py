"""PLAT-8195 §8.1 admission-gateway tests — pure, no cluster required.

Covers the §8.1 invariants the HLD binds:
- Registration shape: `{kind,pid,boot_nonce}`, known kinds only, duplicate
  pids rejected, exactly-one master/mcp enforced.
- Readiness: true only in SERVING with every expected participant registered
  and healthy; a dead participant blocks it immediately.
- Lifecycle: delegated to the §8.2 drain machine — the close/broadcast
  pairing is asserted here too (no gap between them).
"""

from __future__ import annotations

import unittest

from tasks.services.admission_drain import InvalidTransition
from tasks.services.admission_gateway import (
    FRONTEND_MCP_PORT,
    FRONTEND_REST_PORT,
    KIND_GUNICORN_MASTER,
    KIND_MCP,
    KIND_REST_WORKER,
    DuplicatePid,
    ExpectedCountViolation,
    GatewayState,
    UnknownKind,
)


def make_state(rest_workers: int = 2, broadcasts=None):
    return GatewayState(
        expected_rest_workers=rest_workers,
        broadcast_close_admission=(broadcasts or (lambda g: None)),
        epoch_matches=lambda: True,
    )


class RegistrationTests(unittest.TestCase):
    def test_known_kinds_only(self):
        state = make_state()
        with self.assertRaises(UnknownKind):
            state.register("sidecar", 123, "nonce-x")

    def test_duplicate_pid_rejected(self):
        state = make_state()
        state.register(KIND_REST_WORKER, 4242, "nonce-a")
        with self.assertRaises(DuplicatePid):
            state.register(KIND_REST_WORKER, 4242, "nonce-b")

    def test_same_nonce_re_registration_is_idempotent(self):
        state = make_state()
        state.register(KIND_REST_WORKER, 4242, "nonce-a")
        state.register(KIND_REST_WORKER, 4242, "nonce-a")  # no raise
        self.assertEqual(len(state.by_nonce), 1)

    def test_same_nonce_kind_change_is_refused(self):
        # rui P2 (rui review 2026-12-13): kind is fixed per boot epoch — the
        # wire contract is one process per boot_nonce, fixed kind. Mutating
        # the kind in place voids the exactly-one counters (only maintained
        # on the new-registration path) and could let ready() pass with zero
        # masters present.
        state = make_state()
        state.register(KIND_GUNICORN_MASTER, 100, "master-1")
        with self.assertRaises(InvalidTransition):
            state.register(KIND_MCP, 300, "master-1")
        self.assertEqual(state.by_nonce["master-1"].kind, KIND_GUNICORN_MASTER)
        self.assertNotIn(KIND_MCP, [p.kind for p in state.by_nonce.values()])
        self.assertEqual(state.missing_participants(), {"mcp": 1, "rest-worker": 2})

    def test_same_nonce_kind_change_refusal_keeps_counters_exact(self):
        state = make_state()
        state.register(KIND_GUNICORN_MASTER, 100, "master-1")
        with self.assertRaises(InvalidTransition):
            state.register(KIND_MCP, 300, "master-1")
        # The refused flip leaves the master registered and counted: the
        # master missing-gap is gone (this is the pin — the pre-cure head
        # voided it here).
        self.assertNotIn(KIND_GUNICORN_MASTER, state.missing_participants())
        # A compliant same-kind re-registration with a new pid still succeeds:
        # the idempotent contract itself is intact.
        state.register(KIND_GUNICORN_MASTER, 101, "master-1")
        self.assertEqual(state.by_nonce["master-1"].pid, 101)
        self.assertEqual(len(state.by_nonce), 1)

    def test_exactly_one_master(self):
        state = make_state()
        state.register(KIND_GUNICORN_MASTER, 100, "master-1")
        with self.assertRaises(ExpectedCountViolation):
            state.register(KIND_GUNICORN_MASTER, 101, "master-2")

    def test_exactly_one_mcp(self):
        state = make_state()
        state.register(KIND_MCP, 200, "mcp-1")
        with self.assertRaises(ExpectedCountViolation):
            state.register(KIND_MCP, 201, "mcp-2")

    def test_expected_rest_worker_count_is_pinned(self):
        state = make_state(rest_workers=2)
        state.register(KIND_REST_WORKER, 11, "w-1")
        self.assertEqual(
            state.missing_participants(),
            {"gunicorn-master": 1, "mcp": 1, "rest-worker": 1},
        )
        state.register(KIND_REST_WORKER, 12, "w-2")
        self.assertEqual(state.missing_participants(), {"gunicorn-master": 1, "mcp": 1})


class ReadinessTests(unittest.TestCase):
    def test_not_ready_before_serve(self):
        state = make_state()
        state.register(KIND_GUNICORN_MASTER, 100, "m")
        state.register(KIND_MCP, 200, "mcp")
        state.register(KIND_REST_WORKER, 11, "w-1")
        self.assertFalse(state.ready())

    def test_ready_when_serving_with_all_participants(self):
        state = make_state(rest_workers=1)
        state.register(KIND_GUNICORN_MASTER, 100, "m")
        state.register(KIND_MCP, 200, "mcp")
        state.register(KIND_REST_WORKER, 11, "w-1")
        state.serve()
        self.assertTrue(state.ready())

    def test_dead_participant_blocks_readiness(self):
        state = make_state(rest_workers=1)
        state.register(KIND_GUNICORN_MASTER, 100, "m")
        state.register(KIND_MCP, 200, "mcp")
        state.register(KIND_REST_WORKER, 11, "w-1")
        state.serve()
        state.mark_dead("w-1")
        self.assertFalse(state.ready())
        state.mark_healthy("w-1")
        self.assertTrue(state.ready())

    def test_readiness_blocks_again_after_death(self):
        state = make_state(rest_workers=1)
        state.register(KIND_GUNICORN_MASTER, 100, "m")
        state.register(KIND_MCP, 200, "mcp")
        state.register(KIND_REST_WORKER, 11, "w-1")
        state.serve()
        self.assertTrue(state.ready())
        state.mark_dead("m")
        self.assertFalse(state.ready())


class LifecycleDelegationTests(unittest.TestCase):
    def test_drain_broadcast_fires_exactly_once(self):
        seen = []
        state = make_state(broadcasts=seen.append)
        state.register(KIND_GUNICORN_MASTER, 100, "m")
        state.register(KIND_MCP, 200, "mcp")
        state.register(KIND_REST_WORKER, 11, "w-1")
        state.serve()
        gen = state.begin_drain()
        self.assertEqual(seen, [gen])
        self.assertEqual(state.state, "DRAINING")

    def test_ack_and_complete(self):
        state = make_state()
        state.register(KIND_GUNICORN_MASTER, 100, "m")
        state.register(KIND_MCP, 200, "mcp")
        state.register(KIND_REST_WORKER, 11, "w-1")
        state.serve()
        state.begin_drain()
        for nonce in ("m", "mcp", "w-1"):
            state.ack(nonce)
        self.assertEqual(state.maybe_complete(), "QUIESCED")
        state.terminate()
        self.assertEqual(state.state, "TERMINATING")


class PortConstantsTests(unittest.TestCase):
    def test_frontend_ports_match_hld(self):
        self.assertEqual(FRONTEND_REST_PORT, 8002)
        self.assertEqual(FRONTEND_MCP_PORT, 18102)


if __name__ == "__main__":
    unittest.main()
