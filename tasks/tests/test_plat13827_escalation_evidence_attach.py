"""PLAT-13827: receipt-level gen-2 escalation evidence attach.

Contract (architect-confirmed, aoi):
1. Authorization parity — the caller must hold transition rights on the target
   item (same gates as the transition API), not just possession of the receipt
   reference.
2. Idempotency — a repeat call whose evidence digest equals the digest already
   recorded on the gen-2 receipt returns the existing receipt unchanged; only
   genuinely different digests mint.
3. Audit linkage — the gen-2 receipt records the acting seat, the original
   HOLD reason string, and the resolution.

Cure shape: expected_generation check, gate re-runs the full pipeline
server-side, HOLD replaced on valid plan, re-HOLD with a new reason on
malformed evidence (blocked clock preserved).
"""

import uuid

from unittest.mock import patch

from django.contrib.auth import get_user_model

from tasks.models import (
    EscalationRoutingDisposition,
    EscalationRoutingReceipt,
    Item,
    TeamRoster,
    Workflow,
    WorkflowStatus,
    WorkflowTransition,
)
from tasks.services import escalation_routing
from tasks.services.escalation_routing import (
    ORIGIN_EVIDENCE_ATTACH,
    ORIGIN_TRANSITION,
    EscalationRoutingService,
)
from tasks.services.workflow_service import WorkflowService, WorkflowValidationError
from tasks.tests.test_pls525_escalation_hold_blocker import (
    Pls525EscalationHoldBlockerTests as _FixtureBase,
)

SCHEMA = "shizuha.pulse.escalation-evidence.v1"


