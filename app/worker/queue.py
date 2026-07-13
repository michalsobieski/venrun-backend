"""Job queue.

v1: Postgres-backed (FOR UPDATE SKIP LOCKED) — zero extra infrastructure,
transactionally consistent with the data it processes, fine into the
thousands of activities/day. The JobQueue protocol is the seam: when volume
demands, add a PubSubQueue implementing the same three methods and flip
settings.queue_backend. Nothing else changes.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional, Protocol

from app.db import repo

log = logging.getLogger(__name__)


class JobQueue(Protocol):
    async def enqueue(self, kind: str, payload: dict[str, Any]) -> None: ...
    async def dequeue(self) -> Optional[dict]: ...
    async def complete(self, job: dict, error: str | None = None) -> None: ...


class PostgresQueue:
    MAX_ATTEMPTS = 5

    async def enqueue(self, kind: str, payload: dict[str, Any]) -> None:
        pool = await repo.get_pool()
        await pool.execute(
            "INSERT INTO jobs (kind, payload) VALUES ($1, $2)",
            kind, json.dumps(payload),
        )

    async def dequeue(self) -> Optional[dict]:
        pool = await repo.get_pool()
        row = await pool.fetchrow(
            """
            UPDATE jobs SET locked_at = now(), attempts = attempts + 1
            WHERE job_id = (
                SELECT job_id FROM jobs
                WHERE done_at IS NULL AND failed_at IS NULL
                  AND run_after <= now()
                  AND (locked_at IS NULL OR locked_at < now() - interval '10 minutes')
                ORDER BY job_id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING job_id, kind, payload, attempts
            """
        )
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "kind": row["kind"],
            "payload": json.loads(row["payload"]),
            "attempts": row["attempts"],
        }

    async def complete(self, job: dict, error: str | None = None) -> None:
        pool = await repo.get_pool()
        if error is None:
            await pool.execute("UPDATE jobs SET done_at = now() WHERE job_id = $1", job["job_id"])
        elif job["attempts"] >= self.MAX_ATTEMPTS:
            await pool.execute(
                "UPDATE jobs SET failed_at = now(), error = $2 WHERE job_id = $1",
                job["job_id"], error,
            )
        else:  # release for retry with backoff
            await pool.execute(
                """UPDATE jobs SET locked_at = NULL, error = $2,
                   run_after = now() + (interval '30 seconds' * attempts)
                   WHERE job_id = $1""",
                job["job_id"], error,
            )


QUEUE: JobQueue = PostgresQueue()


async def worker_loop(handlers: dict[str, Any], poll_s: float = 1.0) -> None:
    """Long-running consumer. Run as its own process/deployment
    (`python -m app.worker.main`), scaled independently of the API."""
    log.info("worker loop starting; handlers=%s", list(handlers))
    while True:
        job = await QUEUE.dequeue()
        if job is None:
            await asyncio.sleep(poll_s)
            continue
        handler = handlers.get(job["kind"])
        if handler is None:
            await QUEUE.complete(job, error=f"no handler for {job['kind']}")
            continue
        try:
            await handler(job["payload"])
            await QUEUE.complete(job)
        except Exception as e:  # noqa: BLE001 — worker must survive anything
            log.exception("job %s failed", job["job_id"])
            await QUEUE.complete(job, error=str(e))
