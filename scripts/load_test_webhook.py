#!/usr/bin/env python3
"""Reproducible local load test and chaos fault-injection harness for DevHelm Stage 1."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import platform
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = PROJECT_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.db.bootstrap import ensure_schema_compatibility
from app.db.models import ActionDraft, AnalysisResult, BackgroundJob, JobStatus, PRHeadState, Repository, WebhookDelivery
from app.db.session import configure_sqlite_engine


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _sign_body(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


@dataclass
class MockLLMState:
    delay_ms: int = 80
    fail_429_remaining: int = 0
    retry_after_seconds: float = 0.15
    total_requests: int = 0
    rate_limited_requests: int = 0
    succeeded_requests: int = 0


class LocalMockLLMServer:
    """Zero-cost local OpenAI-compatible mock server with configurable latency and 429 injection."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.state = MockLLMState()
        self._lock = threading.Lock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def _build_app(self) -> FastAPI:
        app = FastAPI(title="DevHelm Local Mock LLM")

        @app.post("/chat/completions")
        async def chat_completions() -> JSONResponse:
            with self._lock:
                self.state.total_requests += 1
                if self.state.fail_429_remaining > 0:
                    self.state.fail_429_remaining -= 1
                    self.state.rate_limited_requests += 1
                    retry_after = str(self.state.retry_after_seconds)
                    return JSONResponse(
                        status_code=429,
                        headers={"Retry-After": retry_after},
                        content={"error": {"message": "Injected 429 rate limit", "type": "rate_limit_error"}},
                    )
                delay = self.state.delay_ms / 1000.0

            if delay > 0:
                await asyncio.sleep(delay)

            with self._lock:
                self.state.succeeded_requests += 1

            structured = {
                "failure_summary": "Container registry mirror returned HTTP 503 during dependency fetch.",
                "failure_type": "dependency",
                "plan": ["Inspect failed job logs", "Extract canonical error signature", "Verify upstream mirror"],
                "executed_steps": ["Normalized CI failure stack", "Classified root cause as dependency outage"],
                "first_error": "RuntimeError: upstream registry mirror returned status 503",
                "root_cause": "Shared CI dependency mirror outage (HTTP 503) affecting all concurrent PR builds.",
                "possible_causes": ["Upstream mirror overload", "Transient registry gateway 503"],
                "fix_steps": ["Retry workflow once mirror recovers", "Configure fallback registry mirror"],
                "debug_steps": ["Inspect mirror health endpoint", "Check CI cache hit rate"],
                "related_files": ["pyproject.toml", ".github/workflows/ci.yml"],
                "is_merge_blocking": True,
                "blocking_reason": "Required CI check failed with status 503.",
                "confidence": 0.91,
            }
            return JSONResponse(
                content={
                    "id": f"mock-{uuid.uuid4().hex[:8]}",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": json.dumps(structured)},
                            "finish_reason": "stop",
                        }
                    ],
                }
            )

        return app

    def configure(self, *, delay_ms: int, fail_429_count: int = 0, retry_after_seconds: float = 0.15) -> None:
        with self._lock:
            self.state.delay_ms = delay_ms
            self.state.fail_429_remaining = fail_429_count
            self.state.retry_after_seconds = retry_after_seconds
            self.state.total_requests = 0
            self.state.rate_limited_requests = 0
            self.state.succeeded_requests = 0

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "total_requests": self.state.total_requests,
                "rate_limited_requests": self.state.rate_limited_requests,
                "succeeded_requests": self.state.succeeded_requests,
            }

    def start(self) -> None:
        config = uvicorn.Config(self._build_app(), host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("Mock LLM server failed to start")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)


