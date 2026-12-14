"""PLAT-8195 §8.2 preStop drainctl (``pulse-drainctl``) contract tests.

Pure; no Django DB, no cluster. Pins: the failed-expectation exit contract
(nonzero on every non-quiesced or unposted ending), the bounded summary-post
retry budget, the signed-summary schema + tamper detection, and the
never-claims-to-stop-Kubernetes invariant.
"""

import inspect
import io
import json
import os
import unittest
from contextlib import redirect_stdout

from tasks.services import admission_drainctl as drainctl
from tasks.services.admission_drainctl import (
    CMD_BEGIN_DRAIN,
    CMD_POST_SUMMARY,
    CMD_STATUS,
    EXIT_DRAIN_INCOMPLETE,
    EXIT_OK,
    EXIT_SUMMARY_POST_MISSING,
    EXIT_TRANSPORT_ERROR,
    KNOWN_COMMANDS,
    SUMMARY_FIELDS,
    canonical_summary_bytes,
    main,
    run_drainctl,
    sign_summary,
    verify_summary,
)

SIGN_KEY = b"seat-test-signing-key"


def _hmac_sign(message: bytes) -> bytes:
    import hashlib
    import hmac

    return hmac.new(SIGN_KEY, message, hashlib.sha256).digest()


def _hmac_verify(message: bytes, signature: bytes) -> bool:
    import hashlib
    import hmac

    return hmac.compare_digest(hmac.new(SIGN_KEY, message, hashlib.sha256).digest(), signature)


class FakeClock:
    """Injectable clock; ``sleep`` advances it (so budgets expire)."""

    def __init__(self, start=100.0):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeGateway:
    """Scripted control-socket peer.

    ``status_script`` is a list of status dicts handed out in order (the last
    one repeats). ``post_results`` is a list of booleans handed out per
    post-summary call (the last one repeats). Every request is recorded.
    """

    def __init__(self, begin=None, status_script=None, post_results=(True,)):
        self.begin = begin or {"generation": 1, "state": "DRAINING"}
        self.status_script = status_script or []
        self.post_results = list(post_results)
        self.requests = []
        self.raise_on = {}

    def send(self, payload):
        self.requests.append(dict(payload))
        cmd = payload.get("cmd")
        if cmd in self.raise_on:
            raise drainctl.TransportError(self.raise_on[cmd])
        if cmd == CMD_BEGIN_DRAIN:
            return self.begin
        if cmd == CMD_STATUS:
            if self.status_script:
                status = self.status_script.pop(0)
                if not self.status_script:
                    self.status_script.append(status)  # last repeats
                return status
            raise drainctl.TransportError("no status scripted")
        if cmd == CMD_POST_SUMMARY:
            result = self.post_results.pop(0) if len(self.post_results) > 1 else self.post_results[0]
            return {"accepted": result}
        raise drainctl.TransportError(f"unknown command {cmd!r}")

    def cmds(self):
        return [r.get("cmd") for r in self.requests]


def _status(
    state="DRAINING",
    generation=1,
    acks_pending=0,
    participants=3,
    accepted_rest=0,
    accepted_mcp=0,
    crash=None,
):
    return {
        "state": state,
        "generation": generation,
        "acks_pending": acks_pending,
        "participants": participants,
        "accepted_rest": accepted_rest,
        "accepted_mcp": accepted_mcp,
        "crash": crash,
    }


def _run(gateway, clock=None):
    clock = clock or FakeClock()
    result = run_drainctl(
        send=gateway.send,
        sign=_hmac_sign,
        post_summary=lambda summary: gateway.send({"cmd": CMD_POST_SUMMARY, "summary": summary})["accepted"],
        clock=clock,
        sleep=clock.sleep,
    )
    return result, clock