class Plat13827EvidenceAttachTests(_FixtureBase):
    """Reuse the PLS-525 hermetic fixture (workflow, rosters, patch set)."""

    @staticmethod
    def _valid_evidence(item, *, generation=1, request_id=None):
        return {
            "schema": SCHEMA,
            "request_id": str(request_id or uuid.uuid4()),
            "expected_generation": generation,
            "technical_action": None,
            "dependency": {
                "evidence_class": "operator_held_credential_access",
                "requested_kind": "credential_access",
                "requested_subject": "restic per-writer destination split",
                "holder_type": "operator",
                "holder_ref": "operator console on the arbiter VM",
                "acceptance_check": "per-writer repos exist and accept writes",
                "source_refs": [{"kind": "task", "id": str(item.pk)}],
            },
        }

    def _hold(self, item):
        """Mint the gen-1 schema_repair_hold receipt via the transition lane."""
        return self._execute(item)

    def _attach(self, item, evidence, *, user=None, resolution=""):
        with patch.object(
            WorkflowService,
            "_resolve_team_assignee",
            return_value=(self.owner.id, self.owner.email),
        ), patch.object(
            WorkflowService,
            "_seat_assignment_allowed",
            return_value=True,
        ), patch.object(
            WorkflowService,
            "assignment_org_mismatch",
            return_value=(False, "shizuha", "shizuha"),
        ):
            return EscalationRoutingService.attach_evidence(
                item.pk,
                user=user or self.actor,
                escalation_evidence=evidence,
                resolution=resolution,
            )

    # ------------------------------------------------------------------
    # Cure: valid resubmission replaces the HOLD server-side
    # ------------------------------------------------------------------

    def test_valid_attach_replaces_hold_and_mints_gen2_receipt(self):
        item = self._make_item("attach-1")
        self._hold(item)

        gen1_receipt = EscalationRoutingReceipt.objects.get(item=item)
        self.assertEqual(gen1_receipt.classification, "schema_repair_hold")

        result = self._attach(item, self._valid_evidence(item))

        gen2 = EscalationRoutingReceipt.objects.filter(
            item=item, origin=ORIGIN_EVIDENCE_ATTACH,
        )
        self.assertEqual(gen2.count(), 1)
        receipt = gen2.get()
        self.assertNotEqual(receipt.pk, gen1_receipt.pk)
        disposition = receipt.disposition
        self.assertEqual(disposition.generation, 2)
        self.assertEqual(disposition.classification, "operator_held_dependency")
        self.assertEqual(disposition.reason_code, "validated_operator_held")
        # expected_generation gate: envelope must match the gen-1 generation.
        self.assertEqual(disposition.source_generation, 1)

        result.refresh_from_db()
        # HOLD replaced: the parent follows the evaluated plan.
        self.assertEqual(result.status, self.transition.to_status)
        self.assertEqual(result.assignment_group, "admin-ops")
        gate = result.metadata["escalation_routing_gate"]
        self.assertEqual(gate["origin"], ORIGIN_EVIDENCE_ATTACH)
        self.assertEqual(gate["superseded_receipt_id"], str(gen1_receipt.pk))
        # The gen-1 receipt is consumed by the supersession.
        gen1_receipt.refresh_from_db()
        self.assertIsNotNone(gen1_receipt.consumed_at)

    def test_transition_lane_receipts_keep_transition_origin(self):
        item = self._make_item("attach-origin")
        self._hold(item)
        receipt = EscalationRoutingReceipt.objects.get(item=item)
        self.assertEqual(receipt.origin, ORIGIN_TRANSITION)
        self.assertIsNone(receipt.supersedes_id)
        self.assertEqual(receipt.superseded_hold_reason, "")
        self.assertEqual(receipt.attach_resolution, "")

    # ------------------------------------------------------------------
    # Refinement 1: authorization parity
    # ------------------------------------------------------------------

    def test_attach_refuses_seat_without_transition_rights(self):
        item = self._make_item("attach-authz")
        self._hold(item)

        user_model = get_user_model()
        outsider = user_model.objects.create_user(
            username="pls13827-outsider",
            email="pls13827-outsider@example.com",
        )
        # Not staff, not the assignee, and not on the item's team roster.
        with self.assertRaises(WorkflowValidationError) as ctx:
            self._attach(item, self._valid_evidence(item), user=outsider)
        self.assertEqual(ctx.exception.code, "escalation_forbidden")
        # No state change.
        self.assertEqual(
            EscalationRoutingDisposition.objects.filter(item=item).count(), 1,
        )
        self.assertEqual(
            EscalationRoutingReceipt.objects.filter(item=item).count(), 1,
        )

    def test_attach_allows_assignee_without_staff_flag(self):
        item = self._make_item("attach-assignee")
        self._hold(item)

        user_model = get_user_model()
        # The item's assignee is self.actor (staff in this fixture); make a
        # non-staff assignee variant to prove the assignee path is open.
        nonstaff_assignee = user_model.objects.create_user(
            username="pls13827-assignee",
            email="pls13827-assignee@example.com",
        )
        roster = TeamRoster.objects.get(organization_id=1, team_name="engineering")
        roster.tiers = [[self.actor.email, self.owner.email, nonstaff_assignee.email]]
        roster.save(update_fields=["tiers"])
        WorkflowService._invalidate_team_roster_caches()
        item.assignee_id = nonstaff_assignee.id
        item.assignee_email = nonstaff_assignee.email
        item.save(update_fields=["assignee_id", "assignee_email"])

        result = self._attach(
            item, self._valid_evidence(item), user=nonstaff_assignee,
        )
        receipt = EscalationRoutingReceipt.objects.filter(
            item=item, origin=ORIGIN_EVIDENCE_ATTACH,
        ).get()
        self.assertEqual(receipt.actor_email, nonstaff_assignee.email)
        self.assertIsNotNone(result)

    # ------------------------------------------------------------------
    # Refinement 2: idempotency on identical resubmission
    # ------------------------------------------------------------------

    def test_identical_resubmission_returns_existing_receipt_unchanged(self):
        item = self._make_item("attach-idem")
        self._hold(item)

        evidence = self._valid_evidence(item)
        first = self._attach(item, evidence)
        item.refresh_from_db()
        first_receipt = EscalationRoutingReceipt.objects.filter(
            item=item, origin=ORIGIN_EVIDENCE_ATTACH,
        ).get()
        first_disposition = first_receipt.disposition
        first_state = {
            item.status, item.assignment_group,
            item.assignee_id, item.assignee_email,
        }
        receipts_after_first = EscalationRoutingReceipt.objects.filter(item=item).count()
        dispositions_after_first = EscalationRoutingDisposition.objects.filter(item=item).count()

        second = self._attach(item, evidence)

        second_payload = getattr(second, "_escalation_receipt_payload", {})
        self.assertEqual(second_payload.get("receipt_id"), str(first_receipt.pk))
        self.assertTrue(second_payload.get("replayed"))
        # No new receipt, no new disposition, no state change.
        self.assertEqual(
            EscalationRoutingReceipt.objects.filter(item=item).count(),
            receipts_after_first,
        )
        self.assertEqual(
            EscalationRoutingDisposition.objects.filter(item=item).count(),
            dispositions_after_first,
        )
        second_receipt = EscalationRoutingReceipt.objects.get(pk=first_receipt.pk)
        self.assertEqual(second_receipt.disposition_id, first_disposition.pk)
        item.refresh_from_db()
        self.assertEqual(
            {item.status, item.assignment_group,
             item.assignee_id, item.assignee_email},
            first_state,
        )

    def test_same_request_id_with_different_evidence_is_rejected(self):
        item = self._make_item("attach-reqid")
        self._hold(item)

        request_id = uuid.uuid4()
        first = self._valid_evidence(item, request_id=request_id)
        self._attach(item, first)

        changed = self._valid_evidence(item, request_id=request_id)
        changed["dependency"]["requested_subject"] = "a different ask entirely"
        with self.assertRaises(WorkflowValidationError) as ctx:
            self._attach(item, changed)
        self.assertEqual(ctx.exception.code, "idempotency_key_reused")

    # ------------------------------------------------------------------
    # Refinement 3: audit linkage
    # ------------------------------------------------------------------

    def test_gen2_receipt_records_audit_linkage(self):
        item = self._make_item("attach-audit")
        self._hold(item)

        gen1 = EscalationRoutingReceipt.objects.get(item=item)
        gen1_reason = gen1.reason_code
        self.assertEqual(gen1_reason, "missing_evidence_schema")

        self._attach(
            item, self._valid_evidence(item),
            resolution="per-writer split verified with operator",
        )

        gen2 = EscalationRoutingReceipt.objects.filter(
            item=item, origin=ORIGIN_EVIDENCE_ATTACH,
        ).select_related("disposition").get()
        # Acting seat (already carried by the actor columns).
        self.assertEqual(gen2.actor_email, self.actor.email)
        self.assertEqual(gen2.actor_subject_id, f"org:1:user:{self.actor.id}")
        # Original HOLD reason string.
        self.assertEqual(gen2.superseded_hold_reason, gen1_reason)
        # Resolution, one line.
        self.assertEqual(
            gen2.attach_resolution, "hold_replaced:operator_held_dependency",
        )
        # Supersession link.
        self.assertEqual(gen2.supersedes_id, gen1.pk)

    # ------------------------------------------------------------------
    # Malformed resubmission: re-HOLD with the new reason, clock preserved
    # ------------------------------------------------------------------

    def test_malformed_attach_reholds_with_new_reason_and_keeps_clock(self):
        item = self._make_item("attach-malformed")
        self._hold(item)

        item.refresh_from_db()
        gen1 = EscalationRoutingReceipt.objects.get(item=item)
        pre_block_before = dict(item.metadata.get("pre_block_state") or {})
        self.assertTrue(pre_block_before, "gen-1 hold must capture pre-block state")
        disposition_count = EscalationRoutingDisposition.objects.filter(
            item=item,
        ).count()

        malformed = self._valid_evidence(item)
        malformed["unexpected_key"] = "breaks the TOP_KEYS contract"
        result = self._attach(item, malformed)

        gen2 = EscalationRoutingReceipt.objects.filter(
            item=item, origin=ORIGIN_EVIDENCE_ATTACH,
        ).select_related("disposition").get()
        self.assertEqual(gen2.disposition.classification, "schema_repair_hold")
        self.assertEqual(gen2.disposition.reason_code, "evidence_keys_invalid")
        self.assertEqual(gen2.attach_resolution, "re_hold:evidence_keys_invalid")
        self.assertEqual(gen2.superseded_hold_reason, gen1.reason_code)
        self.assertEqual(gen2.supersedes_id, gen1.pk)

        result.refresh_from_db()
        # Re-HOLD: parent stays blocked with the same owner, and the blocked
        # clock is preserved (the pre-block capture is NOT rewritten).
        self.assertEqual(result.status, "blocked")
        self.assertEqual(
            result.metadata.get("pre_block_state") or {}, pre_block_before,
        )
        self.assertEqual(
            EscalationRoutingDisposition.objects.filter(item=item).count(),
            disposition_count + 1,
        )

    # ------------------------------------------------------------------
    # Stale generation + no-receipt guards
    # ------------------------------------------------------------------

    def test_stale_generation_attach_is_rejected(self):
        item = self._make_item("attach-stale")
        self._hold(item)

        stale = self._valid_evidence(item, generation=5)
        with self.assertRaises(WorkflowValidationError) as ctx:
            self._attach(item, stale)
        self.assertEqual(ctx.exception.code, "stale_escalation_generation")
        self.assertEqual(
            EscalationRoutingDisposition.objects.filter(item=item).count(), 1,
        )

    def test_attach_without_existing_receipt_is_rejected(self):
        item = self._make_item("attach-noreceipt")
        with self.assertRaises(WorkflowValidationError) as ctx:
            self._attach(item, self._valid_evidence(item))
        self.assertEqual(ctx.exception.code, "no_escalation_receipt")
