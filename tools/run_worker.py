"""Run the pipeline worker (PROJECT.md §11).

Claims jobs from the Postgres queue and runs the stage handlers. Safe to run
several of these side by side — `FOR UPDATE SKIP LOCKED` means workers never
block each other or claim the same job.

    python tools/run_worker.py                       # run until stopped
    python tools/run_worker.py --once                # drain the queue and exit
    python tools/run_worker.py --concurrency 8
    python tools/run_worker.py --types parse_document,extract_invoice

`--types` gives a worker a dedicated lane. Useful when one dependency is slow:
a pool pinned to `push_bill` keeps QuickBooks moving even while extraction is
backed up behind a rate-limited provider.

Ctrl-C stops claiming new work and waits for in-flight jobs to finish.
"""

from __future__ import annotations

import argparse

# `_common` must be imported before anything under `app.` — importing it is what
# puts `backend/` on sys.path.
from _common import die, heading, run
from app.core.config import settings
from app.db.enums import JobType


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--concurrency", type=int, default=None,
        help=f"jobs in flight (default: {settings.worker_concurrency})",
    )
    parser.add_argument(
        "--once", action="store_true",
        help="drain the queue once and exit instead of polling forever",
    )
    parser.add_argument(
        "--types",
        help="comma-separated job types to handle; omit to handle all",
    )
    return parser.parse_args()


def parse_types(raw: str | None) -> list[JobType] | None:
    if not raw:
        return None

    wanted: list[JobType] = []
    for name in (n.strip() for n in raw.split(",") if n.strip()):
        try:
            wanted.append(JobType(name))
        except ValueError:
            valid = ", ".join(t.value for t in JobType)
            die(f"unknown job type {name!r}.\nValid types: {valid}")
    return wanted


async def main() -> int:
    args = parse_args()
    job_types = parse_types(args.types)

    from app.workers.runner import run_worker

    stats = await run_worker(
        concurrency=args.concurrency, job_types=job_types, once=args.once
    )

    heading("Worker finished")
    print(f"  {stats.summary()}")
    if stats.by_type:
        for job_type, count in sorted(stats.by_type.items()):
            print(f"    {job_type:<24} {count}")

    # A dead-lettered job is an operational problem, so it shows up in the exit
    # code where a shell loop or CI step can notice it.
    return 1 if stats.dead_lettered else 0


if __name__ == "__main__":
    run(main)
