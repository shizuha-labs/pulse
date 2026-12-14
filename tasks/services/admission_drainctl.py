"""PLAT-8195 §8.2 preStop drainctl (``pulse-drainctl``) — pure driver, injected wire.

The production preStop hook runs ``pulse-drainctl`` against the admission
gateway's Unix-domain control socket. This module holds the hook's *driver
logic* so the §8.2 contract is unit-testable without a cluster; every wire
surface (UDS transport, signer, summary poster, clock, sleep) is injected:

- Drains SERVING → DRAINING → QUIESCED within the §10-gated reference budgets
  (drain-ack 15 s, quiesce 20 s — imported from ``admission_constants`` so
  there is one source of truth; widening them trips the reference-constants
  lint and Architecture re-review).
- Builds a canonical-JSON summary and posts it SIGNED via the injected
  signer, under a bounded retry budget (exhaustion is a failed expectation,
  never a silent skip).
- Failed-expectation contract: the hook exits 0 ONLY when the pod reached
  QUIESCED and the signed summary post succeeded. Every other ending —
  budget exceeded, crash unreconciled, boot-epoch fail-closed, transport or
  protocol error, missing summary post — maps to a DISTINCT nonzero exit
  code. A missing post is therefore an externally visible failed
  expectation, not a silent 0.
- It NEVER claims to stop Kubernetes: the hook's only authority is the
  drain and the summary. It waits for QUIESCED and returns — TERMINATING is
  the pod teardown Kubernetes performs AFTER the hook returns. No summary
  field, wire command, or code path deletes, restarts, or stops the pod.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from .admission_constants import (
    REFERENCE_DRAIN_ACK_BUDGET_S,
    REFERENCE_QUIESCE_BUDGET_S,
)

# --- exit contract (externally visible failed-expectation codes) ------------
EXIT_OK = 0
EXIT_DRAIN_INCOMPLETE = 1
EXIT_SUMMARY_POST_MISSING = 2
EXIT_TRANSPORT_ERROR = 3

# --- control-socket wire vocabulary (the gateway's UDS contract, §8.1) ------
CMD_BEGIN_DRAIN = "begin-drain"
CMD_STATUS = "status"
CMD_POST_SUMMARY = "post-summary"
KNOWN_COMMANDS = (CMD_BEGIN_DRAIN, CMD_STATUS, CMD_POST_SUMMARY)

STATUS_FIELDS = (
    "state",
    "generation",
    "acks_pending",
    "participants",
    "accepted_rest",
    "accepted_mcp",
    "crash",
)

# --- signed summary schema (fixed; pinned by tests) --------------------------
SUMMARY_SCHEMA = "shizuha.pulse.drain-summary.v1"
SUMMARY_FIELDS = (
    "schema",
    "generation",
    "start_state",
    "end_state",
    "participants_final",
    "acks_pending_final",
    "accepted_rest_final",
    "accepted_mcp_final",
    "drain_ack_budget_s",
    "quiesce_budget_s",
    "post_attempts",
    "outcome",
)

# --- hook tuning (NOT §10-gated time budgets; pinned by tests) ---------------
DRAINCTL_SUMMARY_POST_MAX_ATTEMPTS = 3
DRAINCTL_SUMMARY_POST_BACKOFF_S = 0.5
DRAINCTL_POLL_INTERVAL_S = 0.25

SIGNATURE_FIELD = "signature"


class TransportError(Exception):
    """The control socket was unreachable or the reply was unusable."""


@dataclass
class DrainctlResult:
    """Outcome of one preStop drainctl run."""

    exit_code: int
    reason: str
    detail: str
    generation: Optional[int] = None
    start_state: Optional[str] = None
    end_state: Optional[str] = None
    summary: Optional[Dict] = None
    post_attempts: int = 0
    posted: bool = False


def canonical_summary_bytes(payload: Dict) -> bytes:
    """Canonical bytes a signature covers: sorted keys, no whitespace."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_summary(payload: Dict, sign: Callable[[bytes], bytes]) -> Dict:
    """Return the signed summary: payload + hex ``signature`` over the
    canonical bytes of the unsigned payload."""
    signature = sign(canonical_summary_bytes(payload))
    signed = dict(payload)
    signed[SIGNATURE_FIELD] = signature.hex()
    return signed


def verify_summary(signed: Dict, verify: Callable[[bytes, bytes], bool]) -> bool:
    """Verify a signed summary against a verifier callable. Tampered payload
    or signature fails closed."""
    if SIGNATURE_FIELD not in signed:
        return False
    unsigned = {k: v for k, v in signed.items() if k != SIGNATURE_FIELD}
    try:
        signature = bytes.fromhex(signed[SIGNATURE_FIELD])
    except (TypeError, ValueError):
        return False
    return verify(canonical_summary_bytes(unsigned), signature)


