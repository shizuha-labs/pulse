"""PLAT-8195 §5.2 request-layer bindings — shadow contract tests.

Pure + Django-HttpRequest; no DB. Pins: the §5.1 classification table, the
never-widen wire-cutoff derivation, the request-attribute contract, the fixed
shadow-observation schema, the middleware's shadow-only behavior (flag on:
mint+observe+attach, response identity preserved; flag off: inert), the
never-break-the-request-path invariant, and the structural no-enforcement pin
(no response construction, no status codes, anywhere in the binding layer).
"""

import inspect
import sys
import unittest
from pathlib import Path

import django
from django.conf import settings
from django.http import HttpRequest
from django.test import override_settings

if not settings.configured:
    settings.configure(DEBUG=True, USE_TZ=True)
django.setup()

# seat import path: tasks package lives next to this file's parent layout
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from tasks.services import admission_bindings as ab  # noqa: E402
from tasks.services.admission_constants import (  # noqa: E402
    ASYNC_REJECT_THRESHOLD_S,
    LOCAL_MUTATION_WIRE_CUTOFF_S,
    MEMBERSHIP_PROVIDER_WIRE_CUTOFF_S,
    ORDINARY_READ_WIRE_CUTOFF_S,
)
from tasks.services.admission_deadline import (  # noqa: E402
    BUDGET_LOCAL_MUTATION,
    BUDGET_MEMBERSHIP_PROVIDER,
    BUDGET_ORDINARY_READ,
)
from tasks.middleware import AdmissionBudgetMiddleware  # noqa: E402


class ClassificationTests(unittest.TestCase):
    def test_membership_provider_boundary_wins(self):
        self.assertEqual(
            ab.classify_budget_class("GET", "/x", True), BUDGET_MEMBERSHIP_PROVIDER
        )
        self.assertEqual(
            ab.classify_budget_class("POST", "/x", True), BUDGET_MEMBERSHIP_PROVIDER
        )

    def test_method_shape_table(self):
        for m in ("GET", "HEAD", "OPTIONS"):
            self.assertEqual(ab.classify_budget_class(m, "/x", False), BUDGET_ORDINARY_READ)
        for m in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(ab.classify_budget_class(m, "/x", False), BUDGET_LOCAL_MUTATION)

    def test_unknown_method_classifies_stricter(self):
        self.assertEqual(ab.classify_budget_class("TRACE", "/x", False), BUDGET_LOCAL_MUTATION)

    def test_wire_cutoffs_never_widened(self):
        self.assertEqual(ab.wire_cutoff_for(BUDGET_MEMBERSHIP_PROVIDER), MEMBERSHIP_PROVIDER_WIRE_CUTOFF_S)
        self.assertEqual(ab.wire_cutoff_for(BUDGET_ORDINARY_READ), ORDINARY_READ_WIRE_CUTOFF_S)
        self.assertEqual(ab.wire_cutoff_for(BUDGET_LOCAL_MUTATION), LOCAL_MUTATION_WIRE_CUTOFF_S)
        with self.assertRaises(KeyError):
            ab.wire_cutoff_for("nonexistent-class")

    def test_async_threshold_carried_constant_only(self):
        self.assertEqual(ab.async_reject_threshold_s(), ASYNC_REJECT_THRESHOLD_S)


class BindingAccessorTests(unittest.TestCase):
    def test_bind_and_read_roundtrip(self):
        req = HttpRequest()
        deadline = ab  # placeholder replaced below
        from tasks.services.admission_deadline import Deadline

        deadline = Deadline.mint(BUDGET_ORDINARY_READ)
        ab.bind_request_deadline(req, deadline)
        self.assertIs(ab.request_deadline(req), deadline)
        self.assertEqual(ab.request_deadline(req).budget_class, BUDGET_ORDINARY_READ)

    def test_unbound_request_reads_none(self):
        self.assertIsNone(ab.request_deadline(HttpRequest()))


