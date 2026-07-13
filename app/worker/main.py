"""Worker entrypoint: `python -m app.worker.main`.
Deployed separately from the API (own Cloud Run service / K8s deployment)."""
import asyncio
import logging

from app.worker.process_activity import award_holding_income, process_activity, run_decay
from app.worker.queue import worker_loop

logging.basicConfig(level=logging.INFO)

HANDLERS = {
    "process_activity": process_activity,
    "run_decay": run_decay,
    "holding_income": award_holding_income,
}

if __name__ == "__main__":
    asyncio.run(worker_loop(HANDLERS))