def _fail(
    code: int, reason: str, detail: str, **kw
) -> DrainctlResult:
    return DrainctlResult(exit_code=code, reason=reason, detail=detail, **kw)


def _validate_status(resp: Dict) -> Dict:
    if not isinstance(resp, dict):
        raise TransportError(f"status reply not an object: {resp!r}")
    for field in STATUS_FIELDS:
        if field not in resp:
            raise TransportError(f"status reply missing field {field!r}")
    for field in ("generation", "acks_pending", "participants", "accepted_rest", "accepted_mcp"):
        value = resp[field]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise TransportError(f"status field {field!r} not a non-negative int: {value!r}")
    return resp


def run_drainctl(
    send: Callable[[Dict], Dict],
    sign: Callable[[bytes], bytes],
    post_summary: Callable[[Dict], bool],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    drain_ack_budget_s: float = REFERENCE_DRAIN_ACK_BUDGET_S,
    quiesce_budget_s: float = REFERENCE_QUIESCE_BUDGET_S,
    poll_interval_s: float = DRAINCTL_POLL_INTERVAL_S,
) -> DrainctlResult:
    """Drive the §8.2 drain to QUIESCED and post the signed summary.

    ``send`` is one UDS request→reply (raises TransportError), ``sign`` the
    pod-local signer, ``post_summary`` returns True only when the signed
    summary was accepted, ``clock``/``sleep`` are injectable time.
    """
    # --- 1. begin the drain (idempotent re-entry tolerated) -----------------
    try:
        begin = send({"cmd": CMD_BEGIN_DRAIN})
        generation = begin.get("generation")
        start_state = begin.get("state")
    except TransportError as exc:
        return _fail(EXIT_TRANSPORT_ERROR, "transport_error", f"begin-drain: {exc}")
    if not isinstance(generation, int) or generation < 0:
        return _fail(EXIT_TRANSPORT_ERROR, "protocol_error", f"begin-drain generation {generation!r}")
    if start_state == "FAILED_CLOSED":
        return _fail(
            EXIT_DRAIN_INCOMPLETE,
            "boot_epoch_fail_closed",
            "gateway reports FAILED_CLOSED (boot epoch) — pod must be replaced",
            generation=generation,
            start_state=start_state,
        )
    if start_state not in ("DRAINING", "QUIESCED"):
        return _fail(
            EXIT_TRANSPORT_ERROR,
            "protocol_error",
            f"begin-drain left gateway in {start_state!r}",
            generation=generation,
            start_state=start_state,
        )

    participants_final = 0

    # --- 2. phase A: every current-generation participant ACKs --------------
    ack_deadline = clock() + drain_ack_budget_s
    while True:
        try:
            status = _validate_status(send({"cmd": CMD_STATUS}))
        except TransportError as exc:
            return _fail(
                EXIT_TRANSPORT_ERROR, "transport_error", f"status: {exc}",
                generation=generation, start_state=start_state,
            )
        if status["crash"] == "aborted_active":
            return _fail(
                EXIT_DRAIN_INCOMPLETE, "crash_unreconciled",
                "participant died mid-drain (aborted_active) — drain stays blocked",
                generation=generation, start_state=start_state, end_state=status["state"],
            )
        if status["state"] == "FAILED_CLOSED":
            return _fail(
                EXIT_DRAIN_INCOMPLETE, "boot_epoch_fail_closed",
                "gateway failed closed during drain",
                generation=generation, start_state=start_state, end_state=status["state"],
            )
        participants_final = max(participants_final, status["participants"])
        if status["acks_pending"] == 0:
            ack_end = clock()
            break
        if clock() >= ack_deadline:
            return _fail(
                EXIT_DRAIN_INCOMPLETE, "drain_ack_budget_exceeded",
                f"not all participants ACKed within {drain_ack_budget_s}s",
                generation=generation, start_state=start_state, end_state=status["state"],
            )
        sleep(poll_interval_s)

    # --- 3. phase B: both accepted sets drain to zero → QUIESCED ------------
    quiesce_deadline = ack_end + quiesce_budget_s
    end_state = status["state"]
    accepted_rest_final = status["accepted_rest"]
    accepted_mcp_final = status["accepted_mcp"]
    while end_state != "QUIESCED":
        try:
            status = _validate_status(send({"cmd": CMD_STATUS}))
        except TransportError as exc:
            return _fail(
                EXIT_TRANSPORT_ERROR, "transport_error", f"status: {exc}",
                generation=generation, start_state=start_state, end_state=end_state,
            )
        if status["crash"] == "aborted_active":
            return _fail(
                EXIT_DRAIN_INCOMPLETE, "crash_unreconciled",
                "participant died mid-drain (aborted_active) — drain stays blocked",
                generation=generation, start_state=start_state, end_state=status["state"],
            )
        if status["state"] == "FAILED_CLOSED":
            return _fail(
                EXIT_DRAIN_INCOMPLETE, "boot_epoch_fail_closed",
                "gateway failed closed during drain",
                generation=generation, start_state=start_state, end_state=status["state"],
            )
        participants_final = max(participants_final, status["participants"])
        end_state = status["state"]
        accepted_rest_final = status["accepted_rest"]
        accepted_mcp_final = status["accepted_mcp"]
        if clock() >= quiesce_deadline:
            return _fail(
                EXIT_DRAIN_INCOMPLETE, "quiesce_budget_exceeded",
                f"accepted sets not at zero within {quiesce_budget_s}s "
                f"(rest={accepted_rest_final} mcp={accepted_mcp_final})",
                generation=generation, start_state=start_state, end_state=end_state,
            )
        sleep(poll_interval_s)

    # --- 4. build + sign + post the summary (bounded retries) ---------------
    payload = {
        "schema": SUMMARY_SCHEMA,
        "generation": generation,
        "start_state": start_state,
        "end_state": end_state,
        "participants_final": participants_final,
        "acks_pending_final": status["acks_pending"],
        "accepted_rest_final": accepted_rest_final,
        "accepted_mcp_final": accepted_mcp_final,
        "drain_ack_budget_s": drain_ack_budget_s,
        "quiesce_budget_s": quiesce_budget_s,
        "post_attempts": 0,
        "outcome": "quiesced",
    }
    signed = sign_summary(payload, sign)

    post_attempts = 0
    posted = False
    for attempt in range(1, DRAINCTL_SUMMARY_POST_MAX_ATTEMPTS + 1):
        post_attempts = attempt
        try:
            posted = bool(post_summary(signed))
        except Exception as exc:  # poster failures consume the retry budget
            posted = False
            last_post_error = str(exc)
        else:
            last_post_error = ""
        if posted:
            break
        if attempt < DRAINCTL_SUMMARY_POST_MAX_ATTEMPTS:
            sleep(DRAINCTL_SUMMARY_POST_BACKOFF_S)
    if not posted:
        return _fail(
            EXIT_SUMMARY_POST_MISSING, "summary_post_missing",
            f"signed summary not accepted after {post_attempts} attempts"
            + (f": {last_post_error}" if last_post_error else ""),
            generation=generation, start_state=start_state, end_state=end_state,
            summary=signed, post_attempts=post_attempts, posted=False,
        )

    result = DrainctlResult(
        exit_code=EXIT_OK, reason="quiesced_and_posted",
        detail=f"drain complete at generation {generation}; signed summary posted",
        generation=generation, start_state=start_state, end_state=end_state,
        summary=signed, post_attempts=post_attempts, posted=True,
    )
    return result


