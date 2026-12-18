"""
Queues a cleanup job, which deletes old jobs and expired exports.

uv run python -m scripts.queue_cleanup_job
"""

import argparse
import asyncio

from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.enums import JobType
from app.worker import enqueue


async def queue_job() -> None:
  async with AsyncSession(engine, expire_on_commit=False) as session:
    job = await enqueue(session, JobType.cleanup)
  await engine.dispose()
  print(f"Queued cleanup job {job.id}. Follow it at /jobs/{job.id}")


if __name__ == "__main__":
  argparse.ArgumentParser(prog="python -m scripts.queue_cleanup_job", description=__doc__.strip().splitlines()[0]).parse_args()
  asyncio.run(queue_job())