class ShadowObservationTests(unittest.TestCase):
    def test_schema_pinned(self):
        from tasks.services.admission_deadline import Deadline

        d = Deadline.mint(BUDGET_LOCAL_MUTATION)
        obs = ab.shadow_observation("POST", "/tasks/x", BUDGET_LOCAL_MUTATION, d)
        self.assertEqual(set(obs.keys()), set(ab.SHADOW_FIELDS))
        self.assertEqual(obs["method"], "POST")
        self.assertEqual(obs["budget_class"], BUDGET_LOCAL_MUTATION)
        self.assertEqual(obs["wire_cutoff_s"], LOCAL_MUTATION_WIRE_CUTOFF_S)
        self.assertEqual(obs["request_id"], d.request_id)
        for field in ab.SHADOW_FIELDS:
            lowered = field.lower()
            self.assertNotIn("status", lowered)
            self.assertNotIn("response", lowered)


class _Marker:
    pass


class MiddlewareShadowTests(unittest.TestCase):
    def _request(self, method="GET", path="/x"):
        req = HttpRequest()
        req.method = method
        req.path = path
        return req

    def _middleware(self, observations, marker, membership=False):
        return AdmissionBudgetMiddleware(
            lambda req: marker,
            observer=observations.append,
            membership_provider_check=lambda req: membership,
        )

    def test_shadow_on_mints_attaches_observes_and_preserves_response_identity(self):
        observations = []
        marker = _Marker()
        mw = self._middleware(observations, marker)
        req = self._request("POST", "/tasks/x")
        resp = mw(req)
        # response identity preserved: the middleware never wraps or alters it
        self.assertIs(resp, marker)
        # deadline minted and attached
        bound = ab.request_deadline(req)
        self.assertIsNotNone(bound)
        self.assertEqual(bound.budget_class, BUDGET_LOCAL_MUTATION)
        # exactly one observation with the pinned schema
        self.assertEqual(len(observations), 1)
        self.assertEqual(set(observations[0].keys()), set(ab.SHADOW_FIELDS))
        self.assertEqual(observations[0]["request_id"], bound.request_id)

    def test_membership_check_switches_budget_class(self):
        observations = []
        mw = self._middleware(observations, _Marker(), membership=True)
        req = self._request("GET", "/x")
        mw(req)
        self.assertEqual(ab.request_deadline(req).budget_class, BUDGET_MEMBERSHIP_PROVIDER)
        self.assertEqual(observations[0]["budget_class"], BUDGET_MEMBERSHIP_PROVIDER)

    @override_settings(PULSE_ADMISSION_SHADOW="0")
    def test_flag_off_is_inert_pass_through(self):
        observations = []
        marker = _Marker()
        mw = self._middleware(observations, marker)
        req = self._request("POST", "/tasks/x")
        resp = mw(req)
        self.assertIs(resp, marker)
        self.assertIsNone(ab.request_deadline(req))
        self.assertEqual(observations, [])

    def test_observer_exception_never_breaks_the_request_path(self):
        def broken(obs):
            raise RuntimeError("sink down")

        marker = _Marker()
        mw = AdmissionBudgetMiddleware(
            lambda req: marker, observer=broken, membership_provider_check=lambda req: False
        )
        req = self._request("GET", "/x")
        resp = mw(req)  # must not raise
        self.assertIs(resp, marker)
        self.assertIsNotNone(ab.request_deadline(req))  # mint still happened

    def test_shadow_on_is_the_default(self):
        from django.conf import settings as s

        self.assertEqual(str(getattr(s, "PULSE_ADMISSION_SHADOW", "1")), "1")


class NoEnforcementStructuralPinTests(unittest.TestCase):
    """The §11 invariant as structure: the binding layer cannot enforce."""

    def test_module_source_has_no_enforcement_surface(self):
        src = inspect.getsource(ab).lower()
        for forbidden in ("503", "httpresponse", "status_code", "short-circuit", "reject("):
            self.assertNotIn(forbidden, src)

    def test_enforced_status_codes_is_empty_by_construction(self):
        self.assertEqual(ab.ENFORCED_RESPONSES, ())

    def test_middleware_source_never_constructs_a_response(self):
        from tasks import middleware

        src = inspect.getsource(middleware.AdmissionBudgetMiddleware)
        self.assertNotIn("HttpResponse", src)
        self.assertNotIn("status_code", src)
        # the middleware always delegates: get_response is called unconditionally
        self.assertIn("return self.get_response(request)", src)


if __name__ == "__main__":
    unittest.main()
