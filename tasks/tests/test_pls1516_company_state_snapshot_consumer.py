"""PLS-1516 company_state.snapshot.v1 consumer wiring tests.

Covers the four wired sections without touching the approved v1 envelope:
1. Cortex provider counters: 24h request/token vectors plus a timeout vector
   via ``increase(...[24h])`` — tri-state family objects with the load-bearing
   invariant ``known=false => value=null`` (unknown is never zero).
2. Fleet-aggregate: the response must echo the requested org; an unknown or
   wrong org fails closed (constant-time compare).
3. Finance source-dark: honest ``not_configured`` surface with empty errors,
   checked-at/supported-path/auth-contract/reason metadata — contributing no
   ``missing_inputs[]`` entry until a reviewed delegated principal exists.
4. Bounded ``company-state-directives.v1`` completion block superseding strict
   prose formatting, with legacy prose as the fallback.
"""

import json
import os
import re
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from tasks.services.company_state import (
    SNAPSHOT_SCHEMA_V1,
    V1_SECTION_NAMES,
    CompanyStateSnapshotService,
    SnapshotOrg,
)


def _json_response(payload, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


class ProviderVectorHarness(SimpleTestCase):
    """Harness for the wired cortex provider counters."""

    def setUp(self):
        self.now = SnapshotOrg.now if hasattr(SnapshotOrg, "now") else None

    def _service(self):
        with patch.object(
            CompanyStateSnapshotService,
            "_resolve_org",
            return_value=SnapshotOrg(id=1, slug="shizuha", name="Shizuha Global Pvt. Ltd"),
        ):
            service = CompanyStateSnapshotService(org_slug="shizuha")
        service.org = SnapshotOrg(id=1, slug="shizuha", name="Shizuha Global Pvt. Ltd")
        # family -> seconds old (0 = fresh); provider rows configurable per case
        self.family_age = {}
        self.requests_rows = [
            {"metric": {"provider": "gmu", "result": "ok"}, "value": [0, "392"]},
            {"metric": {"provider": "gmu", "result": "timeout"}, "value": [0, "0"]},
        ]
        self.tokens_rows = [
            {"metric": {"provider": "gmu", "direction": "in"}, "value": [0, "1000"]},
            {"metric": {"provider": "gmu", "direction": "out"}, "value": [0, "600"]},
        ]
        return service

    def _patched_prometheus(self):
        service_self = self

        def query(instance, _base, query_text, _deadline):
            # _prometheus_query returns the parsed result vector, not the
            # response. Returning a response object made every probe raise,
            # so the section had no sample time and came back unavailable
            # (premerge run 11531).
            if "label_replace(min(timestamp(" in query_text:
                families = re.findall(r"min\(timestamp\(([^)]+)\)\)", query_text)
                result = []
                for family in families:
                    age = float(service_self.family_age.get(family, 0))
                    stamp = service_self._prom_stamp() - age
                    result.append({
                        "metric": {"family": family},
                        "value": [stamp, str(stamp)],
                    })
                return result
            if "min(timestamp(cortex_provider_" in query_text:
                # Honour a stale fixture. The tranche fails closed when the
                # newest provider sample is older than the external limit, and
                # the stale-sample case sets that age (premerge run 11533).
                ages = [
                    float(service_self.family_age[name])
                    for name in service_self.family_age
                    if name.startswith("cortex_provider_")
                ]
                stamp = service_self._prom_stamp() - max(ages, default=0.0)
                return [{"metric": {}, "value": [stamp, str(stamp)]}]
            if "increase(cortex_provider_requests_total" in query_text:
                return service_self.requests_rows
            if "increase(cortex_provider_tokens_total" in query_text:
                return service_self.tokens_rows
            # remaining scalar probes: a conservative zero sample
            return [{
                "metric": {},
                "value": [service_self._prom_stamp(), "0"],
            }]

        return query

    def _prom_stamp(self):
        from django.utils import timezone as tz
        return tz.now().timestamp()


class Pls1516ProviderVectorsTests(ProviderVectorHarness):
    def test_fresh_provider_counters_expose_known_vectors(self):
        service = self._service()
        with patch.object(
            CompanyStateSnapshotService, "_prometheus_query", self._patched_prometheus(),
        ):
            section = service._cortex_section()
        self.assertEqual(section["state"], "ok")
        usage = section["data"]["provider_usage_last_24h"]
        self.assertTrue(usage["known"])
        self.assertEqual(usage["value"]["by_provider"]["gmu"]["requests_last_24h"], 392)
        self.assertEqual(usage["value"]["by_provider"]["gmu"]["tokens_last_24h"], 1600)
        timeouts = section["data"]["provider_timeout_signals_last_24h"]
        self.assertTrue(timeouts["known"])
        self.assertEqual(timeouts["value"]["by_provider"]["gmu"], 0)

    def test_empty_provider_counters_are_unknown_not_zero(self):
        service = self._service()
        self.requests_rows = []
        self.tokens_rows = []
        with patch.object(
            CompanyStateSnapshotService, "_prometheus_query", self._patched_prometheus(),
        ):
            section = service._cortex_section()
        usage = section["data"]["provider_usage_last_24h"]
        self.assertFalse(usage["known"])
        self.assertIsNone(usage["value"])
        timeouts = section["data"]["provider_timeout_signals_last_24h"]
        self.assertFalse(timeouts["known"])
        self.assertIsNone(timeouts["value"])
        self.assertTrue(section["errors"])

    def test_stale_provider_sample_is_unknown(self):
        service = self._service()
        self.family_age["cortex_provider_requests_total"] = 400
        self.family_age["cortex_provider_tokens_total"] = 400
        with patch.object(
            CompanyStateSnapshotService, "_prometheus_query", self._patched_prometheus(),
        ):
            section = service._cortex_section()
        usage = section["data"]["provider_usage_last_24h"]
        self.assertFalse(usage["known"])
        self.assertIsNone(usage["value"])
        self.assertTrue(section["errors"])

    def test_missing_labels_are_unknown(self):
        service = self._service()
        self.requests_rows = [{"metric": {"provider": "gmu"}, "value": [0, "392"]}]
        self.tokens_rows = [{"metric": {"provider": "gmu", "direction": "in"}, "value": [0, "1000"]}]
        with patch.object(
            CompanyStateSnapshotService, "_prometheus_query", self._patched_prometheus(),
        ):
            section = service._cortex_section()
        usage = section["data"]["provider_usage_last_24h"]
        self.assertFalse(usage["known"])
        self.assertIsNone(usage["value"])
        self.assertTrue(section["errors"])


class Pls1516FleetOrgEchoTests(SimpleTestCase):
    """The fleet endpoint must echo the requested org; wrong org fails closed."""

    def setUp(self):
        super().setUp()
        # The section refuses before it reads the payload when the endpoint or
        # the read token is unset, so every echo case needs both. Premerge run
        # 11527 returned unavailable for a matching echo because neither was set.
        self._env = patch.dict(os.environ, {
            "COMPANY_STATE_HIVE_URL": "http://hive.test/api/internal/company-state/fleet/v1/",
            "COMPANY_STATE_HIVE_TOKEN": "dedicated-read-token",
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def _service(self):
        with patch.object(
            CompanyStateSnapshotService,
            "_resolve_org",
            return_value=SnapshotOrg(id=1, slug="shizuha", name="Shizuha Global Pvt. Ltd"),
        ):
            service = CompanyStateSnapshotService(org_slug="shizuha")
        service.org = SnapshotOrg(id=1, slug="shizuha", name="Shizuha Global Pvt. Ltd")
        return service

    def _hive_payload(self, org_slug="shizuha"):
        return {
            "schema_version": "hive.company_state.fleet.v1",
            "status": "ok",
            "scope": "platform_aggregate",
            "org_slug": org_slug,
            "observed_at": "2026-11-18T07:00:00Z",
            "fleet": {"enabled": 3, "running": 2, "stopped": 1},
            "tenants": {"total": 2},
            "agents": [
                {"username": "ryo", "provider_healthy": {"known": True, "value": True},
                 "auth_failed": {"known": True, "value": False},
                 "bridge_auth_unavailable": {"known": True, "value": False},
                 "mcp_errors": {"known": True, "value": False},
                 "wedge_errors": {"known": True, "value": False},
                 "empty_turn_wedge": {"known": True, "value": False},
                 "pulse_wedge": {"known": True, "value": False},
                 "capacity_unavailable": {"known": True, "value": False}},
            ],
        }

    def test_matching_org_echo_is_ok(self):
        service = self._service()
        with patch(
            "tasks.services.company_state.requests.get",
            return_value=_json_response(self._hive_payload()),
        ):
            section = service._hive_fleet_section()
        self.assertEqual(section["state"], "ok")
        self.assertEqual(section["data"]["tenant_count"], 2)

    def test_wrong_org_echo_fails_closed(self):
        service = self._service()
        with patch(
            "tasks.services.company_state.requests.get",
            return_value=_json_response(self._hive_payload(org_slug="tgp-other-org")),
        ):
            section = service._hive_fleet_section()
        self.assertEqual(section["state"], "unavailable")
        self.assertIsNone(section["data"])
        self.assertTrue(section["errors"])

    def test_missing_org_echo_fails_closed(self):
        service = self._service()
        payload = self._hive_payload()
        payload.pop("org_slug")
        with patch(
            "tasks.services.company_state.requests.get",
            return_value=_json_response(payload),
        ):
            section = service._hive_fleet_section()
        self.assertEqual(section["state"], "unavailable")
        self.assertIsNone(section["data"])
        self.assertTrue(section["errors"])


class Pls1516FinanceSourceDarkTests(SimpleTestCase):
    """Honest source-dark surface: empty errors + bounded metadata."""

    def setUp(self):
        from tasks.services.company_state import BOOKS_LKG
        BOOKS_LKG.clear()

    def _service(self):
        with patch.object(
            CompanyStateSnapshotService,
            "_resolve_org",
            return_value=SnapshotOrg(id=1, slug="shizuha", name="Shizuha Global Pvt. Ltd"),
        ):
            service = CompanyStateSnapshotService(
                org_slug="shizuha", bearer_token="tok-1", subject="user-1",
            )
        service.org = SnapshotOrg(id=1, slug="shizuha", name="Shizuha Global Pvt. Ltd")
        return service

    def test_404_serves_empty_error_source_dark_surface(self):
        service = self._service()
        with patch(
            "tasks.services.company_state.requests.get",
            return_value=_json_response({"code": "company_not_configured"}, status=404),
        ):
            section = service._spend_proxies_section()
        self.assertEqual(section["state"], "not_configured")
        self.assertEqual(section["errors"], [])
        data = section["data"]
        self.assertIsNone(data["finance"])
        self.assertEqual(data["source_availability"], "source_dark")
        self.assertIsNotNone(data["checked_at"])
        self.assertEqual(data["supported_path"], "/api/finance-summary/")
        self.assertIn("caller Bearer", data["auth_contract"])
        self.assertTrue(data["reason"])

    def test_not_configured_section_contributes_no_missing_inputs(self):
        service = self._service()
        with patch(
            "tasks.services.company_state.requests.get",
            return_value=_json_response({"code": "company_not_configured"}, status=404),
        ):
            section = service._spend_proxies_section()
        missing = service._missing_inputs({"spend_proxies": section})
        self.assertEqual(missing, [])


class Pls1516DirectivesBlockTests(SimpleTestCase):
    """The bounded structured block supersedes prose; prose stays the fallback."""

    def _block(self, body):
        return f"```company-state-directives.v1\n{json.dumps(body)}\n```"

    def test_valid_block_parses_keys_and_minutes(self):
        content = (
            "Cycle #12 complete.\n"
            + self._block({
                "top_directives": ["ctx-1058", "PLS-1516"],
                "latest_minutes_ref": {
                    "page_id": "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
                    "version": 7,
                },
            })
        )
        parsed = CompanyStateSnapshotService._parse_directives_block(content)
        self.assertIsNotNone(parsed)
        keys, minutes = parsed
        self.assertEqual(keys, ["CTX-1058", "PLS-1516"])
        self.assertEqual(minutes["page_id"], "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0")
        self.assertEqual(minutes["version"], 7)
        self.assertEqual(minutes["source_task"], "PLAT-1189")

    def test_malformed_block_returns_none(self):
        parsed = CompanyStateSnapshotService._parse_directives_block(
            "```company-state-directives.v1\n{not json\n```"
        )
        self.assertIsNone(parsed)

    def test_oversized_or_malformed_keys_are_rejected(self):
        parsed = CompanyStateSnapshotService._parse_directives_block(
            self._block({"top_directives": ["lowercase key with spaces!"]})
        )
        self.assertIsNone(parsed)
        parsed = CompanyStateSnapshotService._parse_directives_block(
            self._block({"top_directives": ["A" * 60 + "-1"]})
        )
        self.assertIsNone(parsed)

    def test_absent_block_returns_none_so_prose_applies(self):
        parsed = CompanyStateSnapshotService._parse_directives_block(
            "Top three for the next boundary: (1) CTX-1058 ... Canonical minute: page `x`"
        )
        self.assertIsNone(parsed)


class Pls1516V1EnvelopeUnchangedTests(SimpleTestCase):
    def test_schema_and_section_names_are_stable(self):
        self.assertEqual(SNAPSHOT_SCHEMA_V1, "company_state.snapshot.v1")
        self.assertEqual(
            V1_SECTION_NAMES,
            ("pulse_flow", "queues", "alerts_incidents", "product_backlog",
             "cortex", "hive_fleet", "spend_proxies", "learning_loop",
             "executive_directives"),
        )