class HappyPathTests(unittest.TestCase):
    def test_quiesced_and_posted_exits_zero(self):
        gw = FakeGateway(
            status_script=[
                _status(acks_pending=2),
                _status(acks_pending=1),
                _status(accepted_rest=1),  # all ACKed, one accepted REST op
                _status(state="QUIESCED"),
            ],
            post_results=(True,),
        )
        result, clock = _run(gw)
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertEqual(result.reason, "quiesced_and_posted")
        self.assertTrue(result.posted)
        self.assertEqual(result.end_state, "QUIESCED")
        self.assertEqual(result.generation, 1)
        # drain drive vocabulary is exactly the three §8.2 commands
        self.assertEqual(set(gw.cmds()), {CMD_BEGIN_DRAIN, CMD_STATUS, CMD_POST_SUMMARY})
        # polls happen between scripted statuses (bounded, not busy-looping)
        self.assertGreaterEqual(len(clock.sleeps), 1)

    def test_signed_summary_verifies_and_has_exact_schema(self):
        gw = FakeGateway(
            status_script=[_status(acks_pending=1), _status(state="QUIESCED")],
            post_results=(True,),
        )
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_OK)
        summary = result.summary
        self.assertEqual(
            set(summary.keys()) - {"signature"}, set(SUMMARY_FIELDS)
        )
        self.assertEqual(summary["schema"], drainctl.SUMMARY_SCHEMA)
        self.assertEqual(summary["outcome"], "quiesced")
        self.assertTrue(verify_summary(summary, _hmac_verify))
        # signature covers exactly the canonical bytes of the unsigned payload
        unsigned = {k: v for k, v in summary.items() if k != "signature"}
        self.assertTrue(_hmac_verify(canonical_summary_bytes(unsigned), bytes.fromhex(summary["signature"])))

    def test_tampered_summary_fails_verification(self):
        gw = FakeGateway(
            status_script=[_status(acks_pending=1), _status(state="QUIESCED")],
            post_results=(True,),
        )
        result, _ = _run(gw)
        summary = dict(result.summary)
        summary["end_state"] = "TERMINATING"  # forged claim
        self.assertFalse(verify_summary(summary, _hmac_verify))
        summary = dict(result.summary)
        summary["signature"] = "00" * 32
        self.assertFalse(verify_summary(summary, _hmac_verify))

    def test_sign_summary_rejects_empty_key(self):
        with self.assertRaises(drainctl.TransportError):
            drainctl.hmac_signer_from_key_bytes(b"")


