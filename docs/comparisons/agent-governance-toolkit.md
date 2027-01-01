# agent-kit and Microsoft's Agent Governance Toolkit, side by side

One small agent, run twice offline under the same two rules: a list of allowed tools and a $0.20 money cap per run.
This page records what each one blocked, what record each wrote, and how that record is checked. Everything here
was run on 2027-01-01 with the scripts in [`agt-side-by-side/`](agt-side-by-side/). Anything we did not run is
labelled as not run.

## Setup

| | agent-kit | Agent Governance Toolkit (AGT) |
|---|---|---|
| Package | `agent-kit-ai[compliance]==0.6.1` (Apache-2.0) | `agent-governance-toolkit[full]==4.1.0` (MIT, "Public Preview") |
| Also installed | `anthropic==2.25.0`; the agent-kit Cloud server from `server/` in this repo, on SQLite (it is not on PyPI) | `anthropic==2.25.0` |
| Python | 3.12.3, Linux | same |

**The model:** `stub_model.py` is a scripted stand-in for the Anthropic Messages API on 127.0.0.1, so both runs
get identical replies and nothing leaves the machine. Each reply is one tool call and reports 5,000 input and
500 output tokens. At $4 / $20 per million tokens (the `claude-opus-5-5` price) that is $0.03 a call. The script
asks for `lookup_order`, then `delete_account` (not allowed), then `issue_refund`, then repeats `lookup_order`
until something stops it.

**To repeat it:** `bash docs/comparisons/agt-side-by-side/run.sh <empty dir>`. It needs `python3`, `venv` and `curl`,
and network access only for `pip`.

## What each one blocked

| | agent-kit | AGT |
|---|---|---|
| `delete_account` (not allowed) | Refused at call time. The model got `Error: Tool 'delete_account' is not in this agent's allowed_tools list.` and the run went on. It was also left out of the tool list sent to the model. | Refused by `PolicyInterceptor`: `Tool 'delete_account' not in allowed list`. Our loop sent that back to the model and the run went on. |
| Money cap $0.20 | Stopped before call 8 with `BudgetExceededError` after 7 calls: **$0.21** | `CostGuard` refused call 8 after 7 calls: **$0.21** |
| Code you write | Set `allowed_tools=` and `max_run_cost_usd=` on `AgentConfig`. agent-kit runs the loop and prices each call. | The toolkit checks calls but does not run the loop. We wrote the loop: ask the interceptor about each tool call, price each call ourselves, and ask `CostGuard` before each model call. |

Both went $0.01 over the cap, for the same reason: a call may start while spend is under the cap, and the
call that crosses it is counted only when it finishes. agent-kit documents this as "overshoot is at most one
model call", and it holds room for each call so that calls running in parallel add nothing more. This
run did not test parallel calls. Our AGT loop checked money already spent (`estimated_cost=0.0`).

**The toolkit's recommended Anthropic integration did not run from the pinned packages.**
`AnthropicKernel(...).as_message_hook().create(...)` raised `ModuleNotFoundError: No module named 'agt'`. Adding
`agt-policies==5.0.0` from PyPI changed the error to `FileNotFoundError: could not locate policy-engine/policy/lib
stock Rego root`: it needs files from the toolkit's source repository. So the AGT run uses the toolkit's v4
`PolicyInterceptor`, which is in the package and is the fallback the adapter's own docstring names. We did not
build the toolkit from source.

## What record each wrote

