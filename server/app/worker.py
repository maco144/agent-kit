"""
Background evaluation loop: alert rules, fleet budgets, retention purges.

Runs as its own container (``python -m app.worker``) so exactly one process evaluates alerts, however many
API workers are serving traffic. ``main.py`` can also run it in-process with ENABLE_ALERT_WORKER=1 for local
development.
"""

from __future__ import annotations

import asyncio
import logging
import os

from app.database import SessionLocal

logger = logging.getLogger("agentkit.cloud.worker")

CYCLE_SECONDS = 60.0


async def run_cycle() -> None:
    """One pass: evaluate alert rules, then budgets, purge expired audit data, then follow Square when billing is on."""
    from app import billing
    from app.alerting.evaluator import evaluate_all_rules
    from app.budgets import evaluate_all_budgets, retry_unsent_alerts
    from app.compliance.retention import purge_expired

    async with SessionLocal() as db:
        # Commit after each step: if a later one fails, alerts already sent must stay recorded or they go out again
        await evaluate_all_rules(db)  # commits per rule
        await evaluate_all_budgets(db)
        await db.commit()
        await retry_unsent_alerts(db)  # commits around each message
        await purge_expired(db)  # commits per org
        await billing.tick(db)  # commits per org; does nothing without the SQUARE_* settings


async def run_forever(cycle_seconds: float = CYCLE_SECONDS) -> None:
    """Run a cycle every ``cycle_seconds``. A failed cycle is logged; the loop continues."""
    while True:
        await asyncio.sleep(cycle_seconds)
        try:
            await run_cycle()
            logger.debug("alert worker cycle complete")
        except Exception as exc:
            logger.warning("Alert worker error: %s", exc)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logger.info("agent-kit Cloud worker started (%.0fs cadence)", CYCLE_SECONDS)
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
