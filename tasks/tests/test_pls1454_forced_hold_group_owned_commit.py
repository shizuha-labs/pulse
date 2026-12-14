"""PLS-1454: the typed escalation fail-loud HOLD must commit on a group-owned park.

Live failure (shion/admin-ops probe on PLAT-14445, 2026-12-11, three
consecutive 503s): a typed Raise-to-Admin-Ops whose plan fails during
execution routes to ``_commit_unexpected_hold`` — but the forced-hold ``_Plan``
constructions are built positionally and never set
``allow_group_owned_destination=True`` (only the main typed-plan path did,
the 472/478 precedent). When the target operator team has no resolvable live
member, the hold's ``_assign_group`` (hardcoded ``allow_group_owned=True``,
PLAT-7292) parks the parent group-owned with assignee None, and
``_postcondition`` — which still reads the PLAN flag — raised
``postcondition_assignee_missing`` → ``_PlanFailure`` → atomic rollback →
503 ``escalation_hold_commit_failed``: no HOLD row, no typed rejection, item
left in limbo. The fail-loud contract degraded to a silent 503.

Fix: both forced-hold ``_Plan`` constructions set
``allow_group_owned_destination=True``, mirroring the main path.
``_postcondition``'s group-owned tolerance keeps its
``_team_registered_for_item`` guard, so an unregistered team still cannot
absorb a hold.

Regression: target team with no resolvable live member → typed raise whose
plan fails at postcondition (the exact live signature) → the HOLD commits:
disposition + receipt + blocker child exist, item blocked group-owned, and no
``escalation_hold_commit_failed`` validation error is raised.
"""

import uuid
from unittest.mock import patch

from tasks.models import (
    EscalationRoutingDisposition,
    EscalationRoutingReceipt,
    Item,
    ItemLink,
)
from tasks.services import escalation_routing
from tasks.services.escalation_routing import (
    ORIGIN_TRANSITION,
    EscalationRoutingService,
)
from tasks.services.workflow_service import WorkflowService
from tasks.tests.test_pls525_escalation_hold_blocker import (
    Pls525EscalationHoldBlockerTests as _FixtureBase,
)

SCHEMA = "shizuha.pulse.escalation-evidence.v1"