class FailedExpectationTests(unittest.TestCase):
    """The §8.2 hook contract: nonzero hook or missing post = externally
    visible failed expectation. Exit 0 requires QUIESCED AND posted."""

    def test_missing_summary_post_is_nonzero_visible_failure(self):
        gw = FakeGateway(
            status_script=[_status(acks_pending=1), _status(state="QUIESCED")],
            post_results=(False,),
        )
        result, clock = _run(gw)
        self.assertEqual(result.exit_code, EXIT_SUMMARY_POST_MISSING)
        self.assertFalse(result.posted)
        self.assertEqual(result.reason, "summary_post_missing")
        self.assertEqual(result.post_attempts, drainctl.DRAINCTL_SUMMARY_POST_MAX_ATTEMPTS)
        # bounded retry budget: backoff between attempts, never more than max
        # (poll sleeps also ride the shared clock; count only backoffs)
        backoffs = [s for s in clock.sleeps if s == drainctl.DRAINCTL_SUMMARY_POST_BACKOFF_S]
        self.assertEqual(len(backoffs), drainctl.DRAINCTL_SUMMARY_POST_MAX_ATTEMPTS - 1)

    def test_post_retries_within_bounded_budget_then_succeeds(self):
        gw = FakeGateway(
            status_script=[_status(acks_pending=1), _status(state="QUIESCED")],
            post_results=(False, False, True),
        )
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertTrue(result.posted)
        self.assertEqual(result.post_attempts, 3)

    def test_poster_exception_consumes_retry_budget(self):
        gw = FakeGateway(
            status_script=[_status(acks_pending=1), _status(state="QUIESCED")],
        )
        calls = {"n": 0}

        def broken_poster(summary):
            calls["n"] += 1
            raise RuntimeError("observer endpoint down")

        result = run_drainctl(
            send=gw.send, sign=_hmac_sign, post_summary=broken_poster,
            clock=FakeClock(), sleep=lambda s: None,
        )
        self.assertEqual(result.exit_code, EXIT_SUMMARY_POST_MISSING)
        self.assertEqual(calls["n"], drainctl.DRAINCTL_SUMMARY_POST_MAX_ATTEMPTS)
        self.assertIn("observer endpoint down", result.detail)

    def test_drain_ack_budget_exceeded_is_nonzero(self):
        gw = FakeGateway(status_script=[_status(acks_pending=2)])
        clock = FakeClock()
        result, _ = _run(gw, clock)
        self.assertEqual(result.exit_code, EXIT_DRAIN_INCOMPLETE)
        self.assertEqual(result.reason, "drain_ack_budget_exceeded")
        # budget came from the §10-gated reference constant (15 s)
        self.assertGreaterEqual(clock.now - 100.0, 15.0)

    def test_quiesce_budget_exceeded_is_nonzero(self):
        gw = FakeGateway(status_script=[_status(accepted_rest=2)])
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_DRAIN_INCOMPLETE)
        self.assertEqual(result.reason, "quiesce_budget_exceeded")
        self.assertIn("rest=2", result.detail)

    def test_crash_aborted_active_blocks_and_is_nonzero(self):
        gw = FakeGateway(status_script=[_status(crash="aborted_active")])
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_DRAIN_INCOMPLETE)
        self.assertEqual(result.reason, "crash_unreconciled")

    def test_boot_epoch_fail_closed_is_nonzero(self):
        gw = FakeGateway(begin={"generation": 0, "state": "FAILED_CLOSED"})
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_DRAIN_INCOMPLETE)
        self.assertEqual(result.reason, "boot_epoch_fail_closed")
        self.assertEqual(gw.cmds(), [CMD_BEGIN_DRAIN])  # no further drive

    def test_fail_closed_mid_drain_is_nonzero(self):
        gw = FakeGateway(status_script=[_status(state="FAILED_CLOSED")])
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_DRAIN_INCOMPLETE)
        self.assertEqual(result.reason, "boot_epoch_fail_closed")

    def test_exit_zero_requires_quiesced_and_posted(self):
        # enumerate every non-happy ending: all nonzero (the contract pin)
        endings = [
            FakeGateway(status_script=[_status(acks_pending=2)]),           # ack budget
            FakeGateway(status_script=[_status(accepted_rest=1)]),          # quiesce budget
            FakeGateway(status_script=[_status(crash="aborted_active")]),   # crash
            FakeGateway(begin={"generation": 0, "state": "FAILED_CLOSED"}), # fail closed
            FakeGateway(                                                    # post missing
                status_script=[_status(state="QUIESCED")], post_results=(False,),
            ),
        ]
        for gw in endings:
            result, _ = _run(gw)
            self.assertNotEqual(result.exit_code, EXIT_OK, gw.requests)


class TransportAndProtocolTests(unittest.TestCase):
    def test_transport_error_on_begin_maps_to_exit_3(self):
        gw = FakeGateway()
        gw.raise_on[CMD_BEGIN_DRAIN] = "socket refused"
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_TRANSPORT_ERROR)
        self.assertEqual(result.reason, "transport_error")

    def test_transport_error_on_status_maps_to_exit_3(self):
        gw = FakeGateway()
        gw.raise_on[CMD_STATUS] = "uds vanished"
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_TRANSPORT_ERROR)

    def test_protocol_violation_maps_to_exit_3(self):
        gw = FakeGateway(begin={"generation": "x", "state": "DRAINING"})
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_TRANSPORT_ERROR)
        self.assertEqual(result.reason, "protocol_error")

    def test_begin_leaving_gateway_in_serving_is_protocol_error(self):
        gw = FakeGateway(begin={"generation": 0, "state": "SERVING"})
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_TRANSPORT_ERROR)
        self.assertEqual(result.reason, "protocol_error")

    def test_malformed_status_is_transport_error(self):
        gw = FakeGateway(status_script=[{"state": "DRAINING"}])  # missing fields
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_TRANSPORT_ERROR)

    def test_negative_count_status_is_transport_error(self):
        gw = FakeGateway(status_script=[_status(acks_pending=-1)])
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_TRANSPORT_ERROR)

    def test_unix_socket_transport_maps_oserror_to_transport_error(self):
        transport = drainctl.UnixSocketTransport("/nonexistent/pulse-admission.sock")
        with self.assertRaises(drainctl.TransportError):
            transport.request({"cmd": CMD_STATUS})


