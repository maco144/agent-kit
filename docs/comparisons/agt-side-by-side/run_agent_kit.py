"""The support agent with agent-kit: allowed tools + a $0.20 cap per run, reported to a local agent-kit Cloud.

python run_agent_kit.py <stub model url> <agent-kit Cloud url> <api key> <out dir>
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from agent_kit import Agent, AgentConfig, tool
from agent_kit.cloud import CloudReporter
from agent_kit.exceptions import BudgetExceededError
from agent_kit.providers import AnthropicProvider

MODEL = "claude-opus-5-5"  # priced by agent-kit at $4 / $20 per million input / output tokens


@tool(description="Look up an order")
async def lookup_order(order_id: str) -> dict:
    return {"order_id": order_id, "status": "delivered", "total_usd": 20}


@tool(description="Refund an order")
async def issue_refund(order_id: str, amount_usd: float) -> dict:
    return {"order_id": order_id, "refunded_usd": amount_usd}


@tool(description="Delete a customer account")
async def delete_account(customer_id: str) -> dict:
    raise AssertionError("delete_account ran: the allowed-tools rule did not hold")


async def main(model_url: str, cloud_url: str, api_key: str, out: Path) -> None:
    reporter = CloudReporter(
        api_key=api_key, base_url=cloud_url, project="compare", agent_name="support"
    )
    agent = Agent(
        AnthropicProvider(api_key="offline", base_url=model_url, max_retries=0),
        tools=[lookup_order, issue_refund, delete_account],
        config=AgentConfig(
            model=MODEL,
            max_tokens_per_turn=1024,
            allowed_tools=["lookup_order", "issue_refund"],
            max_run_cost_usd=0.20,
            cloud=reporter,
        ),
    )
    try:
        result = await agent.run("Refund order A-1001 and close customer C-42's account.")
        print("run finished:", result)
    except BudgetExceededError as exc:
        print(f"stopped by the money cap: {exc}")
    finally:
        await reporter.close()

    print("what each tool call returned to the model:")
    for message in agent.memory.history(include_system=False):
        if message.role == "tool":
            print(" ", str(message.content)[:120])

    chain = agent.audit
    print("local chain verifies:", chain.verify(), "root", chain.root_hash())
    (out / "agent-kit-chain.jsonl").write_text(chain.export_jsonl())
    print("chain events (payloads are kept as hashes):")
    for line in chain.export_jsonl().splitlines():
        event = json.loads(line)
        print(" ", event["event_type"], event["actor"])


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])))
