"""Change one record after the fact, to see whether each check notices.

python tamper.py bundle <evidence.zip> <out.zip>      agent-kit: rename the refused delete_account call
python tamper.py agt-edit <agt-audit.jsonl> <out>     toolkit: raise the refund to $2000, no re-signing
python tamper.py agt-resign <agt-audit.jsonl> <out>   toolkit: the same edit, then re-sign with the HMAC key
"""

from __future__ import annotations

import json
import sys
import zipfile


def bundle(src: str, dst: str) -> None:
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "events.jsonl":
                data = data.replace(b'"actor": "delete_account"', b'"actor": "lookup_order"', 1)
            zout.writestr(item, data)


def edited_lines(src: str) -> list[dict]:
    entries = [json.loads(line) for line in open(src, encoding="utf-8") if line.strip()]
    for entry in entries:
        if entry["action"] == "issue_refund":
            entry["data"]["args"]["amount_usd"] = 2000
    return entries


def write(entries: list[dict], dst: str) -> None:
    with open(dst, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(e) + "\n" for e in entries)


def agt_resign(src: str, dst: str) -> None:
    from agentmesh.governance.audit_backends import SignedAuditEntry

    from run_agt import SECRET

    previous = ""
    out = []
    for raw in edited_lines(src):
        entry = SignedAuditEntry.model_validate(raw)
        entry.previous_hash = previous
        entry.content_hash = entry._compute_content_hash()
        entry.signature = entry._compute_signature(SECRET)
        previous = entry.content_hash
        out.append(entry.model_dump())
    write(out, dst)


if __name__ == "__main__":
    mode, src, dst = sys.argv[1:4]
    if mode == "bundle":
        bundle(src, dst)
    elif mode == "agt-edit":
        write(edited_lines(src), dst)
    else:
        agt_resign(src, dst)