class NeverStopsKubernetesTests(unittest.TestCase):
    def test_module_source_has_no_cluster_teardown_surface(self):
        source = inspect.getsource(drainctl)
        lowered = source.lower()
        for forbidden in (
            "import kubernetes",
            "from kubernetes",
            "kubectl",
            "subprocess",
            "os.system",
            "urllib.request",
            "import requests",
        ):
            self.assertNotIn(forbidden, lowered)

    def test_wire_vocabulary_is_exactly_the_drain_commands(self):
        self.assertEqual(KNOWN_COMMANDS, (CMD_BEGIN_DRAIN, CMD_STATUS, CMD_POST_SUMMARY))

    def test_summary_schema_carries_no_cluster_mutation_fields(self):
        for field in SUMMARY_FIELDS:
            lowered = field.lower()
            self.assertNotIn("kubernetes", lowered)
            self.assertNotIn("delete", lowered)

    def test_hook_success_waits_only_for_quiesced(self):
        # TERMINATING is never driven or awaited: success ends with the
        # signed summary post as the final wire action, after QUIESCED.
        gw = FakeGateway(
            status_script=[_status(acks_pending=1), _status(state="QUIESCED")],
            post_results=(True,),
        )
        result, _ = _run(gw)
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertEqual(result.end_state, "QUIESCED")
        self.assertEqual(gw.cmds()[-1], CMD_POST_SUMMARY)


class EntrypointTests(unittest.TestCase):
    def test_main_misconfiguration_is_visible_failure(self):
        old = dict(drainctl.os.environ)
        try:
            drainctl.os.environ.pop("PULSE_ADMISSION_UDS", None)
            drainctl.os.environ.pop("PULSE_DRAINCTL_KEY_FILE", None)
            self.assertEqual(main(), EXIT_TRANSPORT_ERROR)
        finally:
            drainctl.os.environ.clear()
            drainctl.os.environ.update(old)

    def test_main_prints_signed_summary_and_exit_zero(self):
        # full in-process main against a FakeGateway reached via monkeypatched
        # transport + key file
        import tempfile

        gw = FakeGateway(
            status_script=[_status(acks_pending=1), _status(state="QUIESCED")],
            post_results=(True,),
        )
        key_fd, key_path = tempfile.mkstemp()
        try:
            with os.fdopen(key_fd, "wb") as fh:
                fh.write(SIGN_KEY)
            old = dict(drainctl.os.environ)
            drainctl.os.environ["PULSE_ADMISSION_UDS"] = "/tmp/fake-uds.sock"
            drainctl.os.environ["PULSE_DRAINCTL_KEY_FILE"] = key_path
            try:
                captured = {}

                class BoundTransport:
                    def __init__(self, path, timeout_s=5.0):
                        captured["path"] = path

                    def request(self, payload):
                        return gw.send(payload)

                real_transport = drainctl.UnixSocketTransport
                drainctl.UnixSocketTransport = BoundTransport
                try:
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        code = main()
                    output = buf.getvalue()
                finally:
                    drainctl.UnixSocketTransport = real_transport
            finally:
                drainctl.os.environ.clear()
                drainctl.os.environ.update(old)
        finally:
            os.unlink(key_path)
        self.assertEqual(code, EXIT_OK)
        # stdout carries the signed summary as its first line (the post record)
        summary = json.loads(output.splitlines()[0])
        self.assertTrue(verify_summary(summary, _hmac_verify))


if __name__ == "__main__":
    unittest.main()