| | agent-kit | AGT |
|---|---|---|
| Written by | The SDK, inside the agent's process, on its own: one event per model call and per tool call, plus `budget_exceeded` and `agent_error` (17 events). Reported to agent-kit Cloud. | Our loop, calling `AuditLog.log(...)` for each model call, tool call and the budget stop (15 entries), into a `FileAuditSink` JSONL file |
| What an entry holds | Event type, actor (tool name), timestamp, and a **hash** of the payload. The payload itself is not in the chain, so the record shows *that* `delete_account` was called but does not spell out that it was refused. | The full entry in plain JSON: tool name, arguments, result, `outcome: "denied"`, `policy_decision: "deny"` |
| Chaining | Each event's hash covers the previous root (v2 chain). The server checks the chain again when the events arrive. | Each entry stores `previous_hash` and an HMAC-SHA256 signature. `AuditLog` also keeps an in-memory Merkle tree. |
| Export | A signed evidence bundle from the server: `manifest.json` + `manifest.sig` (Ed25519), `runs.jsonl`, `events.jsonl`, `verification.json`, `deletions.jsonl` | The JSONL file itself |

## How the record is checked

| | agent-kit | AGT |
|---|---|---|
| Command | `agent-kit verify evidence.zip --public-key keys.json` (the server's published keys) | `HashChainVerifier().verify_file(path, secret_key)` in Python |
| Needs | The signer's **public** key | The same **secret** HMAC key that signed the log |
| Untouched record | `VERIFIED`: signature, file hashes, 1/1 chains | `(True, [])` |
| One field changed (`delete_account` renamed in the bundle; refund raised to $2000 in the log) | `FAILED`, exit 1: `events.jsonl sha256 does not match the manifest`, `chain broken at seq 4` | `(False, [... content hash mismatch, ... HMAC signature invalid])` |
| Same change, then re-signed by the verifier | Not possible: the verifier holds only the public key | `(True, [])`: anyone holding the key can rewrite the log and sign it again |

The point to take away: with AGT's file sink, whoever can check the log can also forge it, because checking needs
the signing secret. agent-kit's bundle can be checked by a third party that cannot sign. That does not make the
signer trustworthy: whoever holds agent-kit Cloud's private key could sign a made-up bundle. What the bundle proves
is that the events have not changed since the server signed them. The `client` chain origin adds that the SDK
chained each event as it happened.

## Where the toolkit does more

These come from the 4.1.0 packages and their README. Apart from the runs above, **we did not run them.**

- **Frameworks:** it ships adapters for LangChain, CrewAI, LangGraph, LlamaIndex, Haystack, PydanticAI, Google ADK,
  Semantic Kernel, OpenAI Agents, Bedrock, Gemini, Mistral, smolagents and others. agent-kit runs its own loop and
  observes the Claude Agent SDK and the OpenAI Agents SDK.
- **Policy languages:** OPA/Rego and Cedar backends, a policy linter (`agt lint-policy`) and fixture replay (`agt test`).
- **Identity and trust between agents:** DIDs, trust scores, mutual TLS and encrypted channels (AgentMesh).
- **Runtime isolation:** execution rings, sandboxing and a kill switch (Agent Runtime). SLOs and chaos testing (Agent SRE).
- **Checks and testing:** an OWASP Agentic Top 10 check (`agt verify`) and a red-team CLI (`agt red-team`).
- **Compliance mappings:** the README names GDPR, HIPAA and SOX frameworks. We did not check these mappings.
- **Readable decisions:** each log entry says in plain text what was denied and why (see above).
- **Licence:** all of it is MIT. agent-kit's SDK is Apache-2.0, and its server in `server/` has its own licence.

## Where agent-kit does more, in this run

- **The rules are settings, not glue code.** Allowed tools and the money cap are two fields on `AgentConfig`. The
  loop, the pricing and the audit record come with them. With AGT we wrote all three (about 40 lines).
- **Cost in dollars.** agent-kit prices each call from token counts. With AGT we passed in a dollar figure we
  worked out ourselves.
- **Third-party checks.** The evidence bundle is signed with Ed25519 and checked offline with a public key, so the
  checker does not need a secret and cannot forge.
- **Chain origin.** The bundle says whether the SDK chained the events as they happened (`client`) or only
  reported them afterwards (`ingest`), and `agent-kit verify` counts each kind.
