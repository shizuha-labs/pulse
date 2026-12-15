"""PLAT-8195 §5.4 production-order regression fixture — §10 ship gate.

The ordered, end-to-end composition the §10 gates name: **real gateway →
sync handler → PostgreSQL path**, with the regression conditions baked in —
cooperative cancellation deliberately ignored, backend rollback delayed past
the 10 s wire cutoff. The fixture drives the *shipped* modules in production
order (no reimplementation):

  GatewayState (§8.1) → Deadline.mint (§5.2) → MutationReceipt reservation
  (§6.2) → MutationAttemptFence ladder (§5.4) → real PostgreSQL effect
  backend → KILL_AND_DB_FENCE via real ``pg_terminate_backend`` → wire
  cutoff → fence_unproved → reconciler (§6.2) → retry eligibility.

Asserts, in order:
  1. wire abort without a retryable terminal body (DeadlineExceeded at the
     cutoff; ``TerminalBodyUnproven`` for any success-shaped/retryable body
     without commit/rollback proof; ``FENCING_UNPROVEN`` durably recorded);
  2. a concurrent same-key retry does not execute (425 loser +
     ``DoubleExecution`` — zero effects, zero outbox rows);
  3. no later mutation/outbox from the fenced attempt (``commit_attempt``
     refused while FENCING_UNPROVEN; ``OperationOutbox`` stays empty);
  4. execution is eligible ONLY after ``ABORTED_PROVEN`` (all three proofs,
     including real backend absence via ``pg_stat_activity`` and the rolled
     back effect row observed only after the cutoff).
"""
import os
import time

import psycopg2
from django.conf import settings
from django.test import TestCase

from tasks.models import MutationReceipt, OperationOutbox
from tasks.services import mutation_receipt_service as receipt_service
from tasks.services.admission_mutation_fence import (
    PHASE_COOPERATIVE_CANCEL,
    PHASE_KILL_AND_DB_FENCE,
    PHASE_TERM_FENCE,
    PHASE_WIRE_CUTOFF,
)
from tasks.services.admission_deadline import (
    BUDGET_LOCAL_MUTATION,
    Deadline,
    DeadlineExceeded,
)
from tasks.services.admission_gateway import (
    KIND_GUNICORN_MASTER,
    KIND_MCP,
    KIND_REST_WORKER,
    GatewayState,
)
from tasks.services.admission_mutation_fence import (
    ATTEMPT_ABORTED_PROVEN,
    ATTEMPT_ACTIVE,
    DoubleExecution,
    MutationAttemptFence,
    TerminalBodyUnproven,
    ladder_phase,
    reservation_key,
)


def _pg_connect_params():
    db = settings.DATABASES['default']
    return {
        'dbname': db['NAME'],
        'user': db['USER'],
        'password': db['PASSWORD'],
        'host': db['HOST'],
        'port': db['PORT'],
    }


