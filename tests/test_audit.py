"""Tests for AuditChain."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from agent_kit.audit import AuditChain
from agent_kit.audit.chain import GENESIS_ROOTS, compute_leaf_hash
from agent_kit.exceptions import AuditVerificationError
from agent_kit.types import AuditEventRecord


def test_audit_chain_append_and_verify():
    chain = AuditChain()
    chain.append("agent_start", actor="agent1", payload={"model": "claude"})
    chain.append("tool_call", actor="web_search", payload={"query": "test"})
    chain.append("agent_complete", actor="agent1", payload={"turns": 2})

    assert len(chain) == 3
    assert chain.verify() is True


def test_audit_chain_root_changes_on_append():
    chain = AuditChain()
    root_before = chain.root_hash()
    chain.append("event", actor="test")
    root_after = chain.root_hash()
    assert root_before != root_after


def test_audit_chain_tamper_detection():
    chain = AuditChain()
    chain.append("event1", actor="a")
    chain.append("event2", actor="b")

    # Tamper with the first event's prev_root
    events = chain._events
    # Directly mutate the frozen model's field (test only — not possible in normal use)
    tampered = events[0].model_copy(update={"prev_root": "0" * 63 + "1"})
    chain._events[0] = tampered

    with pytest.raises(AuditVerificationError):
        chain.verify()


def test_audit_chain_export_jsonl():
    chain = AuditChain()
    chain.append("start", actor="agent", payload={"key": "value"})
    jsonl = chain.export_jsonl()
    lines = jsonl.strip().split("\n")
    assert len(lines) == 1
    import json
    record = json.loads(lines[0])
    assert record["event_type"] == "start"
    assert record["actor"] == "agent"
    assert "leaf_hash" in record
    assert "prev_root" in record


def test_audit_chain_empty_verify():
    chain = AuditChain()
    assert chain.verify() is True
    assert len(chain) == 0


def test_audit_chain_events_returns_copy():
    chain = AuditChain()
    chain.append("e1", actor="a")
    events_copy = chain.events()
    events_copy.clear()
    assert len(chain) == 1  # original unaffected


def test_restore_continues_the_chain():
    chain = AuditChain()
    chain.append("a", actor="x", payload={"n": 1})
    chain.append("b", actor="x")
    restored = AuditChain.restore(chain.events())
    assert restored.root_hash() == chain.root_hash()
    restored.append("c", actor="x")
    assert restored.verify()
    assert AuditChain.restore([]).root_hash() == AuditChain().root_hash()


def test_restore_rejects_a_tampered_chain():
    chain = AuditChain()
    chain.append("a", actor="x")
    chain.append("b", actor="x")
    events = chain.events()
    events[0] = events[0].model_copy(update={"event_type": "forged"})
    with pytest.raises(AuditVerificationError):
        AuditChain.restore(events)


def three_events() -> AuditChain:
    chain = AuditChain()
    chain.append("agent_start", actor="run-1")
    chain.append("tool_call", actor="web_search", payload={"q": "x"})
    chain.append("agent_complete", actor="run-1")
    return chain


def v1_events() -> list[AuditEventRecord]:
    """A chain as agent-kit <= 0.5.1 wrote it."""
    events, root = [], GENESIS_ROOTS[1]
    for i, (event_type, actor) in enumerate([("agent_start", "run-1"), ("tool_call", "web_search")]):
        fields: dict[str, Any] = dict(event_id=f"e{i}", event_type=event_type, actor=actor, payload_hash="a" * 64,
                                      timestamp=datetime(2026, 9, 1, 12, 0, i))
        leaf = compute_leaf_hash(1, root, **fields)
        events.append(AuditEventRecord(prev_root=root, leaf_hash=leaf, **fields))
        root = leaf
    return events


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("field", list(AuditEventRecord.model_fields))
def test_changing_any_exported_field_fails(field, index):
    chain = three_events()
    lines = [json.loads(line) for line in chain.export_jsonl().splitlines()]
    assert set(lines[index]) == set(AuditEventRecord.model_fields)
    lines[index][field] = "2026-01-01T00:00:00" if field == "timestamp" else "f" * 64
    with pytest.raises(AuditVerificationError):
        AuditChain.from_jsonl("\n".join(map(json.dumps, lines)), chain.root_hash())


@pytest.mark.parametrize("kept", [[], [0], [0, 1], [1, 2], [0, 2], [0, 2, 1]])
def test_dropped_or_reordered_events_fail(kept):
    chain = three_events()
    lines = chain.export_jsonl().splitlines()
    assert AuditChain.from_jsonl("\n".join(lines), chain.root_hash()).verify()
    with pytest.raises(AuditVerificationError):
        AuditChain.from_jsonl("\n".join(lines[i] for i in kept), chain.root_hash())
    chain._events = [chain._events[i] for i in kept]
    with pytest.raises(AuditVerificationError):
        chain.verify()


def test_fields_cannot_trade_characters():
    chain = three_events()
    event = chain._events[1]
    chain._events[1] = event.model_copy(update={"event_type": "tool_callweb", "actor": "_search"})
    with pytest.raises(AuditVerificationError):
        chain.verify()


def test_unreadable_export_is_a_verification_error():
    with pytest.raises(AuditVerificationError, match="Unreadable"):
        AuditChain.from_jsonl('{"event_id": "e0"}', "0" * 64)


def test_v1_chains_still_verify_and_continue_as_v1():
    events = v1_events()
    chain = AuditChain.restore(events, events[-1].leaf_hash)
    assert (chain.version, AuditChain().version) == (1, 2)
    chain.append("agent_complete", actor="run-1")
    assert chain.verify() and chain.version == 1

    with pytest.raises(AuditVerificationError):
        AuditChain.restore(events[:1], events[-1].leaf_hash)
    # The weakness the label stands for: v1 hashes do not cover the tool name
    renamed = [events[0], events[1].model_copy(update={"actor": "other_tool"})]
    assert AuditChain.restore(renamed).version == 1


def test_v2_events_cannot_pass_as_v1():
    events = three_events().events()
    events[0] = events[0].model_copy(update={"prev_root": GENESIS_ROOTS[1]})
    with pytest.raises(AuditVerificationError):
        AuditChain.restore(events)


def test_v2_leaf_hash_matches_the_server():
    """The same vector is pinned in server/tests/test_audit_chain_append.py: SDK and server must not drift apart."""
    leaf = compute_leaf_hash(2, GENESIS_ROOTS[2], "e-1", "tool_call", "suche_größe", "a" * 64,
                             datetime(2026, 12, 24, 10, 0, 0, 500))
    assert leaf == "758611b3a499e33dc2846a3e7f1bf46c1dccebaabf4fa7a436883df3919400af"


@pytest.mark.parametrize("root", [None, ""])
def test_from_jsonl_needs_a_root(root):
    with pytest.raises(AuditVerificationError, match="expected_root is required"):
        AuditChain.from_jsonl(three_events().export_jsonl(), root)
