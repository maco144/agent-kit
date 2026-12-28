"""Compliance exports: signing keys, retention, holds, purge receipts, evidence bundles."""

from __future__ import annotations

import base64
import hashlib
import importlib
import io
import json
import sys
import types
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.compliance import bundle as bundle_module
from app.compliance import signing
from app.compliance.retention import effective_retention, purge_expired, receipt_fields
from app.models import AuditEvent, AuditRun, DeletionReceipt, LegalHold, Organization, SigningKey
from tests.conftest import new_org
from tests.otlp_helpers import agent_trace, new_trace_id, post


def verify_sig(public_key_b64: str, signature_b64: str, data: bytes) -> None:
    Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64)).verify(base64.b64decode(signature_b64), data)


async def keys_by_kid(db) -> dict[str, SigningKey]:
    return {k.kid: k for k in (await db.execute(select(SigningKey))).scalars().all()}


async def test_generated_key_is_persisted_and_reused(db, monkeypatch):
    monkeypatch.delenv("AGENTKIT_SIGNING_KEY", raising=False)
    kid1, sig1 = await signing.sign(db, b"hello")
    await db.commit()
    kid2, _ = await signing.sign(db, b"again")
    await db.commit()

    assert kid1 == kid2
    row = (await keys_by_kid(db))[kid1]
    assert (row.source, row.active, row.private_key is not None) == ("generated", True, True)
    verify_sig(row.public_key, sig1, b"hello")


async def test_env_key_takes_over_and_old_key_stays_published(db, monkeypatch):
    monkeypatch.delenv("AGENTKIT_SIGNING_KEY", raising=False)
    old_kid, old_sig = await signing.sign(db, b"old bundle")
    await db.commit()

    seed = Ed25519PrivateKey.generate().private_bytes_raw()
    monkeypatch.setenv("AGENTKIT_SIGNING_KEY", base64.b64encode(seed).decode())
    new_kid, new_sig = await signing.sign(db, b"new bundle")
    await db.commit()

    keys = await keys_by_kid(db)
    assert new_kid != old_kid
    assert (keys[new_kid].source, keys[new_kid].active, keys[new_kid].private_key) == ("env", True, None)
    assert keys[old_kid].active is False and keys[old_kid].retired_at is not None
    verify_sig(keys[old_kid].public_key, old_sig, b"old bundle")
    verify_sig(keys[new_kid].public_key, new_sig, b"new bundle")

    published = {k["kid"]: k for k in await signing.public_keys(db)}
    assert {old_kid, new_kid} <= set(published)
    assert published[new_kid]["active"] is True and published[old_kid]["active"] is False
    assert published[new_kid]["alg"] == "Ed25519"


async def test_env_key_id_override(db, monkeypatch):
    seed = Ed25519PrivateKey.generate().private_bytes_raw()
    monkeypatch.setenv("AGENTKIT_SIGNING_KEY", base64.b64encode(seed).decode())
    monkeypatch.setenv("AGENTKIT_SIGNING_KEY_ID", "customer-kms-2026")
    kid, _ = await signing.sign(db, b"x")
    await db.commit()
    assert kid == "customer-kms-2026"


def test_invalid_env_key_is_a_clear_error(monkeypatch):
    monkeypatch.setenv("AGENTKIT_SIGNING_KEY", "not-a-key")
    with pytest.raises(RuntimeError, match="AGENTKIT_SIGNING_KEY"):
        signing.load_env_key()


def test_canonical_bytes_are_sorted_and_compact():
    assert signing.canonical_bytes({"b": 1, "a": None}) == b'{"a":null,"b":1}'


async def test_keys_endpoint_needs_no_auth(db):
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        resp = await anon.get("/.well-known/agentkit-signing-keys")

    assert resp.status_code == 200
    keys = resp.json()["keys"]
    assert keys and all(k["alg"] == "Ed25519" and len(base64.b64decode(k["public_key"])) == 32 for k in keys)