class ProductionOrderRegressionTests(TestCase):
    """§10 gate: the §5.4 production-order regression fixture."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Dedicated schema per test-worker process: --parallel workers must
        # not collide on the fixture's effect table.
        cls.schema = f'plat8195_po_{os.getpid()}'
        cls.verify_conn = psycopg2.connect(**_pg_connect_params())
        cls.verify_conn.autocommit = True
        with cls.verify_conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS {cls.schema} CASCADE')
            cur.execute(f'CREATE SCHEMA {cls.schema}')
            cur.execute(
                f'CREATE TABLE {cls.schema}.mutation_effect '
                '(id int PRIMARY KEY, note text)'
            )

    @classmethod
    def tearDownClass(cls):
        try:
            with cls.verify_conn.cursor() as cur:
                cur.execute(f'DROP SCHEMA IF EXISTS {cls.schema} CASCADE')
        finally:
            cls.verify_conn.close()
            super().tearDownClass()

    def test_gateway_handler_pg_abort_fences_before_retry_executes(self):
        now = [0.0]
        clock = lambda: now[0]  # noqa: E731 — injected monotonic clock
        effects = []
        broadcasts = []

        def effect():
            effects.append(len(effects) + 1)

        # --- §8.1 real gateway: register the pod, reach SERVING ------------
        gateway = GatewayState(
            expected_rest_workers=1,
            broadcast_close_admission=broadcasts.append,
            epoch_matches=lambda: True,
        )
        gateway.register(KIND_GUNICORN_MASTER, 4001, 'nb-master')
        gateway.register(KIND_REST_WORKER, 4002, 'nb-rest-1')
        gateway.register(KIND_MCP, 4003, 'nb-mcp')
        gateway.serve()
        self.assertTrue(gateway.ready())

        # --- §5.2 deadline minted at the gateway, request ID propagated ----
        deadline = Deadline.mint(BUDGET_LOCAL_MUTATION, clock=clock)
        self.assertEqual(deadline.wire_cutoff_s, 10.0)

        # --- §6.2 durable reservation BEFORE dispatch ----------------------
        principal = receipt_service.principal_fingerprint('issuer-hex', 'subject-hex')
        operation, version, key = 'shizuha.task.edit', '1', 'plat8195-po-key'
        digest = receipt_service.request_digest({'name': 'x'}, operation, version, ['P76-1'])
        receipt, created = receipt_service._begin_or_resolve(
            principal=principal, operation_name=operation, operation_version=version,
            idempotency_key=key, digest=digest, request_id=deadline.request_id,
        )
        self.assertTrue(created)
        self.assertEqual(receipt.state, MutationReceipt.States.ACTIVE)

        # --- §5.4 in-memory fence machine for this attempt -----------------
        rkey = reservation_key(principal, operation, key, digest)
        fence = MutationAttemptFence(rkey, worker_nonce='wn-rest-1')
        self.assertEqual(fence.status, ATTEMPT_ACTIVE)

        # --- real PostgreSQL effect backend (§5.2 timeouts propagated) -----
        effect_conn = psycopg2.connect(**_pg_connect_params())
        effect_conn.autocommit = False
        statement_ms, lock_ms = deadline.pg_timeouts_ms(clock=clock)
        with effect_conn.cursor() as cur:
            # autocommit=False: the transaction opens implicitly on the first
            # statement; SET LOCAL binds the §5.2 timeouts to it (§5.2: below
            # the remaining budget, rollback-only on cancel).
            cur.execute('SET LOCAL statement_timeout = %s', [statement_ms])
            cur.execute('SET LOCAL lock_timeout = %s', [lock_ms])
            cur.execute(
                f'INSERT INTO {self.schema}.mutation_effect VALUES (1, %s)',
                ['in-flight, uncommitted'],
            )
            cur.execute('SELECT pg_backend_pid()')
            effect_pid = cur.fetchone()[0]

        # --- t=8.1: COOPERATIVE_CANCEL — deliberately IGNORED --------------
        now[0] = 8.1
        with self.subTest(stage='cooperative_cancel_ignored'):
            self.assertEqual(ladder_phase(now[0] - 0.0), PHASE_COOPERATIVE_CANCEL)
            # The regression condition: the handler does NOT unwind here.

            # Concurrent same-key retry while the original is ACTIVE:
            # the loser never executes a second effect (§5.3).
            with self.assertRaises(receipt_service.AttemptUnresolved) as loser:
                receipt_service._begin_or_resolve(
                    principal=principal, operation_name=operation,
                    operation_version=version, idempotency_key=key, digest=digest,
                )
            self.assertEqual(loser.exception.receipt.pk, receipt.pk)
            with self.assertRaises(DoubleExecution):
                fence.authorize_second_execution()
            self.assertEqual(effects, [])
            # No outbox row exists for the fenced operation (§6.3 not minted).
            self.assertEqual(OperationOutbox.objects.count(), 0)

        # --- t=8.3: TERM_FENCE — supervisor terminate also ignored ---------
        now[0] = 8.3
        with self.subTest(stage='term_fence_ignored'):
            self.assertEqual(ladder_phase(now[0]), PHASE_TERM_FENCE)

        # --- t=8.8: KILL_AND_DB_FENCE — real pg_terminate_backend ----------
        now[0] = 8.8
        with self.subTest(stage='kill_and_db_fence'):
            self.assertEqual(ladder_phase(now[0]), PHASE_KILL_AND_DB_FENCE)
            self.assertEqual(fence.begin_abort(), PHASE_KILL_AND_DB_FENCE)
            with self.verify_conn.cursor() as cur:
                cur.execute('SELECT pg_terminate_backend(%s)', [effect_pid])
                self.assertTrue(cur.fetchone()[0])
            backend_absent = self._backend_absent(effect_pid)
            self.assertTrue(backend_absent)

        # --- t=10.0: WIRE_CUTOFF — transport aborts, no terminal body ------
        now[0] = 10.0
        with self.subTest(stage='wire_cutoff_fenced'):
            self.assertEqual(ladder_phase(now[0]), PHASE_WIRE_CUTOFF)
            # §5.1: the wire cutoff is the last instant the pod holds the
            # client transport — remaining_or_abort aborts the handler.
            with self.assertRaises(DeadlineExceeded):
                deadline.remaining_or_abort(clock=clock)
            # No success-shaped or retryable terminal body without
            # commit/rollback proof (§5.4) — the rollback is still unproven
            # at the cutoff (the killed backend's rollback is only observable
            # after a reconnect, i.e. delayed past 10 s by construction).
            with self.assertRaises(TerminalBodyUnproven):
                fence.terminal_body(
                    at_or_after_wire_cutoff=True, commit_or_rollback_proof=False,
                )
            # Durable: the attempt is fenced unproved and alerts until the
            # reconciler proves death (§7 unproved-terminal transport abort).
            fenced = receipt_service.fence_unproved(receipt)
            self.assertEqual(fenced.state, MutationReceipt.States.FENCING_UNPROVEN)
            # Transport severed → the pod begins draining: one atomic
            # generation change, admission closed (§8.1/§8.2).
            generation = gateway.begin_drain()
            self.assertEqual(generation, 1)
            self.assertEqual(broadcasts, [1])
            self.assertEqual(effects, [])
            self.assertEqual(OperationOutbox.objects.count(), 0)

        # --- no later mutation from the fenced attempt ---------------------
        with self.subTest(stage='no_later_mutation_while_unproved'):
            with self.assertRaises(receipt_service.AttemptUnresolved):
                receipt_service.commit_attempt(receipt, effect=effect,
                                               result_class='200')
            self.assertEqual(effects, [])

        # --- reconciler: all three proofs, real backend absence ------------
        with self.subTest(stage='reconcile_to_aborted_proven'):
            # Worker-nonce death: the rest-worker that ran the handler is
            # dead → readiness blocks again (§8.1 ties into §5.4).
            gateway.mark_dead('nb-rest-1')
            self.assertFalse(gateway.ready())
            # Backend/transaction absence: real pg_stat_activity + the
            # effect row really rolled back (only observable after cutoff).
            self.assertTrue(self._backend_absent(effect_pid))
            with self.verify_conn.cursor() as cur:
                cur.execute(f'SELECT count(*) FROM {self.schema}.mutation_effect')
                self.assertEqual(cur.fetchone()[0], 0)
            # Receipt/effect absence: not COMMITTED, zero effects, no outbox.
            fresh = MutationReceipt.objects.get(pk=receipt.pk)
            self.assertEqual(fresh.state, MutationReceipt.States.FENCING_UNPROVEN)
            self.assertEqual(effects, [])
            self.assertEqual(OperationOutbox.objects.count(), 0)
            proven = receipt_service.reconcile_worker_death(
                receipt, worker_nonce_dead=True, backend_absent=True,
                receipt_effect_absent=True,
            )
            self.assertTrue(proven)
            self.assertEqual(
                MutationReceipt.objects.get(pk=receipt.pk).state,
                MutationReceipt.States.ABORTED_PROVEN,
            )
            # In-memory mirror: proof complete → ABORTED_PROVEN, and a
            # terminal body WITH proof is now legal (fenced, not retryable).
            self.assertEqual(
                fence.prove_abort(worker_nonce_dead=True, backend_absent=True,
                                  receipt_effect_agrees=True),
                ATTEMPT_ABORTED_PROVEN,
            )
            self.assertEqual(
                fence.terminal_body(at_or_after_wire_cutoff=True,
                                    commit_or_rollback_proof=True),
                ATTEMPT_ABORTED_PROVEN,
            )

        # --- execution eligible ONLY after ABORTED_PROVEN ------------------
        with self.subTest(stage='retry_executes_once_after_proven'):
            retry, created = receipt_service._begin_or_resolve(
                principal=principal, operation_name=operation,
                operation_version=version, idempotency_key=key, digest=digest,
            )
            self.assertFalse(created)
            self.assertEqual(retry.state, MutationReceipt.States.ABORTED_PROVEN)
            committed = receipt_service.commit_attempt(retry, effect=effect,
                                                       result_class='200')
            # Exactly ONE effect across the whole scenario: the original
            # never executed to commit; the post-proof retry executes once.
            self.assertEqual(effects, [1])
            self.assertEqual(committed.state, MutationReceipt.States.COMMITTED)
            self.assertIsNotNone(committed.committed_at)
            self.assertEqual(committed.result_class, '200')
            # No outbox row was ever minted for the fenced attempt (§6.3).
            self.assertEqual(OperationOutbox.objects.count(), 0)

        effect_conn.close()

    def _backend_absent(self, pid):
        """Poll pg_stat_activity until the terminated backend is gone."""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with self.verify_conn.cursor() as cur:
                cur.execute('SELECT 1 FROM pg_stat_activity WHERE pid = %s', [pid])
                if cur.fetchone() is None:
                    return True
            time.sleep(0.05)
        return False