# --- production bindings (stdlib only; pod-local, no cluster surface) -------


class UnixSocketTransport:
    """One JSON request → one JSON reply over the gateway control socket."""

    def __init__(self, path: str, timeout_s: float = 5.0) -> None:
        self.path = path
        self.timeout_s = timeout_s

    def request(self, payload: Dict) -> Dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout_s)
                sock.connect(self.path)
                sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
                chunks = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
        except OSError as exc:
            raise TransportError(f"uds {self.path}: {exc}") from exc
        raw = b"".join(chunks).split(b"\n", 1)[0]
        try:
            reply = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TransportError(f"unusable reply: {raw[:200]!r}") from exc
        if not isinstance(reply, dict):
            raise TransportError(f"reply not an object: {reply!r}")
        return reply


def hmac_signer_from_key_bytes(key: bytes) -> Callable[[bytes], bytes]:
    """HMAC-SHA256 signer bound to the pod-local drainctl key (epoch emptyDir)."""
    if not key:
        raise TransportError("empty drainctl signing key")

    def _sign(message: bytes) -> bytes:
        return hmac.new(key, message, hashlib.sha256).digest()

    return _sign


def main() -> int:
    """preStop entrypoint. Misconfiguration is a VISIBLE failure (exit 3)."""
    uds_path = os.environ.get("PULSE_ADMISSION_UDS", "")
    key_file = os.environ.get("PULSE_DRAINCTL_KEY_FILE", "")
    if not uds_path or not key_file:
        return EXIT_TRANSPORT_ERROR
    transport = UnixSocketTransport(uds_path)
    with open(key_file, "rb") as fh:
        sign = hmac_signer_from_key_bytes(fh.read())

    def post_summary(signed: Dict) -> bool:
        reply = transport.request({"cmd": CMD_POST_SUMMARY, "summary": signed})
        return bool(reply.get("accepted"))

    result = run_drainctl(
        send=transport.request,
        sign=sign,
        post_summary=post_summary,
        clock=time.monotonic,
        sleep=time.sleep,
    )
    if result.summary is not None:
        print(json.dumps(result.summary, sort_keys=True))
    print(f"pulse-drainctl: exit={result.exit_code} reason={result.reason} {result.detail}")
    return result.exit_code