def audit_run(org_id: str, project: str = "prod", completed_days_ago: float | None = 10, created_days_ago: float = 10,
              now: datetime | None = None, events: int = 2, version: int = 2) -> tuple[AuditRun, list[AuditEvent]]:
    from app.audit_chain import GENESIS_ROOTS, append_event

    now = now or datetime.utcnow()
    run = AuditRun(org_id=org_id, project=project, agent_name="support", run_id=str(uuid.uuid4()),
                   genesis_root=GENESIS_ROOTS[version], final_root_hash=GENESIS_ROOTS[version], event_count=0, integrity="verified",
                   started_at=now - timedelta(days=created_days_ago),
                   completed_at=now - timedelta(days=completed_days_ago) if completed_days_ago is not None else None,
                   created_at=now - timedelta(days=created_days_ago))
    chain = [append_event(run, event_id=str(uuid.uuid4()), event_type=f"e{i}", actor="a", payload={"i": i},
                          timestamp=now - timedelta(days=created_days_ago, seconds=-i)) for i in range(events)]
    return run, chain


async def add_runs(db, *pairs):
    for run, events in pairs:
        db.add(run)
        db.add_all(events)
    await db.commit()


@pytest.mark.parametrize("tier", ["free", "pro", "enterprise"])
def test_effective_retention_is_unlimited_until_a_limit_is_set(tier):
    assert effective_retention(Organization(name="o", tier=tier)) == (None, "default")
    assert effective_retention(Organization(name="o", tier=tier, audit_retention_days=30)) == (30, "override")


async def test_purge_keeps_everything_without_a_limit(db, org_and_key):
    org, _ = org_and_key
    old = audit_run(org.id, completed_days_ago=4000, created_days_ago=4000)
    await add_runs(db, old)

    await purge_expired(db)

    assert (await db.execute(select(AuditRun).where(AuditRun.run_id == old[0].run_id))).scalar_one_or_none() is not None
    assert (await db.execute(select(DeletionReceipt).where(DeletionReceipt.org_id == org.id))).scalars().all() == []


async def test_purge_deletes_expired_unheld_runs_with_verifiable_receipts(db, org_and_key):
    org, _ = org_and_key
    org.audit_retention_days = 7
    expired = audit_run(org.id, completed_days_ago=10)
    fresh = audit_run(org.id, completed_days_ago=2, created_days_ago=2)
    abandoned = audit_run(org.id, completed_days_ago=None, created_days_ago=30)
    held_project = audit_run(org.id, project="claims", completed_days_ago=10)
    held_run = audit_run(org.id, completed_days_ago=10)
    await add_runs(db, expired, fresh, abandoned, held_project, held_run)
    db.add_all([
        LegalHold(org_id=org.id, project="claims", reason="case #4471"),
        LegalHold(org_id=org.id, run_id=held_run[0].run_id, reason="incident review"),
        LegalHold(org_id=org.id, project="prod", reason="released hold", released_at=datetime.utcnow()),
    ])
    await db.commit()

    purged = await purge_expired(db)

    remaining = set((await db.execute(select(AuditRun.run_id).where(AuditRun.org_id == org.id))).scalars().all())
    assert remaining == {fresh[0].run_id, held_project[0].run_id, held_run[0].run_id}
    assert purged >= 2
    leftover_events = (await db.execute(select(AuditEvent).where(
        AuditEvent.run_id.in_([expired[0].run_id, abandoned[0].run_id])))).scalars().all()
    assert leftover_events == []

    receipts = {r.run_id: r for r in (await db.execute(
        select(DeletionReceipt).where(DeletionReceipt.org_id == org.id))).scalars().all()}
    assert set(receipts) == {expired[0].run_id, abandoned[0].run_id}
    receipt = receipts[expired[0].run_id]
    assert (receipt.final_root_hash, receipt.event_count, receipt.reason) == (expired[0].final_root_hash, 2, "retention")
    key = (await db.execute(select(SigningKey).where(SigningKey.kid == receipt.kid))).scalar_one()
    verify_sig(key.public_key, receipt.signature, signing.canonical_bytes(receipt_fields(receipt)))


async def test_a_claimed_old_completion_does_not_expire_a_new_run(db, org_and_key):
    org, _ = org_and_key
    org.audit_retention_days = 7
    run = audit_run(org.id, completed_days_ago=2000, created_days_ago=1)
    await add_runs(db, run)

    await purge_expired(db)

    assert (await db.execute(select(AuditRun).where(AuditRun.run_id == run[0].run_id))).scalar_one_or_none() is not None