def _seed_repo(database_url: str, full_name: str) -> str:
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
    engine = create_engine(database_url, **kwargs)
    configure_sqlite_engine(engine)
    ensure_schema_compatibility(engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    try:
        with SessionCls() as db:
            owner, name = full_name.split("/", 1)
            existing = db.query(Repository).filter(Repository.full_name == full_name).one_or_none()
            if existing is None:
                repo = Repository(owner=owner, name=name, full_name=full_name)
                db.add(repo)
                db.commit()
                db.refresh(repo)
                return str(repo.id)
            return str(existing.id)
    finally:
        engine.dispose()


def _reset_benchmark_tables(database_url: str) -> None:
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
    engine = create_engine(database_url, **kwargs)
    configure_sqlite_engine(engine)
    try:
        with engine.begin() as conn:
            for table in (
                "stream_events",
                "action_drafts",
                "analysis_results",
                "background_jobs",
                "singleflight_groups",
                "pr_head_states",
                "webhook_deliveries",
                "workflow_runs",
            ):
                conn.execute(text(f"DELETE FROM {table}"))
    finally:
        engine.dispose()


def _make_session_factory(database_url: str):
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
    engine = create_engine(database_url, **kwargs)
    configure_sqlite_engine(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _spawn_api_server(port: int, env: dict[str, str], *, workers: int = 1) -> subprocess.Popen[str]:
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    if workers > 1:
        cmd.extend(["--workers", str(workers)])
    proc = subprocess.Popen(
        cmd,
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(f"API server exited prematurely: {out}\n{err}")
        try:
            resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5)
            if resp.status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    proc.terminate()
    raise RuntimeError("API server failed health check within 20s")


def _spawn_worker(
    env: dict[str, str],
    *,
    worker_id: str,
    concurrency: int,
    lease_ttl: float,
    heartbeat: float,
    poll_interval: float,
    per_repo_max_inflight: int,
    disable_singleflight: bool = False,
) -> subprocess.Popen[str]:
    cmd = [
        sys.executable,
        "-m",
        "app.worker",
        "--worker-id",
        worker_id,
        "--concurrency",
        str(concurrency),
        "--lease-ttl",
        str(lease_ttl),
        "--heartbeat",
        str(heartbeat),
        "--poll-interval",
        str(poll_interval),
        "--per-repo-max-inflight",
        str(per_repo_max_inflight),
    ]
    if disable_singleflight:
        cmd.append("--disable-singleflight")
    return subprocess.Popen(
        cmd,
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _terminate_proc(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3.0)


def _build_noisy_shared_outage_log(pr_number: int, *, padding_bytes: int = 0) -> str:
    pid = random.randint(10000, 99999)
    port = random.randint(40000, 65000)
    req_uuid = str(uuid.uuid4())
    addr = f"0x7f{random.randint(1000000000, 9999999999):x}"
    ts = f"2026-12-01T12:{pr_number % 60:02d}:{(pr_number * 7) % 60:02d}.{random.randint(100, 999)}Z"
    base_lines = [
        f"{ts} [pid {pid}] PR #{pr_number} workspace=/runner/_work/bench/service/build-{pr_number}",
        f"{ts} INFO fetching dependency wheel via 127.0.0.1:{port} req={req_uuid} obj={addr} in {random.uniform(1.1, 9.9):.2f}s",
        "Traceback (most recent call last):",
        f'  File "/tmp/pytest-of-ci/pytest-{pr_number}/env/bootstrap.py", line 42, in fetch_deps',
        "    raise RuntimeError('upstream registry mirror returned status 503')",
        "ERROR RuntimeError: upstream registry mirror returned status 503",
    ]
    if padding_bytes > 0:
        line = f"{ts} DEBUG build progress chunk seq={pr_number} addr={addr} status=ok\n"
        repeat = max(1, padding_bytes // len(line))
        base_lines.extend([line.strip()] * repeat)
    return "\n".join(base_lines)


def _build_unique_failure_log(tag: str, pr_number: int) -> str:
    return (
        f"2026-12-01T12:00:00.000Z [pid {1000 + pr_number}] PR #{pr_number}\n"
        f"Traceback (most recent call last):\n"
        f'  File "app/modules/{tag}.py", line {10 + pr_number}, in execute\n'
        f"    raise AssertionError('unique chaos failure {tag}-{pr_number}')\n"
        f"ERROR AssertionError: unique chaos failure {tag}-{pr_number}\n"
    )


async def benchmark_1_webhook_burst(
    *,
    api_base: str,
    repo_full_name: str,
    secret: str,
    database_url: str,
    unique_count: int,
    duplicate_count: int,
    concurrency: int,
    log_bytes: int,
) -> dict[str, Any]:
    _reset_benchmark_tables(database_url)
    shared_padding = "INFO step output ok\n" * max(1, log_bytes // 20)
    unique_items: list[tuple[str, bytes, str]] = []
    for i in range(unique_count):
        delivery_id = f"bench1-uniq-{i}"
        payload = {
            "repository": {"full_name": repo_full_name},
            "workflow_run": {
                "id": 50000 + i,
                "name": "CI",
                "status": "completed",
                "conclusion": "failure",
                "head_sha": f"sha-b1-{i:04d}",
                "pull_requests": [{"number": i + 1}],
                "logs_text": shared_padding + "ERROR AssertionError: burst test failure\n",
            },
        }
        raw = json.dumps(payload).encode("utf-8")
        unique_items.append((delivery_id, raw, _sign_body(raw, secret)))

    duplicate_items = unique_items[:duplicate_count]
    all_requests = unique_items + duplicate_items
    random.shuffle(all_requests)

    sem = asyncio.Semaphore(concurrency)
    latencies_ms: list[float] = []
    status_codes: list[int] = []
    dup_flags = 0

    async with httpx.AsyncClient(base_url=api_base, timeout=30.0) as client:
        # Warm up connection pool and route handler once.
        await client.get("/health")

        async def _send(item: tuple[str, bytes, str]) -> None:
            nonlocal dup_flags
            delivery_id, raw, sig = item
            async with sem:
                t0 = time.perf_counter()
                resp = await client.post(
                    "/api/webhooks/github",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-GitHub-Event": "workflow_run",
                        "X-GitHub-Delivery": delivery_id,
                        "X-Hub-Signature-256": sig,
                    },
                )
                elapsed = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(elapsed)
                status_codes.append(resp.status_code)
                if resp.status_code == 202 and resp.json().get("duplicate") is True:
                    dup_flags += 1

        wall_start = time.perf_counter()
        await asyncio.gather(*(_send(item) for item in all_requests))
        wall_sec = time.perf_counter() - wall_start

    engine, SessionCls = _make_session_factory(database_url)
    try:
        with SessionCls() as db:
            db_deliveries = db.query(WebhookDelivery).count()
            db_jobs = db.query(BackgroundJob).count()
            offloaded = db.query(WebhookDelivery).filter(WebhookDelivery.log_object_key.is_not(None)).count()
    finally:
        engine.dispose()

    total_sent = len(all_requests)
    all_202 = sum(1 for code in status_codes if code == 202)
    return {
        "total_requests": total_sent,
        "unique_sent": unique_count,
        "duplicates_sent": duplicate_count,
        "concurrency": concurrency,
        "log_size_bytes": len((shared_padding + "ERROR AssertionError: burst test failure\n").encode("utf-8")),
        "http_202_count": all_202,
        "dropped_messages": unique_count - db_jobs,
        "db_deliveries": db_deliveries,
        "db_jobs_enqueued": db_jobs,
        "cold_offloaded_deliveries": offloaded,
        "duplicate_responses_detected": dup_flags,
        "idempotency_accuracy_pct": round((100.0 if db_deliveries == unique_count and db_jobs == unique_count else 0.0), 2),
        "wall_seconds": round(wall_sec, 3),
        "qps": round(total_sent / wall_sec, 1) if wall_sec > 0 else 0.0,
        "latency_ms": {
            "p50": _percentile(latencies_ms, 50),
            "p95": _percentile(latencies_ms, 95),
            "p99": _percentile(latencies_ms, 99),
        },
    }


async def _run_singleflight_storm_case(
    *,
    api_base: str,
    repo_full_name: str,
    secret: str,
    database_url: str,
    env: dict[str, str],
    mock_llm: LocalMockLLMServer,
    pr_count: int,
    llm_latency_ms: int,
    singleflight_enabled: bool,
) -> dict[str, Any]:
    _reset_benchmark_tables(database_url)
    mock_llm.configure(delay_ms=llm_latency_ms, fail_429_count=0)

    workers = [
        _spawn_worker(
            env,
            worker_id=f"storm-w{idx}-{'on' if singleflight_enabled else 'off'}",
            concurrency=8,
            lease_ttl=20.0,
            heartbeat=5.0,
            poll_interval=0.05,
            per_repo_max_inflight=16,
            disable_singleflight=not singleflight_enabled,
        )
        for idx in range(2)
    ]

    try:
        async with httpx.AsyncClient(base_url=api_base, timeout=30.0) as client:
            sem = asyncio.Semaphore(32)

            async def _send_pr(pr_num: int) -> None:
                payload = {
                    "repository": {"full_name": repo_full_name},
                    "workflow_run": {
                        "id": 70000 + pr_num,
                        "name": "CI",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": f"sha-storm-{pr_num:04d}",
                        "pull_requests": [{"number": pr_num}],
                        "logs_text": _build_noisy_shared_outage_log(pr_num, padding_bytes=512),
                    },
                }
                raw = json.dumps(payload).encode("utf-8")
                async with sem:
                    resp = await client.post(
                        "/api/webhooks/github",
                        content=raw,
                        headers={
                            "Content-Type": "application/json",
                            "X-GitHub-Event": "workflow_run",
                            "X-GitHub-Delivery": f"storm-{'on' if singleflight_enabled else 'off'}-pr-{pr_num}",
                            "X-Hub-Signature-256": _sign_body(raw, secret),
                        },
                    )
                    resp.raise_for_status()

            t_start = time.perf_counter()
            await asyncio.gather(*(_send_pr(i) for i in range(1, pr_count + 1)))
            ingest_sec = time.perf_counter() - t_start

            deadline = time.monotonic() + 120.0
            while time.monotonic() < deadline:
                metrics = (await client.get("/api/jobs/metrics/queue")).json()
                if metrics["completed"] >= pr_count:
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError(f"Storm run timed out before {pr_count} jobs completed: {metrics}")

            total_sec = time.perf_counter() - t_start
            sf_metrics = (await client.get("/api/jobs/metrics/singleflight")).json()
            queue_metrics = (await client.get("/api/jobs/metrics/queue")).json()
    finally:
        for w in workers:
            _terminate_proc(w)

    llm_snap = mock_llm.snapshot()
    return {
        "singleflight_enabled": singleflight_enabled,
        "pr_count": pr_count,
        "llm_latency_ms": llm_latency_ms,
        "llm_calls": llm_snap["total_requests"],
        "ingest_seconds": round(ingest_sec, 3),
        "total_drain_seconds": round(total_sec, 3),
        "jobs_completed": queue_metrics["completed"],
        "singleflight_db_metrics": sf_metrics,
    }


async def benchmark_3_chaos_fault_injection(
    *,
    api_base: str,
    repo_full_name: str,
    secret: str,
    database_url: str,
    env: dict[str, str],
    mock_llm: LocalMockLLMServer,
) -> dict[str, Any]:
    _reset_benchmark_tables(database_url)
    # Slow LLM (600ms) + 6 injected HTTP 429 responses so worker-A holds live leases when killed.
    mock_llm.configure(delay_ms=600, fail_429_count=6, retry_after_seconds=0.15)

    worker_a = _spawn_worker(
        env,
        worker_id="chaos-worker-a",
        concurrency=2,
        lease_ttl=2.0,
        heartbeat=0.6,
        poll_interval=0.05,
        per_repo_max_inflight=16,
        disable_singleflight=False,
    )
    worker_b = _spawn_worker(
        env,
        worker_id="chaos-worker-b",
        concurrency=4,
        lease_ttl=2.0,
        heartbeat=0.6,
        poll_interval=0.05,
        per_repo_max_inflight=16,
        disable_singleflight=False,
    )

    killed_pid: int | None = None
    in_flight_on_a_when_killed = 0
    engine, SessionCls = _make_session_factory(database_url)

    try:
        async with httpx.AsyncClient(base_url=api_base, timeout=30.0) as client:
            # 1) Enqueue 8 unique-failure jobs for kill -9 + 429 resilience check.
            chaos_job_ids: list[str] = []
            for idx in range(1, 9):
                payload = {
                    "repository": {"full_name": repo_full_name},
                    "workflow_run": {
                        "id": 80000 + idx,
                        "name": "ChaosCI",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": f"sha-chaos-{idx}",
                        "pull_requests": [{"number": 300 + idx}],
                        "logs_text": _build_unique_failure_log("chaos_mod", idx),
                    },
                }
                raw = json.dumps(payload).encode("utf-8")
                resp = await client.post(
                    "/api/webhooks/github",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-GitHub-Event": "workflow_run",
                        "X-GitHub-Delivery": f"chaos-job-{idx}",
                        "X-Hub-Signature-256": _sign_body(raw, secret),
                    },
                )
                resp.raise_for_status()
                chaos_job_ids.append(resp.json()["job_id"])

            # Wait until chaos-worker-a actively holds at least 1 running lease, then SIGKILL it.
            wait_deadline = time.monotonic() + 10.0
            while time.monotonic() < wait_deadline:
                with SessionCls() as db:
                    running_on_a = (
                        db.query(BackgroundJob)
                        .filter(
                            BackgroundJob.worker_id == "chaos-worker-a",
                            BackgroundJob.status == JobStatus.RUNNING,
                        )
                        .count()
                    )
                if running_on_a >= 1:
                    in_flight_on_a_when_killed = running_on_a
                    killed_pid = worker_a.pid
                    os.kill(worker_a.pid, signal.SIGKILL)
                    worker_a.wait(timeout=3.0)
                    break
                await asyncio.sleep(0.05)

            # 2) Same-PR rapid consecutive pushes (PR #500: sha_v1 -> sha_v2 -> sha_v3).
            pr_fencing_deliveries = []
            for version in (1, 2, 3):
                payload = {
                    "repository": {"full_name": repo_full_name},
                    "create_action_draft": True,
                    "workflow_run": {
                        "id": 90500 + version,
                        "name": "PRFenceCI",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": f"sha-pr500-v{version}",
                        "pull_requests": [{"number": 500}],
                        "logs_text": _build_unique_failure_log(f"pr500_v{version}", 500),
                    },
                }
                raw = json.dumps(payload).encode("utf-8")
                resp = await client.post(
                    "/api/webhooks/github",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-GitHub-Event": "workflow_run",
                        "X-GitHub-Delivery": f"chaos-pr500-v{version}",
                        "X-Hub-Signature-256": _sign_body(raw, secret),
                    },
                )
                resp.raise_for_status()
                pr_fencing_deliveries.append(resp.json())
                if version < 3:
                    await asyncio.sleep(0.15)

            # 2b) Inject out-of-order cancelled + failure CI webhooks for stale sha-pr500-v1.
            for late_conclusion in ("cancelled", "failure"):
                late_payload = {
                    "repository": {"full_name": repo_full_name},
                    "create_action_draft": True,
                    "workflow_run": {
                        "id": 90590 if late_conclusion == "cancelled" else 90591,
                        "name": "PRFenceCI",
                        "status": "completed",
                        "conclusion": late_conclusion,
                        "head_sha": "sha-pr500-v1",
                        "pull_requests": [{"number": 500}],
                        "logs_text": _build_unique_failure_log(f"pr500_late_{late_conclusion}", 500),
                    },
                }
                late_raw = json.dumps(late_payload).encode("utf-8")
                late_resp = await client.post(
                    "/api/webhooks/github",
                    content=late_raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-GitHub-Event": "workflow_run",
                        "X-GitHub-Delivery": f"chaos-pr500-late-{late_conclusion}",
                        "X-Hub-Signature-256": _sign_body(late_raw, secret),
                    },
                )
                late_resp.raise_for_status()

            # 3) Singleflight leader supersede chaos: PR #601 and PR #602 share a failure fingerprint;
            # supersede PR #601 mid-flight and verify PR #602 still completes with its own SHA draft.
            shared_chaos_log = (
                "2026-12-01T12:15:00.000Z [pid 31337] ERROR RuntimeError: shared chaos dns outage 503\n"
            )
            for pr_num, sha_val in ((601, "sha-pr601-v1"), (602, "sha-pr602-v1")):
                sf_payload = {
                    "repository": {"full_name": repo_full_name},
                    "create_action_draft": True,
                    "workflow_run": {
                        "id": 91000 + pr_num,
                        "name": "SharedChaosCI",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": sha_val,
                        "pull_requests": [{"number": pr_num}],
                        "logs_text": shared_chaos_log,
                    },
                }
                sf_raw = json.dumps(sf_payload).encode("utf-8")
                sf_resp = await client.post(
                    "/api/webhooks/github",
                    content=sf_raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-GitHub-Event": "workflow_run",
                        "X-GitHub-Delivery": f"chaos-sf-pr{pr_num}-v1",
                        "X-Hub-Signature-256": _sign_body(sf_raw, secret),
                    },
                )
                sf_resp.raise_for_status()

            await asyncio.sleep(0.15)
            pr601_push = {
                "repository": {"full_name": repo_full_name},
                "action": "synchronize",
                "pull_request": {"number": 601, "head": {"sha": "sha-pr601-v2"}},
            }
            pr601_raw = json.dumps(pr601_push).encode("utf-8")
            p601_resp = await client.post(
                "/api/webhooks/github",
                content=pr601_raw,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "chaos-sf-pr601-v2-push",
                    "X-Hub-Signature-256": _sign_body(pr601_raw, secret),
                },
            )
            p601_resp.raise_for_status()

            # Wait for all chaos, PR #500, and PR #601/#602 jobs to settle into terminal states.
            drain_deadline = time.monotonic() + 60.0
            while time.monotonic() < drain_deadline:
                q = (await client.get("/api/jobs/metrics/queue")).json()
                if q["queued"] == 0 and q["running"] == 0 and q["waiting_singleflight"] == 0:
                    break
                await asyncio.sleep(0.15)
            else:
                raise RuntimeError(f"Chaos benchmark did not drain in time: {q}")
    finally:
        _terminate_proc(worker_a)
        _terminate_proc(worker_b)

    with SessionCls() as db:
        chaos_jobs = [db.get(BackgroundJob, uuid.UUID(jid)) for jid in chaos_job_ids]
        chaos_completed = sum(1 for j in chaos_jobs if j is not None and j.status == JobStatus.COMPLETED)
        chaos_reclaimed = sum(1 for j in chaos_jobs if j is not None and int(j.attempts) >= 2)
        chaos_dlq = sum(1 for j in chaos_jobs if j is not None and j.status == JobStatus.DLQ)

        all_analyses = db.query(AnalysisResult).all()
        target_ids = [a.target_id for a in all_analyses]
        duplicate_results = len(target_ids) - len(set(target_ids))

        pr500_state = db.query(PRHeadState).filter(PRHeadState.pr_number == 500).one()
        pr500_jobs = db.query(BackgroundJob).filter(BackgroundJob.pr_number == 500).all()
        pr500_superseded = sum(1 for j in pr500_jobs if j.status == JobStatus.SUPERSEDED)
        pr500_completed_shas = [j.head_sha for j in pr500_jobs if j.status == JobStatus.COMPLETED]
        stale_analyses = (
            db.query(AnalysisResult)
            .filter(AnalysisResult.head_sha.in_(("sha-pr500-v1", "sha-pr500-v2")))
            .count()
        )
        stale_drafts = (
            db.query(ActionDraft)
            .filter(ActionDraft.head_sha.in_(("sha-pr500-v1", "sha-pr500-v2")))
            .count()
        )
        valid_v3_drafts = db.query(ActionDraft).filter(ActionDraft.head_sha == "sha-pr500-v3").count()

        pr602_jobs = db.query(BackgroundJob).filter(BackgroundJob.pr_number == 602).all()
        pr602_completed = all(j.status == JobStatus.COMPLETED for j in pr602_jobs) and len(pr602_jobs) == 1
        pr602_draft = db.query(ActionDraft).filter(ActionDraft.head_sha == "sha-pr602-v1").one_or_none()
        pr602_draft_has_own_sha = bool(pr602_draft and "sha-pr60" in pr602_draft.title and "sha-pr601" not in pr602_draft.title)

    engine.dispose()
    llm_snap = mock_llm.snapshot()
    return {
        "worker_a_killed_sigkill": killed_pid is not None,
        "worker_a_inflight_at_kill": in_flight_on_a_when_killed,
        "chaos_jobs_total": len(chaos_job_ids),
        "chaos_jobs_completed": chaos_completed,
        "chaos_jobs_recovered_via_retry_or_reclaim": chaos_reclaimed,
        "chaos_jobs_dlq": chaos_dlq,
        "lease_recovery_rate_pct": round((chaos_completed / len(chaos_job_ids)) * 100.0, 2),
        "llm_429_injected_and_handled": llm_snap["rate_limited_requests"],
        "llm_succeeded_requests": llm_snap["succeeded_requests"],
        "duplicate_analysis_results": duplicate_results,
        "pr500_latest_head_sha": pr500_state.latest_head_sha,
        "pr500_fencing_token": int(pr500_state.fencing_token),
        "pr500_superseded_jobs": pr500_superseded,
        "pr500_completed_shas": pr500_completed_shas,
        "stale_sha_analysis_overwrites": stale_analyses,
        "stale_sha_action_drafts": stale_drafts,
        "latest_sha_v3_action_drafts": valid_v3_drafts,
        "singleflight_leader_superseded_follower_completed": pr602_completed,
        "singleflight_follower_draft_own_sha": pr602_draft_has_own_sha,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run DevHelm Stage 1 local load tests and chaos benchmarks.")
    parser.add_argument("--database-url", default=None, help="Optional PostgreSQL/SQLite URL (defaults to temp SQLite WAL).")
    parser.add_argument("--object-storage-backend", default="local", choices=["local", "minio", "auto"])
    parser.add_argument("--burst-unique", type=int, default=500, help="Unique deliveries in Benchmark 1.")
    parser.add_argument("--burst-duplicates", type=int, default=100, help="Duplicate deliveries in Benchmark 1.")
    parser.add_argument("--burst-concurrency", type=int, default=32, help="Concurrent HTTP clients in Benchmark 1.")
    parser.add_argument("--api-workers", type=int, default=1, help="Uvicorn API worker processes (use >1 with PostgreSQL).")
    parser.add_argument("--storm-prs", type=int, default=200, help="PR count in Benchmark 2.")
    parser.add_argument("--storm-llm-ms", type=int, default=100, help="Mock LLM latency (ms) in Benchmark 2.")
    parser.add_argument("--output-json", default=None, help="Optional path to save JSON benchmark report.")
    return parser


async def run_all_benchmarks(args: argparse.Namespace) -> dict[str, Any]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="devhelm-bench-"))
    secret = "devhelm-local-bench-secret"
    repo_full_name = "devhelm-bench/core-service"
    api_port = _free_port()
    llm_port = _free_port()
    database_url = args.database_url or f"sqlite:///{(tmp_dir / 'bench.db').as_posix()}"

    mock_llm = LocalMockLLMServer(llm_port)
    mock_llm.start()
    api_proc: subprocess.Popen[str] | None = None

    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": database_url,
            "GITHUB_WEBHOOK_SECRET": secret,
            "LLM_API_KEY": "local-mock-key",
            "LLM_BASE_URL": mock_llm.base_url,
            "LLM_MODEL": "local-mock-llm",
            "MILVUS_ENABLED": "false",
            "AUTO_SYNC_ENABLED": "false",
            "WORKER_EMBEDDED_ENABLED": "false",
            "OBJECT_STORAGE_BACKEND": args.object_storage_backend,
            "OBJECT_STORAGE_DIR": str(tmp_dir / "objects"),
            "CI_LOG_COLD_THRESHOLD_BYTES": "1024",
            "LLM_RATE_LIMIT_RPS": "200",
            "LLM_RATE_LIMIT_BURST": "200",
            "UPSTREAM_MAX_RETRIES": "5",
            "UPSTREAM_BACKOFF_BASE_SECONDS": "0.1",
            "UPSTREAM_CIRCUIT_FAILURE_THRESHOLD": "20",
            "UPSTREAM_CIRCUIT_COOLDOWN_SECONDS": "1.0",
            "PYTHONPATH": str(BACKEND_DIR),
        }
    )

    try:
        _seed_repo(database_url, repo_full_name)
        api_workers = args.api_workers if database_url.startswith("postgresql") else 1
        api_proc = _spawn_api_server(api_port, env, workers=api_workers)
        api_base = f"http://127.0.0.1:{api_port}"

        b1 = await benchmark_1_webhook_burst(
            api_base=api_base,
            repo_full_name=repo_full_name,
            secret=secret,
            database_url=database_url,
            unique_count=args.burst_unique,
            duplicate_count=args.burst_duplicates,
            concurrency=args.burst_concurrency,
            log_bytes=16384,
        )

        b2_off = await _run_singleflight_storm_case(
            api_base=api_base,
            repo_full_name=repo_full_name,
            secret=secret,
            database_url=database_url,
            env=env,
            mock_llm=mock_llm,
            pr_count=args.storm_prs,
            llm_latency_ms=args.storm_llm_ms,
            singleflight_enabled=False,
        )
        b2_on = await _run_singleflight_storm_case(
            api_base=api_base,
            repo_full_name=repo_full_name,
            secret=secret,
            database_url=database_url,
            env=env,
            mock_llm=mock_llm,
            pr_count=args.storm_prs,
            llm_latency_ms=args.storm_llm_ms,
            singleflight_enabled=True,
        )

        b3 = await benchmark_3_chaos_fault_injection(
            api_base=api_base,
            repo_full_name=repo_full_name,
            secret=secret,
            database_url=database_url,
            env=env,
            mock_llm=mock_llm,
        )

        report = {
            "environment": {
                "os": platform.platform(),
                "python": platform.python_version(),
                "cpu_count": os.cpu_count(),
                "database_dialect": "postgresql" if database_url.startswith("postgresql") else "sqlite_wal",
                "object_storage_backend": args.object_storage_backend,
            },
            "benchmark_1_webhook_burst": b1,
            "benchmark_2_singleflight_storm": {
                "singleflight_off": b2_off,
                "singleflight_on": b2_on,
                "llm_call_reduction_pct": round(
                    ((b2_off["llm_calls"] - b2_on["llm_calls"]) / max(1, b2_off["llm_calls"])) * 100.0,
                    2,
                ),
                "drain_speedup_x": round(
                    b2_off["total_drain_seconds"] / max(0.001, b2_on["total_drain_seconds"]),
                    2,
                ),
            },
            "benchmark_3_chaos_injection": b3,
        }
        return report
    finally:
        if api_proc is not None:
            _terminate_proc(api_proc)
        mock_llm.stop()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = asyncio.run(run_all_benchmarks(args))
    formatted = json.dumps(report, indent=2, ensure_ascii=False)
    print(formatted)
    if args.output_json:
        Path(args.output_json).write_text(formatted + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
