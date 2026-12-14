"""PLS-1454: typed per-key detail on escalation-evidence structural rejections.

Contract:
1. Structural rejections carry bounded ``validation_detail`` — missing /
   unexpected key NAMES (never payload values), accepted enum slugs, accepted
   pairings — so a seat can distinguish "my payload is wrong WHERE" from a
   validator drift instead of staring at a bare ``evidence_keys_invalid``.
2. Detail reaches the self-repair surface: the schema-repair blocker metadata
   (``escalation_validation_detail``) and the repair notice text.
3. The persisted error-evidence blob keeps its exact legacy shape
   (``{schema, validation_error}``) — detail is additive on
   ``_PreparedEvidence`` and the blocker surface only.
4. A secret-material override supersedes any earlier gate's detail (stale
   detail must not outlive the override, and payload values — including
   hostile KEY names — are never echoed).
"""

import uuid

from django.contrib.auth import get_user_model

from tasks.services.escalation_routing import (
    DEPENDENCY_KEYS,
    EVIDENCE_CLASSES,
    SCHEMA,
    TECHNICAL_KEYS,
    TOP_KEYS,
    _prepare_evidence,
)
from tasks.tests.test_pls525_escalation_hold_blocker import (
    Pls525EscalationHoldBlockerTests as _FixtureBase,
)


class Pls1454EvidenceRejectionDetailTests(_FixtureBase):
    """Reuse the PLS-525 hermetic fixture (workflow, rosters, item)."""

    def _valid_evidence(self, *, generation=0, request_id=None):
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
                "holder_ref": "operator hritik",
                "acceptance_check": "probe returns collaborator write",
                # Hermetic: reference the fixture item's own key — the
                # same_item linkage path, no kept-DB state dependency
                # (the hardcoded live key 'PLS-1454' is not guaranteed to
                # exist in the hermetic fixture DB; run 11839 face).
                "source_refs": [{"kind": "task", "id": self.item.item_key}],
            },
        }

    def _prepare(self, raw):
        return _prepare_evidence(self.item, self.actor, raw)

    def test_success_carries_no_detail_and_legacy_blob(self):
        prepared = self._prepare(self._valid_evidence())
        self.assertEqual(prepared.validation_reason, "")
        self.assertEqual(prepared.validation_detail, {})
        self.assertEqual(
            set(prepared.normalized),
            {"schema", "expected_generation", "dependency", "technical_action"},
        )

    def test_top_keys_rejection_names_missing_and_unexpected(self):
        payload = self._valid_evidence()
        del payload["technical_action"]
        payload["sneaky_extra"] = "value-never-echoed"
        prepared = self._prepare(payload)
        self.assertEqual(prepared.validation_reason, "evidence_keys_invalid")
        self.assertEqual(prepared.validation_detail["missing"], ["technical_action"])
        self.assertEqual(prepared.validation_detail["unexpected"], ["sneaky_extra"])
        self.assertNotIn("value-never-echoed", str(prepared.validation_detail))
        # Legacy error-evidence blob shape unchanged.
        self.assertEqual(
            prepared.normalized,
            {"schema": SCHEMA, "validation_error": "evidence_keys_invalid"},
        )

    def test_dependency_malformed_names_dep_keys(self):
        payload = self._valid_evidence()
        del payload["dependency"]["holder_ref"]
        payload["dependency"]["oops"] = 1
        prepared = self._prepare(payload)
        self.assertEqual(prepared.validation_reason, "dependency_malformed")
        self.assertEqual(prepared.validation_detail["missing"], ["holder_ref"])
        self.assertEqual(prepared.validation_detail["unexpected"], ["oops"])

    def test_enum_miss_carries_accepted_slugs(self):
        payload = self._valid_evidence()
        payload["dependency"]["evidence_class"] = "operator_vibes"
        prepared = self._prepare(payload)
        self.assertEqual(prepared.validation_reason, "evidence_class_invalid")
        self.assertEqual(prepared.validation_detail["accepted"], sorted(EVIDENCE_CLASSES))

    def test_holder_conflict_carries_submitted_and_pairings(self):
        payload = self._valid_evidence()
        payload["dependency"]["holder_type"] = "service_team"
        prepared = self._prepare(payload)
        self.assertEqual(prepared.validation_reason, "evidence_holder_conflict")
        self.assertEqual(
            prepared.validation_detail["submitted"],
            {
                "evidence_class": "operator_held_credential_access",
                "holder_type": "service_team",
                "requested_kind": "credential_access",
            },
        )
        self.assertTrue(prepared.validation_detail["accepted_pairings"])

    def test_technical_action_malformed_names_tech_keys(self):
        payload = self._valid_evidence()
        payload["technical_action"] = {"action": "x", "nope": 1}
        prepared = self._prepare(payload)
        self.assertEqual(prepared.validation_reason, "technical_action_malformed")
        self.assertEqual(prepared.validation_detail["unexpected"], ["nope"])
        missing = set(TECHNICAL_KEYS) - {"action"}
        self.assertEqual(
            sorted(prepared.validation_detail["missing"]),
            sorted(missing),
        )

    def test_secret_override_clears_stale_gate_detail(self):
        payload = self._valid_evidence()
        del payload["expected_generation"]
        # Marker-carried secret evidence: the redaction placeholder counts as
        # secret material to carried_secrets (PLS-1454 predicate), so a
        # secret-laden payload is flagged regardless of structural validity.
        payload["dependency"]["requested_subject"] = "token [REDACTED:aws_access_key_id]"
        prepared = self._prepare(payload)
        self.assertEqual(prepared.validation_reason, "secret_material_forbidden")
        self.assertEqual(prepared.validation_detail, {})

    def test_secret_override_also_fires_on_raw_credential_patterns(self):
        # The raw-pattern face: a real AKIA-form key is detected by
        # has_secrets directly (no marker involved); precedence is the same.
        payload = self._valid_evidence()
        payload["dependency"]["requested_subject"] = "AKIAIOSFODNN7EXAMPLE staging key"
        prepared = self._prepare(payload)
        self.assertEqual(prepared.validation_reason, "secret_material_forbidden")
        self.assertEqual(prepared.validation_detail, {})

    def test_constants_still_exposed_for_detail_comparison(self):
        # The detail contract compares against these module constants; guard
        # against accidental reshaping.
        self.assertEqual(
            TOP_KEYS,
            {"schema", "request_id", "expected_generation", "dependency", "technical_action"},
        )
        self.assertEqual(len(DEPENDENCY_KEYS), 7)