async def test_purge_keeps_runs_within_the_limit(db, org_and_key):
    org, _ = org_and_key
    org.audit_retention_days = 2555
    old = audit_run(org.id, completed_days_ago=400)
    await add_runs(db, old)

    await purge_expired(db)

    assert (await db.execute(select(AuditRun).where(AuditRun.run_id == old[0].run_id))).scalar_one_or_none() is not None


async def test_purge_continues_after_an_org_fails(db, monkeypatch, caplog):
    run_ids = {}
    for name in ("Org A", "Org B"):
        org, _ = await new_org(db, name)
        org.audit_retention_days = 7
        expired = audit_run(org.id, completed_days_ago=10)
        await add_runs(db, expired)
        run_ids[org.id] = expired[0].run_id
    real_sign, failing = signing.sign, []

    async def sign(session, data):
        org_id = json.loads(data)["org_id"]
        if not failing:  # whichever org comes first
            failing.append(org_id)
        if org_id == failing[0]:
            raise RuntimeError("signing broke")
        return await real_sign(session, data)

    monkeypatch.setattr(signing, "sign", sign)

    await purge_expired(db)

    (failed,) = failing
    remaining = (await db.execute(select(AuditRun.run_id).where(AuditRun.org_id.in_(run_ids)))).scalars().all()
    assert remaining == [run_ids[failed]]
    receipts = (await db.execute(select(DeletionReceipt.org_id).where(DeletionReceipt.org_id.in_(run_ids)))).scalars().all()
    assert receipts == [org_id for org_id in run_ids if org_id != failed]
    (record,) = [r for r in caplog.records if "Audit purge failed" in r.getMessage()]
    assert failed in record.getMessage() and str(record.exc_info[1]) == "signing broke"


async def test_retention_api(client, admin_client):
    assert (await client.get("/v1/compliance/retention")).json() == {
        "tier": "free", "audit_retention_days": None, "source": "default", "configurable": True,
    }
    assert (await client.put("/v1/compliance/retention", json={"audit_retention_days": 30})).status_code == 403
    assert (await admin_client.put("/v1/compliance/retention", json={"audit_retention_days": 0})).status_code == 400
    assert (await admin_client.put("/v1/compliance/retention", json={"audit_retention_days": 2556})).status_code == 400
    ok = await admin_client.put("/v1/compliance/retention", json={"audit_retention_days": 2555})
    assert ok.json() == {"tier": "free", "audit_retention_days": 2555, "source": "override", "configurable": True}
    reset = await admin_client.put("/v1/compliance/retention", json={"audit_retention_days": None})
    assert reset.json()["audit_retention_days"] is None


async def test_holds_api(admin_client, db, org_and_key):
    org, _ = org_and_key
    run, events = audit_run(org.id)
    await add_runs(db, (run, events))

    assert (await admin_client.post("/v1/compliance/holds", json={"reason": "no scope"})).status_code == 400
    assert (await admin_client.post("/v1/compliance/holds", json={"project": "a", "run_id": run.run_id, "reason": "both"})).status_code == 400
    assert (await admin_client.post("/v1/compliance/holds", json={"run_id": str(uuid.uuid4()), "reason": "unknown"})).status_code == 404

    project_hold = (await admin_client.post("/v1/compliance/holds", json={"project": "claims", "reason": "case #4471"})).json()
    run_hold = (await admin_client.post("/v1/compliance/holds", json={"run_id": run.run_id, "reason": "incident"})).json()
    assert project_hold["released_at"] is None

    released = (await admin_client.post(f"/v1/compliance/holds/{run_hold['id']}/release")).json()
    assert released["released_at"] is not None
    holds = (await admin_client.get("/v1/compliance/holds")).json()["holds"]
    assert {h["id"] for h in holds} == {project_hold["id"], run_hold["id"]}
    assert (await admin_client.post(f"/v1/compliance/holds/{uuid.uuid4()}/release")).status_code == 404


async def test_deletions_api(client, db, org_and_key):
    org, _ = org_and_key
    org.audit_retention_days = 7
    await add_runs(db, audit_run(org.id, completed_days_ago=20))
    await purge_expired(db)

    deletions = (await client.get("/v1/compliance/deletions")).json()["deletions"]

    assert len(deletions) == 1
    assert {"run_id", "final_root_hash", "event_count", "deleted_at", "kid", "signature"} <= set(deletions[0])


