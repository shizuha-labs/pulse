"""PLAT-8195 §8.1 admission gateway — pure state, injected wire.

The real `pulse-admission-gateway` process binds pod ports 8002 (REST) +
18102 (MCP) and proxies to loopback-only backends; this module holds the
gateway's *state machine* so the invariants are unit-testable without a
cluster:

- Participants register `{kind,pid,boot_nonce}`; readiness is true only in
  SERVING with every expected participant registered and healthy.
- Expected participants: exactly one `gunicorn-master`, exactly
  `PULSE_GUNICORN_WORKERS` `rest-worker`s, exactly one `mcp`.
- The boot epoch is read once at STARTING; any later change fails the pod
  closed (no in-place restart to SERVING — the pod must be replaced).
- Admission closes atomically with the drain broadcast (delegated to the
  §8.2 state machine — this module never opens a close/broadcast gap).
- Registration is idempotent per boot_nonce but rejects duplicate pids and
  unknown kinds; a dead participant blocks readiness immediately.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

from .admission_drain import (
    AdmissionDrainStateMachine,
    DrainError,
    InvalidTransition,
)

KIND_GUNICORN_MASTER = "gunicorn-master"
KIND_REST_WORKER = "rest-worker"
KIND_MCP = "mcp"

KNOWN_KINDS = (KIND_GUNICORN_MASTER, KIND_REST_WORKER, KIND_MCP)

FRONTEND_REST_PORT = 8002
FRONTEND_MCP_PORT = 18102

LOOPBACK_REST_HOST = "127.0.0.1"
LOOPBACK_REST_PORT = 8000
LOOPBACK_MCP_HOST = "127.0.0.1"
LOOPBACK_MCP_PORT = 18080


class GatewayError(DrainError):
    """Base error for admission-gateway violations."""


class DuplicatePid(GatewayError):
    pass


class UnknownKind(GatewayError):
    pass


class ExpectedCountViolation(GatewayError):
    pass


@dataclass
class Participant:
    kind: str
    pid: int
    boot_nonce: str
    healthy: bool = True


@dataclass
class GatewayState:
    """Pure §8.1 gateway state.

    ``broadcast_close_admission`` and ``epoch_matches`` are injected and
    forwarded to the §8.2 drain machine (single source of drain truth).
    ``expected_rest_workers`` comes from `PULSE_GUNICORN_WORKERS` and is
    pinned: more or fewer than exactly that many rest-workers is a
    configuration error, not a runtime state.
    """

    expected_rest_workers: int
    broadcast_close_admission: Callable[[int], None]
    epoch_matches: Callable[[], bool]
    _drain: AdmissionDrainStateMachine = field(init=False)
    by_nonce: Dict[str, Participant] = field(default_factory=dict)
    _master_count: int = 0
    _mcp_count: int = 0

    def __post_init__(self) -> None:
        if self.expected_rest_workers < 1:
            raise ExpectedCountViolation("PULSE_GUNICORN_WORKERS must be >= 1")
        self._drain = AdmissionDrainStateMachine(
            broadcast_close_admission=self.broadcast_close_admission,
            epoch_matches=self.epoch_matches,
        )

    # --- registration ------------------------------------------------------

    def register(self, kind: str, pid: int, boot_nonce: str) -> None:
        """Register a participant. Idempotent per boot_nonce (re-registration
        with the same nonce updates pid in place; a kind change is refused —
        a participant's kind is fixed for its boot epoch); rejects unknown
        kinds and pids already registered under a different nonce."""
        if kind not in KNOWN_KINDS:
            raise UnknownKind(f"unknown participant kind {kind!r}")
        existing = self.by_nonce.get(boot_nonce)
        if existing is not None:
            if existing.kind != kind:
                # A participant's kind is fixed for its boot epoch (wire
                # contract: one process per boot_nonce, fixed kind). Mutating
                # the kind in place would void the exactly-one counters — they
                # are only maintained on the new-registration path — and could
                # let ready() pass with zero masters present (rui P2).
                raise InvalidTransition(
                    f"boot_nonce {boot_nonce!r} registered as {existing.kind!r}; "
                    f"kind is fixed per boot epoch, refusing change to {kind!r}"
                )
            if existing.pid != pid and self._pid_taken(pid, boot_nonce):
                raise DuplicatePid(f"pid {pid} already registered")
            existing.pid = pid
            existing.healthy = True
            return
        if self._pid_taken(pid, None):
            raise DuplicatePid(f"pid {pid} already registered")
        if kind == KIND_GUNICORN_MASTER and self._master_count >= 1:
            raise ExpectedCountViolation("exactly one gunicorn-master allowed")
        if kind == KIND_MCP and self._mcp_count >= 1:
            raise ExpectedCountViolation("exactly one mcp participant allowed")
        self.by_nonce[boot_nonce] = Participant(kind=kind, pid=pid, boot_nonce=boot_nonce)
        if kind == KIND_GUNICORN_MASTER:
            self._master_count += 1
        elif kind == KIND_MCP:
            self._mcp_count += 1
        # Mirror into the §8.2 registry: the drain machine owns the ACK set,
        # so every seat-level nonce must be known there too (single drain
        # source of truth — this module never forks the participant list).
        self._drain.register(boot_nonce)

    def mark_healthy(self, boot_nonce: str) -> None:
        self._require_known(boot_nonce).healthy = True

    def mark_dead(self, boot_nonce: str) -> None:
        self._require_known(boot_nonce).healthy = False

    # --- readiness ---------------------------------------------------------

    def missing_participants(self) -> Dict[str, int]:
        """Expected-kind counts that are still unregistered."""
        have = {"rest-worker": 0}
        for p in self.by_nonce.values():
            if p.kind == KIND_REST_WORKER:
                have["rest-worker"] += 1
        missing = {}
        if self._master_count < 1:
            missing[KIND_GUNICORN_MASTER] = 1 - self._master_count
        if self._mcp_count < 1:
            missing[KIND_MCP] = 1 - self._mcp_count
        if have["rest-worker"] < self.expected_rest_workers:
            missing[KIND_REST_WORKER] = self.expected_rest_workers - have["rest-worker"]
        return missing

    def dead_participants(self) -> list:
        return [p.boot_nonce for p in self.by_nonce.values() if not p.healthy]

    def ready(self) -> bool:
        """True only in SERVING with every expected participant registered
        and healthy."""
        if self._drain.state != "SERVING":
            return False
        if self.missing_participants():
            return False
        if self.dead_participants():
            return False
        return True

    # --- lifecycle (delegated to §8.2) -------------------------------------

    def serve(self) -> None:
        self._drain.serve(epoch_ok=self.epoch_matches())

    def begin_drain(self) -> int:
        return self._drain.begin_drain()

    def ack(self, boot_nonce: str) -> None:
        self._drain.ack(boot_nonce)

    def record_crash(self, boot_nonce: str) -> None:
        self._drain.record_crash(boot_nonce)

    def maybe_complete(self) -> str:
        return self._drain.maybe_complete()

    def terminate(self) -> None:
        self._drain.terminate()

    def fail_closed(self, reason: str) -> None:
        self._drain.fail_closed(reason)

    @property
    def state(self) -> str:
        return self._drain.state

    @property
    def generation(self) -> int:
        return self._drain.generation

    # --- helpers -----------------------------------------------------------

    def _pid_taken(self, pid: int, except_nonce: Optional[str]) -> bool:
        return any(
            p.pid == pid and p.boot_nonce != except_nonce
            for p in self.by_nonce.values()
        )

    def _require_known(self, boot_nonce: str) -> Participant:
        p = self.by_nonce.get(boot_nonce)
        if p is None:
            raise InvalidTransition(f"unknown boot_nonce {boot_nonce!r}")
        return p
