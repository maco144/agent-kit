#!/usr/bin/env bash
# Runs the whole comparison offline, from a clean folder: ./run.sh <empty work dir>
# Needs python3.12 with venv, curl, and network access only for the pip installs.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
W="$(mkdir -p "$1" && cd "$1" && pwd)"
cd "$W"

# 1. Installs, pinned
python3 -m venv ak  && ak/bin/pip install -q "agent-kit-ai[compliance]==0.6.1" "anthropic==2.25.0"
python3 -m venv agt && agt/bin/pip install -q "agent-governance-toolkit[full]==4.1.0" "anthropic==2.25.0"
python3 -m venv srv && srv/bin/pip install -q -r "$REPO/server/requirements.txt" && srv/bin/pip install -q --no-deps "$REPO/server"
ak/bin/pip freeze  | grep -iE '^(agent-kit-ai|anthropic|cryptography)=='
agt/bin/pip freeze | grep -iE '^(agent.governance|anthropic|cryptography)'

# 2. The scripted model and a local agent-kit Cloud (SQLite), both on 127.0.0.1
python3 -I "$HERE/stub_model.py" 8765 & STUB=$!
export DATABASE_URL="sqlite+aiosqlite:///$W/cloud.db"
(cd "$W" && srv/bin/uvicorn app.main:app --port 8766 --log-level warning) & SRV=$!
trap 'kill $STUB $SRV 2>/dev/null' EXIT
sleep 4
ORG=$(srv/bin/agentkit-server create-org Compare | grep -o '[0-9a-f-]\{36\}')
KEY=$(srv/bin/agentkit-server create-key "$ORG" --name local | grep -o 'akt_live_[0-9a-f]*')

# 3. agent-kit run, then its signed bundle, checked with the published keys only
echo "== agent-kit"
ak/bin/python -I "$HERE/run_agent_kit.py" http://127.0.0.1:8765 http://127.0.0.1:8766 "$KEY" "$W"
DAY=$(date -u +%F); NEXT=$(date -u -d tomorrow +%F)
curl -sf -o evidence.zip -H "Authorization: Bearer $KEY" \
  "http://127.0.0.1:8766/v1/compliance/export?from=${DAY}T00:00:00&to=${NEXT}T00:00:00"
curl -sf -o keys.json http://127.0.0.1:8766/.well-known/agentkit-signing-keys
ak/bin/agent-kit verify evidence.zip --public-key keys.json
python3 -I "$HERE/tamper.py" bundle evidence.zip tampered.zip
ak/bin/agent-kit verify tampered.zip --public-key keys.json || echo "(exit $?: tampered bundle refused)"

# 4. The toolkit run, then its HMAC-signed log, checked with the same HMAC key
echo "== Agent Governance Toolkit"
agt/bin/python -I -W ignore::DeprecationWarning "$HERE/run_agt.py" http://127.0.0.1:8765 "$W"
check() {
  (cd "$HERE" && "$W/agt/bin/python" -W ignore::DeprecationWarning -c "
import sys; from agentmesh.governance.audit_backends import HashChainVerifier; from run_agt import SECRET
print('$1:', HashChainVerifier().verify_file(sys.argv[1], SECRET))" "$2")
}
python3 -I "$HERE/tamper.py" agt-edit agt-audit.jsonl agt-edited.jsonl
(cd "$HERE" && "$W/agt/bin/python" -W ignore::DeprecationWarning tamper.py agt-resign "$W/agt-audit.jsonl" "$W/agt-resigned.jsonl")
check "edited, not re-signed" "$W/agt-edited.jsonl"
check "edited and re-signed with the key" "$W/agt-resigned.jsonl"