def open_bundle(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def jsonl(data: bytes) -> list[dict]:
    return [json.loads(line) for line in data.decode().splitlines() if line]


async def test_export_bundle_is_signed_and_self_consistent(client, db, org_and_key):
    org, _ = org_and_key
    now = datetime.utcnow()
    in_range = audit_run(org.id, completed_days_ago=1, created_days_ago=1, now=now, events=3)
    other_project = audit_run(org.id, project="staging", completed_days_ago=1, created_days_ago=1, now=now)
    too_old = audit_run(org.id, completed_days_ago=40, created_days_ago=40, now=now)
    await add_runs(db, in_range, other_project, too_old)
    db.add(LegalHold(org_id=org.id, project="claims", reason="case #4471"))
    await db.commit()

    params = {"from": (now - timedelta(days=2)).isoformat(), "to": now.isoformat()}
    resp = await client.get("/v1/compliance/export", params=params)

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert "attachment" in resp.headers["content-disposition"]
    files = open_bundle(resp.content)
    assert set(files) == {"manifest.json", "manifest.sig", "runs.jsonl", "events.jsonl", "verification.json", "deletions.jsonl"}

    manifest = json.loads(files["manifest.json"])
    sig = json.loads(files["manifest.sig"])
    keys = {k["kid"]: k for k in (await client.get("/.well-known/agentkit-signing-keys")).json()["keys"]}
    verify_sig(keys[sig["kid"]]["public_key"], sig["signature"], files["manifest.json"])
    assert (manifest["format"], sig["alg"], manifest["signing"]["kid"]) == ("agentkit-evidence-bundle/2", "Ed25519", sig["kid"])
    for name, digest in manifest["files"].items():
        assert hashlib.sha256(files[name]).hexdigest() == digest

    runs = jsonl(files["runs.jsonl"])
    assert {r["run_id"] for r in runs} == {in_range[0].run_id, other_project[0].run_id}
    assert manifest["counts"] == {"runs": 2, "events": 5, "deletions": 0}
    assert manifest["retention"] == {"audit_retention_days": None, "source": "default"}
    assert [h["project"] for h in manifest["legal_holds"]] == ["claims"]
    events = [e for e in jsonl(files["events.jsonl"]) if e["run_id"] == in_range[0].run_id]
    assert [e["seq"] for e in events] == [0, 1, 2]
    verification = json.loads(files["verification.json"])
    assert (verification["verified"], verification["failed"]) == (2, 0)

    scoped = open_bundle((await client.get("/v1/compliance/export", params={**params, "project": "prod"})).content)
    assert [r["run_id"] for r in jsonl(scoped["runs.jsonl"])] == [in_range[0].run_id]


def offline_verifier() -> types.ModuleType:
    """
    This repo's agent_kit.compliance, the verifier an outsider runs. Loaded without agent_kit/__init__.py,
    which imports the Anthropic SDK the server does not install.
    """
    if "agent_kit" not in sys.modules:
        package = types.ModuleType("agent_kit")
        package.__path__ = [str(Path(__file__).resolve().parents[2] / "agent_kit")]
        sys.modules["agent_kit"] = package
    module = importlib.import_module("agent_kit.compliance")
    assert Path(module.__file__).resolve().parents[1] == Path(__file__).resolve().parents[2], module.__file__
    return module


async def test_a_run_reported_over_otlp_exports_and_verifies_offline(client, db, org_and_key, tmp_path):
    verifier = offline_verifier()
    trace_id = new_trace_id()
    assert (await post(client, agent_trace(trace_id))).status_code == 200
    now = datetime.utcnow()
    resp = await client.get("/v1/compliance/export", params={"from": (now - timedelta(hours=1)).isoformat(), "to": (now + timedelta(minutes=1)).isoformat()})
    keys_path = tmp_path / "keys.json"
    keys_path.write_bytes((await client.get("/.well-known/agentkit-signing-keys")).content)
    keys = verifier.load_public_keys(str(keys_path))

    files = open_bundle(resp.content)
    assert [r["chain_origin"] for r in jsonl(files["runs.jsonl"])] == ["ingest"]
    origins = json.loads(files["manifest.json"])["chain_origins"]
    assert (origins["ingest"]["runs"], origins["client"]["runs"]) == (1, 0)
    assert "not that they are what the agent did" in origins["ingest"]["meaning"]

    bundle_path = tmp_path / "bundle.zip"
    bundle_path.write_bytes(resp.content)
    report = verifier.verify_bundle(bundle_path, keys)
    assert report.ok, report.errors
    assert (report.runs_total, report.runs_verified, report.runs_reported) == (1, 1, 1)

    events = jsonl(files["events.jsonl"])
    events[1]["actor"] = "someone-else"
    edited = {**files, "events.jsonl": "".join(json.dumps(e) + "\n" for e in events).encode()}
    with zipfile.ZipFile(bundle_path, "w") as zf:
        for name, content in edited.items():
            zf.writestr(name, content)
    report = verifier.verify_bundle(bundle_path, keys)
    assert not report.ok and report.runs_verified == 0
    assert any("events.jsonl sha256" in e for e in report.errors), report.errors
    assert any("chain broken at seq 1" in e for e in report.errors), report.errors


async def test_export_reports_a_tampered_stored_chain(client, db, org_and_key):
    org, _ = org_and_key
    now = datetime.utcnow()
    run, events = audit_run(org.id, completed_days_ago=1, created_days_ago=1, now=now)
    events[1].payload_hash = "f" * 64
    await add_runs(db, (run, events))

    resp = await client.get("/v1/compliance/export", params={"from": (now - timedelta(days=2)).isoformat(), "to": now.isoformat()})

    verification = json.loads(open_bundle(resp.content)["verification.json"])
    assert verification["failed"] == 1
    assert verification["runs"][0] == {"run_id": run.run_id, "verified": False, "broken_seq": 1}


async def test_export_labels_v1_chains_and_reports_a_dropped_tail(client, db, org_and_key):
    org, _ = org_and_key
    now = datetime.utcnow()
    intact = audit_run(org.id, completed_days_ago=1, created_days_ago=1.5, now=now, version=1)
    cut_run, cut_events = audit_run(org.id, completed_days_ago=1, created_days_ago=1, now=now, version=1)
    await add_runs(db, intact, (cut_run, cut_events[:-1]))

    resp = await client.get("/v1/compliance/export", params={"from": (now - timedelta(days=2)).isoformat(), "to": now.isoformat()})

    files = open_bundle(resp.content)
    assert json.loads(files["manifest.json"])["format"] == "agentkit-evidence-bundle/1"  # readable by older verifiers
    assert [r["chain_version"] for r in jsonl(files["runs.jsonl"])] == [1, 1]
    assert [r["verified"] for r in json.loads(files["verification.json"])["runs"]] == [True, False]


async def test_export_includes_deletion_receipts_in_range(client, db, org_and_key):
    org, _ = org_and_key
    org.audit_retention_days = 7
    await add_runs(db, audit_run(org.id, completed_days_ago=20))
    await purge_expired(db)
    now = datetime.utcnow()

    resp = await client.get("/v1/compliance/export", params={"from": (now - timedelta(hours=1)).isoformat(),
                                                             "to": (now + timedelta(hours=1)).isoformat()})

    files = open_bundle(resp.content)
    (receipt,) = jsonl(files["deletions.jsonl"])
    assert json.loads(files["manifest.json"])["counts"]["deletions"] == 1
    assert {"kid", "signature", "final_root_hash"} <= set(receipt)


async def test_export_rejects_bad_ranges_and_oversized_scopes(client, db, org_and_key, monkeypatch):
    org, _ = org_and_key
    now = datetime.utcnow()
    await add_runs(db, audit_run(org.id, completed_days_ago=1, created_days_ago=1, now=now))
    params = {"from": (now - timedelta(days=2)).isoformat(), "to": now.isoformat()}

    same = now.isoformat()
    assert (await client.get("/v1/compliance/export", params={"from": same, "to": same})).status_code == 400

    monkeypatch.setattr(bundle_module, "MAX_RUNS", 0)
    resp = await client.get("/v1/compliance/export", params=params)
    assert resp.status_code == 400
    assert "at most 0" in resp.json()["detail"]