class ForcedHoldGroupOwnedCommitTests(_FixtureBase):
    """Reuse the PLS-525 hermetic fixture (workflow, rosters, patch set)."""

    @staticmethod
    def _operator_evidence(item, *, request_id=None):
        return {
            "schema": SCHEMA,
            "request_id": str(request_id or uuid.uuid4()),
            "expected_generation": 0,
            "technical_action": None,
            "dependency": {
                "evidence_class": "operator_decision",
                "requested_kind": "decision",
                "requested_subject": "operator-only disposal decision",
                "holder_type": "operator",
                "holder_ref": "operator console",
                "acceptance_check": "disposal recorded by the operator",
                "source_refs": [{"kind": "task", "id": str(item.pk)}],
            },
        }

    def _typed_raise(self, item):
        """Fire the typed raise through the routing service directly."""
        with patch.object(
            WorkflowService,
            "assignment_org_mismatch",
            return_value=(False, "shizuha", "shizuha"),
        ):
            return EscalationRoutingService.execute(
                item.pk,
                self.transition,
                user=self.actor,
                screen_data={
                    "comment": "typed raise",
                    "escalation_evidence": self._operator_evidence(item),
                },
            )

    def test_hold_commits_group_owned_when_plan_fails(self):
        """The exact live face: the parent sits group-owned on a team with no
        resolvable live member (pre-state assignee None), the typed plan
        fails at postcondition, and the forced HOLD must commit group-owned
        instead of 503ing with escalation_hold_commit_failed."""
        item = self._make_item("hold-group-owned")
        # Group-owned pre-state: no resolvable live member on the target
        # operator team — the face shion's PLAT-14445 probe presented.
        item.assignee_id = None
        item.assignee_email = None
        item.assignment_group = "admin-ops"
        item.save(update_fields=["assignee_id", "assignee_email", "assignment_group"])

        real_postcondition = escalation_routing._postcondition

        def plan_fails_at_postcondition(item_, plan_, *args, **kwargs):
            # Reproduce the live signature deterministically: the ORIGINAL
            # typed plan fails with postcondition_assignee_missing; the
            # forced HOLD plan (classification schema_repair_hold) must run
            # the real postcondition — it passes only when the plan carries
            # the group-owned tolerance (the fix under test).
            if plan_.classification != "schema_repair_hold":
                raise escalation_routing._PlanFailure("postcondition_assignee_missing")
            return real_postcondition(item_, plan_, *args, **kwargs)

        with patch.object(
            WorkflowService,
            "_resolve_team_assignee",
            return_value=(None, None),
        ), patch.object(
            WorkflowService,
            "_seat_assignment_allowed",
            return_value=False,
        ), patch.object(
            escalation_routing,
            "_postcondition",
            side_effect=plan_fails_at_postcondition,
        ):
            result = self._typed_raise(item)

        result.refresh_from_db()
        # HOLD committed: parent parked blocked, group-owned on admin-ops
        # (the hold target when the pre-state carries no assignee), with NO
        # assignee — the exact face that failed pre-fix.
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.assignment_group, "admin-ops")
        self.assertFalse(result.assignee_id)
        self.assertFalse(result.assignee_email)

        # Disposition + receipt exist (append-only chain advanced).
        receipt = EscalationRoutingReceipt.objects.filter(
            item=item, origin=ORIGIN_TRANSITION,
        ).select_related("disposition").get()
        disposition = receipt.disposition
        self.assertEqual(disposition.classification, "schema_repair_hold")
        self.assertEqual(
            disposition.reason_code, "postcondition_assignee_missing",
        )

        # The owned blocker child exists and is linked to the parent
        # (same direction as the PLS-525 fixture's owned-blocker assertion).
        blocker_ids = ItemLink.objects.filter(
            target_item=item, link_type="blocks",
        ).values_list("source_item_id", flat=True)
        self.assertEqual(blocker_ids.count(), 1)

    def test_postcondition_group_owned_tolerance_requires_registered_team(self):
        """Polarity pair on the guard itself: the plan flag tolerates a
        group-owned park ONLY when the target team is registered for the item
        (_team_registered_for_item) — the fix widens nothing for teams the
        routing authority does not know."""
        from tasks.models import TeamRoster

        self.assertFalse(
            TeamRoster.objects.filter(
                organization_id=1, team_name="ghost-team",
            ).exists(),
        )
        real_postcondition = escalation_routing._postcondition

        def _park_item(suffix, group):
            # Group-owned park face: no resolvable seat, no assignee. The
            # item stays open — the assignee gate sits before the
            # blocked-only checks, so this exercises the gate without
            # tripping the PLAT-4215 blocked-item DB constraint.
            item = self._make_item(suffix, group=group)
            Item.objects.filter(pk=item.pk).update(
                assignee_id=None,
                assignee_email="",
            )
            item.refresh_from_db()
            return item

        # Registered target (fixture roster): the assignee gate PASSES with
        # the flag set — the run proceeds past it and RETURNS cleanly
        # (non-blocked target), proving progression through the gate.
        item = _park_item("po-registered", "admin-ops")
        plan = escalation_routing._Plan(
            "schema_repair_hold", "held", "reason", "open", "admin-ops",
            allow_group_owned_destination=True,
        )
        self.assertIsNone(
            real_postcondition(item, plan, None, None, escalation_routing._BlockerDecision()),
        )

        # Unregistered target: the same plan+flag still refuses — no
        # unregistered team may absorb a hold.
        item = _park_item("po-unregistered", "ghost-team")
        plan = escalation_routing._Plan(
            "schema_repair_hold", "held", "reason", "open", "ghost-team",
            allow_group_owned_destination=True,
        )
        with self.assertRaises(escalation_routing._PlanFailure) as ctx:
            real_postcondition(item, plan, None, None, escalation_routing._BlockerDecision())
        self.assertEqual(ctx.exception.reason_code, "postcondition_assignee_missing")
