from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from app.db.bootstrap import ensure_schema_compatibility
from app.db.session import SessionLocal, engine
from app.services.worker_runtime import StatelessWorker


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a stateless DevHelm background worker process.")
    parser.add_argument("--worker-id", default=None, help="Explicit worker identifier.")
    parser.add_argument("--concurrency", type=int, default=4, help="Max concurrent jobs in this worker process.")
    parser.add_argument("--lease-ttl", type=float, default=None, help="Job lease TTL in seconds.")
    parser.add_argument("--heartbeat", type=float, default=None, help="Lease heartbeat interval in seconds.")
    parser.add_argument("--poll-interval", type=float, default=None, help="Queue poll interval in seconds.")
    parser.add_argument("--per-repo-max-inflight", type=int, default=None, help="Max inflight jobs per repository.")
    parser.add_argument("--disable-singleflight", action="store_true", help="Disable singleflight aggregation.")
    parser.add_argument("--once", action="store_true", help="Drain currently queued jobs and exit.")
    return parser


async def _run_worker(args: argparse.Namespace) -> int:
    ensure_schema_compatibility(engine)
    worker = StatelessWorker(
        session_factory=SessionLocal,
        worker_id=args.worker_id,
        concurrency=args.concurrency,
        lease_ttl_seconds=args.lease_ttl,
        heartbeat_interval_seconds=args.heartbeat,
        poll_interval_seconds=args.poll_interval,
        per_repo_max_inflight=args.per_repo_max_inflight,
        singleflight_enabled=False if args.disable_singleflight else None,
    )

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:
            pass

    if args.once:
        await worker.drain_once()
        return 0

    await worker.run_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    return asyncio.run(_run_worker(args))


if __name__ == "__main__":
    sys.exit(main())
