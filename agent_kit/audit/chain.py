"""
Hash-linked audit chain — tamper-evident record of all agent actions.

The genesis root (the first event's ``prev_root``) names the chain's format:

- v2 (current): each leaf covers every field of its event.
- v1 (agent-kit <= 0.5.1): leaves leave out ``actor`` and ``event_id``, so a changed tool name goes
  unnoticed. v1 chains still verify and can be continued, but ``AuditChain.version`` marks them weaker.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from agent_kit.exceptions import AuditVerificationError
from agent_kit.types import AuditEventRecord


def _sha256(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


CHAIN_VERSION = 2
GENESIS_ROOTS = {1: "0" * 64, 2: _sha256("agentkit-audit-chain/2")}


def chain_version(genesis_root: str) -> int | None:
    """The chain format a genesis root stands for, or None if it is not a genesis root."""
    return next((version for version, root in GENESIS_ROOTS.items() if root == genesis_root), None)


def compute_leaf_hash(
    version: int,
    prev_root: str,
    event_id: str,
    event_type: str,
    actor: str,
    payload_hash: str,
    timestamp: datetime,
) -> str:
    if version == 1:
        return _sha256(prev_root + event_type + payload_hash + timestamp.isoformat())
    # A JSON array keeps field boundaries: moving a character between fields changes the hash
    return _sha256(json.dumps([prev_root, event_id, event_type, actor, payload_hash, timestamp.isoformat()]))


class AuditChain:
    """
    Append-only, hash-linked audit log.

    Every event's leaf_hash is computed from the previous root + event data,
    creating a chain where any tampering with a historical record invalidates
    all subsequent hashes.

    A standard Merkle-style hash chain, provided here as a standalone primitive.

    Usage::

        chain = AuditChain()
        chain.append("agent_start", actor="my_agent", payload={"model": "claude"})
        chain.append("tool_call", actor="web_search", payload={"query": "..."})
        assert chain.verify()
        print(chain.root_hash())

    A chain cannot prove on its own that its tail was not cut off before you got it. Keep the root hash
    (``AgentResult.audit_root_hash``) apart from the export and check against it::

        AuditChain.from_jsonl(exported, expected_root=root_hash)
    """

    def __init__(self) -> None:
        self._events: list[AuditEventRecord] = []
        self._version = CHAIN_VERSION
        self._current_root = GENESIS_ROOTS[CHAIN_VERSION]

    @property
    def version(self) -> int:
        """Hash format: 2 covers every field; 1 (agent-kit <= 0.5.1) is weaker, see the module docstring."""
        return self._version

    def append(
        self,
        event_type: str,
        actor: str,
        payload: dict[str, Any] | None = None,
    ) -> AuditEventRecord:
        """Append an event to the chain and return the resulting record."""
        payload_str = json.dumps(payload or {}, sort_keys=True, default=str)
        payload_hash = _sha256(payload_str)
        timestamp = datetime.utcnow()
        event_id = str(uuid.uuid4())
        leaf_hash = compute_leaf_hash(
            self._version, self._current_root, event_id, event_type, actor, payload_hash, timestamp
        )
        record = AuditEventRecord(
            event_id=event_id,
            event_type=event_type,
            actor=actor,
            payload_hash=payload_hash,
            prev_root=self._current_root,
            leaf_hash=leaf_hash,
            timestamp=timestamp,
        )
        self._events.append(record)
        self._current_root = leaf_hash
        return record

    @classmethod
    def restore(cls, events: list[AuditEventRecord], expected_root: str | None = None) -> AuditChain:
        """
        Rebuild a chain from recorded events (e.g. a run checkpoint) and verify it.

        Without ``expected_root``, events missing from the end cannot be noticed.
        """
        chain = cls()
        chain._events = list(events)
        if events:
            chain._version = chain_version(events[0].prev_root) or CHAIN_VERSION
            chain._current_root = events[-1].leaf_hash
        chain.verify(expected_root)
        return chain

    @classmethod
    def from_jsonl(cls, data: str, expected_root: str) -> AuditChain:
        """Load an export_jsonl() (or server) export and verify it against the run's known root hash."""
        if not expected_root:
            raise AuditVerificationError("expected_root is required: without it, missing events go unnoticed")
        try:
            events = [AuditEventRecord.model_validate_json(line) for line in data.splitlines() if line.strip()]
        except ValidationError as exc:
            raise AuditVerificationError(f"Unreadable audit record: {exc}") from exc
        return cls.restore(events, expected_root)

    def root_hash(self) -> str:
        """Current root hash — changes with every new event."""
        return self._current_root

    def verify(self, expected_root: str | None = None) -> bool:
        """
        Re-derive all hashes from scratch and confirm they match stored values and end at the chain's root.

        ``expected_root`` is a root hash kept elsewhere; it also pins the number of events, since every
        root is reached by exactly one sequence. Returns True if the chain is intact; raises
        AuditVerificationError if not.
        """
        root = GENESIS_ROOTS[self._version]
        for event in self._events:
            if event.prev_root != root:
                raise AuditVerificationError(
                    f"Chain broken at event {event.event_id}: "
                    f"expected prev_root={root!r}, got {event.prev_root!r}"
                )
            expected = compute_leaf_hash(
                self._version, root, event.event_id, event.event_type, event.actor, event.payload_hash, event.timestamp
            )
            if event.leaf_hash != expected:
                raise AuditVerificationError(
                    f"Hash mismatch at event {event.event_id}: "
                    f"expected {expected!r}, got {event.leaf_hash!r}"
                )
            root = event.leaf_hash
        for known in (self._current_root, expected_root):
            if known is not None and root != known:
                raise AuditVerificationError(
                    f"Events are missing or were replaced: {len(self._events)} events end at root {root!r}, "
                    f"expected {known!r}"
                )
        return True

    def events(self) -> list[AuditEventRecord]:
        """Return a copy of the event list."""
        return list(self._events)

    def export_jsonl(self) -> str:
        """Serialize the chain as newline-delimited JSON (one record per line)."""
        lines = []
        for event in self._events:
            lines.append(
                json.dumps(
                    {
                        "event_id": event.event_id,
                        "event_type": event.event_type,
                        "actor": event.actor,
                        "payload_hash": event.payload_hash,
                        "prev_root": event.prev_root,
                        "leaf_hash": event.leaf_hash,
                        "timestamp": event.timestamp.isoformat(),
                    }
                )
            )
        return "\n".join(lines)

    def __len__(self) -> int:
        return len(self._events)

    def __bool__(self) -> bool:
        # Always truthy — an empty chain is still a valid chain object.
        return True

    def __repr__(self) -> str:
        return f"AuditChain(v{self._version}, events={len(self._events)}, root={self._current_root[:12]}...)"
